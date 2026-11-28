"""A Stash-shaped GraphQL + media endpoint in front of a Cove server.

Run:  uvicorn app.main:app --host 0.0.0.0 --port 9997
"""
import asyncio
import contextlib
import hmac
import json
import logging
import os
import re
import time

from ariadne import format_error as ariadne_format_error
from ariadne.asgi import GraphQL
from ariadne.asgi.handlers import GraphQLHTTPHandler
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import config, mapping, marker_index, media, resolvers, schema
from .cove import Cove
from .mapping import Urls

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("bridge")
logging.getLogger("httpx").setLevel(os.environ.get("HTTPX_LOG_LEVEL", "WARNING"))  # one line per Cove call otherwise


class _MaskKey(logging.Filter):
    """Stream URLs carry the bridge key (?apikey=...), and the access log prints URLs: mask it there."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(re.sub(r"(?i)(apikey=)[^&\s\"]+", r"\1***", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = re.sub(r"(?i)(apikey=)[^&\s\"]+", r"\1***", record.msg)
        return True


logging.getLogger("uvicorn.access").addFilter(_MaskKey())

OPEN_PATHS = {"/healthz", "/livez"}


def presented_key(request: Request) -> str:
    # Header as the app sends it; query parameter as Stash writes it into stream URLs.
    return request.headers.get("apikey") or request.query_params.get("apikey") or ""


def server_root(request: Request) -> str:
    """The address the TV used to reach us. Every URL handed back must sit under it."""
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


class KeyGate:
    """Every request except the two health endpoints needs the bridge key."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and scope["path"] not in OPEN_PATHS:
            request = Request(scope)
            key = presented_key(request)
            if not config.BRIDGE_KEY or not key or not hmac.compare_digest(key.encode(), config.BRIDGE_KEY.encode()):
                # Enough to tell "no key sent" from "wrong key" when a TV shows no pictures; never the key itself.
                header = request.headers.get("apikey")
                log.warning("refused %s %s: ApiKey header %s, apikey in URL %s, agent %s", scope.get("method", "WS"), scope["path"],
                            "absent" if header is None else f"present ({len(header)} chars, {'right length' if len(header) == len(config.BRIDGE_KEY) else 'wrong length'})",
                            "yes" if request.query_params.get("apikey") else "no", request.headers.get("user-agent", "-")[:90])
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 4401})
                else:
                    await JSONResponse({"error": "missing or wrong ApiKey"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def livez(request: Request) -> JSONResponse:
    """Is the bridge itself running? (Container health check: must not depend on Cove being up.)"""
    return JSONResponse({"status": "ok"})


async def healthz(request: Request) -> JSONResponse:
    """200 while Cove answers, 503 otherwise. Open, so it says little; with the key it adds versions and counts."""
    cove: Cove = request.app.state.cove

    async def probe():
        try:
            status = await cove.get("/api/system/status")
            version = status.get("version")
            if version != config.TESTED_COVE:
                log.warning("Cove is %s; the bridge was tested with %s (run tests/cove_upgrade_check.py)", version, config.TESTED_COVE)
            return {"reachable": True, "version": version, "tested_version": config.TESTED_COVE,
                    "tested": version == config.TESTED_COVE}
        except Exception as e:  # noqa: BLE001 - any failure means "not reachable"
            return {"reachable": False, "error": type(e).__name__}

    async with _probe_lock:  # many callers at once share one question to Cove
        state = await cove.cached("health", 60, probe)
    ok = bool(state.get("reachable"))
    out: dict = {"status": "ok" if ok else "cove unreachable", "bridge": config.BRIDGE_VERSION}
    key = presented_key(request)
    if config.BRIDGE_KEY and key and hmac.compare_digest(key.encode(), config.BRIDGE_KEY.encode()):
        index = getattr(request.app.state, "marker_index", None)
        out.update(cove=state, markers=await asyncio.to_thread(index.stats) if index else None, marker_frames=bool(media.FFMPEG))
    return JSONResponse(out, status_code=200 if ok else 503)


_probe_lock = asyncio.Lock()


class StashLikeHandler(GraphQLHTTPHandler):
    """Stash answers 200 with an "errors" list when an operation fails; Ariadne would answer 400."""

    async def create_json_response(self, request, result, success):
        return JSONResponse(result, status_code=200)


# Optional record of what the app really sends (operation name + variables, never the key): one JSON line
# per request. Used to check filters and sorts against real traffic. Rotated at 20 MB.
RECORD_PATH = os.environ.get("BRIDGE_RECORD", "")
RECORD_MAX = 20 * 1024 * 1024


def record(request: Request, data: dict) -> None:
    try:
        if os.path.exists(RECORD_PATH) and os.path.getsize(RECORD_PATH) > RECORD_MAX:
            os.replace(RECORD_PATH, RECORD_PATH + ".1")
        with open(RECORD_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "op": data.get("operationName"),
                "variables": data.get("variables"),
                "agent": request.headers.get("user-agent", "")[:120],
                "query": None if data.get("operationName") else (data.get("query") or "")[:2000],
            }) + "\n")
    except OSError as e:
        log.warning("request record not writable: %s", e)


