import os
import re
import sys
import time
import uuid
import shutil
import secrets
import zipfile
import threading
import subprocess
from urllib.parse import urlparse

from flask import Flask, render_template, request, send_from_directory, jsonify
import requests

print("Loading Downloader Bro...")


# ---------------------------------------------------------------------------
# AUTO-UPDATE yt-dlp
# Sites like YouTube and TikTok change often, and old yt-dlp versions break.
# So we ask pip to upgrade yt-dlp every time the app starts (before we load it),
# and again if a download fails in a way that looks like "the site changed".
# ---------------------------------------------------------------------------
def update_ytdlp():
    """Upgrade yt-dlp. Returns True only if a newer version was installed."""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]"],
            capture_output=True, text=True, timeout=180,
        )
        return "Successfully installed" in result.stdout
    except Exception as e:
        print(f"(Could not check for yt-dlp updates: {e})")
        return False


print("Checking for yt-dlp updates...")
update_ytdlp()

import yt_dlp  # noqa: E402  (imported after the update on purpose)

print(f"Using yt-dlp version {yt_dlp.version.__version__}")

# YouTube now needs a small JavaScript program (Deno, or Node.js) installed on the PC.
# Without it YouTube downloads can be slow, missing qualities, or fail.
JS_RUNTIMES = None
if shutil.which("deno"):
    print("JavaScript runtime found: Deno (good for YouTube)")
elif shutil.which("node"):
    JS_RUNTIMES = {"node": {}}
    print("JavaScript runtime found: Node.js (good for YouTube)")
else:
    print("WARNING: Deno is not installed. YouTube may be slow or limited. See the install tip in the chat.")

# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_FOLDER = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

# Optional default proxy, e.g. "socks5://127.0.0.1:1080". Can also be typed in the web page.
DEFAULT_PROXY = os.environ.get("DOWNLOADER_PROXY") or None

KEEP_SECONDS = 60 * 60          # finished files are deleted after 1 hour
UPDATE_COOLDOWN = 6 * 60 * 60   # don't try auto-updating more than once per 6 hours

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

app = Flask(__name__)
app.secret_key = secrets.token_hex(16)  # random every start instead of a guessable word

tasks = {}
last_update_try = 0


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------
def find_ffmpeg():
    """Look for ffmpeg next to this script first, then anywhere on the system."""
    for name in ("ffmpeg.exe", "ffmpeg"):
        local = os.path.join(BASE_DIR, name)
        if os.path.isfile(local):
            return local
    return shutil.which("ffmpeg")


SHORT_LINK_HOSTS = ("vm.tiktok.com", "vt.tiktok.com", "t.co", "bit.ly", "tinyurl.com", "fb.watch", "pin.it")


def resolve_url(url, proxy):
    """Follow short links (like vm.tiktok.com) to the real address. Other links are left alone."""
    host = (urlparse(url).hostname or "").lower()
    if host not in SHORT_LINK_HOSTS:
        return url
    try:
        proxies = {"http": proxy, "https": proxy} if proxy else None
        # stream=True: we only need the final address, not the whole web page
        with requests.get(url, headers={"User-Agent": USER_AGENT}, proxies=proxies,
                          allow_redirects=True, timeout=5, stream=True) as r:
            return r.url
    except Exception:
        return url


def fmt_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def fmt_speed(bytes_per_sec):
    return fmt_size(bytes_per_sec) + "/s"


def fmt_eta(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}:{seconds % 60:02d} left" if seconds >= 60 else f"{seconds}s left"


class SizePP(yt_dlp.postprocessor.PostProcessor):
    """Runs just before each download starts and notes how big the file is expected to be."""

    def __init__(self, ydl, live):
        super().__init__(ydl)
        self.live = live

    def run(self, info):
        try:
            parts = info.get("requested_formats") or [info]
            self.live["expected"] = int(sum((p.get("filesize") or p.get("filesize_approx") or 0) for p in parts))
        except Exception:
            self.live["expected"] = 0
        return [], info


