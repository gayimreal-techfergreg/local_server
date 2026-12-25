#!/usr/bin/env python3
"""
HL2 SoundCloud Studio Server (v7.0)
- Fast in-process yt_dlp + bounded TTL stream cache
- /api/search?q=<query|url>&limit=<n>
- /api/resolve?url=<track> -> returns best direct CDN audio URL
- /api/stream?url=<track>  -> safe proxy with Range/HEAD support & 403/404 retry
- /api/library             -> thread-safe atomic library.json persistence
"""

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

VERSION = "7.0"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8787"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_HTML = os.path.join(BASE_DIR, "static", "index.html")
LIBRARY_FILE = os.path.join(BASE_DIR, "library.json")

CACHE_TTL = 25 * 60
CACHE_MAX_ITEMS = 400
MAX_LIBRARY_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_AUDIO_STREAM_BYTES = 100 * 1024 * 1024  # safety guard for huge non-audio files

STREAM_CACHE = {}
CACHE_LOCK = threading.Lock()
LIBRARY_LOCK = threading.Lock()

ALLOWED_PROXY_SUFFIXES = (
    "soundcloud.com",
    "sndcdn.com",
    "soundcloud.cloud",
)


def is_allowed_host(url, allowed_suffixes=ALLOWED_PROXY_SUFFIXES):
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == s or host.endswith("." + s) for s in allowed_suffixes)


def normalize_track_url(raw_url):
    raw_url = (raw_url or "").strip()
    if not raw_url:
        return ""
    if "api.soundcloud.com/tracks/soundcloud%3Atracks%3A" in raw_url:
        tid = raw_url.split("soundcloud%3Atracks%3A", 1)[1].split("?", 1)[0].split("&", 1)[0]
        return f"https://api.soundcloud.com/tracks/{tid}"
    try:
        parsed = urllib.parse.urlparse(raw_url)
        if parsed.scheme not in ("http", "https"):
            return raw_url
        host = (parsed.hostname or "").lower()
        path = parsed.path.rstrip("/") or "/"
        # Drop tracking query params / fragments on standard SoundCloud track pages
        if host in ("soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"):
            return urllib.parse.urlunparse((parsed.scheme, host.replace("www.", "").replace("m.", ""), path, "", "", ""))
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))
    except Exception:
        return raw_url


def _prune_cache_locked(now):
    expired = [k for k, (_, _, _, ts) in STREAM_CACHE.items() if (now - ts) > CACHE_TTL]
    for k in expired:
        STREAM_CACHE.pop(k, None)
    if len(STREAM_CACHE) > CACHE_MAX_ITEMS:
        oldest = sorted(STREAM_CACHE.items(), key=lambda kv: kv[1][3])
        for k, _ in oldest[: len(STREAM_CACHE) - CACHE_MAX_ITEMS]:
            STREAM_CACHE.pop(k, None)


def cache_get(track_url):
    key = normalize_track_url(track_url)
    if not key:
        return None
    now = time.time()
    with CACHE_LOCK:
        entry = STREAM_CACHE.get(key)
        if not entry:
            return None
        stream_url, ctype, is_hls, ts = entry
        if (now - ts) > CACHE_TTL:
            STREAM_CACHE.pop(key, None)
            return None
        return (stream_url, ctype, is_hls)


def cache_set(track_url, stream_url, ctype, is_hls=False):
    key = normalize_track_url(track_url)
    if not key or not stream_url:
        return
    now = time.time()
    with CACHE_LOCK:
        _prune_cache_locked(now)
        STREAM_CACHE[key] = (stream_url, ctype, is_hls, now)


def cache_delete(track_url):
    key = normalize_track_url(track_url)
    if not key:
        return
    with CACHE_LOCK:
        STREAM_CACHE.pop(key, None)


def default_library():
    return {
        "favorites": [],
        "playlists": [
            {"id": "pl_chill", "name": "Chill & Night", "tracks": []}
        ],
    }


