# MovieMobile

A phone-friendly website for saving YouTube videos, built on [yt-dlp](https://github.com/yt-dlp/yt-dlp).

Paste a YouTube link, pick a quality, and the video downloads as an MP4 (H.264 + AAC) that iPhone Photos accepts. On iPhone, tap **Save to Photos** and choose "Save Video" in the share sheet. Audio-only saves as M4A.

## How it works

- `public/index.html`: the page.
- `app.py`: a FastAPI app with two routes:
  - `GET /api/info?url=…`: title, thumbnail and the qualities you can save.
  - `GET /api/download?url=…&q=720` (or `q=audio`): yt-dlp downloads and merges the file in `/tmp`, then streams it back.
- Only YouTube links are accepted, single videos only. Qualities that won't fit in the server's free space are greyed out.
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

YouTube blocks cloud servers with a "confirm you're not a bot" check, so the site needs a `YT_COOKIES` environment variable in Vercel holding a Netscape `cookies.txt` from a browser signed in to a spare YouTube account:

```
yt-dlp --cookies-from-browser firefox --cookies yt-cookies.txt --skip-download "https://youtu.be/jNQXAC9IVRw"
Get-Content yt-cookies.txt -Raw | vercel env add YT_COOKIES production
```

Then redeploy. If the site starts saying YouTube is blocking it again, the cookies have expired: export and add them again.

Only download videos you have the right to save.