class StatusLogger:
    """Shows what yt-dlp is doing (while it prepares) in the status line, instead of a frozen message."""

    def __init__(self, task, ready_message):
        self.task, self.ready_message = task, ready_message

    def debug(self, msg):
        msg = ANSI.sub("", str(msg)).strip()
        if not msg or msg.startswith("[download]") or msg.startswith("[debug]"):
            return
        waiting = self.task.get("status", "").startswith(("Connecting", "Preparing", "Checking"))
        if "format(s)" in msg:                      # preparation is over, real download starts
            if waiting:
                self.task["status"] = self.ready_message
            return
        if waiting:
            step = re.sub(r"^\[[^\]]+\]\s*(\S+:\s*)?", "", msg)[:70]
            self.task["status"] = f"Preparing... {step}"

    info = debug

    def warning(self, msg):
        print("WARNING:", ANSI.sub("", str(msg)))

    def error(self, msg):
        print("ERROR:", ANSI.sub("", str(msg)))


def parse_time(text):
    """Turn '90', '1:30' or '01:02:03' into seconds. Raises ValueError if it makes no sense."""
    text = (text or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError
    nums = [float(p) for p in parts]
    if any(n < 0 for n in nums):
        raise ValueError
    seconds = 0
    for n in nums:
        seconds = seconds * 60 + n
    return seconds


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def friendly_error(raw):
    """Turn yt-dlp's technical message into a code, a plain-English title and advice."""
    text = ANSI.sub("", str(raw))
    low = text.lower()

    http = re.search(r"http error (\d{3})", low)
    http_code = http.group(1) if http else None

    def result(code, title, help_text):
        return {"code": code, "title": title, "help": help_text, "details": text}

    if any(k in low for k in ("getaddrinfo failed", "name or service not known", "connection refused",
                              "timed out", "network is unreachable", "connection reset",
                              "winerror 10060", "winerror 10061", "max retries exceeded",
                              "failed to establish", "remote end closed", "unable to download webpage")) \
            and not http_code:
        return result(
            "E-NETWORK", "Could not reach the website",
            "Your computer could not connect to the site. Either your internet is down, or the site is "
            "blocked in your country/network. For blocked sites, turn on a VPN (or enter a proxy under "
            "'Advanced') and try again.")
    if http_code == "403" or "forbidden" in low:
        return result(
            "403", "The site refused the request",
            "The site is blocking the download (HTTP 403). This is common for blocked regions or when the "
            "site changed. Try a VPN, or try again in a few minutes. The app also tries to update itself.")
    if http_code == "404" or "not found" in low and "ffmpeg" not in low:
        return result("404", "Video not found",
                      "The link points to a page that doesn't exist. It may have been deleted. Check the link.")
    if http_code == "429" or "too many requests" in low:
        return result("429", "Too many requests",
                      "The site is limiting you for sending too many requests. Wait a few minutes and try again.")
    if http_code and http_code.startswith("5"):
        return result(http_code, "The website has a problem",
                      "The site's server had an error. This is on their side. Try again later.")
    if "ffmpeg" in low or "ffprobe" in low:
        return result("E-FFMPEG", "FFmpeg is missing",
                      "This feature needs FFmpeg. Put ffmpeg.exe in the same folder as app.py "
                      "(or install FFmpeg on your computer) and try again.")
    if any(k in low for k in ("private video", "this video is private")):
        return result("E-PRIVATE", "This video is private",
                      "Only the owner can watch it, so it can't be downloaded.")
    if any(k in low for k in ("sign in", "log in", "login required", "cookies", "confirm your age",
                              "age-restricted", "members-only", "join this channel")):
        return result("E-LOGIN", "This video needs you to be logged in",
                      "The site wants a login (private, age-restricted or members-only video). "
                      "This app can't download those.")
    if any(k in low for k in ("not available in your country", "geo restrict", "geo-restrict", "blocked it in your country",
                              "not made this video available")):
        return result("E-REGION", "Video not available in your country",
                      "The video is region-locked. A VPN set to another country may help.")
    if any(k in low for k in ("video unavailable", "has been removed", "no longer available",
                              "account associated with this video has been terminated")):
        return result("E-GONE", "Video is unavailable",
                      "The video was removed or made unavailable by the uploader or the site.")
    if "unsupported url" in low:
        return result("E-URL", "This link isn't supported",
                      "The app doesn't recognise this link as a video page. Copy the link of the video "
                      "itself (not the home page or a search page).")
    if "requested format is not available" in low:
        return result("E-FORMAT", "That quality isn't available",
                      "This video doesn't have the quality you picked. Try 'Best available'.")
    if any(k in low for k in ("unable to extract", "unable to find", "extractor error",
                              "please report this issue", "nsig")):
        return result("E-OUTDATED", "The site changed, the downloader is out of date",
                      "The site changed how it works. The app is updating itself now.")
    return result("E-UNKNOWN", "Something went wrong",
                  "An unexpected problem happened. Open 'Technical details' below. If it keeps "
                  "happening, copy that text and ask for help.")


def restart_app():
    """Restart this script so the newly installed yt-dlp is loaded."""
    print("Restarting to load the updated yt-dlp...")
    os.execv(sys.executable, [sys.executable] + sys.argv)


def cleanup_old_files():
    now = time.time()
    for name in os.listdir(DOWNLOAD_FOLDER):
        path = os.path.join(DOWNLOAD_FOLDER, name)
        try:
            if now - os.path.getmtime(path) > KEEP_SECONDS:
                shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else os.remove(path)
        except OSError:
            pass
    for tid in [t for t, v in tasks.items() if now - v["created"] > KEEP_SECONDS]:
        tasks.pop(tid, None)


# ---------------------------------------------------------------------------
# THE DOWNLOAD JOB (runs in the background)
# ---------------------------------------------------------------------------
def run_download_task(task_id, video_url, quality, start_sec, end_sec, playlist, proxy):
    global last_update_try
    task = tasks[task_id]
    task["status"] = "Checking the link..."
    video_url = resolve_url(video_url, proxy)
    task["status"] = "Connecting to the website..."
    out_dir = os.path.join(DOWNLOAD_FOLDER, task_id)   # every job gets its own folder
    os.makedirs(out_dir, exist_ok=True)

    # "live" is shared between the progress hook, the size reader and the disk watcher below.
    live = {"last_hook": 0.0, "expected": 0}
    state = {"idx": None, "frac": {}}
    stop_watching = threading.Event()

    def progress_hook(d):
        if live["last_hook"] == 0.0:
            print("[progress] yt-dlp is reporting progress - the live bar is working")
        live["last_hook"] = time.time()

        info = d.get("info_dict") or {}
        idx, total = info.get("playlist_index"), info.get("n_entries")
        in_playlist = bool(playlist and idx and total)
        prefix = f"Video {idx} of {total}: " if in_playlist else ""

        if state["idx"] != idx:            # a new video in the playlist started
            state["idx"], state["frac"] = idx, {}
        key = d.get("filename") or d.get("tmpfilename") or "file"
        parts = max(len(info.get("requested_formats") or []), 1)

        known = True
        if d["status"] == "downloading":
            got = d.get("downloaded_bytes") or 0
            size = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if size:
                f = got / size
            elif d.get("fragment_count"):   # sites that send video in many small pieces
                f = (d.get("fragment_index") or 0) / d["fragment_count"]
            else:
                f, known = 0, False
            state["frac"][key] = min(f, 1.0)
            extras = []
            if d.get("speed"):
                extras.append(fmt_speed(d["speed"]))
            if d.get("eta") is not None:
                extras.append(fmt_eta(d["eta"]))
            tail = f" ({', '.join(extras)})" if extras else ""
        else:  # finished this part
            state["frac"][key] = 1.0
            tail = ""

        item = min(sum(state["frac"].values()) / parts, 1.0)
        overall = ((idx - 1) + item) / total if in_playlist else item
        task["percent"] = min(int(overall * 100), 98)

        if d["status"] == "downloading":
            task["indeterminate"] = not known
            if known:
                task["status"] = f"{prefix}Downloading... {int(item * 100)}%{tail}"
            else:
                task["status"] = f"{prefix}Downloading... {fmt_size(d.get('downloaded_bytes'))} so far{tail}"
        elif item >= 1.0:
            task["indeterminate"] = True
            task["status"] = f"{prefix}Processing & merging... (can take a while for big files)"

    def disk_bytes():
        total = 0
        try:
            for name in os.listdir(out_dir):
                try:
                    total += os.path.getsize(os.path.join(out_dir, name))
                except OSError:
                    pass
        except OSError:
            pass
        return total

    def watcher():
        """Backup: if yt-dlp stays silent, measure the download by watching the file grow on disk."""
        last_b, last_t, speed = disk_bytes(), time.time(), 0.0
        while not stop_watching.wait(1.0):
            now, b = time.time(), disk_bytes()
            inst = max(b - last_b, 0) / max(now - last_t, 0.001)
            speed = inst if speed == 0 else speed * 0.6 + inst * 0.4
            last_b, last_t = b, now
            if b == 0 or now - live["last_hook"] < 3:
                continue                                  # nothing yet, or the normal hook is working
            exp = live["expected"]
            if exp and not playlist and b < exp * 1.05:
                pct = min(int(b / exp * 100), 98)
                task["percent"], task["indeterminate"] = pct, False
                task["status"] = f"Downloading... {pct}% ({fmt_speed(speed)}, {fmt_size(b)} of {fmt_size(exp)})"
            elif exp and not playlist:
                task["indeterminate"] = True
                task["status"] = "Processing & merging... (can take a while for big files)"
            else:
                task["indeterminate"] = True
                task["status"] = f"Downloading... {fmt_size(b)} so far ({fmt_speed(speed)})"

    opts = {
        "outtmpl": os.path.join(
            out_dir, "%(playlist_index)03d - %(title).100s.%(ext)s" if playlist else "%(title).100s.%(ext)s"),
        "restrictfilenames": True,
        "noplaylist": not playlist,
        "concurrent_fragment_downloads": 16,   # download 16 small pieces at once
        "http_chunk_size": 10 * 1024 * 1024,   # asking in 10 MB bites avoids YouTube's slow-down
        "socket_timeout": 15,                  # give up on a dead connection after 15 s
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "progress_hooks": [progress_hook],
        "rm_cachedir": True,
        "http_headers": {"User-Agent": USER_AGENT},
        "quiet": True,
        "no_warnings": True,
    }
    ready_message = "Starting download..."
    if JS_RUNTIMES:
        opts["js_runtimes"] = JS_RUNTIMES
    if playlist:
        opts["ignoreerrors"] = True   # skip broken videos instead of stopping the whole playlist

    ffmpeg = find_ffmpeg()
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    if proxy:
        opts["proxy"] = proxy

    # Download only a section of the video
    if start_sec is not None or end_sec is not None:
        s = start_sec if start_sec is not None else 0
        e = end_sec if end_sec is not None else float("inf")
        opts["download_ranges"] = yt_dlp.utils.download_range_func(None, [(s, e)])
        opts["force_keyframes_at_cuts"] = True
        ready_message = "Cutting your clip... (clips have no live percentage, please wait)"

    opts["logger"] = StatusLogger(task, ready_message)

    # Quality
    if quality in ("audio", "mp3"):
        opts["format"] = "ba/b"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio",
                                   "preferredcodec": "mp3", "preferredquality": "192"}]
    else:
        opts["format"] = "bv*+ba/b"
        opts["merge_output_format"] = "mp4"
        height = quality.rstrip("p")          # "2160", "1440", "1080", "720p" ... or "max"
        if height.isdigit():
            opts["format_sort"] = [f"res:{height}", "ext:mp4:m4a"]
        else:
            opts["format_sort"] = ["res", "ext:mp4:m4a"]

    threading.Thread(target=watcher, daemon=True).start()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.add_post_processor(SizePP(ydl, live), when="before_dl")
            info = ydl.extract_info(video_url, download=True)

        files = sorted(
            f for f in os.listdir(out_dir)
            if os.path.isfile(os.path.join(out_dir, f))
            and not f.endswith((".part", ".ytdl", ".temp", ".zip"))
        )
        if not files:
            raise RuntimeError("Nothing was downloaded. The video may be unavailable.")

        skipped = 0
        if playlist and info:
            skipped = sum(1 for e in list(info.get("entries") or []) if e is None)

        if len(files) == 1:
            final = files[0]
        else:
            task["status"] = "Packing videos into a ZIP file..."
            title = re.sub(r"[^\w\-]+", "_", (info or {}).get("title") or "playlist")[:60]
            final = f"{title}.zip"
            with zipfile.ZipFile(os.path.join(out_dir, final), "w", zipfile.ZIP_STORED) as z:
                for f in files:
                    z.write(os.path.join(out_dir, f), f)
            for f in files:
                os.remove(os.path.join(out_dir, f))

        task["filename"] = final
        task["url"] = f"/download_file/{task_id}/{final}"
        task["percent"] = 100
        task["indeterminate"] = False
        task["status"] = "complete"
        if skipped:
            task["note"] = f"{skipped} video(s) in the playlist were skipped (private, deleted or blocked)."

    except Exception as e:
        err = friendly_error(e)
        # "the site changed" -> try to update yt-dlp and restart
        if err["code"] in ("E-OUTDATED", "403") and time.time() - last_update_try > UPDATE_COOLDOWN:
            last_update_try = time.time()
            if update_ytdlp():
                err["help"] = ("The downloader was out of date. It has just been updated and is restarting "
                               "(about 5 seconds). Then press Download again.")
                task["error"] = err
                task["status"] = "error"
                threading.Timer(3, restart_app).start()
                return
            err["help"] += " (The app checked for an update, but you already have the newest version.)"
        task["error"] = err
        task["status"] = "error"
    finally:
        stop_watching.set()


