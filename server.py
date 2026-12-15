#!/usr/bin/env python3
"""Cyber Punk Archive - a BitChord addon server backed by the Internet Archive.

Routes (BitChord addon protocol):
  GET /manifest.json   addon identity + capabilities
  GET /search?q=...    track search over archive.org audio items
  GET /stream/{id}     playable file URL for a track id from /search
  GET /health          keep-alive ping

Only free/legal Internet Archive audio is served. No dependencies:
Python 3 standard library only, so it runs anywhere (Render free tier).
"""
import base64
import json
import os
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MANIFEST = {
    "id": "io.github.cyberpunkmegithub.archive-addon",
    "name": "Cyber Punk Archive",
    "version": "1.3.3",
    "resources": ["search", "stream"],
    "allowDownloads": 1,
    "checkValidLossless": 0,
    "settings": [
        {
            "key": "quality",
            "type": "select",
            "label": "Audio quality",
            "default": "lossless",
            "options": [
                {"value": "lossless", "label": "Lossless (FLAC when available)"},
                {"value": "high", "label": "High (MP3)"},
                {"value": "low", "label": "Low (small MP3)"},
            ],
        }
    ],
}

AUDIO_EXTS = {
    ".flac": ("flac", "LOSSLESS"),
    ".wav": ("wav", "LOSSLESS"),
    ".aiff": ("aiff", "LOSSLESS"),
    ".mp3": ("mp3", "HIGH"),
    ".ogg": ("ogg", "HIGH"),
    ".opus": ("opus", "HIGH"),
    ".m4a": ("aac", "HIGH"),
}
UA = {"User-Agent": "CyberPunkArchive/1.3.0 (BitChord addon; contact via GitHub cyberpunkmegithub)"}

import time

_SEARCH_CACHE = {}
_CACHE_TTL = 600  # seconds; BitChord caches searches 10 minutes too


def fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def encode_id(identifier, filename):
    raw = json.dumps([identifier, filename]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_id(track_id):
    pad = "=" * (-len(track_id) % 4)
    identifier, filename = json.loads(base64.urlsafe_b64decode(track_id + pad))
    return identifier, filename


def parse_duration(value):
    """Archive file 'length' is seconds or mm:ss / hh:mm:ss."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    parts = str(value).split(":")
    try:
        secs = 0.0
        for part in parts:
            secs = secs * 60 + float(part)
        return secs
    except ValueError:
        return None


def clean_title(filename, file_title):
    if file_title:
        name = os.path.basename(str(file_title).strip())
    else:
        name = re.sub(r"\.[a-z0-9]+$", "", os.path.basename(filename), flags=re.I)
        name = re.sub(r"^\d+[\s._-]+", "", name)
        name = name.replace("_", " ").strip() or filename
    # Strip Archive uploader junk so BitChord title matching can succeed:
    # "Pavithram  Sreeragamo - High Quality Audio - Sharreth" -> "Pavithram Sreeragamo"
    name = re.sub(r"\s+", " ", name)
    name = re.sub(
        r"\s*-\s*(high quality audio|flac quality|flac|hd audio|audio song|full song|lyrical video|official audio|official video|malayalam songs|tamil songs|hindi songs)\b.*$",
        "",
        name,
        flags=re.I,
    )
    name = name.strip(" -") or filename
    # Known Archive titles whose film-name prefix / spelling makes
    # BitChord/Auris matching reject an otherwise exact recording.
    aliases = {
        "pavithram sreeragamo": "Sreeraagamo Thedunnu",
        "premodaranayi": "Premodharanaai Anayoo Nadha",
    }
    return aliases.get(name.lower(), name)


def pick_files(files, quality):
    """Choose one file per track stem, preferring the requested quality."""
    by_stem = {}
    for f in files:
        name = f.get("name", "")
        ext = os.path.splitext(name)[1].lower()
        if ext not in AUDIO_EXTS:
            continue
        if "_sample." in name.lower() or "preview" in os.path.basename(name).lower():
            continue  # 30-second preview copies, not full tracks
        # Basename stem: archive items often carry a 30s preview copy in a
        # subfolder with the same file name as the full track.
        stem = os.path.splitext(os.path.basename(name))[0].lower()
        by_stem.setdefault(stem, []).append(f)

    def rank(f):
        ext = os.path.splitext(f["name"])[1].lower()
        size = int(f.get("size") or 0)
        duration = parse_duration(f.get("length")) or 0
        if quality == "low":
            order = {".mp3": 0, ".ogg": 1, ".opus": 1, ".m4a": 2, ".flac": 3, ".wav": 4, ".aiff": 4}
            return (order.get(ext, 5), -duration, size)
        if quality == "high":
            order = {".mp3": 0, ".m4a": 1, ".ogg": 2, ".opus": 2, ".flac": 3, ".wav": 4, ".aiff": 4}
            return (order.get(ext, 5), -duration, -size)
        order = {".flac": 0, ".wav": 1, ".aiff": 1, ".mp3": 2, ".m4a": 3, ".ogg": 3, ".opus": 3}
        return (order.get(ext, 5), -duration, -size)

    chosen = []
    for stem in sorted(by_stem):
        chosen.append(sorted(by_stem[stem], key=rank)[0])
    return chosen


def item_tracks(doc, quality):
    identifier = doc["identifier"]
    try:
        meta = fetch_json(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}")
    except Exception:
        return []
    files = meta.get("files") or []
    md = meta.get("metadata") or {}
    creator = doc.get("creator") or md.get("creator") or ""
    if isinstance(creator, list):
        creator = ", ".join(str(c) for c in creator)
    album = doc.get("title") or md.get("title") or identifier
    tracks = []
    for f in pick_files(files, quality)[:10]:
        ext = os.path.splitext(f["name"])[1].lower()
        codec, tier = AUDIO_EXTS[ext]
        track = {
            "id": encode_id(identifier, f["name"]),
            "title": clean_title(f["name"], f.get("title")),
            "artist": str(creator).title() if str(creator).isupper() else str(creator),
            "album": str(album),
            "artworkURL": f"https://archive.org/services/img/{urllib.parse.quote(identifier)}",
            "format": codec,
            "audioQuality": tier,
        }
        duration = parse_duration(f.get("length"))
        if duration:
            track["duration"] = duration
        tracks.append(track)
    return tracks


def _search_once(query, quality, flac_only=False):
    q = query.strip()
    if not q:
        return []
    # Keep a trailing ~ (Archive fuzzy term, e.g. Premodharanaai~ matches
    # Premodaranayi); strip every other Lucene operator character.
    safe = re.sub(r'[\\"+\-!(){}[\]^*?:/]', " ", q)
    safe = re.sub(r"~(?=\w)", " ", safe)
    safe = re.sub(r"(?<=\s)~", " ", safe)
    safe = " ".join(safe.split())
    if not safe:
        return []
    base_query = (
        f"(title:({safe}) OR creator:({safe}) OR subject:({safe}))"
        " AND mediatype:audio AND -creator:(news on air)"
    )

    def fetch_docs(ia_query, rows=8):
        params = urllib.parse.urlencode(
            {
                "q": ia_query,
                "fl[]": ["identifier", "title", "creator"],
                "rows": rows,
                "page": 1,
                "output": "json",
            },
            doseq=True,
        )
        data = fetch_json(f"https://archive.org/advancedsearch.php?{params}")
        return (data.get("response") or {}).get("docs") or []

    def tracks_for(docs):
        out = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            for item in pool.map(lambda d: item_tracks(d, quality), docs):
                out.extend(item)
        return out

    tracks = []
    seen = set()
    if quality == "lossless":
        # FLAC first; only pay for the general query when FLAC is thin.
        # Matching queries usually resolve on the FLAC pass alone, which
        # keeps BitChord's quality-upgrade wait short.
        for track in tracks_for(fetch_docs(base_query + " AND format:(FLAC)")):
            if track["id"] not in seen:
                seen.add(track["id"])
                tracks.append(track)
        if len(tracks) < 12 and not flac_only:
            for track in tracks_for(fetch_docs(base_query)):
                if track["id"] not in seen:
                    seen.add(track["id"])
                    tracks.append(track)
    else:
        for track in tracks_for(fetch_docs(base_query)):
            if track["id"] not in seen:
                seen.add(track["id"])
                tracks.append(track)
    if quality == "lossless":
        tracks.sort(key=lambda t: 0 if t["audioQuality"] == "LOSSLESS" else 1)
    return tracks[:30]


def search(query, quality):
    """Cached search with word-drop fallback.

    BitChord matching queries can be long (title + artists), which the
    Archive ANDs into zero results. Retry with fewer words until hits.
    """
    key = (query.strip().lower(), quality)
    hit = _SEARCH_CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]
    # Jamendo runs in parallel with Archive: sequentially it only
    # started after Archive's slow search finished, so Auris could
    # time out / trim before Jamendo tracks ever arrived.
    with ThreadPoolExecutor(max_workers=2) as pool:
        archive_future = pool.submit(_search_once, query, quality)
        jamendo_future = pool.submit(jamendo_search, query, quality)
        tracks = archive_future.result()
        jamendo_tracks = jamendo_future.result()
    words = query.split()

    def collapse(text):
        # Indian-title spelling varies: Sreeraagamo vs Sreeragamo.
        for double, single in (("aa", "a"), ("oo", "o")):
            text = text.replace(double, single).replace(double.upper(), single.upper())
        return text

    variants = []
    for keep in (3, 2, 1):
        if len(words) > keep or keep == 1:
            variants.append(" ".join(words[:keep]))
            variants.append(collapse(" ".join(words[:keep])))
    if len(words) >= 2:
        variants.append(words[0] + words[1])  # "Ila Venil" -> "Ilavenil"
    if words:
        variants.append(collapse(max(words, key=len)))
        # Fuzzy first/longest word: transliteration spellings differ
        # (Premodharanaai vs Premodaranayi), Archive fuzzy search bridges it.
        variants.append(words[0] + "~")
        variants.append(max(words, key=len) + "~")
    seen_variants = {query.strip().lower()}
    todo = []
    for variant in variants:
        if variant.strip().lower() in seen_variants:
            continue
        seen_variants.add(variant.strip().lower())
        todo.append(variant)
    if not tracks and todo:
        # Run spelling/word-drop variants in parallel; first hit wins.
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            for result in pool.map(lambda v: _search_once(v, quality, flac_only=(quality == "lossless")), todo):
                if result:
                    tracks = result
                    break
    # Jamendo MP3s join after Archive results (FLAC stays first), but
    # reserve slots for them: Archive alone can fill all 30, which
    # would silently cut every Jamendo track off the end.
    seen_ids = {t["id"] for t in tracks}
    jamendo_tracks = [t for t in jamendo_tracks if t["id"] not in seen_ids]
    if jamendo_tracks:
        # Interleave, don't append at 21-30: BitChord/Auris trims
        # addon results, so Jamendo at the tail was never seen.
        # Archive FLAC still leads; first Jamendo lands at #6.
        tracks = (tracks[:5] + jamendo_tracks[:5]
                  + tracks[5:15] + jamendo_tracks[5:10]
                  + tracks[15:20])
    tracks = tracks[:30]
    _SEARCH_CACHE[key] = (time.time(), tracks)
    return tracks

JAMENDO_CLIENT_ID = os.environ.get("JAMENDO_CLIENT_ID", "").strip()
_JAMENDO_LAST = {"error": None, "results": None}


def jamendo_search(query, quality):
    """Jamendo Creative Commons MP3 catalogue (needs free client_id).

    Set JAMENDO_CLIENT_ID in the server environment (Render env var).
    Without it this source stays off and Archive results are unchanged.
    """
    if not JAMENDO_CLIENT_ID or not query.strip():
        return []
    audioformat = "mp32"  # Jamendo always 320kbps MP3, no low tier
    params = urllib.parse.urlencode({
        "client_id": JAMENDO_CLIENT_ID,
        "format": "json",
        "limit": 20,
        "search": query.strip(),
        "audioformat": audioformat,
    })
    try:
        data = fetch_json(f"https://api.jamendo.com/v3.0/tracks/?{params}", timeout=10)
    except Exception as exc:
        _JAMENDO_LAST["error"] = f"request failed: {exc}"
        print("jamendo search failed:", exc, flush=True)
        return []
    headers = data.get("headers") or {}
    if headers.get("status") not in (None, "success"):
        # Log Jamendo's own error (never the client_id) so a bad key
        # is distinguishable from an empty catalogue result.
        _JAMENDO_LAST["error"] = f"{headers.get('code')}: {headers.get('error_message')}"
        print("jamendo api error:", headers.get("code"),
              headers.get("error_message"), flush=True)
        return []
    _JAMENDO_LAST["error"] = None
    _JAMENDO_LAST["results"] = len(data.get("results") or [])
    tracks = []
    for t in data.get("results") or []:
        if not t.get("audio"):
            continue
        track = {
            "id": encode_id("jamendo", f"{t['id']}.{audioformat}"),
            "title": t.get("name") or "Unknown",
            "artist": t.get("artist_name") or "",
            "album": t.get("album_name") or "Jamendo",
            "artworkURL": t.get("album_image") or t.get("image") or "",
            "format": "mp3",
            "audioQuality": "HIGH",
        }
        if t.get("duration"):
            track["duration"] = float(t["duration"])
        tracks.append(track)
    return tracks


def jamendo_stream(filename):
    track_id, _, audioformat = filename.rpartition(".")
    if not JAMENDO_CLIENT_ID or not track_id.isdigit():
        return None
    params = urllib.parse.urlencode({
        "client_id": JAMENDO_CLIENT_ID,
        "format": "json",
        "id": track_id,
        "audioformat": audioformat or "mp32",
    })
    data = fetch_json(f"https://api.jamendo.com/v3.0/tracks/?{params}", timeout=10)
    results = data.get("results") or []
    return results[0].get("audio") if results else None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("%s %s" % (self.command, self.path), flush=True)

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        params = urllib.parse.parse_qs(url.query)
        quality = (params.get("quality") or ["lossless"])[0].lower()
        if quality not in ("lossless", "high", "low"):
            quality = "lossless"
        try:
            if path == "/manifest.json":
                return self.send_json(MANIFEST)
            if path in ("/", "/health"):
                return self.send_json(
                    {"ok": True, "name": MANIFEST["name"], "version": MANIFEST["version"],
                     "manifest": "/manifest.json",
                     "jamendo_configured": bool(JAMENDO_CLIENT_ID), "jamendo_last": _JAMENDO_LAST}
                )
            if path == "/search":
                query = (params.get("q") or [""])[0]
                return self.send_json({"tracks": search(query, quality)})
            if path.startswith("/stream/"):
                track_id = urllib.parse.unquote(path[len("/stream/"):])
                try:
                    identifier, filename = decode_id(track_id)
                except Exception:
                    return self.send_json({"error": "bad track id"}, 404)
                if identifier == "jamendo":
                    media = jamendo_stream(filename)
                    if not media:
                        return self.send_json({"error": "jamendo track unavailable"}, 404)
                    return self.send_json({
                        "url": media, "format": "mp3", "quality": "High",
                        "codec": "mp3", "container": "mp3",
                        "manifest": "none", "encrypted": False,
                    })
                ext = os.path.splitext(filename)[1].lower()
                codec, tier = AUDIO_EXTS.get(ext, ("mp3", "HIGH"))
                media = (
                    "https://archive.org/download/"
                    + urllib.parse.quote(identifier)
                    + "/"
                    + urllib.parse.quote(filename)
                )
                return self.send_json(
                    {
                        "url": media,
                        "format": codec,
                        "quality": "Lossless" if tier == "LOSSLESS" else "High",
                        "codec": codec,
                        "container": ext.lstrip(".") or codec,
                        "manifest": "none",
                        "encrypted": False,
                    }
                )
            return self.send_json({"error": "not found"}, 404)
        except Exception as exc:  # keep the addon alive on upstream hiccups
            print("error:", exc, flush=True)
            if path == "/search":
                return self.send_json({"tracks": []})
            return self.send_json({"error": "upstream error"}, 502)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"Cyber Punk Archive listening on {port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
