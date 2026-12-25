#!/usr/bin/env python3
"""
HL2 SoundCloud Studio Server (v5.1) - Fast In-Process yt_dlp + Stream Cache
Optimized for Render free tier & GMod BASS (avoids BASS_ERROR_TIMEOUT).
"""

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8787"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_HTML = os.path.join(BASE_DIR, "static", "index.html")
LIBRARY_FILE = os.path.join(BASE_DIR, "library.json")

# Cache resolved progressive stream URLs for 25 minutes so BASS connects instantly
CACHE_TTL = 25 * 60
STREAM_CACHE = {}
CACHE_LOCK = threading.Lock()


def cache_get(track_url):
    with CACHE_LOCK:
        entry = STREAM_CACHE.get(track_url)
        if not entry:
            return None
        stream_url, ctype, ts = entry
        if (time.time() - ts) > CACHE_TTL:
            STREAM_CACHE.pop(track_url, None)
            return None
        return (stream_url, ctype)


def cache_set(track_url, stream_url, ctype):
    if not track_url or not stream_url:
        return
    with CACHE_LOCK:
        STREAM_CACHE[track_url] = (stream_url, ctype, time.time())


def default_library():
    return {
        "favorites": [],
        "playlists": [
            {"id": "pl_chill", "name": "Chill & Night", "tracks": []}
        ],
    }


