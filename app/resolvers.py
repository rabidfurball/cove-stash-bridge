"""GraphQL root resolvers: the part of Stash's API that clients use, answered from Cove.

Root fields without a resolver here answer "not supported" (schema.py).
"""
import asyncio
import functools
import logging
import re
import time

from ariadne import MutationType, QueryType
from graphql import GraphQLError

from . import activity, config, filters, mapping, marker_index, markers, saved_filters
from .cove import Cove, CoveError

log = logging.getLogger("bridge.resolvers")
query = QueryType()
mutation = MutationType()


# ---- helpers ------------------------------------------------------------------------------------


class _Everything(set):
    def __contains__(self, item) -> bool:
        return True


# Passed as `info` when one resolver calls another and wants the items, whatever the outer selection is.
EVERYTHING = object()


def selected(info) -> set[str]:
    """Names of the fields selected directly under the current field (fragments expanded)."""
    if info is EVERYTHING:
        return _Everything()
    names: set[str] = set()

    def walk(selection_set):
        for sel in selection_set.selections:
            if sel.kind == "field":
                names.add(sel.name.value)
            elif sel.kind == "fragment_spread":
                walk(info.fragments[sel.name.value].selection_set)
            elif sel.kind == "inline_fragment":
                walk(sel.selection_set)

    for node in info.field_nodes:
        if node.selection_set:
            walk(node.selection_set)
    return names


def resolver(fn):
    """Turns translation and Cove failures into GraphQL errors the app can show."""

    @functools.wraps(fn)
    async def wrapped(obj, info, **args):
        try:
            return await fn(info.context, info, **args)
        except filters.Unsupported as e:
            raise GraphQLError(f"Not supported by the Cove TV bridge: {e}") from e
        except CoveError as e:
            log.warning("%s: %s", info.field_name, e)
            raise GraphQLError(f"Cove error {e.status} while answering {info.field_name}") from e
        except GraphQLError:
            raise
        except Exception as e:  # noqa: BLE001 - the text of an unexpected error may hold addresses or header values
            log.exception("%s failed", info.field_name)
            raise GraphQLError(f"Internal bridge error while answering {info.field_name} (see the bridge log)") from e

    return wrapped


