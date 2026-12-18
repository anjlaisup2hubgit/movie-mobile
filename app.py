"""movie-mobile: a small yt-dlp backend for downloading YouTube videos on a phone.

GET /api/info?url=...          -> title, thumbnail and the qualities that can be saved
GET /api/download?url=...&q=.. -> the video (mp4, H.264 + AAC so iPhone Photos accepts it)
                                  or audio only (m4a) when q=audio
"""

import os
import re
import shutil
import tempfile
import uuid
import time
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
import yt_dlp
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.utils import DownloadError

TMP = tempfile.gettempdir()
os.environ.setdefault("DENO_DIR", os.path.join(TMP, "deno"))

# Vercel's /tmp holds about 500 MB, shared with deno and ffmpeg. The video is piped
# straight into ffmpeg, so a download needs room for the audio and the finished file.
MAX_BYTES = 450 * 1024 * 1024


def _free_bytes():
    try:
        return max(0, shutil.disk_usage(TMP).free - 30 * 1024 * 1024)
    except OSError:
        return MAX_BYTES


HEIGHTS = [1080, 720, 480, 360]
YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtu.be", "www.youtube-nocookie.com", "youtube-nocookie.com",
}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class UserError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


DENO_VERSION = "2.9.9"
DENO_ZIP = "deno-x86_64-unknown-linux-gnu.zip"
DENO_URL = f"https://github.com/denoland/deno/releases/download/v{DENO_VERSION}/{DENO_ZIP}"


def _fetch_deno():
    """Vercel doesn't ship pip's deno binary with the function, so fetch the
    official pinned release once per instance, check its checksum, and keep it in /tmp."""
    import hashlib
    import io
    import urllib.request
    import zipfile

    dest = os.path.join(TMP, f"deno-{DENO_VERSION}")
    if os.path.exists(dest):
        return dest
    with urllib.request.urlopen(DENO_URL + ".sha256sum", timeout=30) as r:
        expected = r.read().decode().split()[0].lower()
    with urllib.request.urlopen(DENO_URL, timeout=60) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != expected:
        raise RuntimeError("deno checksum mismatch")
    tmp = f"{dest}.{uuid.uuid4().hex}.part"
    with zipfile.ZipFile(io.BytesIO(data)) as z, open(tmp, "wb") as f:
        f.write(z.read("deno"))
    os.chmod(tmp, 0o755)
    os.replace(tmp, dest)
    return dest


def _find_deno():
    path = shutil.which("deno")
    if path:
        return path
    if os.name == "nt":
        return None
    try:
        return _fetch_deno()
    except Exception as e:
        print("couldn't get deno:", repr(e)[:200], flush=True)
        return None


def _find_ffmpeg():
    try:
        import imageio_ffmpeg
        path = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")
    # Vercel can drop the executable bit and the code folder is read-only,
    # so run a copy from /tmp when needed.
    if os.name != "nt" and not os.access(path, os.X_OK):
        dest = os.path.join(TMP, "ffmpeg-bin")
        if not os.path.exists(dest):
            tmp = f"{dest}.{uuid.uuid4().hex}.part"
            shutil.copyfile(path, tmp)
            os.chmod(tmp, 0o755)
            os.replace(tmp, dest)
        path = dest
    return path


COOKIE_BLOB = "secrets/yt-cookies.txt"
COOKIE_TTL = 120  # seconds before checking Blob for newer cookies
_cookie_cache = {"at": 0.0, "text": None}