def sanitize_track(item):
    if not isinstance(item, dict):
        return None
    url = str(item.get("url") or "").strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        return None
    return {
        "id": str(item.get("id") or url)[:200],
        "title": str(item.get("title") or "Unknown Track")[:200],
        "artist": str(item.get("artist") or "SoundCloud")[:150],
        "duration": float(item.get("duration") or 0) if isinstance(item.get("duration"), (int, float)) else 0,
        "thumbnail": str(item.get("thumbnail") or "")[:500],
        "url": url[:500],
        "direct_url": "",  # never persist expiring signed CDN URLs in library.json
    }


def sanitize_library(data):
    if not isinstance(data, dict):
        return default_library()
    favs = []
    for t in (data.get("favorites") or [])[:500]:
        st = sanitize_track(t)
        if st:
            favs.append(st)

    playlists = []
    for p in (data.get("playlists") or [])[:50]:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or f"pl_{int(time.time() * 1000)}")[:80]
        name = str(p.get("name") or "Playlist").strip()[:80] or "Playlist"
        tracks = []
        for t in (p.get("tracks") or [])[:500]:
            st = sanitize_track(t)
            if st:
                tracks.append(st)
        playlists.append({"id": pid, "name": name, "tracks": tracks})

    return {"favorites": favs, "playlists": playlists}


