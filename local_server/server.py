#!/usr/bin/env python3
"""
HL2 SoundCloud Studio Server (v7.2)
- Direct SoundCloud api-v2 search & resolve with automatic client_id extraction + caching
- HTML hydration & yt-dlp fallbacks
- Plays BOTH progressive MP3 AND HLS-only tracks in GMod BASS & browsers:
  * Progressive MP3/HTTP audio -> direct Range-capable proxy
  * HLS-MP3 playlists -> seamless pure-Python MP3 segment stitching (no ffmpeg needed!)
  * HLS-AAC/Opus playlists -> ffmpeg transcode to MP3 when ffmpeg is available, or hls_url for hls.js
- Thread-safe atomic library.json persistence + SSRF host allowlist
"""

import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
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

VERSION = "8.2"
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8787"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_HTML = os.path.join(BASE_DIR, "static", "index.html")
LIBRARY_FILE = os.path.join(BASE_DIR, "library.json")
LAST_FFMPEG_ERROR = ""

FX_FILTERS = {
    "water": "lowpass=f=380:poles=2,volume=0.88",
    "room": "aecho=0.8:0.86:55|115:0.32|0.18",
    "water_room": "aecho=0.8:0.86:55|115:0.30|0.16,lowpass=f=380:poles=2,volume=0.88",
    "muffled": "lowpass=f=900:poles=2",
}

# --- Release / Free-tier scaling & protection (override via env vars on paid plans) ---
MAX_FFMPEG_CONCURRENT = max(1, int(os.environ.get("MAX_FFMPEG_CONCURRENT", "6")))
SEARCH_CACHE_TTL      = max(30, int(os.environ.get("SEARCH_CACHE_TTL", "300")))
SEARCH_CACHE_MAX      = max(50, int(os.environ.get("SEARCH_CACHE_MAX", "250")))
RL_MAX_PER_MIN        = max(10, int(os.environ.get("RL_MAX_PER_MIN", "45")))

FFMPEG_SEM = threading.BoundedSemaphore(MAX_FFMPEG_CONCURRENT)
FFMPEG_ACTIVE_LOCK = threading.Lock()
FFMPEG_ACTIVE = 0

SEARCH_CACHE_LOCK = threading.Lock()
SEARCH_CACHE = {}  # (query_lower, limit) -> (results, ts)

STATIC_CACHE_LOCK = threading.Lock()
STATIC_CACHE = {"mtime": 0.0, "raw": b"", "gz": b"", "etag": ""}

RL_LOCK = threading.Lock()
RL_BUCKETS = {}  # ip -> [timestamps]

def _get_static_html():
    st = os.stat(STATIC_HTML)
    with STATIC_CACHE_LOCK:
        if STATIC_CACHE["raw"] and STATIC_CACHE["mtime"] == st.st_mtime:
            return STATIC_CACHE["raw"], STATIC_CACHE["gz"], STATIC_CACHE["etag"]
        with open(STATIC_HTML, "rb") as f:
            raw = f.read()
        gz = gzip.compress(raw, compresslevel=6)
        etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
        STATIC_CACHE["mtime"] = st.st_mtime
        STATIC_CACHE["raw"] = raw
        STATIC_CACHE["gz"] = gz
        STATIC_CACHE["etag"] = etag
        return raw, gz, etag

def _search_cache_get(key):
    now = time.time()
    with SEARCH_CACHE_LOCK:
        entry = SEARCH_CACHE.get(key)
        if not entry:
            return None
        results, ts = entry
        if (now - ts) > SEARCH_CACHE_TTL:
            SEARCH_CACHE.pop(key, None)
            return None
        return results

def _search_cache_set(key, results):
    now = time.time()
    with SEARCH_CACHE_LOCK:
        if len(SEARCH_CACHE) >= SEARCH_CACHE_MAX:
            expired = [k for k, (_, ts) in SEARCH_CACHE.items() if (now - ts) > SEARCH_CACHE_TTL]
            for k in expired:
                SEARCH_CACHE.pop(k, None)
            if len(SEARCH_CACHE) >= SEARCH_CACHE_MAX:
                oldest = sorted(SEARCH_CACHE.items(), key=lambda kv: kv[1][1])
                for k, _ in oldest[: max(1, len(SEARCH_CACHE) - SEARCH_CACHE_MAX + 1)]:
                    SEARCH_CACHE.pop(k, None)
        SEARCH_CACHE[key] = (results, now)

def _check_rate_limit(ip):
    now = time.time()
    cutoff = now - 60.0
    with RL_LOCK:
        if len(RL_BUCKETS) > 1000:
            stale = [k for k, v in RL_BUCKETS.items() if not v or v[-1] < cutoff]
            for k in stale:
                RL_BUCKETS.pop(k, None)
        bucket = [t for t in RL_BUCKETS.get(ip, []) if t >= cutoff]
        if len(bucket) >= RL_MAX_PER_MIN:
            RL_BUCKETS[ip] = bucket
            return False
        bucket.append(now)
        RL_BUCKETS[ip] = bucket
        return True


