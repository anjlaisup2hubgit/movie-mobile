# MovieMobile

A phone-friendly website for saving YouTube videos, built on [yt-dlp](https://github.com/yt-dlp/yt-dlp).

Paste a YouTube link, pick a quality, and the video downloads as an MP4 (H.264 + AAC) that iPhone Photos accepts. On iPhone, tap **Save to Photos** and choose "Save Video" in the share sheet. Audio-only saves as M4A.

## How it works

- `public/index.html`: the page.
- `app.py`: a FastAPI app with two routes:
  - `GET /api/info?url=…`: title, thumbnail and the qualities you can save.
  - `GET /api/download?url=…&q=720` (or `q=audio`): yt-dlp downloads and merges the file in `/tmp`, then streams it back.
- Only YouTube links are accepted, single videos only, up to about 450 MB per file.

## Run locally

```
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements.txt uvicorn
.venv/Scripts/python -m uvicorn app:app --port 8765
```

Then open http://localhost:8765 (or your PC's IP from a phone on the same Wi-Fi, with `--host 0.0.0.0`).

## Deploy

Deploys to Vercel as a Python function. Vercel's limits apply: 5 minutes per download on Hobby and about 500 MB of `/tmp`.

YouTube sometimes blocks cloud servers with a "confirm you're not a bot" check. If that happens, you can set a `YT_COOKIES` environment variable in Vercel to the contents of a Netscape `cookies.txt` exported from a browser signed in to a spare YouTube account.

Only download videos you have the right to save.