def _read_cookie_blob():
    """Plain HTTPS read of the private blob (no SDK: its extra packages would be
    installed into /tmp on Vercel and crowd out downloads)."""
    import urllib.error
    import urllib.request

    token = os.environ.get("BLOB_READ_WRITE_TOKEN", "").strip()
    prefix = "vercel_blob_rw_"
    if not token.startswith(prefix):
        return None
    store = token[len(prefix):].split("_", 1)[0].lower()
    # The random query skips cached copies, so a fresh upload is seen straight away.
    url = f"https://{store}.private.blob.vercel-storage.com/{COOKIE_BLOB}?v={uuid.uuid4().hex}"
    req = urllib.request.Request(url, headers={"authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print("couldn't read cookies from Blob: HTTP", e.code, flush=True)
    except Exception as e:
        print("couldn't read cookies from Blob:", type(e).__name__, flush=True)
    return None


def _cookie_text():
    """YouTube cookies (Netscape cookies.txt). Read from the private Blob store, which
    update-cookies.ps1 writes to, falling back to the YT_COOKIES env var."""
    now = time.time()
    if _cookie_cache["text"] is not None and now - _cookie_cache["at"] < COOKIE_TTL:
        return _cookie_cache["text"]
    text = _read_cookie_blob()
    if not text:
        text = os.environ.get("YT_COOKIES", "")
    _cookie_cache.update(at=now, text=text)
    return text


def _cookie_file():
    text = _cookie_text()
    if not text.strip():
        return None
    # Tidy up what pasting or piping on Windows can do to the file.
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if "\n" not in text.strip() and "\\n" in text:
        text = text.replace("\\n", "\n")
    lines = [ln.strip("\ufeff") for ln in text.split("\n")]
    good = [ln for ln in lines if ln and (not ln.startswith("#") or ln.startswith("#HttpOnly_")) and len(ln.split("\t")) == 7]
    if not good:
        print("cookies: none usable", flush=True)
        return None
    # One file per request: yt-dlp writes cookies back when it finishes,
    # so a shared file could be corrupted by two requests at once.
    path = os.path.join(TMP, f"yt-cookies-{uuid.uuid4().hex}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write("# Netscape HTTP Cookie File\n")
        f.write("\n".join(good) + "\n")
    return path


def _cleanup(opts):
    path = opts.get("cookiefile")
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


def _base_opts():
    opts = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "cachedir": os.path.join(TMP, "yt-dlp-cache"),
        "allowed_extractors": ["youtube"],
    }
    deno_path = _find_deno()
    if deno_path:
        opts["js_runtimes"] = {"deno": {"path": deno_path}}
    ffmpeg = _find_ffmpeg()
    if ffmpeg:
        opts["ffmpeg_location"] = ffmpeg
    cookies = _cookie_file()
    if cookies:
        opts["cookiefile"] = cookies
    return opts


PLAYLIST_MAX = 100


def _list_id(url):
    """The playlist id in a link, if it has a usable one."""
    try:
        parsed = urlparse(url if re.match(r"^https?://", url or "", re.I) else "https://" + (url or ""))
    except ValueError:
        return None
    if (parsed.hostname or "").lower() not in YOUTUBE_HOSTS:
        return None
    lid = (parse_qs(parsed.query).get("list") or [None])[0]
    return lid if lid and re.fullmatch(r"[\w-]{2,64}", lid) else None


def _check_url(url, allow_playlist=False):
    url = (url or "").strip()
    if not url:
        raise UserError("Paste a YouTube link first.")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        raise UserError("That isn't a YouTube link. Copy the link from the YouTube app's Share button.")
    # A video inside a playlist: keep just the video.
    video_id = (parse_qs(parsed.query).get("v") or [None])[0]
    if video_id and parsed.path.rstrip("/") == "/watch":
        url = "https://www.youtube.com/watch?v=" + video_id
    elif "list" in parse_qs(parsed.query) and host == "youtu.be" and len(parsed.path) > 1:
        url = "https://youtu.be" + parsed.path
    if not YoutubeIE.suitable(url):
        if "list" in parse_qs(parsed.query) or "/playlist" in parsed.path:
            lid = _list_id(url)
            if allow_playlist and lid:
                return "https://www.youtube.com/playlist?list=" + lid
            if allow_playlist:
                raise UserError("That playlist link looks incomplete. Copy it again with YouTube's Share button.")
            raise UserError("That's a playlist. Open one video and share its link instead.")
        raise UserError("That isn't a link to a YouTube video. Open the video and use its Share button.")
    return url


def _friendly(err):
    text = str(err)
    print("yt-dlp error:", text[:500], flush=True)
    low = text.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return UserError("YouTube is blocking this server right now. Try again in a few minutes.", 503)
    if "private video" in low:
        return UserError("This video is private.", 404)
    if "age" in low and ("restrict" in low or "confirm your age" in low):
        return UserError("This video is age-restricted, so it can't be downloaded here.", 403)
    if "members-only" in low or "join this channel" in low:
        return UserError("This video is for channel members only.", 403)
    if "live event" in low or "is live" in low or "premieres in" in low:
        return UserError("Live streams and premieres can't be downloaded until they've finished.", 400)
    if "no space left" in low:
        return UserError("This video is too big for this quality here. Pick a lower one.", 413)
    if "requested format is not available" in low:
        return UserError("That quality isn't available for this video. Pick another one.", 400)
    if "unavailable" in low or "not available" in low or "removed" in low:
        return UserError("This video isn't available.", 404)
    return UserError("Couldn't get this video. Check the link and try again.", 502)


def _size(f, duration):
    size = f.get("filesize") or f.get("filesize_approx")
    if not size and f.get("tbr") and duration:
        size = f["tbr"] * 1000 / 8 * duration
    return int(size or 0)


def _video_format(height):
    return (
        f"bv*[vcodec^=avc1][height<={height}][ext=mp4]+ba[ext=m4a]"
        f"/b[vcodec^=avc1][height<={height}][ext=mp4]"
        f"/b[ext=mp4][height<={height}]"
    )


AUDIO_FORMAT = "ba[ext=m4a]/ba[acodec^=mp4a]"


def _qualities(info):
    duration = info.get("duration") or 0
    formats = info.get("formats") or []
    audio = [f for f in formats if f.get("vcodec") == "none" and f.get("ext") == "m4a"]
    best_audio = max(audio, key=lambda f: f.get("abr") or 0, default=None)
    audio_size = _size(best_audio, duration) if best_audio else 0

    videos = [
        f for f in formats
        if f.get("height") and f.get("ext") == "mp4" and str(f.get("vcodec", "")).startswith("avc1")
    ]
    free = min(_free_bytes(), MAX_BYTES)
    out = []
    seen = set()
    for h in HEIGHTS:
        fits = [f for f in videos if f["height"] <= h]
        if not fits:
            continue
        best = max(fits, key=lambda f: (f["height"], f.get("tbr") or 0))
        if best["height"] in seen:
            continue
        seen.add(best["height"])
        size = _size(best, duration)
        needs = size
        if best.get("acodec") in (None, "none"):
            size += audio_size
            # The video streams straight into the merged file; only the audio is kept apart.
            needs = size + audio_size
        out.append({
            "id": str(best["height"]),
            "label": f"{best['height']}p",
            "bytes": size,
            "tooBig": needs > free,
        })
    if best_audio:
        out.append({"id": "audio", "label": "Audio only", "bytes": audio_size, "tooBig": audio_size > free})
    return out


@app.exception_handler(UserError)
async def _user_error(_, exc: UserError):
    return JSONResponse({"error": exc.message}, status_code=exc.status)


@app.get("/api/info")
def info(url: str = Query("")):
    raw = url
    url = _check_url(url, allow_playlist=True)
    if url.startswith("https://www.youtube.com/playlist?"):
        return _playlist_info(url)
    opts = _base_opts()
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except DownloadError as e:
        low = str(e).lower()
        if "requested format is not available" in low or "no video formats found" in low:
            print("yt-dlp error:", str(e)[:300], flush=True)
            raise UserError("No phone-friendly version of this video was found.", 404)
        raise _friendly(e)
    finally:
        _cleanup(opts)
    if data.get("_type") == "playlist":
        raise UserError("That's a playlist. Open one video and share its link instead.")
    if data.get("is_live") or data.get("live_status") in ("is_live", "is_upcoming"):
        raise UserError("Live streams and premieres can't be downloaded until they've finished.")
    qualities = _qualities(data)
    if not qualities:
        raise UserError("No phone-friendly version of this video was found.", 404)
    return {
        "id": data.get("id"),
        "title": data.get("title") or "video",
        "channel": data.get("channel") or data.get("uploader") or "",
        "duration": data.get("duration") or 0,
        "thumbnail": data.get("thumbnail"),
        "url": data.get("webpage_url") or url,
        "qualities": qualities,
        # A video opened from a playlist: let the page offer the whole list too.
        # (Mixes, ids starting RD, can't be listed.)
        "playlist": ("https://www.youtube.com/playlist?list=" + _list_id(raw))
        if _list_id(raw) and not _list_id(raw).startswith("RD") else None,
    }


def _playlist_info(url):
    opts = _base_opts()
    opts.update({
        "extract_flat": "in_playlist",
        "playlistend": PLAYLIST_MAX,
        "noplaylist": False,
        # youtube:tab reads playlists; the playlist page then lists plain videos.
        "allowed_extractors": ["youtube", "youtube:tab"],
    })
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except DownloadError as e:
        low = str(e).lower()
        if "unviewable" in low:
            print("yt-dlp error:", str(e)[:300], flush=True)
            raise UserError("YouTube Mixes can't be downloaded as a playlist. Use a normal playlist.", 400)
        if "does not exist" in low or ("playlist" in low and "unavailable" in low):
            print("yt-dlp error:", str(e)[:300], flush=True)
            raise UserError("This playlist can't be opened. It may be private or deleted.", 404)
        raise _friendly(e)
    finally:
        _cleanup(opts)
    entries = []
    for e in data.get("entries") or []:
        if not e or not e.get("id"):
            continue
        title = e.get("title") or ""
        # Private and deleted videos stay listed in playlists but can't be fetched.
        if title in ("[Private video]", "[Deleted video]") or e.get("availability") in ("private", "needs_auth"):
            continue
        if e.get("live_status") in ("is_live", "is_upcoming"):
            continue
        entries.append({
            "id": e["id"],
            "title": title or "video",
            "duration": e.get("duration") or 0,
            "url": "https://www.youtube.com/watch?v=" + e["id"],
        })
    if not entries:
        raise UserError("This playlist has no videos that can be downloaded.", 404)
    total = data.get("playlist_count") or len(entries)
    return {
        "kind": "playlist",
        "id": data.get("id"),
        "title": data.get("title") or "Playlist",
        "channel": data.get("channel") or data.get("uploader") or "",
        "url": url,
        "count": len(entries),
        "more": max(0, total - PLAYLIST_MAX),
        "entries": entries,
    }


def _not_live(info, incomplete=False):
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return "live"
    return None


def _remove_stale_workdirs(max_age=600):
    """Downloads cut off by the time limit never reach their cleanup; clear them out."""
    now = time.time()
    try:
        names = os.listdir(TMP)
    except OSError:
        return
    for name in names:
        if name.startswith(("mm-", "yt-cookies-")):
            path = os.path.join(TMP, name)
            try:
                if now - os.path.getmtime(path) > max_age:
                    if os.path.isdir(path):
                        shutil.rmtree(path, ignore_errors=True)
                    else:
                        os.remove(path)
            except OSError:
                pass


def _safe_name(title, ext):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title or "video")
    name = re.sub(r"\s+", " ", name).strip(" .")[:120] or "video"
    return f"{name}.{ext}"


class _TooBig(Exception):
    pass


CHUNK = 10 * 1024 * 1024  # YouTube slows down long single requests, so fetch in ranges


def _fetch(ydl, fmt, write, limit):
    """Download one format through yt-dlp's networking, in byte ranges, passing each
    piece to write(). Stops with _TooBig once more than `limit` bytes arrive."""
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import HTTPError, TransportError

    headers = dict(fmt.get("http_headers") or {})
    total = fmt.get("filesize") or None
    pos = 0
    stalls = 0
    while total is None or pos < total:
        end = pos + CHUNK - 1
        if total:
            end = min(end, total - 1)
        start = pos
        try:
            with ydl.urlopen(Request(fmt["url"], headers={**headers, "Range": f"bytes={pos}-{end}"})) as r:
                if r.status == 206:
                    rng = r.headers.get("Content-Range") or ""
                    if total is None and rng.rsplit("/", 1)[-1].isdigit():
                        total = int(rng.rsplit("/", 1)[-1])
                elif pos == 0:  # range ignored: this reply is the whole file
                    length = r.headers.get("Content-Length") or ""
                    total = int(length) if length.isdigit() else None
                    end = None
                else:
                    raise ConnectionError("server ignored the byte range")
                while True:
                    buf = r.read(1024 * 1024)
                    if not buf:
                        break
                    pos += len(buf)
                    if pos > limit:
                        raise _TooBig()
                    write(buf)
        except HTTPError as e:
            if e.status == 416 and pos > 0:  # asked past the end: we have it all
                break
            raise
        except TransportError:
            pass  # dropped connection: carry on from where it stopped
        if pos == start:
            stalls += 1
            if stalls > 3:
                raise ConnectionError(f"download stalled at {pos} bytes")
            continue
        stalls = 0
        if total is None and (end is None or pos - start < end - start + 1):
            break  # no size known and a short reply: that was the end
    if total and pos < total:
        raise ConnectionError(f"download stopped at {pos} of {total} bytes")


def _save_merged(ydl, data, workdir, out, ffmpeg):
    """Write the finished file. The video goes straight from YouTube into ffmpeg,
    so only the audio and the output ever sit on disk."""
    import subprocess

    if not ffmpeg:
        ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")
    formats = data.get("requested_formats") or [data]
    main, extra = formats[0], formats[1:]
    limit = min(_free_bytes(), MAX_BYTES)

    audio_path = None
    if extra:
        audio_path = os.path.join(workdir, "audio.part")
        with open(audio_path, "wb") as f:
            _fetch(ydl, extra[0], f.write, limit)
        limit -= os.path.getsize(audio_path)

    is_audio = main.get("vcodec") == "none"
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", "pipe:0"]
    if audio_path:
        args += ["-i", audio_path, "-map", "0:v:0", "-map", "1:a:0"]
    else:
        args += ["-map", "0:a:0"] if is_audio else ["-map", "0"]
    args += ["-c", "copy", "-f", "mp4", out]
    log_path = os.path.join(workdir, "ffmpeg.log")
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=log)
        try:
            # The output is about as big as what goes in, so the same limit covers it.
            _fetch(ydl, main, proc.stdin.write, limit)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        code = proc.wait(timeout=120)
    if audio_path:
        try:
            os.remove(audio_path)
        except OSError:
            pass
    with open(log_path, "rb") as log:
        err = log.read().decode("utf-8", "replace")
    if code != 0 or not os.path.isfile(out) or os.path.getsize(out) == 0:
        print("ffmpeg failed:", code, err[-500:], flush=True)
        if "no space left" in err.lower():
            raise _TooBig()
        raise RuntimeError("ffmpeg failed")