def _ffmpeg_has_mp3(exe_path):
    if not exe_path:
        return False
    try:
        r = subprocess.run([exe_path, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=6)
        return "libmp3lame" in (r.stdout or "")
    except Exception:
        return False


def find_ffmpeg():
    candidates = []
    sys_ff = shutil.which("ffmpeg")
    if sys_ff:
        candidates.append(sys_ff)
    try:
        import imageio_ffmpeg
        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    for c in candidates:
        if _ffmpeg_has_mp3(c):
            return c
    return candidates[0] if candidates else None


FFMPEG_BIN = find_ffmpeg()

CACHE_TTL = 25 * 60
CACHE_MAX_ITEMS = 400
CLIENT_ID_TTL = 6 * 60 * 60
MAX_LIBRARY_BYTES = 2 * 1024 * 1024
MAX_AUDIO_STREAM_BYTES = 100 * 1024 * 1024
MAX_HLS_SEGMENTS = 600

STREAM_CACHE = {}
CACHE_LOCK = threading.Lock()
LIBRARY_LOCK = threading.Lock()

CLIENT_ID_STATE = {
    "value": os.environ.get("SOUNDCLOUD_CLIENT_ID", "").strip() or None,
    "ts": time.time() if os.environ.get("SOUNDCLOUD_CLIENT_ID", "").strip() else 0.0,
    "env_override": bool(os.environ.get("SOUNDCLOUD_CLIENT_ID", "").strip()),
}
CLIENT_ID_LOCK = threading.Lock()

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_PROXY_SUFFIXES = (
    "soundcloud.com",
    "sndcdn.com",
    "soundcloud.cloud",
)

SC_ASSET_RE = re.compile(r'https://a-v2\.sndcdn\.com/assets/[a-zA-Z0-9\-_./]+\.js')
SC_CID_PATTERNS = (
    re.compile(r'client_id\s*[:=]\s*["\']([a-zA-Z0-9]{20,40})["\']'),
    re.compile(r'client_id=([a-zA-Z0-9]{20,40})'),
)
SC_HYDRATION_RE = re.compile(r'window\.__sc_hydration\s*=\s*(\[.*?\]);\s*</script>', re.DOTALL)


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
        if host in ("soundcloud.com", "www.soundcloud.com", "m.soundcloud.com"):
            return urllib.parse.urlunparse((parsed.scheme, "soundcloud.com", path, "", "", ""))
        return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))
    except Exception:
        return raw_url


