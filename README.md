# Cyber Punk Archive — BitChord addon server

A BitChord addon server backed by the free/legal Internet Archive audio
collection. Built for Arjun Sukumaran (@cyber_punk_me).

## Add it in BitChord

Settings → Sources → Add an addon → paste:

```
https://cyber-punk-archive.onrender.com/manifest.json
```

## Routes

- `GET /manifest.json` — addon identity + quality options
- `GET /search?q=...&quality=lossless|high|low` — track search
- `GET /stream/{id}` — playable archive.org file URL
- `GET /health` — keep-alive ping

## Run locally

```sh
python3 server.py          # PORT env var, default 8000
```

No dependencies — Python 3 standard library only.

## Deploy (Render free)

Blueprint in `render.yaml`, or create a free web service from this repo:
build command `true`, start command `python server.py`.
Free services sleep after ~15 idle minutes; ping `/health` every
10 minutes (e.g. cron-job.org) to keep it awake.