@app.get("/api/download")
def download(url: str = Query(""), q: str = Query("720")):
    url = _check_url(url)
    if q == "audio":
        fmt, ext = AUDIO_FORMAT, "m4a"
    elif q.isdigit() and 100 <= int(q) <= 1080:
        fmt, ext = _video_format(int(q)), "mp4"
    else:
        raise UserError("Unknown quality.")

    _remove_stale_workdirs()
    print(f"download q={q} free={_free_bytes() // 1048576} MB", flush=True)
    workdir = os.path.join(TMP, "mm-" + uuid.uuid4().hex)
    os.makedirs(workdir)
    opts = _base_opts()
    opts.update({"format": fmt, "match_filter": _not_live})
    out = os.path.join(workdir, "video." + ext)
    too_big = UserError("This video is too big for this quality here. Pick a lower one.", 413)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
            if data.get("is_live") or data.get("live_status") in ("is_live", "is_upcoming"):
                raise UserError("Live streams and premieres can't be downloaded until they've finished.")
            if not data.get("requested_formats") and not data.get("url"):
                raise UserError("That quality isn't available for this video. Pick another one.")
            _save_merged(ydl, data, workdir, out, opts.get("ffmpeg_location"))
    except UserError:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    except _TooBig:
        shutil.rmtree(workdir, ignore_errors=True)
        raise too_big
    except DownloadError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise _friendly(e)
    except OSError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        if e.errno == 28:
            raise too_big
        print("download failed:", repr(e)[:500], flush=True)
        raise UserError("Something went wrong while downloading. Try again.", 500)
    except Exception as e:
        print("download failed:", repr(e)[:500], flush=True)
        shutil.rmtree(workdir, ignore_errors=True)
        raise UserError("Something went wrong while downloading. Try again.", 500)
    finally:
        _cleanup(opts)

    path = out
    real_ext = ext
    name = _safe_name(data.get("title"), real_ext)
    media = "video/mp4" if real_ext == "mp4" else "audio/mp4"
    return FileResponse(
        path,
        media_type=media,
        headers={
            "Content-Disposition": f"attachment; filename=\"video.{real_ext}\"; filename*=UTF-8''{quote(name)}",
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(shutil.rmtree, workdir, ignore_errors=True),
    )


# On Vercel the public/ folder is served by the CDN. Locally, serve it from here.
if not os.environ.get("VERCEL"):
    from fastapi.staticfiles import StaticFiles
    app.mount("/", StaticFiles(directory=os.path.join(os.path.dirname(__file__), "public"), html=True))