def _int_id(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _and_filter(body: dict, extra: dict) -> None:
    """Adds one more Cove filter that must also match."""
    if "filterExpression" in body:
        body["filterExpression"] = {
            "operator": "and",
            "children": [{"filter": extra}, {"group": body["filterExpression"]}],
        }
    else:
        body.setdefault("objectFilter", {}).update(extra)


async def _by_ids(cove: Cove, path: str, ids) -> list[dict]:
    """Performers, studios and groups have no ids filter in Cove: fetch each (pages are small)."""
    wanted = _limited([i for i in (_int_id(x) for x in ids) if i is not None], "ids")
    slots = asyncio.Semaphore(8)

    async def one(i):
        async with slots:  # the same few performers / studios / groups are asked for on page after page
            return await cove.cached(f"{path}/{i}", 60, lambda: cove.get_or_none(f"{path}/{i}"))

    found = await asyncio.gather(*(one(i) for i in wanted))
    return [f for f in found if f]


MAX_LIST = 1000   # ids in one request
MAX_TIMES = 50    # plays / likes added or removed in one request


def _limited(values: list, what: str, limit: int = MAX_LIST) -> list:
    """One request must not fan out into an unbounded number of Cove calls."""
    if len(values) > limit:
        raise filters.Unsupported(f"more than {limit} {what} in one request")
    return values


async def _search(ctx, info, kind: str, object_filter, find, to_stash, ids=None, extra: dict | None = None) -> dict:
    """The common part of every list query: Stash filter -> Cove search -> {"count", kind: [items]}.
    `to_stash` maps one Cove item; `extra` is AND-ed onto the Cove filter."""
    cove: Cove = ctx["cove"]
    count_only = kind not in selected(info)
    object_filter, sentinel = saved_filters.take_sentinel(kind, object_filter)
    body = filters.query(kind, object_filter, find, ids, count_only)
    await _apply_saved(cove, kind, sentinel, body, find)
    if extra:
        _and_filter(body, extra)
    res = await cove.post(f"/api/{kind}/find", body)
    return {"count": max(0, res.get("totalCount") or 0), kind: [to_stash(item) for item in res.get("items") or []]}


def _page(items: list, find: dict | None) -> list:
    find = find or {}
    per_page = find.get("per_page")
    per_page = 25 if per_page is None else per_page
    if per_page < 0:
        return items
    start = (max(1, find.get("page") or 1) - 1) * per_page
    return items[start : start + per_page]


# ---- server info --------------------------------------------------------------------------------


@query.field("version")
@resolver
async def version(ctx, info):
    return {"version": config.STASH_VERSION, "hash": f"cove-tv-bridge-{config.BRIDGE_VERSION}", "build_time": ""}


@query.field("systemStatus")
@resolver
async def system_status(ctx, info):
    return {"databaseSchema": 85, "appSchema": 85, "status": "OK", "os": "linux"}


@query.field("configuration")
@resolver
async def configuration(ctx, info):
    cfg = ctx["cfg"]
    return {
        "general": {"apiKey": ""},
        "interface": {
            "sfwContentMode": False,
            "menuItems": cfg["menu_items"],
            "showStudioAsText": False,
            "customLocalesEnabled": False,
            "customLocales": None,
        },
        # A JSON map, exactly as the Stash web UI stores it. The app reads these keys by name.
        "ui": {
            "frontPageContent": cfg["front_page"],
            "trackActivity": bool(cfg["track_activity"]),
            "minimumPlayPercent": int(cfg["minimum_play_percent"]),
            "alwaysStartFromBeginning": bool(cfg["always_start_from_beginning"]),
            "ratingSystemOptions": cfg["rating_system"],
            "abbreviateCounters": False,
            "defaultFilters": cfg["default_filters"],
        },
        "defaults": {"scan": None, "generate": None},
        "plugins": {},
    }


@query.field("plugins")
@resolver
async def plugins(ctx, info):
    return []  # no companion plugin: the app then keeps its crash/log upload off


@query.field("stats")
@resolver
async def stats(ctx, info):
    cove: Cove = ctx["cove"]
    return mapping.stats(await cove.cached("stats", 120, lambda: cove.get("/api/system/stats"), stale_ok=True))


_JOB_STATUS = {"pending": "READY", "queued": "READY", "running": "RUNNING", "completed": "FINISHED", "succeeded": "FINISHED",
               "failed": "FAILED", "cancelled": "CANCELLED", "canceled": "CANCELLED", "cancelling": "STOPPING"}


def _job(j: dict) -> dict:
    """A Cove job as a Stash job."""
    status = _JOB_STATUS.get(str(j.get("status") or "").lower(), "RUNNING" if not j.get("completedAt") else "FINISHED")
    progress = j.get("progress")
    return {"__typename": "Job", "id": str(j.get("id")), "status": status, "subTasks": [j["subTask"]] if j.get("subTask") else [],
            "description": j.get("description") or j.get("type") or "", "progress": (float(progress) / 100 if progress and progress > 1 else progress),
            "startTime": mapping.clean_time(j["startedAt"]) if j.get("startedAt") else None,
            "endTime": mapping.clean_time(j["completedAt"]) if j.get("completedAt") else None,
            "addTime": mapping.clean_time(j.get("createdAt") or j.get("startedAt")), "error": j.get("error")}


@query.field("jobQueue")
@resolver
async def job_queue(ctx, info):
    return [_job(j) for j in await ctx["cove"].get_or_none("/api/jobs") or []]


@query.field("findJob")
@resolver
async def find_job(ctx, info, input=None):
    cove: Cove = ctx["cove"]
    wanted = str((input or {}).get("id") or "")
    for j in await cove.get_or_none("/api/jobs") or []:
        if str(j.get("id")) == wanted:
            return _job(j)
    history = await cove.get_or_none("/api/jobs/history", page=1, perPage=50) or []
    for j in (history.get("items") if isinstance(history, dict) else history) or []:
        if str(j.get("id")) == wanted:
            return _job(j)
    return None


def _jobs_allowed(ctx) -> None:
    if not ctx["cfg"].get("allow_jobs"):
        raise filters.Unsupported("starting jobs in Cove (allow_jobs is off in the bridge config)")


def _job_id(res) -> str:
    return str((res or {}).get("jobId") or "")


@mutation.field("metadataScan")
@resolver
async def metadata_scan(ctx, info, input):
    _jobs_allowed(ctx)
    return _job_id(await ctx["cove"].send("POST", "/api/metadata/scan", {
        "paths": input.get("paths") or None, "rescan": bool(input.get("rescan")),
        "scanGenerateCovers": bool(input.get("scanGenerateCovers")), "scanGeneratePreviews": bool(input.get("scanGeneratePreviews")),
        "scanGenerateSprites": bool(input.get("scanGenerateSprites")), "scanGeneratePhashes": bool(input.get("scanGeneratePhashes")),
        "scanGenerateThumbnails": bool(input.get("scanGenerateThumbnails")), "scanGenerateImagePhashes": bool(input.get("scanGenerateImagePhashes"))}))


@mutation.field("metadataClean")
@resolver
async def metadata_clean(ctx, info, input):
    _jobs_allowed(ctx)
    paths = [p for p in input.get("paths") or [] if p]
    if not paths:
        raise filters.Unsupported("cleaning the whole library through the bridge (give paths, or use Cove's own page)")
    return _job_id(await ctx["cove"].send("POST", "/api/metadata/clean", {"paths": paths, "dryRun": bool(input.get("dryRun"))}))


@mutation.field("metadataGenerate")
@resolver
async def metadata_generate(ctx, info, input):
    _jobs_allowed(ctx)
    return _job_id(await ctx["cove"].send("POST", "/api/metadata/generate", {
        "thumbnails": bool(input.get("covers")), "previews": bool(input.get("previews")), "sprites": bool(input.get("sprites")),
        "phashes": bool(input.get("phashes")), "imageThumbnails": bool(input.get("imageThumbnails")),
        "imagePhashes": bool(input.get("imagePhashes")), "overwrite": bool(input.get("overwrite")),
        "videoIds": _ids(input.get("sceneIDs")) or None}))


async def _videos_under(cove: Cove, paths: list[str]) -> list[int]:
    found: list[int] = []
    for path in paths[:50]:
        res = await cove.post("/api/videos/find-ids", {"objectFilter": {"pathCriterion": {"value": path, "modifier": "includes"}}})
        found += [int(i) for i in res.get("ids") or []]
    return list(dict.fromkeys(found))


@mutation.field("metadataIdentify")
@resolver
async def metadata_identify(ctx, info, input):
    """Cove identifies videos, not paths. A tool that sends "scan this path, then identify it" in one request
    (Whisparr does) names files Cove has not read yet: so with paths, the bridge waits for Cove's running scan
    to finish, then asks Cove to identify whatever is under those paths."""
    _jobs_allowed(ctx)
    cove: Cove = ctx["cove"]
    ids = _ids(input.get("sceneIDs"))
    paths = [p for p in input.get("paths") or [] if p]
    if ids:
        return _job_id(await ctx["cove"].send("POST", "/api/metadata/identify", {"videoIds": ids}))
    if not paths:
        raise filters.Unsupported("identifying the whole library through the bridge (give scene ids or paths)")

    async def later():
        try:
            for _ in range(360):   # up to an hour for the scan that was queued just before
                await asyncio.sleep(10)
                running = await cove.get_or_none("/api/jobs") or []
                if not any("scan" in str(j.get("type") or j.get("description") or "").lower() for j in running):
                    break
            found = await _videos_under(cove, paths)
            if found:
                await cove.send("POST", "/api/metadata/identify", {"videoIds": found})
            log.info("identify after scan: %d videos under %d path(s)", len(found), len(paths))
        except Exception as e:  # noqa: BLE001
            log.warning("identify after scan failed: %s", e)

    task = asyncio.create_task(later())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return "identify-after-scan"


_background: set = set()


# ---- scenes -------------------------------------------------------------------------------------


@query.field("findScenes")
@resolver
async def find_scenes(ctx, info, scene_filter=None, scene_ids=None, ids=None, filter=None):
    cove: Cove = ctx["cove"]
    count_only = "scenes" not in selected(info)
    scene_filter, sentinel = saved_filters.take_sentinel("scenes", scene_filter)
    if sentinel and sentinel.startswith(saved_filters.FEED_PREFIX):
        return await _feed_scenes(ctx, sentinel[len(saved_filters.FEED_PREFIX):], scene_filter, filter, count_only)
    similar_to = None if count_only else saved_filters.is_suggestions(scene_filter, filter)
    if similar_to is not None:
        videos = await _similar_videos(cove, similar_to, (filter or {}).get("per_page") or 25)
        if videos:
            return {"count": len(videos), "duration": 0.0, "filesize": 0.0, "scenes": await _scenes(ctx, videos)}
    # Search by description (Cove's AI visual extension): "~a beach at sunset" asks for it outright; a plain
    # search that finds nothing by text falls back to it. Only for a bare search, not inside another filter.
    text = str((filter or {}).get("q") or "").strip()
    bare = bool(text) and not scene_filter and not sentinel and not (ids or scene_ids)
    prefix = ctx["cfg"].get("visual_search_prefix") or ""
    if bare and prefix and text.startswith(prefix):
        return await _visual_search(ctx, text[len(prefix):].strip(), filter, count_only)
    body = filters.query("scenes", scene_filter, filter, ids or scene_ids, count_only)
    await _apply_saved(cove, "scenes", sentinel, body, filter)
    res = await cove.post("/api/videos/find", body)
    out = {"count": max(0, res.get("totalCount") or 0), "duration": res.get("aggregateDuration") or 0.0, "filesize": 0.0}
    if bare and out["count"] == 0 and ctx["cfg"].get("visual_search_fallback", True):
        return await _visual_search(ctx, text, filter, count_only)
    if count_only:
        return {**out, "scenes": []}
    items = res.get("items") or []
    out["scenes"] = await _scenes(ctx, items)
    return out


async def _apply_saved(cove: Cove, kind: str, sentinel: str | None, body: dict, find: dict | None) -> None:
    """Adds a Cove saved filter (the opaque "cove:filter/<id>" criterion) to a Cove query, as Cove stored it."""
    if not sentinel:
        return
    if not sentinel.startswith(saved_filters.FILTER_PREFIX):
        raise filters.Unsupported(f"'{sentinel}' on {kind}")
    filter_id = _int_id(sentinel[len(saved_filters.FILTER_PREFIX):])
    saved = await cove.cached(f"savedfilter:{filter_id}", 60, lambda: cove.get_or_none(f"/api/savedfilters/{filter_id}"))
    if not saved:
        raise GraphQLError(f"Cove saved filter {filter_id} no longer exists")
    stored = saved_filters.api_filter(saved_filters._loads(saved.get("objectFilter")))
    stored_find = saved_filters._loads(saved.get("findFilter"))
    _and_filter(body, stored)
    if "sort" not in body["findFilter"]:  # the app sent our placeholder sort: keep the order Cove saved
        for key in ("sort", "direction", "seed"):
            if stored_find.get(key) is not None:
                body["findFilter"][key] = stored_find[key]
        if body["findFilter"].get("direction"):
            body["findFilter"]["direction"] = str(body["findFilter"]["direction"]).lower()


async def _similar_videos(cove: Cove, video_id: int, limit: int) -> list[dict]:
    """Cove's similar videos for the scene page's suggestions row: by picture, or by sound where a video has
    no picture embeddings ([] when Cove has neither)."""
    for extension in ("ai-visual", "ai-audio"):
        try:
            res = await cove.get_or_none(f"/api/ext/{extension}/videos/{video_id}/similar-videos", perPage=limit)
        except CoveError:
            continue
        found = [i.get("video") or i for i in (res or {}).get("items") or [] if i.get("video") or i.get("files")]
        if found:
            return found
    return []


async def _visual_search(ctx, text: str, find: dict | None, count_only: bool) -> dict:
    """Videos that look like a description ("two people at a table"), best match first. The sort a client asks
    for is ignored: the order is the ranking. {"count": 0} when Cove has no such extension or no match."""
    cove: Cove = ctx["cove"]
    empty = {"count": 0, "duration": 0.0, "filesize": 0.0, "scenes": []}
    if not text:
        return empty
    wanted = filters.find_filter(find, "scenes", count_only)
    page, per_page = wanted["page"], max(1, min(wanted["perPage"] or 1, 100))

    async def load():
        try:
            return await cove.post("/api/ext/ai-visual/videos/search", {"findFilter": {"q": text, "page": page, "perPage": per_page}})
        except CoveError as e:
            log.info("search by description unavailable: %s", e)
            return {}

    res = await cove.cached(f"visual-search:{text[:200]}:{page}:{per_page}", 120, load)
    out = {**empty, "count": max(0, res.get("totalCount") or 0)}
    if not count_only:
        out["scenes"] = await _scenes(ctx, res.get("items") or [])
    return out


async def _feed_ids(cove: Cove, recommender: str) -> list[int]:
    """Ranked video ids from Cove's recommendations extension, cached so counts and pages agree."""

    async def load() -> list[int]:
        wanted = [recommender]
        if recommender == "auto":  # the richest recommender that has anything to say
            listed = await cove.get_or_none("/api/ext/recommendations/recommenders") or []
            ids = [r["id"] for r in listed if "video" in (r.get("targetEntityTypes") or [])]
            order = ("niche", "affinity", "clusters", "engagement")
            wanted = sorted(ids, key=lambda i: next((n for n, tail in enumerate(order) if i.endswith(tail)), 99))
        for candidate in wanted:
            try:
                feed = await cove.get_or_none("/api/ext/recommendations/feed", recommender=candidate, entityType="video", limit=200)
            except CoveError:
                continue
            ranked = [int(i["entityId"]) for i in (feed or {}).get("items") or [] if i.get("entityType") == "video"]
            if ranked:
                return ranked
        return []

    if not re.fullmatch(r"[\w.-]{1,80}", recommender):
        return []
    group = re.fullmatch(r"group-(\d+)", recommender)
    if group:  # a Cove group in its own order (dynamic groups: Watch History, Save for Later, ...)
        async def items() -> list[int]:
            listed = await cove.get_or_none(f"/api/groups/{group.group(1)}/items") or []
            return list(dict.fromkeys(int(i["hostId"]) for i in listed if i.get("hostType") == "video" and i.get("hostId")))

        return await cove.cached(f"feed:{recommender}", 60, items)
    return await cove.cached(f"feed:{recommender}", 600, load)


def _feed_row(row_id: str, name: str, feed: str) -> dict:
    return {"id": row_id, "mode": "SCENES", "name": name, "ui_options": {},
            "find_filter": {"q": None, "page": 1, "per_page": 40, "sort": saved_filters.RANK_SORT, "direction": "ASC"},
            "object_filter": {"url": {"modifier": "EQUALS", "value": saved_filters.FEED_PREFIX + feed}}}


async def _virtual_rows(cove: Cove) -> dict[str, dict]:
    """Rows that exist only in the bridge: the fixed ones, one per Cove recommender, one per Cove dynamic group.
    Ids are made from names, so a home row set in config.yml keeps working when Cove's ids change."""

    async def load() -> dict[str, dict]:
        rows = dict(saved_filters.VIRTUAL)
        try:
            for r in await cove.get_or_none("/api/ext/recommendations/recommenders") or []:
                if "video" in (r.get("targetEntityTypes") or []):
                    tail = str(r["id"]).rsplit(".", 1)[-1]
                    rows[f"cove-rec-{tail}"] = _feed_row(f"cove-rec-{tail}", f"Recommended: {r.get('displayName') or tail}", str(r["id"]))
            res = await cove.post("/api/groups/find", {"findFilter": {"page": 1, "perPage": 100},
                                                       "objectFilter": {"kindCriterion": {"value": "dynamic", "modifier": "equals"}}})
            for g in res.get("items") or []:
                slug = re.sub(r"[^a-z0-9]+", "-", str(g.get("name") or "").lower()).strip("-")
                # the bridge's own "Continue watching" row covers that one; a group without videos would be an empty row
                if slug and slug != "continue-watching" and (g.get("videoCount") or slug in ("watch-history", "save-for-later")):
                    rows[f"cove-group-{slug}"] = _feed_row(f"cove-group-{slug}", g["name"], f"group-{g['id']}")
        except CoveError as e:
            log.info("Cove-only rows: %s", e)
        return rows

    return await cove.cached("virtual-rows", 300, load, stale_ok=True)



async def _feed_scenes(ctx, recommender: str, scene_filter: dict, find: dict | None, count_only: bool) -> dict:
    cove: Cove = ctx["cove"]
    ranked = await _feed_ids(cove, recommender)
    find = find or {}
    sort = find.get("sort")
    if scene_filter or (sort and sort != saved_filters.RANK_SORT):
        # The user filtered or re-sorted the row on the TV: let Cove do that within the recommended set.
        body = filters.query("scenes", scene_filter, find, ranked or [0], count_only)
        res = await cove.post("/api/videos/find", body)
        out = {"count": max(0, res.get("totalCount") or 0), "duration": 0.0, "filesize": 0.0}
        return {**out, "scenes": [] if count_only else await _scenes(ctx, res.get("items") or [])}
    out = {"count": len(ranked), "duration": 0.0, "filesize": 0.0, "scenes": []}
    page_ids = _page(ranked, find)
    if count_only or not page_ids:
        return out
    res = await cove.post("/api/videos/find", {"findFilter": {"page": 1, "perPage": len(page_ids)}, "objectFilter": {"ids": page_ids}})
    by_id = {v["id"]: v for v in res.get("items") or []}
    out["scenes"] = await _scenes(ctx, [by_id[i] for i in page_ids if i in by_id])
    return out


async def _scenes(ctx, videos: list[dict]) -> list[dict]:
    """Cove videos of one page as Stash scenes, with engagement and (from the index) their markers."""
    cove: Cove = ctx["cove"]
    ids = [v["id"] for v in videos]
    eng, tags = await asyncio.gather(cove.engagement("video", ids), cove.tags_by_id())
    index = ctx.get("marker_index")
    marked = await asyncio.to_thread(index.for_videos, ids) if index and ids else {}
    return [mapping.scene(v, ctx["urls"], eng.get(v["id"]), tags, None, marked.get(v["id"])) for v in videos]


@query.field("findScene")
@resolver
async def find_scene(ctx, info, id=None, checksum=None):
    return await _load_scene(ctx, id)


async def _load_scene(ctx, id):
    cove: Cove = ctx["cove"]
    scene_id = _int_id(id)
    if scene_id is None:
        return None
    v = await cove.video(scene_id)
    if v is None:
        return None

    async def studio_detail():
        if not v.get("studioId"):
            return None, []
        dto = await cove.get_or_none(f"/api/studios/{v['studioId']}")
        return dto, await _studio_children(cove, dto)

    eng, tags, (studio_dto, children), groups, marker_rows = await asyncio.gather(
        cove.get_or_none(f"/api/engagement/video/{scene_id}"),
        cove.tags_by_id(),
        studio_detail(),
        _by_ids(cove, "/api/groups", [g["id"] for g in v.get("groups") or []]),
        markers.for_video(cove, scene_id, ctx.get("marker_index")),
    )
    full = {"studio": studio_dto, "studio_children": children, "groups": {g["id"]: g for g in groups}}
    return mapping.scene(v, ctx["urls"], eng, tags, full, marker_rows)


# ---- performers ---------------------------------------------------------------------------------


@query.field("findPerformers")
@resolver
async def find_performers(ctx, info, performer_filter=None, filter=None, performer_ids=None, ids=None):
    cove: Cove = ctx["cove"]
    wanted = ids or performer_ids
    if wanted:
        items = await _by_ids(cove, "/api/performers", wanted)
        return {"count": len(items), "performers": [mapping.performer(p, ctx["urls"]) for p in items]}
    count_only = "performers" not in selected(info)
    asked = performer_filter
    performer_filter, sentinel = saved_filters.take_sentinel("performers", performer_filter)
    together = (performer_filter or {}).get("performers") or {}
    if set(performer_filter or {}) == {"performers"} and len(together.get("value") or []) == 1 and not sentinel:
        # the performer page's "appears with" tab
        find = filters.find_filter(filter, "performers", count_only)
        res = await cove.get(f"/api/performers/{_video_id(together['value'][0])}/appears-with",
                             page=find["page"], perPage=find["perPage"] or 1, sort=find.get("sort"),
                             direction=find.get("direction"), seed=find.get("seed"), q=find.get("q"))
        shown = [] if count_only else res.get("items") or []
        return {"count": max(0, res.get("totalCount") or 0), "performers": [mapping.performer(p, ctx["urls"]) for p in shown]}
    return await _search(ctx, info, "performers", asked, filter, lambda p: mapping.performer(p, ctx["urls"]))


@query.field("findPerformer")
@resolver
async def find_performer(ctx, info, id):
    cove: Cove = ctx["cove"]
    pid = _int_id(id)
    p = await cove.get_or_none(f"/api/performers/{pid}") if pid is not None else None
    if p is None:
        return None
    eng = await cove.get_or_none(f"/api/engagement/performer/{pid}")
    return mapping.performer(p, ctx["urls"], eng)


# ---- studios ------------------------------------------------------------------------------------


async def _studio_children(cove: Cove, dto: dict | None) -> list[dict]:
    if not dto or not dto.get("childStudioCount"):
        return []
    res = await cove.post(
        "/api/studios/find",
        {"findFilter": {"page": 1, "perPage": 200, "sort": "name", "direction": "asc"}, "objectFilter": {"parentId": dto["id"]}},
    )
    return res.get("items") or []


async def _studios_of_scenes(cove: Cove, scenes_filter: dict) -> list[dict]:
    """Stash's `scenes_filter` on studios ("studios this performer worked for"): via the matching videos."""
    body = filters.query("scenes", scenes_filter, {"per_page": 1000}, None)
    res = await cove.post("/api/videos/find", body)
    studio_ids = sorted({v["studioId"] for v in res.get("items") or [] if v.get("studioId")})
    studios = await _by_ids(cove, "/api/studios", studio_ids)
    return sorted(studios, key=lambda s: (s.get("name") or "").lower())


@query.field("findStudios")
@resolver
async def find_studios(ctx, info, studio_filter=None, filter=None, ids=None):
    cove: Cove = ctx["cove"]
    urls = ctx["urls"]
    studio_filter = dict(studio_filter or {})
    scenes_filter = studio_filter.pop("scenes_filter", None)
    if ids or scenes_filter:
        if studio_filter:
            raise filters.Unsupported("scenes_filter or ids combined with other studio criteria")
        items = await (_by_ids(cove, "/api/studios", ids) if ids else _studios_of_scenes(cove, scenes_filter))
        shown = items if ids else _page(items, filter)
        return {"count": len(items), "studios": [mapping.studio(s, urls) for s in shown]}
    return await _search(ctx, info, "studios", studio_filter, filter, lambda s: mapping.studio(s, urls))


@query.field("findStudio")
@resolver
async def find_studio(ctx, info, id):
    cove: Cove = ctx["cove"]
    sid = _int_id(id)
    dto = await cove.get_or_none(f"/api/studios/{sid}") if sid is not None else None
    if dto is None:
        return None
    children, eng = await asyncio.gather(_studio_children(cove, dto), cove.get_or_none(f"/api/engagement/studio/{sid}"))
    return mapping.studio(dto, ctx["urls"], children, eng)


# ---- tags ---------------------------------------------------------------------------------------


@query.field("findTags")
@resolver
async def find_tags(ctx, info, tag_filter=None, filter=None, ids=None):
    cove: Cove = ctx["cove"]
    urls = ctx["urls"]
    if ids:
        tags = await cove.tags_by_id()
        found = mapping.tags_from_ids([i for i in (_int_id(x) for x in ids) if i is not None], tags, urls)
        return {"count": len(found), "tags": found}
    return await _search(ctx, info, "tags", tag_filter, filter, lambda t: mapping.tag(t, urls))


@query.field("findTag")
@resolver
async def find_tag(ctx, info, id):
    tid = _int_id(id)
    dto = await ctx["cove"].get_or_none(f"/api/tags/{tid}") if tid is not None else None
    return mapping.tag(dto, ctx["urls"]) if dto else None


@query.field("allTags")
@resolver
async def all_tags(ctx, info):
    tags = await ctx["cove"].tags_by_id()
    return [mapping.tag(t, ctx["urls"]) for t in sorted(tags.values(), key=lambda t: (t.get("name") or "").lower())]


# ---- groups -------------------------------------------------------------------------------------


@query.field("findGroups")
@resolver
async def find_groups(ctx, info, group_filter=None, filter=None, ids=None):
    cove: Cove = ctx["cove"]
    urls = ctx["urls"]
    if ids:
        items = await _by_ids(cove, "/api/groups", ids)
        return {"count": len(items), "groups": [mapping.group(g, urls) for g in items]}
    static_only = None if ctx["cfg"]["show_dynamic_groups"] else {"kindCriterion": {"value": "static", "modifier": "equals"}}
    return await _search(ctx, info, "groups", group_filter, filter, lambda g: mapping.group(g, urls), extra=static_only)


@query.field("findGroup")
@resolver
async def find_group(ctx, info, id):
    gid = _int_id(id)
    dto = await ctx["cove"].get_or_none(f"/api/groups/{gid}") if gid is not None else None
    return mapping.group(dto, ctx["urls"]) if dto else None


# ---- galleries ----------------------------------------------------------------------------------


@query.field("findGalleries")
@resolver
async def find_galleries(ctx, info, gallery_filter=None, filter=None, ids=None):
    return await _search(ctx, info, "galleries", gallery_filter, filter, lambda g: mapping.gallery(g, ctx["urls"]), ids=ids)


@query.field("findGallery")
@resolver
async def find_gallery(ctx, info, id):
    gid = _int_id(id)
    dto = await ctx["cove"].get_or_none(f"/api/galleries/{gid}") if gid is not None else None
    return mapping.gallery(dto, ctx["urls"]) if dto else None


# ---- not built yet: answer "nothing here" so pages stay usable ---------------------------------------


async def _scene_with_markers(ctx, video_id: int) -> tuple[dict | None, list[dict]]:
    cove: Cove = ctx["cove"]
    v = await cove.video(video_id)
    if v is None:
        return None, []
    eng, tags, rows = await asyncio.gather(
        cove.get_or_none(f"/api/engagement/video/{video_id}"), cove.tags_by_id(),
        markers.for_video(cove, video_id, ctx.get("marker_index")),
    )
    scene_obj = mapping.scene(v, ctx["urls"], eng, tags)
    return scene_obj, [mapping.marker(m, scene_obj, ctx["urls"], tags) for m in rows]


_MARKER_SORTS = {
    "seconds": lambda m: m["seconds"],
    "title": lambda m: (m["title"].lower(), m["seconds"]),
    "duration": lambda m: (m["end_seconds"] or m["seconds"]) - m["seconds"],
    "created_at": lambda m: m["created_at"],
    "updated_at": lambda m: m["updated_at"],
}


async def _tag_children(cove: Cove) -> dict[int, list[int]]:
    """Parent tag id -> child tag ids. Cove's tag list carries no hierarchy, so the few parents are read one by one."""
    async def load() -> dict[int, list[int]]:
        res = await cove.post("/api/tags/find", {"findFilter": {"page": 1, "perPage": 1000},
                                                 "objectFilter": {"childCountCriterion": {"value": 0, "modifier": "greaterThan"}}})
        out: dict[int, list[int]] = {}
        for parent in res.get("items") or []:
            detail = await cove.get_or_none(f"/api/tags/{parent['id']}") or {}
            out[int(parent["id"])] = [int(c["id"]) for c in detail.get("children") or []]
        return out

    return await cove.cached("tag-children", 600, load, stale_ok=True)


async def _with_subtags(cove: Cove, tag_ids: list[int], depth) -> list[int]:
    """Stash's `depth` on a tag criterion: 0/None = these tags only, -1 = all their sub-tags, n = n levels down."""
    if not depth or not tag_ids:
        return tag_ids
    children = await _tag_children(cove)
    seen, level, left = list(dict.fromkeys(tag_ids)), list(tag_ids), depth
    while level and left != 0:
        below = [c for t in level for c in children.get(int(t), ())]
        level = [c for c in dict.fromkeys(below) if c not in seen]
        seen += level
        left -= 1
    return seen


_DURATION_SQL = {"EQUALS": "= ?", "NOT_EQUALS": "<> ?", "GREATER_THAN": "> ?", "LESS_THAN": "< ?",
                 "BETWEEN": "BETWEEN ? AND ?", "NOT_BETWEEN": "NOT BETWEEN ? AND ?"}


async def _marker_videos(cove: Cove, wanted: dict) -> list[int] | None:
    """Stash's scene-side marker criteria -> the Cove videos that match (None = no such criterion)."""
    scene_filter = dict(wanted.pop("scene_filter", None) or {})
    for marker_key, scene_key in (("scenes", "id_list"), ("scene_tags", "tags"), ("performers", "performers"),
                                  ("scene_date", "date"), ("scene_created_at", "created_at"),
                                  ("scene_updated_at", "updated_at")):
        value = wanted.pop(marker_key, None)
        if value is not None:
            scene_filter[scene_key] = value
    if not scene_filter:
        return None
    scene_ids = scene_filter.pop("id_list", None)
    body = filters.query("scenes", scene_filter, {"per_page": -1}, (scene_ids or {}).get("value"))
    body.pop("findFilter", None)
    return [int(i) for i in (await cove.post("/api/videos/find-ids", body)).get("ids") or []]


@query.field("findSceneMarkers")
@resolver
async def find_scene_markers(ctx, info, scene_marker_filter=None, filter=None, ids=None):
    cove: Cove = ctx["cove"]
    index = ctx.get("marker_index")
    wanted = {k: v for k, v in (scene_marker_filter or {}).items() if v is not None}
    find = filter or {}
    count_only = "scene_markers" not in selected(info)

    # One scene (scene page, player, "play all markers"): read live from Cove, always current.
    scenes = wanted.get("scenes") or {}
    scene_ids = [i for i in (_int_id(x) for x in scenes.get("value") or []) if i is not None]
    only_scene = len(scene_ids) == 1 and set(wanted) <= {"scenes", "tags"} and scenes.get("modifier") in (None, "INCLUDES", "INCLUDES_ALL", "EQUALS")
    if ids and index is None:
        found = []
        for marker_id in _limited(ids, "ids"):
            segment = await cove.get_or_none(f"/api/segments/{_int_id(marker_id)}") if _int_id(marker_id) else None
            if segment and segment.get("hostType") == "video":
                _, scene_markers = await _scene_with_markers(ctx, segment["hostId"])
                found += [m for m in scene_markers if m["id"] == str(marker_id)]
        return {"count": len(found), "scene_markers": found}
    if only_scene and not ids:
        _, found = await _scene_with_markers(ctx, scene_ids[0])
        tag_filter = wanted.get("tags")
        if tag_filter and tag_filter.get("value"):
            keep = {str(t) for t in await _with_subtags(cove, [int(t) for t in tag_filter["value"]], tag_filter.get("depth"))}
            found = [m for m in found if (m["primary_tag"]["id"] in keep) != (tag_filter.get("modifier") == "EXCLUDES")]
        sort = find.get("sort") or "seconds"
        if sort.startswith("random"):
            import random

            random.Random(sort).shuffle(found)
        else:
            found.sort(key=_MARKER_SORTS.get(sort, _MARKER_SORTS["seconds"]), reverse=find.get("direction") == "DESC")
        return {"count": len(found), "scene_markers": _page(found, find)}
    if index is None:
        return {"count": 0, "scene_markers": []}

    # Library-wide: from the marker index.
    if ids:
        rows = await asyncio.to_thread(index.by_ids, [i for i in (_int_id(x) for x in ids) if i is not None])
        total = len(rows)
    else:
        tags_in = tags_out = None
        tag_filter = wanted.pop("tags", None)
        if tag_filter:
            depth = tag_filter.get("depth")
            values = await _with_subtags(cove, [int(t) for t in tag_filter.get("value") or []], depth)
            if tag_filter.get("modifier") in ("EXCLUDES",):
                tags_out = values
            elif values:
                tags_in = values  # a marker has one tag: "includes all" of several tags is read as "any of them"
            tags_out = (tags_out or []) + await _with_subtags(cove, [int(t) for t in tag_filter.get("excludes") or []], depth)
        duration = None
        criterion = wanted.pop("duration", None)
        if criterion:
            operator = _DURATION_SQL.get(criterion.get("modifier") or "EQUALS")
            if operator is None:
                raise filters.Unsupported(f"marker duration {criterion.get('modifier')}")
            duration = (operator, criterion.get("value") or 0) + ((criterion.get("value2") or 0,) if "AND" in operator else ())
        video_ids = await _marker_videos(cove, wanted)
        if wanted:
            raise filters.Unsupported(f"marker filter '{sorted(wanted)[0]}'")
        per_page = find.get("per_page")
        per_page = 25 if per_page is None else per_page
        total, rows = await asyncio.to_thread(
            lambda: index.find(tags_in=tags_in, tags_out=tags_out or None, video_ids=video_ids, duration=duration,
                               text=find.get("q"),
                               sort=find.get("sort") or "title", descending=find.get("direction") == "DESC",
                               limit=0 if count_only else per_page, offset=(max(1, find.get("page") or 1) - 1) * max(per_page, 0)))
    if count_only or not rows:
        return {"count": total, "scene_markers": []}
    return {"count": total, "scene_markers": await _marker_objects(ctx, rows)}


async def _marker_objects(ctx, rows: list[dict]) -> list[dict]:
    """Index rows as Stash markers, each with its scene."""
    cove: Cove = ctx["cove"]
    video_ids = sorted({r["video_id"] for r in rows})
    res = await cove.post("/api/videos/find", {"findFilter": {"page": 1, "perPage": len(video_ids)}, "objectFilter": {"ids": video_ids}})
    scenes_by_id = {int(sc["id"]): sc for sc in await _scenes(ctx, res.get("items") or [])}
    tags = await cove.tags_by_id()
    return [mapping.marker(r, scenes_by_id[r["video_id"]], ctx["urls"], tags) for r in rows if r["video_id"] in scenes_by_id]


# ---- images -------------------------------------------------------------------------------------


@query.field("findImages")
@resolver
async def find_images(ctx, info, image_filter=None, filter=None, image_ids=None, ids=None):
    cove: Cove = ctx["cove"]
    count_only = "images" not in selected(info)
    image_filter, sentinel = saved_filters.take_sentinel("images", image_filter)
    body = filters.query("images", image_filter, filter, ids or image_ids, count_only)
    await _apply_saved(cove, "images", sentinel, body, filter)
    res = await cove.post("/api/images/find", body)
    out = {"count": max(0, res.get("totalCount") or 0), "megapixels": 0.0, "filesize": 0.0, "images": []}
    items = res.get("items") or []
    if count_only or not items:
        return out
    eng, tags = await asyncio.gather(cove.engagement("image", [i["id"] for i in items]), cove.tags_by_id())
    out["images"] = [mapping.image(i, ctx["urls"], eng.get(i["id"]), tags) for i in items]
    return out


async def _load_image(ctx, id):
    cove: Cove = ctx["cove"]
    image_id = _int_id(id)
    dto = await cove.get_or_none(f"/api/images/{image_id}") if image_id is not None else None
    if dto is None:
        return None
    eng, tags = await asyncio.gather(cove.get_or_none(f"/api/engagement/image/{image_id}"), cove.tags_by_id())
    return mapping.image(dto, ctx["urls"], eng, tags)


@query.field("findImage")
@resolver
async def find_image(ctx, info, id=None, checksum=None):
    return await _load_image(ctx, id)


@mutation.field("imageIncrementO")
@resolver
async def image_increment_o(ctx, info, id):
    return int(await ctx["cove"].send("POST", f"/api/images/{_video_id(id)}/like") or 0)


@mutation.field("imageDecrementO")
@resolver
async def image_decrement_o(ctx, info, id):
    return int(await ctx["cove"].send("DELETE", f"/api/images/{_video_id(id)}/like") or 0)


@mutation.field("imageResetO")
@resolver
async def image_reset_o(ctx, info, id):
    await ctx["cove"].send("POST", f"/api/images/{_video_id(id)}/like/reset")
    return 0


# ---- favourites and ratings on other things (the star and heart buttons on their pages) --------------


async def _engage(ctx, host: str, input: dict, allowed: tuple[str, ...]) -> int:
    """Applies `favorite` / `rating100` from a Stash update input through Cove's per-user engagement API.
    Any other field is an edit of the library itself, which the TV is not allowed to make (yet)."""
    cove: Cove = ctx["cove"]
    entity_id = _video_id(input.get("id"))
    other = sorted(k for k, v in input.items() if k not in ("id", "clientMutationId", *allowed) and v is not None)
    if other:
        raise filters.Unsupported(f"changing {', '.join(other)} from the TV")
    cove.forget(f"/api/{host}s/{entity_id}")
    if "favorite" in allowed and input.get("favorite") is not None:
        await cove.send("PUT", f"/api/engagement/{host}/{entity_id}/favorite", {"isFavorite": bool(input["favorite"])})
    if "rating100" in allowed and "rating100" in input:
        value = None if input["rating100"] is None else max(0, min(100, int(input["rating100"])))
        await cove.send("PUT", f"/api/engagement/{host}/{entity_id}/rating", {"value": value, "aspect": "overall"})
    return entity_id


@mutation.field("imageUpdate")
@resolver
async def image_update(ctx, info, input):
    return await _load_image(ctx, await _engage(ctx, "image", input, ("rating100",)))


@mutation.field("performerUpdate")
@resolver
async def performer_update(ctx, info, input):
    entity_id = await _engage(ctx, "performer", input, ("favorite", "rating100"))
    return await find_performer.__wrapped__(ctx, info, id=entity_id)


@mutation.field("studioUpdate")
@resolver
async def studio_update(ctx, info, input):
    entity_id = await _engage(ctx, "studio", input, ("favorite", "rating100"))
    return await find_studio.__wrapped__(ctx, info, id=entity_id)


@mutation.field("tagUpdate")
@resolver
async def tag_update(ctx, info, input):
    entity_id = await _engage(ctx, "tag", input, ("favorite",))
    return await find_tag.__wrapped__(ctx, info, id=entity_id)


@mutation.field("galleryUpdate")
@resolver
async def gallery_update(ctx, info, input):
    entity_id = await _engage(ctx, "gallery", input, ("rating100",))
    return await find_gallery.__wrapped__(ctx, info, id=entity_id)


@mutation.field("groupUpdate")
@resolver
async def group_update(ctx, info, input):
    entity_id = await _engage(ctx, "group", input, ("rating100",))
    return await find_group.__wrapped__(ctx, info, id=entity_id)


async def _tag_labels(cove: Cove) -> dict[int, str]:
    return {tag_id: t.get("name") or "" for tag_id, t in (await cove.tags_by_id()).items()}


@query.field("findSavedFilters")
@resolver
async def find_saved_filters(ctx, info, mode=None):
    """Cove's saved filters for one mode (all modes when none is given), plus the bridge's own rows."""
    cove: Cove = ctx["cove"]
    modes = [mode] if mode else list(saved_filters.MODES)
    labels = await _tag_labels(cove)
    out = [v for v in (await _virtual_rows(cove)).values() if v["mode"] in modes]
    for stash_mode in modes:
        if stash_mode not in saved_filters.MODES:
            continue
        cove_mode = saved_filters.MODES[stash_mode][0]
        stored = await cove.cached(f"savedfilters:{cove_mode}", 30, lambda m=cove_mode: cove.get_or_none("/api/savedfilters", mode=m))
        out += [f for f in (saved_filters.to_stash(s, labels) for s in stored or []) if f]
    return out


@query.field("findSavedFilter")
@resolver
async def find_saved_filter(ctx, info, id):
    cove: Cove = ctx["cove"]
    if str(id).startswith("cove-"):
        # a row named in config.yml that this Cove does not have (no such group or recommender): an empty row
        return (await _virtual_rows(cove)).get(str(id)) or _feed_row(str(id), str(id)[5:].replace("-", " ").title(), "none")
    filter_id = _int_id(id)
    stored = await cove.get_or_none(f"/api/savedfilters/{filter_id}") if filter_id is not None else None
    return saved_filters.to_stash(stored, await _tag_labels(cove)) if stored else None


# ---- play tracking, O-counter, rating (see activity.py) -----------------------------------------


def _video_id(value) -> int:
    video_id = _int_id(value)
    if video_id is None:
        raise GraphQLError(f"'{value}' is not a scene id")
    return video_id


async def _duration(cove: Cove, video_id: int) -> float:
    async def load() -> float:
        v = await cove.video(video_id) or {}
        files = v.get("files") or []
        primary = next((f for f in files if f.get("id") == v.get("primaryFileId")), files[0] if files else {})
        return float(primary.get("duration") or 0)

    return await cove.cached(f"duration:{video_id}", 3600, load)


async def _history(cove: Cove, video_id: int, count_key: str, history_key: str) -> dict:
    eng, history = await asyncio.gather(
        cove.get_or_none(f"/api/engagement/video/{video_id}"), cove.get_or_none(f"/api/videos/{video_id}/history")
    )
    stamps = [mapping.clean_time(t) for t in (history or {}).get(history_key) or []]
    return {"count": int((eng or {}).get(count_key) or 0), "history": stamps}


@mutation.field("sceneSaveActivity")
@resolver
async def scene_save_activity(ctx, info, id, resume_time=None, playDuration=None):
    cove: Cove = ctx["cove"]
    video_id = _video_id(id)
    if not ctx["cfg"].get("track_activity", True):
        return False
    entry = activity.session(ctx["urls"].key, video_id)
    body = activity.intervals_body(entry, video_id, await _duration(cove, video_id), resume_time, playDuration)
    try:
        await cove.send("POST", "/api/playback/intervals", body)
    except CoveError as e:
        if e.status == 404:
            return False
        raise
    return True


def _counter_mutation(name: str, method: str, what: str, count_key: str, history_key: str | None) -> None:
    """Registers one play / like counter mutation. Stash's O-counter is Cove's like count. Cove stamps "now"
    itself, so a `times` list only says how many. With `history_key` the answer is Stash's {count, history};
    without it (the older single-step mutations) it is the new count."""

    async def change(ctx, info, id, times=None):
        cove: Cove = ctx["cove"]
        video_id = _video_id(id)
        for _ in range(max(1, len(_limited(times or [], "times", MAX_TIMES)))):
            await cove.send(method, f"/api/videos/{video_id}/{what}")
        if history_key:
            return await _history(cove, video_id, count_key, history_key)
        return int((await cove.get_or_none(f"/api/engagement/video/{video_id}") or {}).get(count_key) or 0)

    mutation.field(name)(resolver(change))


for _args in (
    ("sceneAddPlay", "POST", "play", "playCount", "playHistory"),
    ("sceneDeletePlay", "DELETE", "play", "playCount", "playHistory"),
    ("sceneAddO", "POST", "like", "likeCount", "likeHistory"),
    ("sceneDeleteO", "DELETE", "like", "likeCount", "likeHistory"),
    ("sceneIncrementO", "POST", "like", "likeCount", None),
    ("sceneDecrementO", "DELETE", "like", "likeCount", None),
    ("sceneIncrementPlayCount", "POST", "play", "playCount", None),
    ("sceneResetPlayCount", "POST", "play/reset", "playCount", None),
):
    _counter_mutation(*_args)


@mutation.field("sceneResetO")
@resolver
async def scene_reset_o(ctx, info, id):
    await ctx["cove"].send("POST", f"/api/videos/{_video_id(id)}/like/reset")
    return 0


_SCENE_NOT_EDITABLE = ("cover_image", "stash_ids", "primary_file_id", "custom_fields", "o_counter", "play_count",
                       "resume_time", "play_duration")


def _ids(values) -> list[int]:
    return [_video_id(v) for v in values or []]


async def _scene_edit_body(cove: Cove, video_id: int, input: dict) -> dict:
    """Stash's SceneUpdateInput as Cove's partial video update (a key that is absent stays unchanged)."""
    blocked = sorted(k for k in _SCENE_NOT_EDITABLE if input.get(k) is not None)
    if blocked:
        raise filters.Unsupported(f"changing {', '.join(blocked)} through the bridge")
    body: dict = {}
    clear: list[str] = []
    for key in ("title", "code", "details", "director"):
        if key in input:
            body[key] = input[key] or ""  # Cove reads an empty string as "clear this"
    if "date" in input:
        if input["date"]:
            body["date"] = input["date"]
        else:
            clear.append("date")
    if "urls" in input or "url" in input:
        body["urls"] = list(input.get("urls") or ([input["url"]] if input.get("url") else []))
    if input.get("organized") is not None:
        body["organized"] = bool(input["organized"])
    if "studio_id" in input:
        if input["studio_id"] in (None, ""):
            clear.append("studioId")
        else:
            body["studioId"] = _video_id(input["studio_id"])
    if "performer_ids" in input:
        body["performerIds"] = _ids(input["performer_ids"])
    if "gallery_ids" in input:
        body["galleryIds"] = _ids(input["gallery_ids"])
    groups = input.get("groups") if "groups" in input else input.get("movies") if "movies" in input else None
    if "groups" in input or "movies" in input:
        body["groups"] = [{"groupId": _video_id(g.get("group_id") or g.get("movie_id")), "videoIndex": g.get("scene_index")}
                          for g in groups or []]
    if "tag_ids" in input:
        # The scene shows its hand-set tags AND the tags Cove derives from AI results, and a client sends the
        # whole list back. Only the hand-set list is editable: a derived tag must not be written as hand-set.
        v = await cove.get_or_none(f"/api/videos/{video_id}") or {}
        derived = {int(x["id"]) for x in v.get("tags") or [] if x.get("isDerived")}
        by_hand = {int(x["id"]) for x in v.get("tags") or [] if not x.get("isDerived")} | {int(i) for i in v.get("tagIds") or []}
        body["tagIds"] = [i for i in dict.fromkeys(_ids(input["tag_ids"])) if i not in derived or i in by_hand]
    if clear:
        body["clearFields"] = clear
    return body


@mutation.field("sceneUpdate")
@resolver
async def scene_update(ctx, info, input):
    """The scene page's stars (per-user rating) and, when `edit_metadata` is on, the scene's own metadata."""
    cove: Cove = ctx["cove"]
    video_id = _video_id(input.get("id"))
    edits = {k: v for k, v in input.items() if k not in ("id", "rating100", "clientMutationId")}
    if edits:
        if not ctx["cfg"].get("edit_metadata", True):
            raise filters.Unsupported(f"changing {', '.join(sorted(edits))} (edit_metadata is off in the bridge config)")
        body = await _scene_edit_body(cove, video_id, edits)
        if body:
            await cove.send("PUT", f"/api/videos/{video_id}", body)
            cove.forget(f"video:{video_id}", f"duration:{video_id}")
    if "rating100" in input:
        if input["rating100"] is None:
            await cove.send("DELETE", f"/api/videos/{video_id}/rating", aspect="overall")
        else:
            value = max(0, min(100, int(input["rating100"])))
            await cove.send("POST", f"/api/videos/{video_id}/rating", {"value": value, "aspect": "overall"})
    return await _load_scene(ctx, video_id)


# ---- new tags, performers, studios and groups (typed in while editing a scene) -------------------------

_GENDER_OUT = {"MALE": "Male", "FEMALE": "Female", "TRANSGENDER_MALE": "Transgender Male",
               "TRANSGENDER_FEMALE": "Transgender Female", "INTERSEX": "Intersex", "NON_BINARY": "Non-Binary"}


def _create_body(ctx, input: dict, fields: dict[str, str], ignored: tuple[str, ...] = ()) -> dict:
    """Maps the given Stash input keys to Cove keys; anything else that is set is refused, not dropped."""
    if not ctx["cfg"].get("edit_metadata", True):
        raise filters.Unsupported("creating things (edit_metadata is off in the bridge config)")
    other = sorted(k for k, v in input.items() if k not in fields and k not in ignored and v not in (None, [], ""))
    if other:
        raise filters.Unsupported(f"setting {', '.join(other)} when creating through the bridge")
    body = {}
    for key, target in fields.items():
        value = input.get(key)
        if value in (None, ""):
            continue
        body[target] = _ids(value) if key.endswith("_ids") else _video_id(value) if key.endswith("_id") else value
    return body


@mutation.field("tagCreate")
@resolver
async def tag_create(ctx, info, input):
    cove: Cove = ctx["cove"]
    body = _create_body(ctx, input, {"name": "name", "sort_name": "sortName", "description": "description", "aliases": "aliases",
                                     "favorite": "favorite", "parent_ids": "parentIds", "child_ids": "childIds"}, ("ignore_auto_tag",))
    created = await cove.send("POST", "/api/tags", body)
    for key in ("tags", "tag-children"):
        cove._cache.pop(key, None)
    return await find_tag.__wrapped__(ctx, info, id=created["id"])


@mutation.field("performerCreate")
@resolver
async def performer_create(ctx, info, input):
    body = _create_body(ctx, input, {
        "name": "name", "disambiguation": "disambiguation", "urls": "urls", "birthdate": "birthdate", "death_date": "deathDate",
        "ethnicity": "ethnicity", "country": "country", "eye_color": "eyeColor", "hair_color": "hairColor", "height_cm": "heightCm",
        "weight": "weight", "measurements": "measurements", "fake_tits": "fakeTits", "penis_length": "penisLength",
        "career_start": "careerStart", "career_end": "careerEnd", "tattoos": "tattoos", "piercings": "piercings",
        "alias_list": "aliases", "favorite": "favorite", "rating100": "rating", "details": "details", "tag_ids": "tagIds",
    }, ("ignore_auto_tag", "gender", "circumcised"))
    if input.get("gender"):
        body["gender"] = _GENDER_OUT.get(input["gender"], input["gender"])
    if input.get("circumcised"):
        body["circumcised"] = str(input["circumcised"]).capitalize()
    created = await ctx["cove"].send("POST", "/api/performers", body)
    return await find_performer.__wrapped__(ctx, info, id=created["id"])


@mutation.field("studioCreate")
@resolver
async def studio_create(ctx, info, input):
    body = _create_body(ctx, input, {"name": "name", "urls": "urls", "parent_id": "parentId", "rating100": "rating",
                                     "favorite": "favorite", "details": "details", "aliases": "aliases", "tag_ids": "tagIds",
                                     "organized": "organized"}, ("ignore_auto_tag",))
    created = await ctx["cove"].send("POST", "/api/studios", body)
    return await find_studio.__wrapped__(ctx, info, id=created["id"])


@mutation.field("groupCreate")
@resolver
async def group_create(ctx, info, input):
    body = _create_body(ctx, input, {"name": "name", "aliases": "aliases", "date": "date", "rating100": "rating",
                                     "studio_id": "studioId", "director": "director", "synopsis": "description", "urls": "urls",
                                     "tag_ids": "tagIds"}, ("duration",))
    created = await ctx["cove"].send("POST", "/api/groups", body)
    return await find_group.__wrapped__(ctx, info, id=created["id"])


# ---- saving a filter from the TV ----------------------------------------------------------------------


@mutation.field("saveFilter")
@resolver
async def save_filter(ctx, info, input):
    """Stores the TV's filter as a Cove saved filter (so the Cove web UI shows it too)."""
    cove: Cove = ctx["cove"]
    mode, name = input.get("mode"), (input.get("name") or "").strip()
    if not name:
        raise GraphQLError("A saved filter needs a name")
    if str(input.get("id") or "").startswith("cove-"):
        raise filters.Unsupported("overwriting a row the bridge provides; save it under another name")
    kind = saved_filters.MODES.get(mode, (None, None))[1]
    carrier = (input.get("object_filter") or {}).get(saved_filters.CARRIER.get(kind or ""), {}) if kind else {}
    marker = str((carrier or {}).get("value") or "")
    opaque_base = None
    if marker.startswith(saved_filters.FEED_PREFIX):
        raise filters.Unsupported("saving a recommendations row as a filter")
    if marker.startswith(saved_filters.FILTER_PREFIX):
        opaque_base = await cove.get_or_none(f"/api/savedfilters/{_int_id(marker[len(saved_filters.FILTER_PREFIX):])}")
    body = saved_filters.to_cove(mode, name, input.get("find_filter"), input.get("object_filter"), opaque_base)
    filter_id = _int_id(input.get("id"))
    if filter_id is not None:
        saved = await cove.send("PUT", f"/api/savedfilters/{filter_id}", body)
    else:
        saved = await cove.send("POST", "/api/savedfilters", body)
    for key in [k for k in cove._cache if k.startswith("savedfilter")]:
        cove._cache.pop(key, None)
    return saved_filters.to_stash(saved, await _tag_labels(cove))


@mutation.field("destroySavedFilter")
@resolver
async def destroy_saved_filter(ctx, info, input):
    cove: Cove = ctx["cove"]
    filter_id = _int_id(input.get("id"))
    if filter_id is None:
        raise filters.Unsupported("deleting a row the bridge provides")
    await cove.send("DELETE", f"/api/savedfilters/{filter_id}")
    for key in [k for k in cove._cache if k.startswith("savedfilter")]:
        cove._cache.pop(key, None)
    return True


# ---- markers made on the TV: Cove "user" segments ------------------------------------------------------


async def _marker_changed(ctx, video_id: int) -> None:
    """After a write: forget the cached markers of that video and bring the index up to date."""
    cove: Cove = ctx["cove"]
    cove._cache.pop(f"markers:{video_id}", None)
    await markers.for_video(cove, video_id, ctx.get("marker_index"))


async def _one_marker(ctx, video_id: int, segment_id: int) -> dict | None:
    _, found = await _scene_with_markers(ctx, video_id)
    return next((m for m in found if m["id"] == str(segment_id)), None)


async def _own_segment(cove: Cove, marker_id) -> dict:
    """The Cove segment behind a marker id, if it is one a person made. AI markers are not editable here."""
    segment_id = _video_id(marker_id)
    if segment_id >= marker_index.ISSUED_FROM:  # an id the index issued: always an AI marker
        raise filters.Unsupported("changing a marker the AI tagger made (only markers made by hand can be edited)")
    segment = await cove.get_or_none(f"/api/segments/{segment_id}")
    if not segment or segment.get("hostType") != "video":
        raise GraphQLError(f"Marker {marker_id} no longer exists")
    if segment.get("sourceKey") != markers.USER_SOURCE:
        raise filters.Unsupported("changing a marker the AI tagger made (only markers made by hand can be edited)")
    return segment


@mutation.field("sceneMarkerCreate")
@resolver
async def scene_marker_create(ctx, info, input):
    cove: Cove = ctx["cove"]
    video_id = _video_id(input.get("scene_id"))
    body = {"startSec": float(input["seconds"]), "endSec": input.get("end_seconds"), "tagId": _video_id(input["primary_tag_id"]),
            "kind": "tag", "sourceKey": markers.USER_SOURCE, "title": input.get("title") or None}
    extra = [_video_id(t) for t in input.get("tag_ids") or []]
    if extra:
        body["payload"] = {"secondaryTagIds": extra}
    created = await cove.send("POST", f"/api/videos/{video_id}/segments", body)
    await _marker_changed(ctx, video_id)
    return await _one_marker(ctx, video_id, int(created["id"]))


@mutation.field("sceneMarkerUpdate")
@resolver
async def scene_marker_update(ctx, info, input):
    cove: Cove = ctx["cove"]
    segment = await _own_segment(cove, input.get("id"))
    video_id = int(segment["hostId"])
    body = {k: segment.get(k) for k in ("startSec", "endSec", "tagId", "kind", "refId", "payload", "sourceKey", "sourceRunId",
                                        "confidence", "title", "colorHint")}
    if input.get("seconds") is not None:
        body["startSec"] = float(input["seconds"])
    if "end_seconds" in input:
        body["endSec"] = input["end_seconds"]
    if input.get("primary_tag_id") is not None:
        body["tagId"] = _video_id(input["primary_tag_id"])
    if input.get("title") is not None:
        body["title"] = input["title"] or None
    await cove.send("PUT", f"/api/videos/{video_id}/segments/{segment['id']}", body)
    await _marker_changed(ctx, video_id)
    return await _one_marker(ctx, video_id, int(segment["id"]))


@mutation.field("sceneMarkerDestroy")
@resolver
async def scene_marker_destroy(ctx, info, id):
    cove: Cove = ctx["cove"]
    segment = await _own_segment(cove, id)
    await cove.send("DELETE", f"/api/videos/{segment['hostId']}/segments/{segment['id']}")
    await _marker_changed(ctx, int(segment["hostId"]))
    return True


# ---- operations other Stash clients and scripts use (the TV app does not) ------------------------------
# Older "all…" lists, the former name of groups ("movies"), lookups, wall and marker helpers, and the
# deprecated counter mutations. Each is a thin layer over a resolver above.


async def _everything(find, ctx, key: str, **kwargs) -> list[dict]:
    """All items of a find resolver, page by page (Cove caps a page)."""
    out: list[dict] = []
    for page in range(1, 500):
        res = await find.__wrapped__(ctx, EVERYTHING, filter={"per_page": 500, "page": page}, **kwargs)
        out += res[key]
        if not res[key] or len(out) >= res["count"]:
            break
    return out


@query.field("allScenes")
@resolver
async def all_scenes(ctx, info):
    return await _everything(find_scenes, ctx, "scenes")


@query.field("allPerformers")
@resolver
async def all_performers(ctx, info):
    return await _everything(find_performers, ctx, "performers")


@query.field("allStudios")
@resolver
async def all_studios(ctx, info):
    return await _everything(find_studios, ctx, "studios")


@query.field("allGalleries")
@resolver
async def all_galleries(ctx, info):
    return await _everything(find_galleries, ctx, "galleries")


@query.field("allImages")
@resolver
async def all_images(ctx, info):
    return await _everything(find_images, ctx, "images")


@query.field("allSceneMarkers")
@resolver
async def all_scene_markers(ctx, info):
    raise filters.Unsupported("allSceneMarkers (every marker with its scene in one answer); page through findSceneMarkers instead")


def _movie(group: dict | None) -> dict | None:
    """Stash's former name for a group, still in its schema."""
    if group is None:
        return None
    return {**group, "__typename": "Movie", "url": (group.get("urls") or [None])[0], "scenes": []}


@query.field("findMovie")
@resolver
async def find_movie(ctx, info, id):
    return _movie(await find_group.__wrapped__(ctx, info, id=id))


@query.field("findMovies")
@resolver
async def find_movies(ctx, info, movie_filter=None, filter=None, ids=None):
    count_only = "movies" not in selected(info)
    res = await find_groups.__wrapped__(ctx, EVERYTHING, group_filter=movie_filter,
                                        filter={**(filter or {}), "per_page": 0} if count_only else filter, ids=ids)
    return {"count": res["count"], "movies": [_movie(g) for g in res["groups"]]}


@query.field("allMovies")
@resolver
async def all_movies(ctx, info):
    return [_movie(g) for g in await _everything(find_groups, ctx, "groups")]


@query.field("findSceneByHash")
@resolver
async def find_scene_by_hash(ctx, info, input):
    cove: Cove = ctx["cove"]
    for kind, value in (("oshash", input.get("oshash")), ("md5", input.get("checksum"))):
        if value:
            res = await cove.post("/api/videos/find", {"findFilter": {"page": 1, "perPage": 1}, "objectFilter": {
                "fingerprintCriterion": {"type": kind, "value": value, "modifier": "equals"}}})
            if res.get("items"):
                return await _load_scene(ctx, res["items"][0]["id"])
    return None


@query.field("findScenesByPathRegex")
@resolver
async def find_scenes_by_path_regex(ctx, info, filter=None):
    find = dict(filter or {})
    pattern = find.pop("q", None)
    scene_filter = {"path": {"value": pattern, "modifier": "MATCHES_REGEX"}} if pattern else None
    return await find_scenes.__wrapped__(ctx, info, scene_filter=scene_filter, filter=find)


@query.field("sceneStreams")
@resolver
async def scene_streams(ctx, info, id=None):
    v = await ctx["cove"].video(_video_id(id))
    return ctx["urls"].scene_streams(v) if v else []


@query.field("sceneWall")
@resolver
async def scene_wall(ctx, info, q=None):
    find = {"q": q, "per_page": 80, "sort": f"random_{int(time.time())}"}
    return (await find_scenes.__wrapped__(ctx, EVERYTHING, filter=find))["scenes"]


@query.field("markerWall")
@resolver
async def marker_wall(ctx, info, q=None):
    index = ctx.get("marker_index")
    if index is None:
        return []
    _, rows = await asyncio.to_thread(lambda: index.find(text=q, sort=f"random_{int(time.time())}", limit=80))
    return await _marker_objects(ctx, rows)


@query.field("markerStrings")
@resolver
async def marker_strings(ctx, info, q=None, sort=None):
    index = ctx.get("marker_index")
    return await asyncio.to_thread(index.titles, q, sort == "count") if index is not None else []


@query.field("sceneMarkerTags")
@resolver
async def scene_marker_tags(ctx, info, scene_id):
    _, found = await _scene_with_markers(ctx, _video_id(scene_id))
    by_tag: dict[str, dict] = {}
    for m in found:
        by_tag.setdefault(m["primary_tag"]["id"], {"tag": m["primary_tag"], "scene_markers": []})["scene_markers"].append(m)
    return sorted(by_tag.values(), key=lambda entry: entry["tag"]["name"].lower())


@query.field("latestversion")
@resolver
async def latest_version(ctx, info):
    # There is no newer Stash to offer: the bridge always reports the version it emulates.
    return {"version": config.STASH_VERSION, "shorthash": "", "release_date": "", "url": ""}


@mutation.field("sceneResetActivity")
@resolver
async def scene_reset_activity(ctx, info, id, reset_resume=None, reset_duration=None):
    # Cove resets the resume position and the watched time together; Stash can reset either one.
    if not (reset_resume and reset_duration):
        raise filters.Unsupported("resetting only the resume position or only the play duration (Cove resets both together)")
    await ctx["cove"].send("POST", f"/api/videos/{_video_id(id)}/activity/reset")
    return True


@mutation.field("sceneMarkersDestroy")
@resolver
async def scene_markers_destroy(ctx, info, ids):
    cove: Cove = ctx["cove"]
    segments = [await _own_segment(cove, marker_id) for marker_id in _limited(ids, "ids", MAX_TIMES)]  # refuses AI markers before anything is deleted
    for segment in segments:
        await cove.send("DELETE", f"/api/videos/{segment['hostId']}/segments/{segment['id']}")
    for video_id in {int(s["hostId"]) for s in segments}:
        await _marker_changed(ctx, video_id)
    return True


BINDABLES = [query, mutation]