def load_library():
    with LIBRARY_LOCK:
        if not os.path.exists(LIBRARY_FILE):
            return default_library()
        try:
            with open(LIBRARY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return sanitize_library(data)
        except Exception as e:
            print(f"[library] load warning: {e}", flush=True)
            return default_library()


def save_library(data):
    clean = sanitize_library(data)
    with LIBRARY_LOCK:
        fd, tmp_path = tempfile.mkstemp(prefix="library_", suffix=".tmp", dir=BASE_DIR)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(clean, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, LIBRARY_FILE)
        except Exception as e:
            print(f"[library] save warning: {e}", flush=True)
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            raise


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


def pick_best_audio(info):
    formats = info.get("formats") or []
    mp3_candidates = []
    prog_candidates = []
    hls_candidates = []

    for f in formats:
        url = f.get("url") or ""
        if not url:
            continue
        proto = (f.get("protocol") or "").lower()
        ext = (f.get("ext") or "").lower()
        fid = (f.get("format_id") or "").lower()
        url_l = url.lower()

        is_preview = ("preview" in fid) or ("/preview/" in url_l)
        is_hls = ("m3u8" in proto) or (".m3u8" in url_l) or ("hls" in fid)
        bitrate = float(f.get("abr") or f.get("tbr") or 0)
        score = (0 if is_preview else 1, bitrate)

        if not is_hls and proto in ("http", "https"):
            if ext == "mp3" or "http_mp3" in fid:
                mp3_candidates.append((score, url, "audio/mpeg", False))
            elif f.get("acodec") not in (None, "none"):
                if ext in ("ogg", "opus"):
                    ctype = "audio/ogg"
                elif ext in ("m4a", "mp4"):
                    ctype = "audio/mp4"
                else:
                    ctype = "audio/mpeg"
                prog_candidates.append((score, url, ctype, False))
        elif is_hls and f.get("acodec") not in (None, "none"):
            hls_candidates.append((score, url, "application/vnd.apple.mpegurl", True))

    for pool in (mp3_candidates, prog_candidates, hls_candidates):
        if pool:
            pool.sort(key=lambda x: x[0], reverse=True)
            _, best_url, best_ctype, best_hls = pool[0]
            return (best_url, best_ctype, best_hls)

    top_url = info.get("url") or ""
    if top_url:
        return (top_url, "audio/mpeg", ".m3u8" in top_url.lower())
    return (None, None, False)


def item_to_track(item):
    raw_url = item.get("webpage_url") or item.get("url") or ""
    url = normalize_track_url(raw_url)
    if not url:
        return None
    stream_url, ctype, is_hls = pick_best_audio(item)
    if stream_url:
        cache_set(url, stream_url, ctype, is_hls)
    return {
        "id": str(item.get("id") or url),
        "title": item.get("title") or "Unknown Track",
        "artist": item.get("uploader") or item.get("channel") or "SoundCloud",
        "duration": item.get("duration") or 0,
        "thumbnail": pick_thumbnail(item),
        "url": url,
        "direct_url": stream_url if (stream_url and not is_hls) else "",
    }


def search_soundcloud(query, limit=25):
    if yt_dlp is None:
        raise RuntimeError("yt_dlp is not installed on server")
    query = query.strip()
    is_url = query.startswith("http://") or query.startswith("https://")
    if is_url and not is_allowed_host(query):
        raise ValueError("Разрешены только ссылки SoundCloud")

    safe_limit = max(5, min(int(limit), 40))
    target = query if is_url else f"scsearch{safe_limit}:{query}"

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": True,
        "noplaylist": not is_url,
        "socket_timeout": 15,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(target, download=False)
    if not info:
        return []
    entries = info.get("entries") if "entries" in info else [info]
    results, seen = [], set()
    for item in (entries or []):
        if not item:
            continue
        track = item_to_track(item)
        if not track or track["url"] in seen:
            continue
        seen.add(track["url"])
        results.append(track)
    return results


def resolve_audio_stream(track_url, force_refresh=False):
    norm_url = normalize_track_url(track_url)
    if not norm_url or not is_allowed_host(norm_url):
        raise ValueError("Недопустимый URL (разрешены только SoundCloud)")

    if not force_refresh:
        cached = cache_get(norm_url)
        if cached:
            return cached

    if yt_dlp is None:
        raise RuntimeError("yt_dlp is not installed on server")

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 15,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(norm_url, download=False)
    if not info:
        raise RuntimeError("Could not extract track info")

    stream_url, ctype, is_hls = pick_best_audio(info)
    if not stream_url:
        raise RuntimeError("No audio stream found for this track")

    cache_set(norm_url, stream_url, ctype, is_hls)
    return (stream_url, ctype, is_hls)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print(f"[{self.address_string()}] {fmt % args}", flush=True)

    def _safe_write(self, data):
        try:
            self.wfile.write(data)
            return True
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return False

    def send_json(self, payload, status=200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            self._safe_write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Range")
        self.send_header("Connection", "close")
        self.end_headers()

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            if not os.path.exists(STATIC_HTML):
                self.send_error(404, "index.html not found")
                return
            size = os.path.getsize(STATIC_HTML)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        if parsed.path == "/api/stream":
            self._handle_stream(parsed, head_only=True)
            return
        self.send_response(200 if parsed.path == "/api/health" else 404)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()

    def _open_upstream(self, direct_url, range_header=None, head_only=False):
        req_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "*/*",
        }
        if range_header:
            req_headers["Range"] = range_header
        req = urllib.request.Request(
            direct_url,
            headers=req_headers,
            method="HEAD" if head_only else "GET",
        )
        return urllib.request.urlopen(req, timeout=20)

    def _handle_stream(self, parsed, head_only=False):
        qs = urllib.parse.parse_qs(parsed.query)
        track_url = (qs.get("url", [""])[0] or "").strip()
        if not track_url or not is_allowed_host(track_url):
            self.send_json({"error": "Invalid or disallowed URL"}, status=400)
            return

        range_header = self.headers.get("Range")
        headers_sent = False
        try:
            direct_url, fallback_ctype, is_hls = resolve_audio_stream(track_url, force_refresh=False)
            if is_hls:
                self.send_json({"error": "HLS_ONLY", "hls_url": direct_url}, status=422)
                return

            try:
                resp = self._open_upstream(direct_url, range_header=range_header, head_only=head_only)
            except urllib.error.HTTPError as http_err:
                if http_err.code in (401, 403, 404, 410):
                    # Cached CDN URL likely expired; invalidate and retry once
                    cache_delete(track_url)
                    direct_url, fallback_ctype, is_hls = resolve_audio_stream(track_url, force_refresh=True)
                    if is_hls:
                        self.send_json({"error": "HLS_ONLY", "hls_url": direct_url}, status=422)
                        return
                    resp = self._open_upstream(direct_url, range_header=range_header, head_only=head_only)
                else:
                    raise

            with resp:
                status_code = getattr(resp, "status", 200)
                ctype = resp.headers.get("Content-Type", fallback_ctype)
                if not ctype or "mpegurl" in ctype.lower() or "text/" in ctype.lower() or "octet-stream" in ctype.lower():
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
                self.send_header("Cache-Control", "no-store")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True

                if head_only:
                    return

                bytes_sent = 0
                while True:
                    chunk = resp.read(32768)
                    if not chunk:
                        break
                    bytes_sent += len(chunk)
                    if bytes_sent > MAX_AUDIO_STREAM_BYTES:
                        break
                    if not self._safe_write(chunk):
                        break
        except ValueError as ve:
            if not headers_sent:
                self.send_json({"error": str(ve)}, status=400)
        except urllib.error.HTTPError as he:
            print(f"[stream] HTTP {he.code} for {track_url}", flush=True)
            if not headers_sent:
                self.send_json({"error": f"Upstream HTTP {he.code}"}, status=502)
        except Exception as e:
            print(f"[stream] ERROR for {track_url}: {e}", flush=True)
            if not headers_sent:
                self.send_json({"error": str(e)}, status=500)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Connection", "close")
            self.end_headers()
            return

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
            self.send_header("Connection", "close")
            self.end_headers()
            self._safe_write(data)
            return

        if parsed.path == "/api/health":
            with CACHE_LOCK:
                cached_count = len(STREAM_CACHE)
            self.send_json({
                "ok": True,
                "service": "hl2_sc_studio",
                "version": VERSION,
                "yt_dlp": yt_dlp is not None,
                "cached": cached_count,
            })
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
            except ValueError as ve:
                self.send_json({"error": str(ve), "results": []}, status=400)
            except Exception as e:
                print(f"[search] ERROR: {e}", flush=True)
                self.send_json({"error": str(e), "results": []}, status=500)
            return

        if parsed.path == "/api/resolve":
            track_url = (qs.get("url", [""])[0] or "").strip()
            if not track_url:
                self.send_json({"ok": False, "error": "Missing url"}, status=400)
                return
            try:
                stream_url, ctype, is_hls = resolve_audio_stream(track_url)
                self.send_json({"ok": True, "stream_url": stream_url, "content_type": ctype, "is_hls": is_hls})
            except ValueError as ve:
                self.send_json({"ok": False, "error": str(ve)}, status=400)
            except Exception as e:
                print(f"[resolve] ERROR for {track_url}: {e}", flush=True)
                self.send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path == "/api/stream":
            self._handle_stream(parsed, head_only=False)
            return

        self.send_error(404, "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/library":
            self.send_error(404, "Not Found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > MAX_LIBRARY_BYTES:
                self.send_json({"error": "Payload too large"}, status=413)
                return
            body = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
            payload = json.loads(body)
        except Exception:
            self.send_json({"error": "Invalid JSON"}, status=400)
            return

        if isinstance(payload, dict) and "favorites" in payload and "playlists" in payload:
            try:
                save_library(payload)
                self.send_json({"ok": True})
            except Exception as e:
                self.send_json({"error": str(e)}, status=500)
            return

        self.send_json({"error": "Expected {favorites, playlists}"}, status=400)


def main():
    print("==============================================")
    print(f"  HL2 SoundCloud Studio Server (v{VERSION})")
    print(f"  Listening on http://{HOST}:{PORT}")
    print("  Endpoints: /api/search, /api/resolve, /api/stream, /api/library")
    print("==============================================", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
