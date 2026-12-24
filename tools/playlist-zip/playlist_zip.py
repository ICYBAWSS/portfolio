#!/usr/bin/env python3
"""Turn a list of songs into a zip of audio files, via YouTube search + yt-dlp.

  python playlist_zip.py              open http://localhost:8000 on this device
  python playlist_zip.py --lan        also let other devices on your wifi use it
  python playlist_zip.py songs.txt    no web page, just write songs.zip

Needs: pip install -U "yt-dlp[default]", plus Deno or Node (22+) on the PATH.
ffmpeg is optional (adds title/artist tags and the MP3 option).
Only download music you have the right to download.
"""
import argparse
import json
import re
import shutil
import socket
import sys
import tempfile
import threading
import unicodedata
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse

try:
    import yt_dlp
except ImportError:
    sys.exit('yt-dlp is missing. Run:  pip install -U "yt-dlp[default]"')

WORKERS = 3
HAS_FFMPEG = bool(shutil.which("ffmpeg"))
COOKIES = None
WORK = None  # temp folder, set in main()
JOBS = {}

# Versions people rarely want unless they typed the word themselves.
VARIANTS = {
    "live", "cover", "karaoke", "instrumental", "remix", "sped", "slowed", "reverb",
    "nightcore", "8d", "reaction", "tutorial", "lesson", "acoustic", "loop", "hour",
    "hours", "concert", "mashup", "teaser", "trailer", "parody", "bass",
    "unplugged", "session", "sessions", "demo", "rehearsal",
}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}


# ---------- picking songs ----------

def parse_list(text):
    """One song per line; tolerates '1. ', '2) ', '- ' and bullet prefixes."""
    lines = (re.sub(r"^\s*(?:\d+[.)]\s+|[-*•–]\s+)", "", l).strip() for l in text.splitlines())
    return [l for l in lines if l]


def words(s):
    s = unicodedata.normalize("NFKD", s.casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return set(re.findall(r"\w+", re.sub(r"['’]", "", s)))


def coverage(query, entry):
    """How much of what was typed appears in the video's title/channel (0-1)."""
    want = words(query) - {"by", "ft", "feat", "the", "a", "and"} or words(query)
    have = words(f"{entry.get('title') or ''} {entry.get('channel') or ''}")
    return len(want & have) / len(want) if want else 0


def score(query, entry, rank):
    title, channel = words(entry.get("title") or ""), entry.get("channel") or ""
    s = 10 * coverage(query, entry) - 0.5 * rank
    s -= 4 * len((title & VARIANTS) - words(query))
    if channel.endswith("- Topic"):  # label-supplied album audio
        s += 2
    elif "audio" in title:
        s += 1
    duration = entry.get("duration")
    if duration and not 60 <= duration <= 900:
        s -= 5
    return s


def is_url(s):
    return bool(re.match(r"https?://", s))


def candidates(query):
    """Best matches first, as (url, title, looks_right)."""
    if is_url(query):
        if urlparse(query).hostname not in YOUTUBE_HOSTS:
            raise ValueError("Only YouTube links are supported")
        return [(query, query, True)]
    with yt_dlp.YoutubeDL({**base_options(), "extract_flat": True}) as ydl:
        found = ydl.extract_info(f"ytsearch8:{query}", download=False).get("entries") or []
    found = [e for e in found if e and e.get("id") and e.get("live_status") not in ("is_live", "is_upcoming")]
    ranked = sorted(enumerate(found), key=lambda p: -score(query, p[1], p[0]))
    return [(f"https://www.youtube.com/watch?v={e['id']}", e.get("title") or "", coverage(query, e) >= 0.6)
            for _, e in ranked[:3]]


# ---------- downloading ----------

class Quiet:
    def debug(self, msg): pass
    info = warning = error = debug


def base_options():
    opts = {"quiet": True, "noprogress": True, "logger": Quiet(), "noplaylist": True,
            "retries": 5, "socket_timeout": 30, "js_runtimes": {"deno": {}, "node": {}}}
    if COOKIES:
        opts["cookiefile"] = COOKIES
    return opts


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    while len(s.encode()) > 180:  # phone filesystems cap names at 255 bytes
        s = s[:-1]
    return s.strip(" .") or "untitled"


def friendly(err):
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(err)).replace("ERROR: ", "").strip()
    if "not a bot" in msg:
        return "YouTube wants a sign-in from this network. Try other wifi/mobile data, or --cookies."
    return msg[:200] or type(err).__name__