# ---------------------------------------------------------------------------
# WEB PAGES
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/start_download", methods=["POST"])
def start_download():
    raw_url = (request.form.get("url") or "").strip()
    quality = request.form.get("quality", "best")
    playlist = request.form.get("playlist") == "on"
    proxy = (request.form.get("proxy") or "").strip() or DEFAULT_PROXY

    def fail(code, title, help_text):
        return jsonify({"error": {"code": code, "title": title, "help": help_text, "details": ""}}), 400

    if not raw_url:
        return fail("E-INPUT", "No link entered", "Paste a video link first.")
    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return fail("E-INPUT", "That doesn't look like a link",
                    "The link must start with http:// or https://")
    if proxy and "://" not in proxy:
        return fail("E-PROXY", "The proxy address is not valid",
                    "Write it like socks5://127.0.0.1:1080 or http://127.0.0.1:8080")

    try:
        start_sec = parse_time(request.form.get("start_time"))
        end_sec = parse_time(request.form.get("end_time"))
    except ValueError:
        return fail("E-TIME", "The time is not valid",
                    "Write times like 90 (seconds), 1:30 (minutes:seconds) or 1:02:03 (hours:minutes:seconds).")
    if start_sec is not None and end_sec is not None and end_sec <= start_sec:
        return fail("E-TIME", "End time must be after start time",
                    "Make the end time bigger than the start time.")

    cleanup_old_files()

    video_url = raw_url
    task_id = str(uuid.uuid4())
    tasks[task_id] = {"status": "Connecting to the website...", "percent": 0, "filename": None,
                      "url": None, "error": None, "note": None, "indeterminate": True,
                      "created": time.time()}

    threading.Thread(
        target=run_download_task,
        args=(task_id, video_url, quality, start_sec, end_sec, playlist, proxy),
        daemon=True,
    ).start()
    return jsonify({"task_id": task_id})


