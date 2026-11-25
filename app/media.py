"""Media under the bridge's own root, passed through from Cove.

The TV app sends its key only to URLs under the server address it was given, and builds scrub-thumbnail
URLs itself as <server>/scene/<name>. So nothing here redirects: the bytes are streamed through, with the
Range header handed to Cove so seeking works.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from .cove import Cove

log = logging.getLogger("bridge.media")

_REQUEST_HEADERS = ("range", "if-range", "if-none-match", "if-modified-since")
_RESPONSE_HEADERS = {
    "content-type", "content-length", "content-range", "accept-ranges", "etag", "last-modified", "cache-control",
}  # fmt: skip
IMAGE_CACHE = "private, max-age=86400"
CHUNK = 256 * 1024


async def proxy(request: Request, path: str, params: dict | None = None, cache: str | None = None) -> Response:
    cove: Cove = request.app.state.cove
    headers = {h: request.headers[h] for h in _REQUEST_HEADERS if h in request.headers}
    headers["accept-encoding"] = "identity"  # bytes go through untouched, so lengths and ranges stay true
    method = "HEAD" if request.method == "HEAD" else "GET"
    upstream = await cove.client.send(
        cove.client.build_request(method, path, params=params, headers=headers), stream=True
    )
    out = {k: v for k, v in upstream.headers.items() if k.lower() in _RESPONSE_HEADERS}
    if cache and upstream.status_code < 300 and "cache-control" not in upstream.headers:
        out["cache-control"] = cache
    if method == "HEAD" or upstream.status_code in (204, 304):
        await upstream.aclose()
        return Response(status_code=upstream.status_code, headers=out)

    async def body():
        try:
            async for chunk in upstream.aiter_raw(CHUNK):
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(body(), status_code=upstream.status_code, headers=out)


# ---- picture cache ---------------------------------------------------------------------------------
# Cove checks its API token with bcrypt on every request (about 250 ms of CPU each, measured on Cove 1.8.0).
# A grid of 50 cards would cost Cove 12 CPU-seconds per page, so small media is kept on local disk and
# Cove is asked once per picture version. Rebuildable: delete the folder at any time.

CACHE_DIR = os.environ.get("BRIDGE_CACHE", "/cache")
CACHE_MAX_BYTES = int(os.environ.get("BRIDGE_CACHE_MAX_MB", "4096")) * 1024 * 1024
CACHE_ITEM_MAX = 32 * 1024 * 1024
STAMPED_TTL = 30 * 86400   # the URL carries a version stamp (?t=...): a new version is a new entry
UNSTAMPED_TTL = 86400
_writes = 0


_DIGEST = re.compile(r"[0-9a-f]{40}")


def _cache_file(key: str) -> str:
    digest = hashlib.sha1(key.encode()).hexdigest()
    return os.path.join(CACHE_DIR, digest[:2], digest)


def _prune() -> None:
    """Drop the least recently used entries once the folder is over its size limit."""
    entries = []
    for root, _, files in os.walk(CACHE_DIR):
        for name in files:
            if _DIGEST.fullmatch(name):  # pictures only: the marker index lives in the same folder
                full = os.path.join(root, name)
                try:
                    st = os.stat(full)
                    entries.append((st.st_atime, st.st_size, full))
                except OSError:
                    pass
    total = sum(size for _, size, _ in entries)
    for _, size, full in sorted(entries):
        if total <= CACHE_MAX_BYTES * 0.9:
            break
        for victim in (full, full + ".json"):
            try:
                os.remove(victim)
            except OSError:
                pass
        total -= size


def _cache_get(key: str, ttl: float) -> Response | None:
    data_file = _cache_file(key)
    try:
        if time.time() - os.stat(data_file + ".json").st_mtime < ttl:
            with open(data_file + ".json", encoding="utf-8") as fh:
                meta = json.load(fh)
            return FileResponse(data_file, media_type=meta["type"], headers={"cache-control": IMAGE_CACHE})
    except (OSError, ValueError, KeyError):
        pass
    return None


def _cache_put(key: str, media_type: str, body: bytes, source: str) -> None:
    global _writes
    if len(body) > CACHE_ITEM_MAX:
        return
    data_file = _cache_file(key)
    try:
        os.makedirs(os.path.dirname(data_file), exist_ok=True)
        tmp = f"{data_file}.{os.getpid()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(body)
        os.replace(tmp, data_file)
        with open(data_file + ".json", "w", encoding="utf-8") as fh:
            json.dump({"type": media_type, "path": source}, fh)
        _writes += 1
        if _writes % 200 == 1:
            threading.Thread(target=_prune, daemon=True).start()
    except OSError as e:  # a cache that cannot be written is only slower
        log.warning("picture cache not writable: %s", e)


async def cached(request: Request, path: str, params: dict | None = None) -> Response:
    """Like proxy(), for small whole files: answered from disk after the first request."""
    # The version stamp the bridge put on the URL. Anything else a client sends is not part of the key, and
    # "0" means "no version known" (short lifetime), not a version.
    stamp = request.query_params.get("t") or ""
    stamp = stamp if re.fullmatch(r"[1-9]\d{0,13}", stamp) else ""
    key = f"{path}?{sorted((params or {}).items())}#{stamp}"
    hit = _cache_get(key, STAMPED_TTL if stamp else UNSTAMPED_TTL)
    if hit is not None:
        return hit
    cove: Cove = request.app.state.cove
    upstream = await cove.client.send(
        cove.client.build_request("GET", path, params=params, headers={"accept-encoding": "identity"}), stream=True)
    try:
        media_type = upstream.headers.get("content-type", "application/octet-stream")
        if upstream.status_code != 200:
            return Response(status_code=upstream.status_code)
        if int(upstream.headers.get("content-length") or 0) > CACHE_ITEM_MAX:
            return Response(status_code=413)  # these routes are for pictures and short previews
        body = b""
        async for chunk in upstream.aiter_bytes(CHUNK):
            body += chunk
            if len(body) > CACHE_ITEM_MAX:
                return Response(status_code=413)
    finally:
        await upstream.aclose()
    _cache_put(key, media_type, body, path)
    # Same answer shape whether or not it was stored; Range is honoured by re-reading from disk next time.
    return Response(body, media_type=media_type, headers={"cache-control": IMAGE_CACHE})


TEXT_MAX = 4 * 1024 * 1024
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")  # one path piece: no "..", no "/", no "?"


async def _text(request: Request, path: str, params: dict | None = None) -> tuple[int, str]:
    """A small text answer from Cove (playlist, cue file, captions); anything larger is refused."""
    client = request.app.state.cove.client
    upstream = await client.send(client.build_request("GET", path, params=params), stream=True)
    try:
        body = b""
        async for chunk in upstream.aiter_bytes(CHUNK):
            body += chunk
            if len(body) > TEXT_MAX:
                return 502, ""
        return upstream.status_code, body.decode(upstream.encoding or "utf-8", errors="replace")
    finally:
        await upstream.aclose()


def _sid(request: Request) -> int:
    return request.path_params["sid"]


# ---- video ----------------------------------------------------------------------------------------


async def stream(request: Request) -> Response:
    return await proxy(request, f"/api/stream/video/{_sid(request)}")


async def stream_mp4(request: Request) -> Response:
    return await proxy(request, f"/api/stream/video/{_sid(request)}/transcode")


async def stream_unavailable(request: Request) -> Response:
    return JSONResponse({"error": "Cove has no DASH or WebM transcode. Use HLS."}, status_code=404)


def _rewrite_playlist(text: str, sid: int, prefix: str, key: str = "") -> str:
    """Point Cove's root-relative playlist entries at the bridge, as paths relative to the playlist.
    `key`: the bridge key, when the player sent it in the URL (it sends no headers, so children need it too)."""
    base = f"/api/stream/video/{sid}/hls/"

    def child(uri_and_query: str) -> str:
        uri, _, query_string = uri_and_query.partition("?")
        if base in uri:
            uri = prefix + uri.split(base, 1)[1]
        # Cove appends the caller's credentials to child URLs when it was called with a query token.
        kept = [p for p in query_string.split("&") if p and not re.match(r"(access_token|share_\w+|apikey)=", p)]
        if key:
            kept.append("apikey=" + quote(key, safe=""))
        return uri + ("?" + "&".join(kept) if kept else "")

    lines = []
    for line in text.splitlines():
        if line and not line.startswith("#"):
            line = child(line)
        elif 'URI="' in line:  # #EXT-X-MAP, #EXT-X-MEDIA, #EXT-X-KEY carry a child address too
            line = re.sub(r'URI="([^"]*)"', lambda m: f'URI="{child(m.group(1))}"', line)
        lines.append(line)
    return "\n".join(lines) + "\n"


def _url_key(request: Request) -> str:
    return request.query_params.get("apikey") or ""


async def hls_master(request: Request) -> Response:
    sid = _sid(request)
    status, text = await _text(request, f"/api/stream/video/{sid}/hls/master.m3u8")
    if status != 200:
        return PlainTextResponse(text, status_code=status)
    # served at /scene/{id}/stream.m3u8, so children are "hls/<profile>.m3u8"
    return PlainTextResponse(_rewrite_playlist(text, sid, "hls/", _url_key(request)), media_type="application/vnd.apple.mpegurl")


async def hls_playlist(request: Request) -> Response:
    sid, name = _sid(request), request.path_params["name"]
    if not _NAME.fullmatch(name):
        return Response(status_code=404)
    params = {k: v for k, v in request.query_params.items() if k in ("start", "fileId")}
    status, text = await _text(request, f"/api/stream/video/{sid}/hls/{name}", params)
    if status != 200:
        return PlainTextResponse(text, status_code=status)
    # served at /scene/{id}/hls/<profile>.m3u8, so segments are "segment/<name>"
    return PlainTextResponse(_rewrite_playlist(text, sid, "", _url_key(request)), media_type="application/vnd.apple.mpegurl")


async def hls_segment(request: Request) -> Response:
    if not _NAME.fullmatch(request.path_params["name"]):
        return Response(status_code=404)
    return await proxy(request, f"/api/stream/video/{_sid(request)}/hls/segment/{request.path_params['name']}")


async def screenshot(request: Request) -> Response:
    return await cached(request, f"/api/videos/{_sid(request)}/image")


async def preview(request: Request) -> Response:
    return await cached(request, f"/api/stream/video/{_sid(request)}/preview")


_SCENE_FILE = re.compile(r"^(\d+)_(thumbs\.vtt|sprite\.jpg)$")
_CUE = re.compile(r"^\S+?(#xywh=[\d,]+)\s*$")


async def scene_file(request: Request) -> Response:
    """/scene/<id>_thumbs.vtt and /scene/<id>_sprite.jpg (the scrub-thumbnail pair)."""
    m = _SCENE_FILE.match(request.path_params["name"])
    if not m:
        return Response(status_code=404)
    sid, what = int(m.group(1)), m.group(2)
    if what == "sprite.jpg":
        return await cached(request, f"/api/stream/video/{sid}/sprite")
    status, text = await _text(request, f"/api/stream/video/{sid}/vtt/thumbs")
    if status != 200:
        return Response(status_code=status)
    # The app accepts only "<word>.<word>#xywh=..." and fetches <server>/scene/<that name>.
    lines = [_CUE.sub(rf"{sid}_sprite.jpg\1", line) for line in text.splitlines()]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/vtt", headers={"cache-control": IMAGE_CACHE})


def srt_to_vtt(srt: str) -> str:
    body = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", srt.replace("\r\n", "\n").lstrip("﻿"))
    return "WEBVTT\n\n" + body


async def caption(request: Request) -> Response:
    """Stash style: /scene/<id>/caption?lang=en&type=srt. The app always expects WebVTT back."""
    sid = _sid(request)
    cove: Cove = request.app.state.cove
    captions = await cove.get_or_none(f"/api/stream/video/{sid}/captions") or []
    lang, kind = request.query_params.get("lang"), request.query_params.get("type")
    ranked = sorted(
        captions,
        key=lambda c: (c.get("languageCode") != lang if lang else False, c.get("captionType") != kind if kind else False),
    )
    if not ranked or (lang and ranked[0].get("languageCode") != lang):
        return Response(status_code=404)
    chosen = ranked[0]
    status, text = await _text(request, f"/api/stream/video/{sid}/caption/{chosen['id']}")
    if status != 200:
        return Response(status_code=status)
    if (chosen.get("captionType") or "").lower() == "srt" or not text.lstrip("﻿").startswith("WEBVTT"):
        text = srt_to_vtt(text)
    return PlainTextResponse(text, media_type="text/vtt")


# ---- pictures -------------------------------------------------------------------------------------

_IMAGES = {
    ("performer", "image"): "/api/performers/{id}/image",
    ("studio", "image"): "/api/studios/{id}/image",
    ("tag", "image"): "/api/tags/{id}/image",
    ("group", "frontimage"): "/api/groups/{id}/image/front",
    ("group", "backimage"): "/api/groups/{id}/image/back",
    ("gallery", "cover"): "/api/galleries/{id}/cover",
    ("image", "thumbnail"): "/api/stream/image/{id}/thumbnail",
    ("image", "image"): "/api/stream/image/{id}",
}


async def entity_image(request: Request) -> Response:
    template = _IMAGES.get((request.path_params["kind"], request.path_params["part"]))
    if template is None:
        return Response(status_code=404)
    # the full picture is served at its own size; everything else is a card-sized rendition
    params = None if request.path_params["part"] == "image" and request.path_params["kind"] == "image" else {"max": 640}
    return await cached(request, template.format(id=request.path_params["eid"]), params)


# ---- marker pictures --------------------------------------------------------------------------------
# Cove's only picture for a point in a video is a 160x90 sprite tile. The library is mounted read-only at the
# same path Cove uses (/data), so the bridge cuts the frame itself and keeps it in the picture cache. Without
# ffmpeg or the file (tests, a missing mount) the small Cove tile is served instead.

FFMPEG = shutil.which("ffmpeg") if os.environ.get("BRIDGE_FRAMES", "1") == "1" else None
FRAME_WIDTH = 640
FRAME_TIMEOUT = 25
_frame_slots = asyncio.Semaphore(2)  # each ffmpeg decodes up to one GOP; two at a time keeps within the CPU limit
FRAME_RETRY_SECONDS = 600
_frame_failed: dict[str, float] = {}  # picture key -> when the cut failed (not retried for a while)


async def grab_frame(path: str, seconds: float) -> bytes | None:
    """One JPEG frame at `seconds`, at most FRAME_WIDTH wide (never enlarged). None if it cannot be cut."""
    if not FFMPEG or not os.path.isfile(path):
        return None
    command = [FFMPEG, "-nostdin", "-loglevel", "error", "-threads", "2", "-ss", f"{max(seconds, 0.0):.2f}",
               "-protocol_whitelist", "file", "-i", path,
               "-an", "-sn", "-frames:v", "1", "-vf", f"scale='min({FRAME_WIDTH},iw)':-2", "-q:v", "4",
               "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
    async with _frame_slots:
        proc = await asyncio.create_subprocess_exec(*command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), FRAME_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("frame at %.1f s of %s: ffmpeg took longer than %d s", seconds, path, FRAME_TIMEOUT)
            return None
    if proc.returncode != 0 or len(out) < 500:
        log.warning("frame at %.1f s of %s: ffmpeg exit %s %s", seconds, path, proc.returncode, err.decode(errors="replace")[:200])
        return None
    return out


# Cove hides file paths from a viewer token (the bridge's): it gets the file name and size only. So the bridge
# keeps its own list of the mounted library and finds the file by name, and by size when a name occurs twice.
MEDIA_ROOT = os.environ.get("BRIDGE_MEDIA", "/data")
_library: dict[str, list[str]] = {}
_library_scanned = 0.0
_library_lock = asyncio.Lock()


def _scan_library() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for root, _, files in os.walk(MEDIA_ROOT):
        for name in files:
            found.setdefault(name, []).append(os.path.join(root, name))
    return found


def _pick(basename: str, size) -> str | None:
    hits = [p for p in _library.get(basename, ()) if os.path.isfile(p)]
    same_size = [p for p in hits if size and os.path.getsize(p) == size]
    return same_size[0] if same_size else hits[0] if len(hits) == 1 else None


async def locate(basename: str, size) -> str | None:
    """Where a library file is under MEDIA_ROOT. The list is read at the first use and again (at most every
    ten minutes) when a file is not in it."""
    global _library, _library_scanned
    found = _pick(basename, size)
    if found is None and (not _library_scanned or time.monotonic() - _library_scanned > 600):
        async with _library_lock:
            if not _library_scanned or time.monotonic() - _library_scanned > 600:
                _library = await asyncio.to_thread(_scan_library)
                _library_scanned = time.monotonic()
                log.info("library list: %d files under %s", sum(len(v) for v in _library.values()), MEDIA_ROOT)
        found = _pick(basename, size)
    return found


async def _video_path(cove: Cove, video_id: int) -> str | None:
    async def load():
        v = await cove.get_or_none(f"/api/videos/{video_id}") or {}
        files = sorted(v.get("files") or [], key=lambda f: 0 if f.get("id") == v.get("primaryFileId") else 1)
        return (files[0].get("path"), files[0].get("basename"), files[0].get("size")) if files else None

    file = await cove.cached(f"video-file:{video_id}", 3600, load)
    if not file:
        return None
    path, basename, size = file
    if path and os.path.isfile(path):
        return path
    return await locate(basename, size) if basename else None


async def marker_screenshot(request: Request) -> Response:
    """/marker/<id>/screenshot. The id is one the marker index issued (AI marker) or a Cove segment id."""
    cove: Cove = request.app.state.cove
    marker_id = request.path_params["eid"]
    index = getattr(request.app.state, "marker_index", None)
    rows = await asyncio.to_thread(index.by_ids, [marker_id]) if index is not None else []
    if rows:
        video_id, seconds, segment_id = rows[0]["video_id"], rows[0]["seconds"], rows[0].get("segment_id")
    else:  # not in the index (yet): a segment id still tells where the marker is
        segment = await cove.get_or_none(f"/api/segments/{marker_id}") or {}
        if segment.get("hostType") != "video":
            return Response(status_code=404)
        video_id, seconds, segment_id = int(segment["hostId"]), float(segment.get("startSec") or 0), marker_id
    key = f"marker-frame:{video_id}:{seconds:.1f}:{FRAME_WIDTH}"
    hit = _cache_get(key, STAMPED_TTL)
    if hit is not None:
        return hit
    if FFMPEG and time.monotonic() - _frame_failed.get(key, -1e9) > FRAME_RETRY_SECONDS:
        path = await _video_path(cove, video_id)
        body = await grab_frame(path, seconds) if path else None
        if body:
            _cache_put(key, "image/jpeg", body, f"{path}@{seconds:.1f}")
            return Response(body, media_type="image/jpeg", headers={"cache-control": IMAGE_CACHE})
        log.warning("marker %s: no frame from video %s (%s); serving Cove's small picture", marker_id, video_id,
                    path or "file not found in the library mount")
        if len(_frame_failed) > 5000:
            _frame_failed.clear()
        _frame_failed[key] = time.monotonic()
    if segment_id:
        return await cached(request, f"/api/segments/{segment_id}/image", {"max": 640})
    return await cached(request, f"/api/stream/video/{video_id}/screenshot", {"seconds": int(seconds)})


_GET = ["GET", "HEAD"]
routes = [
    Route("/scene/{sid:int}/stream", stream, methods=_GET),
    Route("/scene/{sid:int}/stream.m3u8", hls_master, methods=_GET),
    Route("/scene/{sid:int}/stream.mp4", stream_mp4, methods=_GET),
    Route("/scene/{sid:int}/stream.mpd", stream_unavailable, methods=_GET),
    Route("/scene/{sid:int}/stream.webm", stream_unavailable, methods=_GET),
    Route("/scene/{sid:int}/hls/segment/{name}", hls_segment, methods=_GET),
    Route("/scene/{sid:int}/hls/{name}", hls_playlist, methods=_GET),
    Route("/scene/{sid:int}/screenshot", screenshot, methods=_GET),
    Route("/scene/{sid:int}/preview", preview, methods=_GET),
    Route("/scene/{sid:int}/caption", caption, methods=_GET),
    Route("/scene/{name}", scene_file, methods=_GET),
    Route("/marker/{eid:int}/screenshot", marker_screenshot, methods=_GET),
    Route("/{kind}/{eid:int}/{part}", entity_image, methods=_GET),
]