def fetch(url, song, folder, number, fmt):
    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if total:
            song["percent"] = min(100, int(100 * d.get("downloaded_bytes", 0) / total))

    opts = {**base_options(), "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": {"default": str(folder / f"{number}.%(ext)s").replace("\\", "/")},
            "progress_hooks": [hook], "postprocessors": []}
    if fmt == "mp3":
        opts["postprocessors"].append(
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "0"})
    if HAS_FFMPEG:
        opts["postprocessors"].append({"key": "FFmpegMetadata"})
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [Path(d["filepath"]) for d in info.get("requested_downloads") or [] if d.get("filepath")]
    if not files or not files[0].exists():
        raise RuntimeError("Nothing was downloaded")
    return files[0], info.get("title") or ""


def do_song(job, i, on_update):
    song = job["songs"][i]
    number = str(i + 1).zfill(max(2, len(str(len(job["songs"])))))
    try:
        song["status"] = "searching"
        options = candidates(song["query"])
        if not options:
            raise RuntimeError("No match found")
        for attempt, (url, title, sure) in enumerate(options):
            song.update(status="downloading", percent=0, url=url, match=title, sure=sure)
            try:
                path, title = fetch(url, song, job["dir"], number, job["format"])
                break
            except Exception:
                if attempt == len(options) - 1:
                    raise
        name = title if is_url(song["query"]) else song["query"]
        song.update(status="done", match=title, percent=100)
        song["_file"] = (path, f"{number} - {safe_name(name)}{path.suffix}")
    except Exception as e:
        song.update(status="failed", error=friendly(e))
    on_update(song)


def run_job(job, zip_path, on_update=lambda song: None):
    try:
        job["dir"].mkdir(parents=True)
        with ThreadPoolExecutor(WORKERS) as pool:
            list(pool.map(lambda i: do_song(job, i, on_update), range(len(job["songs"]))))
        done = [s["_file"] for s in job["songs"] if "_file" in s]
        if done:
            # Audio is already compressed, so store it as is.
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
                for path, name in done:
                    z.write(path, f"{job['name']}/{name}")
            job["zip"] = zip_path
        job["status"] = "ready" if done else "failed"
    except Exception as e:
        job.update(status="failed", error=friendly(e))
    finally:
        shutil.rmtree(job["dir"], ignore_errors=True)


def new_job(name, songs, fmt):
    job_id = uuid.uuid4().hex
    return {"id": job_id, "name": safe_name(name or "playlist"), "status": "working",
            "format": "mp3" if fmt == "mp3" and HAS_FFMPEG else "m4a", "dir": WORK / job_id,
            "songs": [{"query": q, "status": "waiting"} for q in songs]}


# ---------- web page ----------

PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Playlist to zip</title>
<style>
:root{color-scheme:light dark;--bg:#f6f5f2;--card:#fff;--ink:#1c1b19;--dim:#6b6861;--line:#dedbd3;--go:#1f6f4a;--on:#fff;--bad:#b3261e;--warn:#8a5a00}
@media(prefers-color-scheme:dark){:root{--bg:#161614;--card:#21201e;--ink:#f0eee9;--dim:#a29e95;--line:#3a3835;--go:#7fd1a6;--on:#10231a;--bad:#ff9c93;--warn:#f0c060}}
*{box-sizing:border-box}[hidden]{display:none!important}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,sans-serif}
main{max-width:560px;margin:auto;padding:20px 16px 120px}h1{font-size:24px;margin:0 0 16px}
label{display:block;font-weight:600;margin:14px 0 6px}
input,textarea,select{width:100%;font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px}
textarea{height:42vh;resize:vertical}
.bar{position:fixed;inset:auto 0 0;padding:12px 16px calc(12px + env(safe-area-inset-bottom));background:var(--bg);border-top:1px solid var(--line)}
.bar>*{display:block;width:100%;max-width:528px;margin:auto}
.btn{font:inherit;font-weight:600;text-align:center;text-decoration:none;padding:14px;border:0;border-radius:10px;background:var(--go);color:var(--on)}
.file{width:100%;margin-top:8px;background:var(--card);color:var(--ink);border:1px solid var(--line)}
.btn:disabled{opacity:.55}.plain{background:none;color:var(--ink);padding:10px;margin-top:4px}
ol{list-style:none;margin:0;padding:0}li{padding:12px 0;border-bottom:1px solid var(--line)}
.top{display:flex;gap:12px;justify-content:space-between}.q{font-weight:600;overflow-wrap:anywhere}
.s{color:var(--dim);white-space:nowrap;font-variant-numeric:tabular-nums}
.m{font-size:14px;color:var(--dim);overflow-wrap:anywhere}.m a{color:inherit}
.bad{color:var(--bad)}.warn{color:var(--warn)}#msg{margin:0 0 8px}
</style></head><body><main>
<h1 id="h">Playlist to zip</h1><p id="msg" role="status" hidden></p>
<form id="form"><label for="name">Playlist name</label><input id="name" placeholder="playlist" autocomplete="off">
<label for="songs">Songs, one per line</label>
<textarea id="songs" required placeholder="Artist - Song title&#10;Artist - Another song&#10;or a YouTube link"></textarea>
<button type="button" class="btn file" id="pick">Load a text file</button><input type="file" id="file" accept=".txt,text/plain" hidden>
<div id="fmtbox" hidden><label for="fmt">Format</label><select id="fmt"><option value="m4a">M4A (original quality, fastest)</option><option value="mp3">MP3</option></select></div>
</form><ol id="list" hidden></ol></main>
<div class="bar"><button class="btn" id="go" form="form">Get songs</button><a class="btn" id="zip" hidden>Download zip</a><button class="btn plain" id="again" hidden>Edit list</button></div>
<script>
const $=id=>document.getElementById(id);let timer;
$('fmtbox').hidden=!__MP3__;
try{$('songs').value=localStorage.songs||'';$('name').value=localStorage.name||''}catch(e){}
function say(t,c){$('msg').textContent=t||'';$('msg').className=c||'';$('msg').hidden=!t}
function el(tag,cls,text){const e=document.createElement(tag);e.className=cls;e.textContent=text;return e}
function view(job){$('form').hidden=$('go').hidden=job;$('list').hidden=!job;if(!job){$('zip').hidden=$('again').hidden=true;$('h').textContent='Playlist to zip'}}
$('form').onsubmit=async e=>{e.preventDefault();say();$('go').disabled=true;
 try{localStorage.songs=$('songs').value;localStorage.name=$('name').value}catch(e){}
 try{const r=await fetch('/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:$('name').value,songs:$('songs').value,format:$('fmt').value})});
  const d=await r.json();if(!r.ok)throw Error(d.error);location.hash=d.id;poll()}
 catch(e){say(e instanceof TypeError?'Can\'t reach the script. Is it still running?':e.message,'bad')}
 $('go').disabled=false};
$('pick').onclick=()=>$('file').click();
$('file').onchange=async()=>{const f=$('file').files[0];if(!f)return;
 try{if(f.size>1e6)throw Error('That file is too big to be a song list');
  const b=new Uint8Array(await f.arrayBuffer()),enc=b[0]==255&&b[1]==254?'utf-16le':b[0]==254&&b[1]==255?'utf-16be':'utf-8',t=new TextDecoder(enc).decode(b);
  if(t.includes('\0'))throw Error('That doesn\'t look like a text file');
  if(!t.trim())throw Error('That file is empty');
  $('songs').value=t.trim();$('name').value=f.name.replace(/\.[^.]*$/,'');say('Loaded '+f.name)}
 catch(e){say(e.message||'Couldn\'t read that file','bad')}
 $('file').value=''};
$('again').onclick=()=>{clearTimeout(timer);history.replaceState(0,'','/');say();view(false)};
async function poll(){clearTimeout(timer);const id=location.hash.slice(1);if(!id)return;
 let j;try{const r=await fetch('/jobs/'+id);if(r.status==404){history.replaceState(0,'','/');view(false);return say('The script was restarted, so that download is gone. Start it again below.','bad')}j=await r.json()}
 catch(e){say('Lost contact with the script. Retrying…','bad');timer=setTimeout(poll,2000);return}
 if(location.hash.slice(1)!=id)return;
 view(true);$('h').textContent=j.name;const n=j.songs.filter(s=>s.status=='done').length,f=j.songs.filter(s=>s.status=='failed').length;
 say(j.error||(n+' of '+j.songs.length+' downloaded'+(f?', '+f+' failed':'')),j.status=='failed'?'bad':'');
 $('list').replaceChildren(...j.songs.map(s=>{const li=document.createElement('li'),t=el('div','top','');
  t.append(el('span','q',s.query),el('span','s'+(s.status=='failed'?' bad':''),s.status=='downloading'?(s.percent||0)+'%':s.status));li.append(t);
  if(s.error)li.append(el('div','m bad',s.error));
  if(s.match){const m=el('div','m',s.sure?'':'Check this one: '),a=el('a','',s.match);if(!s.sure)m.classList.add('warn');a.href=s.url;a.target='_blank';a.rel='noopener';m.append(a);li.append(m)}
  return li}));
 const over=j.status!='working';$('again').hidden=!over;$('zip').hidden=j.status!='ready';$('zip').href='/jobs/'+id+'/zip';
 if(!over)timer=setTimeout(poll,1000)}
poll();
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args): pass

    def reply(self, code, body, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            page = PAGE.replace("__MP3__", "true" if HAS_FFMPEG else "false")
            return self.reply(200, page.encode(), "text/html; charset=utf-8")
        m = re.fullmatch(r"/jobs/([0-9a-f]{32})(/zip)?", path)
        job = JOBS.get(m[1]) if m else None
        if not job:
            return self.reply(404, {"error": "Not found"})
        if not m[2]:
            songs = [{k: v for k, v in s.copy().items() if k != "_file"} for s in job["songs"]]
            return self.reply(200, {"name": job["name"], "status": job["status"],
                                    "error": job.get("error"), "songs": songs})
        if "zip" not in job:
            return self.reply(409, {"error": "Not ready yet"})
        with open(job["zip"], "rb") as f:
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(job["zip"].stat().st_size))
            self.send_header("Content-Disposition",
                             f"attachment; filename=\"playlist.zip\"; filename*=UTF-8''{quote(job['name'], safe='')}.zip")
            self.end_headers()
            try:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
            except ConnectionError:
                pass  # phone cancelled the download

    def do_POST(self):
        # Requiring JSON stops other websites from submitting jobs via a plain form.
        if self.path != "/jobs" or self.headers.get_content_type() != "application/json":
            return self.reply(404, {"error": "Not found"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= 1_000_000:
                raise ValueError
            data = json.loads(self.rfile.read(size))
            songs, name = parse_list(data["songs"]), str(data.get("name") or "")
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply(400, {"error": "Couldn't read that list"})
        if not songs:
            return self.reply(400, {"error": "Add at least one song"})
        job = new_job(name, songs, data.get("format"))
        JOBS[job["id"]] = job
        threading.Thread(target=run_job, args=(job, WORK / f"{job['id']}.zip"), daemon=True).start()
        self.reply(200, {"id": job["id"]})


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 80))  # sends nothing; just picks the outgoing interface
            return s.getsockname()[0]
        except OSError:
            return "<this device's IP>"


def main():
    global COOKIES, WORK
    p = argparse.ArgumentParser(description="Turn a list of songs into a zip.")
    p.add_argument("list", nargs="?", help="text file with one song per line (skips the web page)")
    p.add_argument("--lan", action="store_true", help="let other devices on your wifi open the page")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--mp3", action="store_true", help="with a list file: convert to MP3 (needs ffmpeg)")
    p.add_argument("--cookies", help="cookies.txt, if YouTube asks for a sign-in")
    args = p.parse_args()
    COOKIES = args.cookies
    if args.mp3 and not HAS_FFMPEG:
        p.error("--mp3 needs ffmpeg")
    if not (shutil.which("deno") or shutil.which("node")):
        print("Warning: no Deno or Node found. YouTube downloads may fail without one.")

    with tempfile.TemporaryDirectory(prefix="playlist-zip-", ignore_cleanup_errors=True) as tmp:
        WORK = Path(tmp)
        if args.list:
            src = Path(args.list)
            songs = parse_list(src.read_text(encoding="utf-8-sig"))
            if not songs:
                sys.exit("That list is empty")
            job, out = new_job(src.stem, songs, "mp3" if args.mp3 else "m4a"), src.with_suffix(".zip")

            def show(s):
                if s["status"] == "failed":
                    print(f"FAILED  {s['query']}: {s['error']}")
                else:
                    print(f"{'ok    ' if s['sure'] else 'CHECK '}  {s['query']}  ->  {s['match']}")
            run_job(job, out, show)
            if job["status"] != "ready":
                sys.exit(job.get("error") or "Nothing downloaded")
            print(f"Saved {out}")
            return
        server = ThreadingHTTPServer(("0.0.0.0" if args.lan else "127.0.0.1", args.port), Handler)
        print(f"Open http://{lan_ip() if args.lan else 'localhost'}:{args.port}   (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