def format_error(error, debug: bool = False) -> dict:
    """Errors go back to the app as usual and into the log, so a failed TV page can be traced."""
    log.warning("graphql error at %s: %s", ".".join(str(p) for p in error.path or []) or "(request)", error.message)
    return ariadne_format_error(error, debug)


def context(request, data=None) -> dict:
    app = request.app
    if isinstance(data, dict):
        if data.get("operationName"):
            log.info("op %s", data["operationName"])
        if RECORD_PATH:
            record(request, data)
    return {
        "request": request,
        "cove": app.state.cove,
        "cfg": app.state.cfg,
        "marker_index": getattr(app.state, "marker_index", None),
        "urls": Urls(server_root(request), presented_key(request)),
        "started": time.monotonic(),
    }


async def marker_counts(index) -> None:
    """Per-tag marker counts for Tag.scene_marker_count, refreshed every minute."""
    while True:
        try:
            counts = await asyncio.to_thread(index.tag_counts)
            mapping.marker_counts.clear()
            mapping.marker_counts.update(counts)
        except Exception as e:  # noqa: BLE001
            log.warning("marker counts: %s", e)
        await asyncio.sleep(60)


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    app.state.cove = Cove()
    app.state.cfg = config.load()
    log.info("bridge %s -> %s (reports Stash %s)", config.BRIDGE_VERSION, config.COVE_URL, config.STASH_VERSION)
    if not config.BRIDGE_KEY or not config.COVE_PAT:
        log.error("COVE_TV_KEY and COVE_TV_PAT must both be set; every request will be refused")

    async def warm():
        try:
            log.info("tag list warmed: %d tags", len(await app.state.cove.tags_by_id()))
        except Exception as e:  # noqa: BLE001 - Cove may still be starting; the first request loads it then
            log.warning("could not warm the tag list: %s", e)

    tasks = [asyncio.create_task(warm())]
    if media.FFMPEG:  # read the library list now, so the first marker picture does not wait for it
        tasks.append(asyncio.create_task(media.locate("", None)))
    app.state.marker_index = None
    if os.environ.get("BRIDGE_MARKER_INDEX", "1") == "1":
        try:
            app.state.marker_index = marker_index.MarkerIndex()
            tasks.append(asyncio.create_task(marker_index.run(app.state.marker_index, app.state.cove)))
            tasks.append(asyncio.create_task(marker_counts(app.state.marker_index)))
        except Exception as e:  # noqa: BLE001 - without the index only library-wide marker lists are missing
            log.error("marker index unavailable: %s", e)
    yield
    for task in tasks:
        task.cancel()
    await app.state.cove.close()


def create_app() -> Starlette:
    graphql = GraphQL(
        schema.build(*resolvers.BINDABLES), context_value=context, debug=False, http_handler=StashLikeHandler(),
        error_formatter=format_error,
    )
    app = Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/livez", livez),
            Route("/graphql", graphql, methods=["GET", "POST", "OPTIONS"]),
            *media.routes,
        ],
        lifespan=lifespan,
    )
    app.add_middleware(KeyGate)
    origins = [o for o in (config.load().get("cors_origins") or []) if isinstance(o, str) and o.startswith("http")]
    if origins:   # added last = outermost: the browser's preflight (which carries no key) is answered here
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "OPTIONS"],
                           allow_headers=["ApiKey", "Content-Type"], max_age=600)
        log.info("browser access allowed from: %s", ", ".join(origins))
    return app


app = create_app()