@app.route("/progress/<task_id>")
def progress(task_id):
    task = tasks.get(task_id)
    if not task:
        return jsonify({"error": {"code": "E-GONE-TASK", "title": "Download not found",
                                  "help": "The app was restarted or the job expired. Start it again.",
                                  "details": ""}}), 404
    return jsonify(task)


@app.route("/download_file/<task_id>/<filename>")
def download_file(task_id, filename):
    if not re.fullmatch(r"[0-9a-f\-]{36}", task_id):
        return "Not found", 404
    # send_from_directory refuses paths that try to escape the folder
    return send_from_directory(os.path.join(DOWNLOAD_FOLDER, task_id), filename, as_attachment=True)


if __name__ == "__main__":
    # Clear leftovers from previous runs
    for name in os.listdir(DOWNLOAD_FOLDER):
        p = os.path.join(DOWNLOAD_FOLDER, name)
        shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)

    if not find_ffmpeg():
        print("WARNING: ffmpeg not found. Put ffmpeg.exe next to app.py (needed for 1080p+, MP3 and clipping).")

    print("\n" + "=" * 40)
    print("STARTING DOWNLOADER BRO SERVER")
    print("Open this link in your browser:")
    print("   http://127.0.0.1:5000")
    print("=" * 40 + "\n")
    app.run(host="127.0.0.1", port=5000, debug=False)
