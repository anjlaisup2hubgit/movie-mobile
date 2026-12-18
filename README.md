# MovieMobile

A phone-friendly website for saving YouTube videos, built on [yt-dlp](https://github.com/yt-dlp/yt-dlp).

Paste a YouTube link, pick a quality, and the video downloads as an MP4 (H.264 + AAC) that iPhone Photos accepts. On iPhone, tap **Save to Photos** and choose "Save Video" in the share sheet. Audio-only saves as M4A.

## How it works

- `public/index.html`: the page.
- `app.py`: a FastAPI app with two routes:
  - `GET /api/info?url=…`: title, thumbnail and the qualities you can save. For a playlist link, the list of its videos (the first 100).
  - `GET /api/download?url=…&q=720` (or `q=audio`): yt-dlp finds the video, then the server fetches it in 10 MB pieces and pipes it straight into ffmpeg, which joins it with the audio into an MP4 in `/tmp` that is streamed back. Only the audio and the finished file sit on disk, so 1080p fits for videos up to about 400 MB.
- Only YouTube links are accepted. Qualities that won't fit in the server's free space are greyed out.
- Playlists: the page downloads the videos one at a time. On iPhone it stops about every 500 MB so you can save that batch to Photos in one go (phones run out of memory holding more); elsewhere each file downloads as it finishes. YouTube Mixes can't be listed.
- On Vercel, deno (which yt-dlp needs for YouTube) is fetched from the official pinned GitHub release on first use and checked against its SHA-256.

## Run locally

```
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt uvicorn
.venv/Scripts/python -m uvicorn app:app --port 8765
```

Then open http://localhost:8765 (or your PC's IP from a phone on the same Wi-Fi, with `--host 0.0.0.0`).

## Deploy

Deploys to Vercel as a Python function. Vercel's limits apply: 5 minutes per download and about 500 MB of `/tmp`, so long videos may only be available at lower qualities.

YouTube blocks cloud servers with a "confirm you're not a bot" check, so the site uses cookies from a spare YouTube account. They live in the project's private Vercel Blob store (`secrets/yt-cookies.txt`), and the server checks for new ones every 2 minutes, so updating them needs no redeploy.

To set or update them, sign in to the spare account in Firefox, then run this from this folder:

```
powershell -ExecutionPolicy Bypass -File .\update-cookies.ps1
```

The script exports the cookies with yt-dlp, keeps only the YouTube and Google ones, uploads them and deletes the local copy. Run it again whenever the site says YouTube is blocking it. A `YT_COOKIES` environment variable still works as a fallback.

Only download videos you have the right to save.