def load_library():
    if not os.path.exists(LIBRARY_FILE):
        return default_library()
    try:
        with open(LIBRARY_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                return default_library()
            data.setdefault("favorites", [])
            data.setdefault("playlists", [])
            return data
    except Exception:
        return default_library()


def save_library(data):
    try:
        with open(LIBRARY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[library] save warning: {e}", flush=True)


def pick_thumbnail(item):
    thumb = item.get("thumbnail") or ""
    if not thumb:
        thumbs = item.get("thumbnails") or []
        if isinstance(thumbs, list) and thumbs:
            for t in reversed(thumbs):
                u = t.get("url") if isinstance(t, dict) else None
                if u:
                    thumb = u
                    break
    if thumb and "-original." in thumb:
        thumb = thumb.replace("-original.", "-t300x300.")
    return thumb


def normalize_track_url(raw_url):
    raw_url = (raw_url or "").strip()
    if "api.soundcloud.com/tracks/soundcloud%3Atracks%3A" in raw_url:
        tid = raw_url.split("soundcloud%3Atracks%3A", 1)[1].split("?", 1)[0]
        return f"https://api.soundcloud.com/tracks/{tid}"
    return raw_url


def pick_progressive_audio(info):
    formats = info.get("formats") or []
    best_mp3 = None
    best_other = None

    for f in formats:
        url = f.get("url") or ""
        proto = (f.get("protocol") or "").lower()
        ext = (f.get("ext") or "").lower()
        fid = (f.get("format_id") or "").lower()
        if not url or "m3u8" in proto or ".m3u8" in url.lower() or "hls" in fid:
            continue
        if proto not in ("http", "https"):
            continue
        if ext == "mp3" or "http_mp3" in fid:
            best_mp3 = (url, "audio/mpeg")
            break
        if f.get("acodec") not in (None, "none"):
            ctype = "audio/ogg" if ext in ("ogg", "opus") else ("audio/mp4" if ext in ("m4a", "mp4") else "audio/mpeg")
            best_other = (url, ctype)

    if best_mp3:
        return best_mp3
    if best_other:
        return best_other

    top_url = info.get("url") or ""
    if top_url and ".m3u8" not in top_url.lower():
        return (top_url, "audio/mpeg")
    return (None, None)


def item_to_track(item):
    url = item.get("webpage_url") or normalize_track_url(item.get("url") or "")
    if not url:
        return None
    # Pre-cache direct progressive audio URL right during search!
    stream_url, ctype = pick_progressive_audio(item)
    if stream_url:
        cache_set(url, stream_url, ctype)
    return {
        "id": str(item.get("id") or url),
        "title": item.get("title") or "Unknown Track",
        "artist": item.get("uploader") or item.get("channel") or "SoundCloud",
        "duration": item.get("duration") or 0,
        "thumbnail": pick_thumbnail(item),
        "url": url,
    }


def search_soundcloud(query, limit=25):
    if yt_dlp is None:
        raise RuntimeError("yt_dlp is not installed on server")

    query = query.strip()
    is_url = query.startswith("http://") or query.startswith("https://")
    target = query if is_url else f"scsearch{max(5, min(int(limit), 40))}:{query}"

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        "noplaylist": not is_url,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=False)

    if not info:
        return []
    entries = info.get("entries") if "entries" in info else [info]
    results = []
    seen = set()
    for item in (entries or []):
        if not item:
            continue
        track = item_to_track(item)
        if not track or track["url"] in seen:
            continue
        seen.add(track["url"])
        results.append(track)
    return results


def resolve_audio_stream(track_url):
    track_url = normalize_track_url(track_url)
    cached = cache_get(track_url)
    if cached:
        print(f"[stream] CACHE HIT for {track_url[:65]}", flush=True)
        return cached

    if yt_dlp is None:
        raise RuntimeError("yt_dlp is not installed on server")

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(track_url, download=False)

    if not info:
        raise RuntimeError("Could not extract track info from SoundCloud")

    stream_url, ctype = pick_progressive_audio(info)
    if not stream_url:
        raise RuntimeError("No direct progressive MP3 stream available for this track (HLS-only or geo/Go+ restricted)")

    cache_set(track_url, stream_url, ctype)
    return (stream_url, ctype)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[{self.address_string()}] {fmt % args}", flush=True)

    def send_json(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path in ("/", "/index.html"):
            if not os.path.exists(STATIC_HTML):
                self.send_error(404, "index.html not found")
                return
            with open(STATIC_HTML, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if parsed.path == "/api/health":
            self.send_json({"ok": True, "service": "hl2_sc_studio", "version": "5.1", "cached": len(STREAM_CACHE)})
            return

        if parsed.path == "/api/library":
            self.send_json(load_library())
            return

        if parsed.path == "/api/search":
            q = (qs.get("q", [""])[0] or "").strip()
            try:
                limit = int(qs.get("limit", ["25"])[0])
            except Exception:
                limit = 25
            if not q:
                self.send_json({"results": [], "count": 0})
                return
            try:
                results = search_soundcloud(q, limit=limit)
                self.send_json({"results": results, "count": len(results)})
            except Exception as e:
                print(f"[search] ERROR: {e}", flush=True)
                self.send_json({"error": str(e), "results": []}, status=500)
            return

        if parsed.path == "/api/stream":
            track_url = (qs.get("url", [""])[0] or "").strip()
            if not track_url or not (track_url.startswith("http://") or track_url.startswith("https://")):
                self.send_json({"error": "Invalid URL"}, status=400)
                return
            try:
                if "soundcloud.com" in track_url.lower():
                    direct_url, fallback_ctype = resolve_audio_stream(track_url)
                else:
                    direct_url, fallback_ctype = (track_url, "audio/mpeg")

                req_headers = {"User-Agent": "Mozilla/5.0"}
                if "Range" in self.headers:
                    req_headers["Range"] = self.headers["Range"]

                req = urllib.request.Request(direct_url, headers=req_headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    status_code = getattr(resp, "status", 200)
                    ctype = resp.headers.get("Content-Type", fallback_ctype)
                    if "mpegurl" in ctype.lower() or "text/" in ctype.lower():
                        ctype = fallback_ctype
                    clen = resp.headers.get("Content-Length")
                    crange = resp.headers.get("Content-Range")

                    self.send_response(status_code)
                    self.send_header("Content-Type", ctype)
                    if clen:
                        self.send_header("Content-Length", clen)
                    if crange:
                        self.send_header("Content-Range", crange)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()

                    while True:
                        chunk = resp.read(32768)
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            break
            except Exception as e:
                print(f"[stream] ERROR for {track_url}: {e}", flush=True)
                try:
                    self.send_json({"error": str(e)}, status=500)
                except Exception:
                    pass
            return

        self.send_error(404, "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/library":
            self.send_error(404, "Not Found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            payload = json.loads(body)
        except Exception:
            self.send_json({"error": "Invalid JSON"}, status=400)
            return

        if isinstance(payload, dict) and "favorites" in payload and "playlists" in payload:
            save_library({"favorites": payload["favorites"], "playlists": payload["playlists"]})
            self.send_json({"ok": True})
            return

        self.send_json({"error": "Expected {favorites, playlists}"}, status=400)


def main():
    print("==============================================")
    print("  HL2 SoundCloud Studio Server (v5.1)")
    print(f"  Listening on http://{HOST}:{PORT}")
    print("  In-process yt_dlp + 25m stream cache enabled")
    print("==============================================")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