def http_get_text(url, timeout=15, headers=None):
    hdrs = {
        "User-Agent": BROWSER_UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def http_get_json(url, timeout=15, headers=None):
    text = http_get_text(url, timeout=timeout, headers=headers)
    return json.loads(text)


def _prune_cache_locked(now):
    expired = [k for k, (_, _, _, ts) in STREAM_CACHE.items() if (now - ts) > CACHE_TTL]
    for k in expired:
        STREAM_CACHE.pop(k, None)
    if len(STREAM_CACHE) > CACHE_MAX_ITEMS:
        oldest = sorted(STREAM_CACHE.items(), key=lambda kv: kv[1][3])
        for k, _ in oldest[: len(STREAM_CACHE) - CACHE_MAX_ITEMS]:
            STREAM_CACHE.pop(k, None)


def _cache_key(track_url, prefer_mp3=False):
    base = normalize_track_url(track_url)
    return f"{base}#mp3" if (base and prefer_mp3) else base


def cache_get(track_url, prefer_mp3=False):
    key = _cache_key(track_url, prefer_mp3)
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


def cache_set(track_url, stream_url, ctype, is_hls=False, prefer_mp3=False):
    key = _cache_key(track_url, prefer_mp3)
    if not key or not stream_url:
        return
    now = time.time()
    with CACHE_LOCK:
        _prune_cache_locked(now)
        STREAM_CACHE[key] = (stream_url, ctype, is_hls, now)


def cache_delete(track_url):
    base = normalize_track_url(track_url)
    with CACHE_LOCK:
        STREAM_CACHE.pop(base, None)
        STREAM_CACHE.pop(f"{base}#mp3", None)
    return

def _unused_del(track_url):
    key = normalize_track_url(track_url)
    if not key:
        return
    with CACHE_LOCK:
        STREAM_CACHE.pop(key, None)


# --- Dynamic SoundCloud client_id extraction ---

def invalidate_client_id(bad_cid=None):
    with CLIENT_ID_LOCK:
        if CLIENT_ID_STATE["env_override"]:
            return
        if bad_cid is None or CLIENT_ID_STATE["value"] == bad_cid:
            CLIENT_ID_STATE["value"] = None
            CLIENT_ID_STATE["ts"] = 0.0


def _test_client_id(cid):
    if not cid or len(cid) < 20:
        return False
    test_url = (
        "https://api-v2.soundcloud.com/search/tracks"
        f"?q=test&limit=1&client_id={urllib.parse.quote(cid)}"
    )
    try:
        data = http_get_json(test_url, timeout=8, headers={"Origin": "https://soundcloud.com", "Referer": "https://soundcloud.com/"})
        return isinstance(data, dict) and "collection" in data
    except Exception:
        return False


def get_soundcloud_client_id(force_refresh=False):
    now = time.time()
    with CLIENT_ID_LOCK:
        if CLIENT_ID_STATE["env_override"] and CLIENT_ID_STATE["value"]:
            return CLIENT_ID_STATE["value"]
        if (
            not force_refresh
            and CLIENT_ID_STATE["value"]
            and (now - CLIENT_ID_STATE["ts"]) < CLIENT_ID_TTL
        ):
            return CLIENT_ID_STATE["value"]

    pages = (
        "https://soundcloud.com/discover",
        "https://soundcloud.com/",
        "https://soundcloud.com/search?q=music",
    )
    seen_scripts = set()
    script_urls = []

    for page in pages:
        try:
            html = http_get_text(page, timeout=12, headers={"Accept": "text/html,application/xhtml+xml"})
        except Exception as e:
            print(f"[client_id] fetch {page} failed: {e}", flush=True)
            continue

        for pat in SC_CID_PATTERNS:
            for cid in pat.findall(html):
                if _test_client_id(cid):
                    with CLIENT_ID_LOCK:
                        CLIENT_ID_STATE["value"] = cid
                        CLIENT_ID_STATE["ts"] = time.time()
                    print(f"[client_id] extracted from HTML ({page})", flush=True)
                    return cid

        for su in SC_ASSET_RE.findall(html):
            if su not in seen_scripts:
                seen_scripts.add(su)
                script_urls.append(su)
        if script_urls:
            break

    candidates = []
    for su in list(reversed(script_urls))[:12]:
        try:
            js = http_get_text(su, timeout=12)
        except Exception:
            continue
        for pat in SC_CID_PATTERNS:
            for cid in pat.findall(js):
                if cid not in candidates:
                    candidates.append(cid)
        for cid in list(candidates):
            if _test_client_id(cid):
                with CLIENT_ID_LOCK:
                    CLIENT_ID_STATE["value"] = cid
                    CLIENT_ID_STATE["ts"] = time.time()
                print(f"[client_id] extracted from JS bundle {os.path.basename(su)}", flush=True)
                return cid

    print("[client_id] WARNING: could not extract valid SoundCloud client_id", flush=True)
    return None


def _sc_api_v2_get(path, params=None, retry_cid=True):
    cid = get_soundcloud_client_id(force_refresh=False)
    if not cid:
        raise RuntimeError("Не удалось получить client_id от SoundCloud")

    q = dict(params or {})
    q["client_id"] = cid
    url = f"https://api-v2.soundcloud.com{path}?{urllib.parse.urlencode(q)}"
    headers = {
        "Origin": "https://soundcloud.com",
        "Referer": "https://soundcloud.com/",
        "Accept": "application/json, text/javascript, */*; q=0.01",
    }
    try:
        return http_get_json(url, timeout=15, headers=headers), cid
    except urllib.error.HTTPError as he:
        if he.code in (401, 403) and retry_cid:
            invalidate_client_id(cid)
            new_cid = get_soundcloud_client_id(force_refresh=True)
            if not new_cid or new_cid == cid:
                raise
            q["client_id"] = new_cid
            url = f"https://api-v2.soundcloud.com{path}?{urllib.parse.urlencode(q)}"
            return http_get_json(url, timeout=15, headers=headers), new_cid
        raise


def _pick_thumbnail_from_sc(obj):
    art = obj.get("artwork_url") or ""
    if not art and isinstance(obj.get("user"), dict):
        art = obj["user"].get("avatar_url") or ""
    if art and "-large." in art:
        art = art.replace("-large.", "-t300x300.")
    if art and "-original." in art:
        art = art.replace("-original.", "-t300x300.")
    return art


def _sc_track_obj_to_track(obj):
    if not isinstance(obj, dict):
        return None
    permalink = obj.get("permalink_url") or ""
    url = normalize_track_url(permalink)
    if not url:
        return None
    user = obj.get("user") if isinstance(obj.get("user"), dict) else {}
    dur_ms = obj.get("duration") or obj.get("full_duration") or 0
    try:
        dur_sec = float(dur_ms) / 1000.0
    except Exception:
        dur_sec = 0.0
    return {
        "id": str(obj.get("id") or url),
        "title": obj.get("title") or "Unknown Track",
        "artist": user.get("username") or "SoundCloud",
        "duration": dur_sec,
        "thumbnail": _pick_thumbnail_from_sc(obj),
        "url": url,
        "direct_url": "",
    }


def _resolve_transcodings(track_obj, cid, prefer_mp3=False):
    media = track_obj.get("media") if isinstance(track_obj, dict) else None
    transcodings = (media or {}).get("transcodings") or []
    prog_candidates = []
    hls_candidates = []

    for tr in transcodings:
        if not isinstance(tr, dict):
            continue
        tr_url = tr.get("url") or ""
        if not tr_url:
            continue
        fmt = tr.get("format") or {}
        proto = (fmt.get("protocol") or "").lower()
        mime = (fmt.get("mime_type") or "").lower()
        is_snipped = bool(tr.get("snipped")) or ("/preview/" in tr_url)
        is_mp3 = ("mpeg" in mime) or ("mp3" in tr_url.lower())
        is_aac = ("mp4" in mime) or ("aac" in mime)
        is_opus = ("ogg" in mime) or ("opus" in mime)

        # Prefer full track > preview, and MP3 > AAC > Opus for max BASS/browser compatibility
        codec_score = 3 if is_mp3 else (2 if is_aac else (1 if is_opus else 0))
        score = (0 if is_snipped else 1, codec_score)

        if proto == "progressive":
            ctype = "audio/mpeg" if is_mp3 else ("audio/ogg" if is_opus else "audio/mp4")
            prog_candidates.append((score, tr_url, ctype, False))
        elif "hls" in proto:
            ctype = "audio/mpeg" if is_mp3 else ("audio/mp4" if is_aac else "audio/ogg")
            hls_candidates.append((score, tr_url, ctype, True))

    headers = {"Origin": "https://soundcloud.com", "Referer": "https://soundcloud.com/"}
    if prefer_mp3:
        # For GMod BASS: progressive MP3 -> HLS MP3 -> progressive other -> HLS other (for ffmpeg)
        prog_mp3 = [c for c in prog_candidates if c[2] == "audio/mpeg"]
        hls_mp3 = [c for c in hls_candidates if c[2] == "audio/mpeg"]
        prog_other = [c for c in prog_candidates if c[2] != "audio/mpeg"]
        hls_other = [c for c in hls_candidates if c[2] != "audio/mpeg"]
        pools = (prog_mp3, hls_mp3, prog_other, hls_other)
    else:
        pools = (prog_candidates, hls_candidates)

    for pool in pools:
        if not pool:
            continue
        pool.sort(key=lambda x: x[0], reverse=True)
        for _, tr_url, ctype, is_hls in pool:
            sep = "&" if "?" in tr_url else "?"
            full_tr = f"{tr_url}{sep}client_id={urllib.parse.quote(cid)}"
            if track_obj.get("track_authorization"):
                full_tr += f"&track_authorization={urllib.parse.quote(str(track_obj['track_authorization']))}"
            try:
                data = http_get_json(full_tr, timeout=12, headers=headers)
                stream_url = (data or {}).get("url") or ""
                if stream_url:
                    return (stream_url, ctype, is_hls)
            except urllib.error.HTTPError as he:
                if he.code in (401, 403):
                    invalidate_client_id(cid)
                continue
            except Exception:
                continue
    return (None, None, False)


def parse_m3u8_segments(playlist_text, base_url, start_sec=0.0):
    """Returns (init_url, [segment_urls], is_encrypted, is_mp3_like, total_dur)."""
    init_url = None
    raw_segments = []
    is_encrypted = False
    pending_dur = 0.0
    total_dur = 0.0

    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY"):
            if "METHOD=NONE" not in line.upper():
                is_encrypted = True
            continue
        if line.startswith("#EXT-X-MAP:"):
            m = re.search(r'URI="([^"]+)"', line)
            if m:
                init_url = urllib.parse.urljoin(base_url, m.group(1))
            continue
        if line.startswith("#EXTINF:"):
            try:
                dur_part = line.split(":", 1)[1].split(",", 1)[0].strip()
                pending_dur = max(0.0, float(dur_part))
            except Exception:
                pending_dur = 0.0
            continue
        if line.startswith("#"):
            continue
        seg_url = urllib.parse.urljoin(base_url, line)
        raw_segments.append((seg_url, pending_dur))
        total_dur += pending_dur
        pending_dur = 0.0
        if len(raw_segments) >= MAX_HLS_SEGMENTS:
            break

    if start_sec > 0.5 and raw_segments:
        elapsed = 0.0
        kept = []
        for seg_url, seg_dur in raw_segments:
            if elapsed + seg_dur > start_sec or seg_dur <= 0:
                kept.append(seg_url)
            elapsed += seg_dur
        segments = kept if kept else [raw_segments[-1][0]]
    else:
        segments = [u for u, _ in raw_segments]

    is_mp3_like = bool(segments) and all(
        (".mp3" in u.lower().split("?", 1)[0]) or (".mpeg" in u.lower().split("?", 1)[0])
        for u in segments[:5]
    )
    return init_url, segments, is_encrypted, is_mp3_like, total_dur


def search_via_api_v2(query, limit=25):
    safe_limit = max(5, min(int(limit), 40))
    is_url = query.startswith("http://") or query.startswith("https://")

    if is_url:
        data, _ = _sc_api_v2_get("/resolve", {"url": query})
        if not isinstance(data, dict):
            return []
        kind = data.get("kind")
        if kind == "playlist" and isinstance(data.get("tracks"), list):
            raw_tracks = data["tracks"][:safe_limit]
        elif kind == "track":
            raw_tracks = [data]
        else:
            raw_tracks = []
        results, seen = [], set()
        for item in raw_tracks:
            tr = _sc_track_obj_to_track(item)
            if not tr or tr["url"] in seen:
                continue
            seen.add(tr["url"])
            results.append(tr)
        return results

    data, _ = _sc_api_v2_get("/search/tracks", {"q": query, "limit": safe_limit, "offset": 0})
    collection = (data or {}).get("collection") or []
    results, seen = [], set()
    for item in collection:
        if item.get("kind") and item.get("kind") != "track":
            continue
        tr = _sc_track_obj_to_track(item)
        if not tr or tr["url"] in seen:
            continue
        seen.add(tr["url"])
        results.append(tr)
    return results


def search_via_hydration(query, limit=25):
    safe_limit = max(5, min(int(limit), 40))
    url = f"https://soundcloud.com/search/sounds?q={urllib.parse.quote(query)}"
    html = http_get_text(url, timeout=15, headers={"Accept": "text/html,application/xhtml+xml"})
    m = SC_HYDRATION_RE.search(html)
    if not m:
        return []
    blocks = json.loads(m.group(1))
    results, seen = [], set()
    for block in blocks:
        if not isinstance(block, dict):
            continue
        data = block.get("data")
        items = []
        if block.get("hydratable") == "sound" and isinstance(data, dict):
            items = [data]
        elif isinstance(data, dict) and isinstance(data.get("collection"), list):
            items = data["collection"]
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("kind") and item.get("kind") != "track":
                continue
            tr = _sc_track_obj_to_track(item)
            if not tr or tr["url"] in seen:
                continue
            seen.add(tr["url"])
            results.append(tr)
            if len(results) >= safe_limit:
                return results
    return results


# --- Library persistence ---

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
        "direct_url": "",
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


# --- yt-dlp helpers (fallback) ---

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
        is_mp3 = (ext == "mp3") or ("mp3" in fid)
        score = (0 if is_preview else 1, 1 if is_mp3 else 0, bitrate)

        if not is_hls and proto in ("http", "https"):
            if is_mp3:
                mp3_candidates.append((score, url, "audio/mpeg", False))
            elif f.get("acodec") not in (None, "none"):
                ctype = "audio/ogg" if ext in ("ogg", "opus") else ("audio/mp4" if ext in ("m4a", "mp4") else "audio/mpeg")
                prog_candidates.append((score, url, ctype, False))
        elif is_hls and f.get("acodec") not in (None, "none"):
            ctype = "audio/mpeg" if is_mp3 else ("audio/mp4" if ext in ("m4a", "mp4") else "audio/ogg")
            hls_candidates.append((score, url, ctype, True))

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


def search_via_ytdlp(query, limit=25):
    if yt_dlp is None:
        raise RuntimeError("yt_dlp is not installed on server")
    is_url = query.startswith("http://") or query.startswith("https://")
    safe_limit = max(5, min(int(limit), 40))
    target = query if is_url else f"scsearch{safe_limit}:{query}"

    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignoreerrors": False,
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


def search_soundcloud(query, limit=25):
    query = query.strip()
    is_url = query.startswith("http://") or query.startswith("https://")
    if is_url and not is_allowed_host(query):
        raise ValueError("Разрешены только ссылки SoundCloud")

    errors = []

    try:
        results = search_via_api_v2(query, limit=limit)
        if results:
            return results
    except Exception as e:
        errors.append(f"api-v2: {e}")
        print(f"[search] api-v2 failed: {e}", flush=True)

    if not is_url:
        try:
            results = search_via_hydration(query, limit=limit)
            if results:
                return results
        except Exception as e:
            errors.append(f"hydration: {e}")
            print(f"[search] hydration failed: {e}", flush=True)

    try:
        results = search_via_ytdlp(query, limit=limit)
        if results:
            return results
    except Exception as e:
        errors.append(f"yt-dlp: {e}")
        print(f"[search] yt-dlp failed: {e}", flush=True)

    if errors:
        raise RuntimeError("Не удалось выполнить поиск (" + "; ".join(errors[:2]) + ")")
    return []


def resolve_audio_stream(track_url, force_refresh=False, prefer_mp3=False):
    norm_url = normalize_track_url(track_url)
    if not norm_url or not is_allowed_host(norm_url):
        raise ValueError("Недопустимый URL (разрешены только SoundCloud)")

    if not force_refresh:
        cached = cache_get(norm_url, prefer_mp3=prefer_mp3)
        if cached:
            return cached

    errors = []

    try:
        track_obj, cid = _sc_api_v2_get("/resolve", {"url": norm_url})
        if isinstance(track_obj, dict):
            stream_url, ctype, is_hls = _resolve_transcodings(track_obj, cid, prefer_mp3=prefer_mp3)
            if stream_url:
                cache_set(norm_url, stream_url, ctype, is_hls, prefer_mp3=prefer_mp3)
                return (stream_url, ctype, is_hls)
    except Exception as e:
        errors.append(f"api-v2: {e}")
        print(f"[resolve] api-v2 failed for {norm_url}: {e}", flush=True)

    if yt_dlp is not None:
        try:
            opts = {
                "quiet": True,
                "no_warnings": True,
                "skip_download": True,
                "noplaylist": True,
                "socket_timeout": 15,
            }
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(norm_url, download=False)
            if info:
                stream_url, ctype, is_hls = pick_best_audio(info)
                if stream_url:
                    cache_set(norm_url, stream_url, ctype, is_hls)
                    return (stream_url, ctype, is_hls)
        except Exception as e:
            errors.append(f"yt-dlp: {e}")
            print(f"[resolve] yt-dlp failed for {norm_url}: {e}", flush=True)

    raise RuntimeError("No audio stream found" + (f" ({'; '.join(errors[:2])})" if errors else ""))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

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
        if parsed.path in ("/ping", "/healthz", "/api/health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            return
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
            "User-Agent": BROWSER_UA,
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

    def _stream_hls_via_ffmpeg(self, hls_url, head_only=False, start_sec=0.0, fx=""):
        if head_only:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Accept-Ranges", "none")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            return True

        global LAST_FFMPEG_ERROR, FFMPEG_ACTIVE
        acquired = FFMPEG_SEM.acquire(timeout=4.0)
        if not acquired:
            LAST_FFMPEG_ERROR = "SERVER_BUSY_MAX_FFMPEG"
            return False
        with FFMPEG_ACTIVE_LOCK:
            FFMPEG_ACTIVE += 1
        cmd = [
            FFMPEG_BIN,
            "-hide_banner",
            "-loglevel", "error",
            "-threads", "1",
            "-user_agent", BROWSER_UA,
            "-headers", "Origin: https://soundcloud.com\r\nReferer: https://soundcloud.com/\r\n",
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
            "-allowed_extensions", "ALL",
            "-i", hls_url,
        ]
        if start_sec and start_sec > 0.5:
            cmd += ["-ss", f"{float(start_sec):.2f}"]
        af_filter = FX_FILTERS.get((fx or "").strip().lower(), "")
        cmd += ["-vn"]
        if af_filter:
            cmd += ["-af", af_filter]
        cmd += [
            "-ar", "44100",
            "-ac", "2",
            "-c:a", "libmp3lame",
            "-b:a", "128k",
            "-write_xing", "0",
            "-f", "mp3",
            "pipe:1",
        ]
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            first = proc.stdout.read(4096)
            if not first:
                err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                LAST_FFMPEG_ERROR = err[:500]
                print(f"[hls-ffmpeg] failed: {err}", flush=True)
                return False
            LAST_FFMPEG_ERROR = ""

            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Accept-Ranges", "none")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()

            if not self._safe_write(first):
                return True

            bytes_sent = len(first)
            while True:
                chunk = proc.stdout.read(32768)
                if not chunk:
                    break
                bytes_sent += len(chunk)
                if bytes_sent > MAX_AUDIO_STREAM_BYTES:
                    break
                if not self._safe_write(chunk):
                    break
            return True
        finally:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
            with FFMPEG_ACTIVE_LOCK:
                FFMPEG_ACTIVE = max(0, FFMPEG_ACTIVE - 1)
            FFMPEG_SEM.release()

    def _stream_hls_mp3_segments(self, hls_url, fallback_ctype, head_only=False, start_sec=0.0, fx=""):
        """Pure-Python HLS segment stitcher with ?start=<sec> segment seeking."""
        playlist_text = http_get_text(hls_url, timeout=15)
        init_url, segments, is_encrypted, is_mp3_like, _ = parse_m3u8_segments(playlist_text, hls_url, start_sec=start_sec)

        if is_encrypted:
            return False, "HLS_ENCRYPTED"
        if not segments:
            return False, "HLS_EMPTY"

        # If fMP4 (init_url present) and not plain MP3 segments, only stitch if it's browser-playable MP4
        ctype = "audio/mpeg" if is_mp3_like else (fallback_ctype or "audio/mp4")
        if init_url and FFMPEG_BIN:
            # Prefer ffmpeg for fMP4 -> MP3 so GMod BASS plays it seamlessly
            if self._stream_hls_via_ffmpeg(hls_url, head_only=head_only, start_sec=start_sec, fx=fx):
                return True, ""

        if head_only:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "none")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()
            return True, ""

        urls_to_stream = ([init_url] if init_url else []) + segments
        first_seg_url = urls_to_stream[0]
        if not is_allowed_host(first_seg_url):
            return False, "DISALLOWED_SEG_HOST"

        try:
            first_resp = self._open_upstream(first_seg_url, range_header=None, head_only=False)
        except Exception as e:
            print(f"[hls-stitch] first segment error: {e}", flush=True)
            return False, f"SEG_ERR:{e}"

        with first_resp:
            first_chunk = first_resp.read(32768)
            if not first_chunk:
                return False, "EMPTY_SEG"

            is_real_mp3 = (
                first_chunk.startswith(b"ID3")
                or (len(first_chunk) >= 2 and first_chunk[0] == 0xFF and (first_chunk[1] & 0xE0) == 0xE0)
            )
            # If the playlist claims MP3 or we need MP3, but bytes are NOT MP3 (e.g. fMP4/AAC/TS), hand off to ffmpeg!
            if not is_real_mp3 and FFMPEG_BIN:
                if self._stream_hls_via_ffmpeg(hls_url, head_only=False, start_sec=start_sec, fx=fx):
                    return True, ""

            if is_real_mp3:
                ctype = "audio/mpeg"

            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "none")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Connection", "close")
            self.end_headers()

            if not self._safe_write(first_chunk):
                return True, ""
            bytes_sent = len(first_chunk)

            while True:
                chunk = first_resp.read(32768)
                if not chunk:
                    break
                bytes_sent += len(chunk)
                if bytes_sent > MAX_AUDIO_STREAM_BYTES:
                    return True, ""
                if not self._safe_write(chunk):
                    return True, ""

        for seg_url in urls_to_stream[1:]:
            if not is_allowed_host(seg_url):
                break
            try:
                with self._open_upstream(seg_url, range_header=None, head_only=False) as sresp:
                    while True:
                        chunk = sresp.read(32768)
                        if not chunk:
                            break
                        bytes_sent += len(chunk)
                        if bytes_sent > MAX_AUDIO_STREAM_BYTES:
                            return True, ""
                        if not self._safe_write(chunk):
                            return True, ""
            except Exception as e:
                print(f"[hls-stitch] segment error: {e}", flush=True)
                break
        return True, ""

    def _handle_stream(self, parsed, head_only=False):
        qs = urllib.parse.parse_qs(parsed.query)
        track_url = (qs.get("url", [""])[0] or "").strip()
        try:
            start_sec = max(0.0, min(float(qs.get("start", ["0"])[0] or 0), 36000.0))
        except Exception:
            start_sec = 0.0
        prefer_mp3 = (qs.get("format", [""])[0] or "").strip().lower() == "mp3"
        fx = (qs.get("fx", [""])[0] or "").strip().lower()
        if fx not in FX_FILTERS:
            fx = ""
        if not track_url or not is_allowed_host(track_url):
            self.send_json({"error": "Invalid or disallowed URL"}, status=400)
            return

        range_header = self.headers.get("Range")
        headers_sent = False
        try:
            direct_url, fallback_ctype, is_hls = resolve_audio_stream(track_url, force_refresh=False, prefer_mp3=prefer_mp3)

            if is_hls:
                # For GMod BASS (?format=mp3), non-MP3 HLS (fMP4/AAC/Opus) MUST be transcoded via ffmpeg
                is_non_mp3_hls = ("mp4" in (fallback_ctype or "")) or ("ogg" in (fallback_ctype or ""))
                if is_non_mp3_hls or fx:
                    if FFMPEG_BIN and self._stream_hls_via_ffmpeg(direct_url, head_only=head_only, start_sec=start_sec, fx=fx):
                        return
                    if prefer_mp3:
                        self.send_json({"error": "MP3_REQUIRED_NO_FFMPEG", "hls_url": direct_url}, status=422)
                        return
                try:
                    ok, reason = self._stream_hls_mp3_segments(direct_url, fallback_ctype, head_only=head_only, start_sec=start_sec, fx=fx)
                    if ok:
                        return
                except urllib.error.HTTPError as he:
                    if he.code in (401, 403, 404, 410):
                        cache_delete(track_url)
                        direct_url, fallback_ctype, is_hls = resolve_audio_stream(track_url, force_refresh=True, prefer_mp3=prefer_mp3)
                        ok, reason = self._stream_hls_mp3_segments(direct_url, fallback_ctype, head_only=head_only, start_sec=start_sec, fx=fx)
                        if ok:
                            return
                    else:
                        reason = f"HTTP_{he.code}"

                if FFMPEG_BIN and self._stream_hls_via_ffmpeg(direct_url, head_only=head_only, start_sec=start_sec, fx=fx):
                    return
                self.send_json({"error": reason or "HLS_ONLY", "hls_url": direct_url}, status=422)
                return

            if fx and FFMPEG_BIN:
                if self._stream_hls_via_ffmpeg(direct_url, head_only=head_only, start_sec=start_sec, fx=fx):
                    return

            try:
                resp = self._open_upstream(direct_url, range_header=range_header, head_only=head_only)
            except urllib.error.HTTPError as http_err:
                if http_err.code in (401, 403, 404, 410):
                    cache_delete(track_url)
                    direct_url, fallback_ctype, is_hls = resolve_audio_stream(track_url, force_refresh=True, prefer_mp3=prefer_mp3)
                    if is_hls:
                        ok, reason = self._stream_hls_mp3_segments(direct_url, fallback_ctype, head_only=head_only, start_sec=start_sec, fx=fx)
                        if ok:
                            return
                        self.send_json({"error": reason or "HLS_ONLY", "hls_url": direct_url}, status=422)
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

        if parsed.path in ("/ping", "/healthz"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self._safe_write(b"ok")
            return

        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Connection", "close")
            self.end_headers()
            return

        if parsed.path in ("/", "/index.html"):
            if not os.path.exists(STATIC_HTML):
                self.send_error(404, "index.html not found")
                return
            raw, gz, etag = _get_static_html()
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "public, max-age=300")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            use_gz = "gzip" in accept_enc
            data = gz if use_gz else raw
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("ETag", etag)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=300")
            self.send_header("Connection", "close")
            self.end_headers()
            self._safe_write(data)
            return

        if parsed.path == "/api/health":
            with CACHE_LOCK:
                cached_count = len(STREAM_CACHE)
            with CLIENT_ID_LOCK:
                cid_cached = bool(CLIENT_ID_STATE["value"])
            self.send_json({
                "ok": True,
                "service": "hl2_sc_studio",
                "version": VERSION,
                "yt_dlp": yt_dlp is not None,
                "ffmpeg": bool(FFMPEG_BIN),
                "client_id_cached": cid_cached,
                "cached": cached_count,
                "search_cached": len(SEARCH_CACHE),
                "active_ffmpeg": FFMPEG_ACTIVE,
                "max_ffmpeg": MAX_FFMPEG_CONCURRENT,
            })
            return

        if parsed.path == "/api/diag":
            track_url = (qs.get("url", [""])[0] or "").strip()
            info = {
                "version": VERSION,
                "ffmpeg": bool(FFMPEG_BIN),
                "ffmpeg_path": FFMPEG_BIN or "",
                "has_libmp3lame": _ffmpeg_has_mp3(FFMPEG_BIN),
                "last_ffmpeg_error": LAST_FFMPEG_ERROR,
                "yt_dlp": yt_dlp is not None,
                "client_id_cached": bool(CLIENT_ID_STATE["value"]),
            }
            if track_url and is_allowed_host(track_url):
                try:
                    su, ct, ih = resolve_audio_stream(track_url, force_refresh=False, prefer_mp3=True)
                    info["picked"] = {"content_type": ct, "is_hls": ih, "host": urllib.parse.urlparse(su).hostname}
                    if not ih:
                        with self._open_upstream(su, range_header="bytes=0-15") as r:
                            head_bytes = r.read(16)
                        info["first_bytes_hex"] = head_bytes.hex()
                        info["is_mp3_magic"] = head_bytes.startswith(b"ID3") or (len(head_bytes) >= 2 and head_bytes[0] == 0xFF and (head_bytes[1] & 0xE0) == 0xE0)
                    elif FFMPEG_BIN:
                        p = subprocess.run([
                            FFMPEG_BIN, "-hide_banner", "-loglevel", "error",
                            "-user_agent", BROWSER_UA,
                            "-headers", "Origin: https://soundcloud.com\r\nReferer: https://soundcloud.com/\r\n",
                            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                            "-allowed_extensions", "ALL",
                            "-i", su, "-t", "1", "-vn", "-ar", "44100", "-ac", "2",
                            "-c:a", "libmp3lame", "-b:a", "128k", "-write_xing", "0", "-f", "mp3", "pipe:1"
                        ], capture_output=True, timeout=12)
                        info["ffmpeg_probe_ok"] = (p.returncode == 0 and len(p.stdout) > 100)
                        info["ffmpeg_probe_bytes"] = len(p.stdout)
                        info["ffmpeg_probe_first_hex"] = p.stdout[:8].hex()
                        if p.stderr:
                            info["ffmpeg_probe_stderr"] = p.stderr.decode("utf-8", errors="ignore")[:400]
                except Exception as e:
                    info["error"] = str(e)
            self.send_json(info)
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
            client_ip = (self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0])
            if not _check_rate_limit(client_ip):
                self.send_json({"error": "Too many requests, slow down a bit.", "results": []}, status=429)
                return
            cache_key = (q.lower(), max(1, min(limit, 50)))
            cached_res = _search_cache_get(cache_key)
            if cached_res is not None:
                self.send_json({"results": cached_res, "count": len(cached_res), "cached": True})
                return
            try:
                results = search_soundcloud(q, limit=limit)
                if results:
                    _search_cache_set(cache_key, results)
                self.send_json({"results": results, "count": len(results)})
            except ValueError as ve:
                self.send_json({"error": str(ve), "results": []}, status=400)
            except Exception as e:
                print(f"[search] ERROR: {e}", flush=True)
                self.send_json({"error": str(e), "results": []}, status=502)
            return

        if parsed.path == "/api/resolve":
            track_url = (qs.get("url", [""])[0] or "").strip()
            if not track_url:
                self.send_json({"ok": False, "error": "Missing url"}, status=400)
                return
            client_ip = (self.headers.get("X-Forwarded-For", "").split(",")[0].strip() or self.client_address[0])
            if not _check_rate_limit(client_ip):
                self.send_json({"ok": False, "error": "Too many requests"}, status=429)
                return
            try:
                stream_url, ctype, is_hls = resolve_audio_stream(track_url)
                self.send_json({
                    "ok": True,
                    "stream_url": stream_url,
                    "proxy_url": f"/api/stream?url={urllib.parse.quote(track_url, safe='')}",
                    "content_type": ctype,
                    "is_hls": is_hls,
                })
            except ValueError as ve:
                self.send_json({"ok": False, "error": str(ve)}, status=400)
            except Exception as e:
                print(f"[resolve] ERROR for {track_url}: {e}", flush=True)
                self.send_json({"ok": False, "error": str(e)}, status=502)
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
    print(f"  ffmpeg available: {bool(FFMPEG_BIN)}")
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
