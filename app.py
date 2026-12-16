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
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
import yt_dlp
from yt_dlp.utils import DownloadError

TMP = tempfile.gettempdir()
os.environ.setdefault("DENO_DIR", os.path.join(TMP, "deno"))

# Vercel's /tmp holds about 500 MB, so keep each download well under that.
MAX_BYTES = 450 * 1024 * 1024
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


def _find_deno():
    try:
        import deno
        return deno.find_deno_bin()
    except Exception:
        return shutil.which("deno")


def _find_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg")


def _cookie_file():
    """Optional: YT_COOKIES env var holding a Netscape cookies.txt, for when YouTube blocks the server."""
    text = os.environ.get("YT_COOKIES", "").strip()
    if not text:
        return None
    path = os.path.join(TMP, "yt-cookies.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.replace("\\n", "\n") + "\n")
    return path


def _base_opts():
    opts = {
        "quiet": True,
        "no_warnings": True,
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


def _check_url(url):
    url = (url or "").strip()
    if not url:
        raise UserError("Paste a YouTube link first.")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    host = (urlparse(url).hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        raise UserError("That isn't a YouTube link. Copy the link from the YouTube app's Share button.")
    return url


def _friendly(err):
    text = str(err)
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
    if "unavailable" in low or "not available" in low or "removed" in low:
        return UserError("This video isn't available.", 404)
    if "requested format is not available" in low:
        return UserError("That quality isn't available for this video. Pick another one.", 400)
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
        if best.get("acodec") in (None, "none"):
            size += audio_size
        out.append({
            "id": str(best["height"]),
            "label": f"{best['height']}p",
            "bytes": size,
            "tooBig": size > MAX_BYTES,
        })
    if best_audio:
        out.append({"id": "audio", "label": "Audio only", "bytes": audio_size, "tooBig": audio_size > MAX_BYTES})
    return out


@app.exception_handler(UserError)
async def _user_error(_, exc: UserError):
    return JSONResponse({"error": exc.message}, status_code=exc.status)


@app.get("/api/info")
def info(url: str = Query("")):
    url = _check_url(url)
    try:
        with yt_dlp.YoutubeDL(_base_opts()) as ydl:
            data = ydl.extract_info(url, download=False)
    except DownloadError as e:
        raise _friendly(e)
    if data.get("_type") == "playlist":
        raise UserError("That's a playlist. Open one video and share its link instead.")
    if data.get("is_live"):
        raise UserError("Live streams can't be downloaded until they've finished.")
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
    }


def _safe_name(title, ext):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title or "video")
    name = re.sub(r"\s+", " ", name).strip(" .")[:120] or "video"
    return f"{name}.{ext}"


@app.get("/api/download")
def download(url: str = Query(""), q: str = Query("720")):
    url = _check_url(url)
    if q == "audio":
        fmt, ext = AUDIO_FORMAT, "m4a"
    elif q.isdigit() and 100 <= int(q) <= 1080:
        fmt, ext = _video_format(int(q)), "mp4"
    else:
        raise UserError("Unknown quality.")

    workdir = os.path.join(TMP, "mm-" + uuid.uuid4().hex)
    os.makedirs(workdir)
    opts = _base_opts()
    opts.update({
        "format": fmt,
        "outtmpl": os.path.join(workdir, "video.%(ext)s"),
        "max_filesize": MAX_BYTES,
        "overwrites": True,
    })
    if ext == "mp4":
        opts["merge_output_format"] = "mp4"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=True)
    except DownloadError as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise _friendly(e)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise UserError("Something went wrong while downloading. Try again.", 500)

    files = [f for f in os.listdir(workdir) if not f.endswith((".part", ".ytdl", ".temp"))]
    if not files:
        shutil.rmtree(workdir, ignore_errors=True)
        raise UserError("This video is too big for this quality. Pick a lower one.", 413)
    path = os.path.join(workdir, files[0])
    real_ext = files[0].rsplit(".", 1)[-1]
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
