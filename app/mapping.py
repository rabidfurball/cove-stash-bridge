"""Cove DTOs -> the shapes Stash's GraphQL types expect (plain dicts keyed by Stash field names).

Anything a Stash type declares non-null and that is missing here is zero-filled by schema.py, so these
functions only set what Cove actually knows.
"""
import re
from urllib.parse import quote

EPOCH = "1970-01-01T00:00:00Z"
_DATE = re.compile(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$")
_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?$")
INT32_MAX = 2**31 - 1


def clean_date(value) -> str | None:
    """Stash dates are yyyy, yyyy-MM or yyyy-MM-dd. The app's parser throws on a month or day of 00."""
    if not value or not isinstance(value, str):
        return None
    m = _DATE.match(value[:10])
    if not m:
        return None
    year, month, day = m.groups()
    if month is not None and not 1 <= int(month) <= 12:
        return year
    if day is not None and not 1 <= int(day) <= 31:
        return f"{year}-{month}"
    return m.group(0)


def clean_time(value) -> str:
    """RFC 3339 to the second, always with a zone."""
    if not value or not isinstance(value, str):
        return EPOCH
    m = _TIME.match(value)
    if not m:
        return EPOCH
    return m.group(1) + (m.group(2) or "Z")


def _stamp(value) -> str:
    """Short cache-buster taken from an updatedAt value."""
    return re.sub(r"\D", "", str(value or ""))[:14] or "0"


def _enum(value, allowed: set[str]) -> str | None:
    if not value:
        return None
    name = re.sub(r"[^A-Z]+", "_", str(value).upper()).strip("_")
    return name if name in allowed else None


# tag id -> number of markers, kept current by the marker index (marker_index.py)
marker_counts: dict[int, int] = {}

GENDERS = {"MALE", "FEMALE", "TRANSGENDER_MALE", "TRANSGENDER_FEMALE", "INTERSEX", "NON_BINARY"}


class Urls:
    """Every media URL lives under the bridge's own root: the app only sends its key there."""

    def __init__(self, root: str, key: str):
        self.root = root.rstrip("/")
        self.key = quote(key, safe="")

    def _stream(self, scene_id, suffix: str, extra: str = "") -> str:
        # Stash puts the key in stream URLs (the app's mpv player sends no headers); same here.
        return f"{self.root}/scene/{scene_id}/stream{suffix}?apikey={self.key}{extra}"

    def scene_paths(self, v: dict) -> dict:
        i = v["id"]
        return {
            "screenshot": f"{self.root}/scene/{i}/screenshot?t={_stamp(v.get('updatedAt'))}",
            "preview": f"{self.root}/scene/{i}/preview",
            "stream": self._stream(i, ""),
            "webp": None,
            "vtt": f"{self.root}/scene/{i}_thumbs.vtt",
            "sprite": f"{self.root}/scene/{i}_sprite.jpg",
            "funscript": None,
            "interactive_heatmap": None,
            "caption": f"{self.root}/scene/{i}/caption",
        }

    def scene_streams(self, v: dict) -> list[dict]:
        i = v["id"]
        # The app looks streams up by these exact labels and crashes when the one it wants is missing.
        # DASH and WEBM have no Cove source: their endpoints answer 404, which the app shows as an error.
        return [
            {"url": self._stream(i, ""), "mime_type": "video/mp4", "label": "Direct stream"},
            {"url": self._stream(i, ".m3u8"), "mime_type": "application/vnd.apple.mpegurl", "label": "HLS"},
            {"url": self._stream(i, ".mp4"), "mime_type": "video/mp4", "label": "MP4"},
            {"url": self._stream(i, ".mpd"), "mime_type": "application/dash+xml", "label": "DASH"},
            {"url": self._stream(i, ".webm"), "mime_type": "video/webm", "label": "WEBM"},
        ]

    def image(self, kind: str, entity_id, has_image, updated=None, part: str = "image") -> str:
        url = f"{self.root}/{kind}/{entity_id}/{part}?t={_stamp(updated)}"
        # "default=true" is how Stash marks a placeholder; the app then draws its own.
        return url if has_image else url + "&default=true"


# ---- files --------------------------------------------------------------------------------------

# The app decides direct play from the container name and knows only ffprobe-style names (as Stash reports
# them). Cove reports the file extension for files it scanned itself ("mkv") and Stash's name for imported
# ones ("matroska"); without this, a Cove-scanned MKV would be transcoded for no reason.
CONTAINER = {"mkv": "matroska", "mka": "matroska", "m4v": "mp4", "ts": "mpegts", "m2ts": "mpegts", "mts": "mpegts",
             "mpg": "mpeg", "qt": "mov", "asf": "wmv"}



def video_file(f: dict, v: dict) -> dict:
    return {
        "__typename": "VideoFile",
        "id": str(f["id"]),
        # Cove hides the full path from tokens without files.read; the file name is enough for the app.
        "path": f.get("path") or f.get("basename") or "",
        "basename": f.get("basename") or "",
        "size": int(f.get("size") or 0),
        "mod_time": clean_time(v.get("updatedAt")),
        "duration": float(f.get("duration") or 0),
        "video_codec": f.get("videoCodec") or "",
        "audio_codec": f.get("audioCodec") or "",
        "format": CONTAINER.get((f.get("format") or "").lower(), f.get("format") or ""),
        "width": int(f.get("width") or 0),
        "height": int(f.get("height") or 0),
        "frame_rate": float(f.get("frameRate") or 0),
        "bit_rate": min(int(f.get("bitRate") or 0), INT32_MAX),
        "fingerprints": [
            {"type": fp.get("type") or "", "value": str(fp.get("value") or "")} for fp in f.get("fingerprints") or []
        ],
        "created_at": clean_time(v.get("createdAt")),
        "updated_at": clean_time(v.get("updatedAt")),
    }


def _ordered_files(v: dict) -> list[dict]:
    files = list(v.get("files") or [])
    primary = v.get("primaryFileId")
    files.sort(key=lambda f: 0 if f.get("id") == primary else 1)
    return files


# ---- tags ---------------------------------------------------------------------------------------


def tag(t: dict, urls: Urls) -> dict:
    """From a Cove TagListDto / TagDetailDto / TagDto (whatever is at hand)."""
    has_image = t.get("hasImage", bool(t.get("imagePath")))
    return {
        "__typename": "Tag",
        "id": str(t["id"]),
        "name": t.get("name") or "",
        "sort_name": t.get("sortName"),
        "description": t.get("description"),
        "aliases": list(t.get("aliases") or []),
        "favorite": bool(t.get("favorite")),
        "image_path": urls.image("tag", t["id"], has_image),
        "scene_count": int(t.get("videoCount") or 0),
        "performer_count": int(t.get("performerCount") or 0),
        "image_count": int(t.get("imageCount") or 0),
        "gallery_count": int(t.get("galleryCount") or 0),
        "studio_count": int(t.get("studioCount") or 0),
        "group_count": int(t.get("groupCount") or 0),
        "scene_marker_count": marker_counts.get(int(t["id"]), 0),
        "parents": [tag(p, urls) for p in t.get("parents") or []],
        "children": [tag(c, urls) for c in t.get("children") or []],
        "parent_count": len(t.get("parents") or []),
        "child_count": len(t.get("children") or []),
        "created_at": clean_time(t.get("createdAt")),
        "updated_at": clean_time(t.get("updatedAt")),
    }


def tags_from_ids(ids, tags_by_id: dict[int, dict], urls: Urls) -> list[dict]:
    return [tag(tags_by_id[int(i)], urls) for i in ids or [] if int(i) in tags_by_id]


# ---- performers, studios, groups, galleries -----------------------------------------------------


def performer(p: dict, urls: Urls, eng: dict | None = None, tags_by_id: dict | None = None) -> dict:
    """From a PerformerDto or the shorter PerformerSummaryDto."""
    # Cove stores full dates (2006-01-01); Stash shows career years.
    start = (clean_date(p.get("careerStart")) or "")[:4] or None
    end = (clean_date(p.get("careerEnd")) or "")[:4] or None
    career = " - ".join(x for x in (start, end) if x) or None
    tag_dtos = p.get("tags") or []
    return {
        "__typename": "Performer",
        "id": str(p["id"]),
        "name": p.get("name") or "",
        "disambiguation": p.get("disambiguation"),
        "urls": list(p.get("urls") or []),
        "gender": _enum(p.get("gender"), GENDERS),
        "birthdate": clean_date(p.get("birthdate")),
        "death_date": clean_date(p.get("deathDate")),
        "ethnicity": p.get("ethnicity"),
        "country": p.get("country"),
        "eye_color": p.get("eyeColor"),
        "hair_color": p.get("hairColor"),
        "height_cm": p.get("heightCm"),
        "weight": p.get("weight"),
        "measurements": p.get("measurements"),
        "fake_tits": p.get("fakeTits"),
        "penis_length": p.get("penisLength"),
        "circumcised": _enum(p.get("circumcised"), {"CUT", "UNCUT"}),
        "career_length": career,
        "career_start": start,
        "career_end": end,
        "tattoos": p.get("tattoos"),
        "piercings": p.get("piercings"),
        "alias_list": list(p.get("aliases") or []),
        "favorite": bool(p.get("favorite")),
        "details": p.get("details"),
        "image_path": urls.image("performer", p["id"], bool(p.get("imagePath")), p.get("updatedAt")),
        "scene_count": int(p.get("videoCount") or 0),
        "image_count": int(p.get("imageCount") or 0),
        "gallery_count": int(p.get("galleryCount") or 0),
        "group_count": int(p.get("groupCount") or 0),
        "o_counter": p.get("likeCount"),
        "rating100": (eng or {}).get("rating"),
        "tags": [tag(t, urls) for t in tag_dtos],
        "custom_fields": p.get("customFields") or {},
        "created_at": clean_time(p.get("createdAt")),
        "updated_at": clean_time(p.get("updatedAt")),
    }


def studio(s: dict, urls: Urls, children: list[dict] | None = None, eng: dict | None = None) -> dict:
    parent = None
    if s.get("parentId"):
        parent = {
            "__typename": "Studio",
            "id": str(s["parentId"]),
            "name": s.get("parentName") or "",
            "url": None,
            "image_path": urls.image("studio", s["parentId"], True),
        }
    site_urls = list(s.get("urls") or [])
    return {
        "__typename": "Studio",
        "id": str(s["id"]),
        "name": s.get("name") or "",
        "url": site_urls[0] if site_urls else None,
        "urls": site_urls,
        "parent_studio": parent,
        "child_studios": [studio(c, urls) for c in children or []],
        "aliases": list(s.get("aliases") or []),
        "tags": [tag(t, urls) for t in s.get("tags") or []],
        "ignore_auto_tag": False,
        "organized": bool(s.get("organized")),
        "favorite": bool(s.get("favorite")),
        "details": s.get("details"),
        "image_path": urls.image("studio", s["id"], bool(s.get("imagePath")), s.get("updatedAt")),
        "scene_count": int(s.get("videoCount") or 0),
        "image_count": int(s.get("imageCount") or 0),
        "gallery_count": int(s.get("galleryCount") or 0),
        "performer_count": int(s.get("performerCount") or 0),
        "group_count": int(s.get("groupCount") or 0),
        "rating100": (eng or {}).get("rating"),
        "o_counter": None,
        "created_at": clean_time(s.get("createdAt")),
        "updated_at": clean_time(s.get("updatedAt")),
    }


def studio_stub(studio_id, name, urls: Urls) -> dict | None:
    if not studio_id:
        return None
    return {
        "__typename": "Studio",
        "id": str(studio_id),
        "name": name or "",
        "image_path": urls.image("studio", studio_id, True),
    }


def group(g: dict, urls: Urls) -> dict:
    return {
        "__typename": "Group",
        "id": str(g["id"]),
        "name": g.get("name") or "",
        "aliases": g.get("aliases"),
        "date": clean_date(g.get("date")),
        "duration": None,
        "rating100": None,
        "synopsis": g.get("description"),
        "director": g.get("director"),
        "urls": list(g.get("urls") or []),
        "studio": studio_stub(g.get("studioId"), g.get("studioName"), urls),
        "tags": [tag(t, urls) for t in g.get("tags") or []],
        "containing_groups": [],
        "sub_groups": [],
        "sub_group_count": int(g.get("subGroupCount") or 0),
        "scene_count": int(g.get("videoCount") or 0),
        "performer_count": int(g.get("performerCount") or 0),
        "o_counter": None,
        "front_image_path": urls.image("group", g["id"], bool(g.get("frontImagePath")), g.get("updatedAt"), "frontimage"),
        "back_image_path": urls.image("group", g["id"], bool(g.get("backImagePath")), g.get("updatedAt"), "backimage"),
        "created_at": clean_time(g.get("createdAt")),
        "updated_at": clean_time(g.get("updatedAt")),
    }


def gallery(g: dict, urls: Urls) -> dict:
    folder = None
    if g.get("folderPath"):
        folder = {"id": "0", "path": g["folderPath"], "basename": g["folderPath"].rstrip("/").rsplit("/", 1)[-1]}
    files = [
        {"id": str(f.get("id", 0)), "path": f.get("path") or f.get("basename") or "", "basename": f.get("basename") or ""}
        for f in g.get("files") or []
    ]
    return {
        "__typename": "Gallery",
        "id": str(g["id"]),
        "title": g.get("title") or g.get("displayName"),
        "code": g.get("code"),
        "urls": list(g.get("urls") or []),
        "date": clean_date(g.get("date")),
        "details": g.get("details"),
        "photographer": g.get("photographer"),
        "rating100": None,
        "organized": bool(g.get("organized")),
        "files": files,
        "folder": folder,
        "scenes": [{"__typename": "Scene", "id": str(i)} for i in g.get("videoIds") or []],
        "studio": studio_stub(g.get("studioId"), g.get("studioName"), urls),
        "image_count": int(g.get("imageCount") or 0),
        "tags": [tag(t, urls) for t in g.get("tags") or []],
        "performers": [performer(p, urls) for p in g.get("performers") or []],
        "paths": {"cover": urls.image("gallery", g["id"], bool(g.get("coverPath")), g.get("updatedAt"), "cover"), "preview": ""},
        "created_at": clean_time(g.get("createdAt")),
        "updated_at": clean_time(g.get("updatedAt")),
    }


# ---- scenes -------------------------------------------------------------------------------------


def scene(v: dict, urls: Urls, eng: dict | None, tags_by_id: dict[int, dict], full: dict | None = None,
          marker_rows: list[dict] | None = None) -> dict:
    """A Cove video as a Stash scene.

    `full` carries what only the single-scene page needs: {"studio": StudioDto, "groups": {id: GroupDto}}.
    """
    eng = eng or {}
    files = _ordered_files(v)
    captions = [
        {"language_code": c.get("languageCode") or "00", "caption_type": c.get("captionType") or "vtt"}
        for c in (files[0].get("captions") if files else None) or []
    ]
    tag_ids = v.get("tagIds") or [t["id"] for t in v.get("tags") or []]
    full = full or {}
    studio_obj = (
        studio(full["studio"], urls, full.get("studio_children"))
        if full.get("studio")
        else studio_stub(v.get("studioId"), v.get("studioName"), urls)
    )
    groups = []
    for g in v.get("groups") or []:
        dto = (full.get("groups") or {}).get(g["id"])
        groups.append(
            {
                "group": group(dto, urls) if dto else {"__typename": "Group", "id": str(g["id"]), "name": g.get("name") or ""},
                "scene_index": g.get("videoIndex"),
            }
        )
    return {
        "__typename": "Scene",
        "id": str(v["id"]),
        "title": v.get("title"),
        "code": v.get("code"),
        "details": v.get("details"),
        "director": v.get("director"),
        "urls": list(v.get("urls") or []),
        "date": clean_date(v.get("date")),
        "organized": bool(v.get("organized")),
        "interactive": False,
        "interactive_speed": None,
        "rating100": eng.get("rating"),
        "o_counter": int(eng.get("likeCount") or 0),
        "play_count": int(eng.get("playCount") or 0),
        "play_duration": float(eng.get("playDuration") or 0),
        "resume_time": float(eng.get("resumeTime") or 0),
        "last_played_at": clean_time(eng["lastPlayedAt"]) if eng.get("lastPlayedAt") else None,
        "play_history": [],
        "o_history": [],
        "created_at": clean_time(v.get("createdAt")),
        "updated_at": clean_time(v.get("updatedAt")),
        "files": [video_file(f, v) for f in files],
        "paths": urls.scene_paths(v),
        "sceneStreams": urls.scene_streams(v),
        "captions": captions or None,
        # Lists leave this empty (one Cove call per scene would be needed); the scene page fills it.
        "scene_markers": [marker(m, None, urls, tags_by_id) for m in marker_rows or []],
        "galleries": [
            {"__typename": "Gallery", "id": str(g["id"]), "title": g.get("title"), "date": clean_date(g.get("date"))}
            for g in v.get("galleries") or []
        ],
        "studio": studio_obj,
        "groups": groups,
        "tags": tags_from_ids(tag_ids, tags_by_id, urls),
        "performers": [performer(p, urls) for p in v.get("performers") or []],
        "stash_ids": [
            {"endpoint": r.get("endpoint") or "", "stash_id": r.get("remoteId") or "", "updated_at": EPOCH}
            for r in v.get("remoteIds") or []
        ],
        "custom_fields": v.get("customFields") or {},
    }


def image(i: dict, urls: Urls, eng: dict | None, tags_by_id: dict[int, dict]) -> dict:
    eng = eng or {}
    files = [
        {
            "__typename": "ImageFile",  # the app's selection is a union: without the type name it cannot read it
            "id": str(f["id"]),
            "path": f.get("path") or f.get("basename") or "",
            "basename": f.get("basename") or "",
            "size": int(f.get("size") or 0),
            "format": f.get("format") or "",
            "width": int(f.get("width") or 0),
            "height": int(f.get("height") or 0),
            "mod_time": clean_time(i.get("updatedAt")),
            "created_at": clean_time(i.get("createdAt")),
            "updated_at": clean_time(i.get("updatedAt")),
            "fingerprints": [],
        }
        for f in i.get("files") or []
    ] or [{"__typename": "ImageFile", "id": "0", "path": "", "basename": ""}]  # the app reads the first entry unguarded
    stamp = _stamp(i.get("updatedAt"))
    tag_ids = i.get("tagIds") or [t["id"] for t in i.get("tags") or []]
    return {
        "__typename": "Image",
        "id": str(i["id"]),
        "title": i.get("title"),
        "code": i.get("code"),
        "details": i.get("details"),
        "photographer": i.get("photographer"),
        "urls": list(i.get("urls") or []),
        "date": clean_date(i.get("date")),
        "organized": bool(i.get("organized")),
        "rating100": eng.get("rating"),
        "o_counter": int(eng.get("likeCount") or 0),
        "created_at": clean_time(i.get("createdAt")),
        "updated_at": clean_time(i.get("updatedAt")),
        "visual_files": files,
        "files": files,
        "paths": {
            "thumbnail": f"{urls.root}/image/{i['id']}/thumbnail?t={stamp}",
            "preview": None,
            "image": f"{urls.root}/image/{i['id']}/image?t={stamp}",
        },
        "galleries": [{"__typename": "Gallery", "id": str(g)} for g in i.get("galleryIds") or []],
        "studio": studio_stub(i.get("studioId"), i.get("studioName"), urls),
        "tags": tags_from_ids(tag_ids, tags_by_id, urls),
        "performers": [performer(p, urls) for p in i.get("performers") or []],
        "custom_fields": i.get("customFields") or {},
    }


def marker(m: dict, scene_obj: dict | None, urls: Urls, tags_by_id: dict[int, dict]) -> dict:
    """A merged marker row (markers.py) as a Stash SceneMarker. Ids: see marker_index.py."""
    tag_dto = tags_by_id.get(int(m["tag_id"])) or {"id": m["tag_id"], "name": m["tag_name"]}
    return {
        "__typename": "SceneMarker",
        "id": str(m["id"]),
        "title": m.get("title") or m.get("tag_name") or "",
        "seconds": float(m["seconds"]),
        "end_seconds": m.get("end_seconds"),
        # Cove has no per-marker clips; the app only uses these for a focus preview.
        "stream": "",
        "preview": "",
        # the stamp makes the TV fetch the picture again when a re-tag moves the marker
        "screenshot": f"{urls.root}/marker/{m['id']}/screenshot?t={int(float(m['seconds']) * 10)}",
        "primary_tag": tag(tag_dto, urls),
        "tags": [],
        "scene": scene_obj or {},
        "created_at": clean_time(m.get("created_at")),
        "updated_at": clean_time(m.get("updated_at")),
    }


def stats(s: dict) -> dict:
    return {
        "scene_count": int(s.get("videoCount") or 0),
        "scenes_size": float(s.get("videoFileSize") or 0),
        "scenes_duration": float(s.get("videoDuration") or 0),
        "image_count": int(s.get("imageCount") or 0),
        "images_size": float(s.get("imageFileSize") or 0),
        "gallery_count": int(s.get("galleryCount") or 0),
        "performer_count": int(s.get("performerCount") or 0),
        "studio_count": int(s.get("studioCount") or 0),
        "group_count": int(s.get("groupCount") or 0),
        "movie_count": int(s.get("groupCount") or 0),
        "tag_count": int(s.get("tagCount") or 0),
        "total_o_count": int(s.get("totalLikes") or 0),
        "total_play_duration": float(s.get("totalPlayDuration") or 0),
        "total_play_count": int(s.get("videoPlayCount") or 0),
        "scenes_played": int(s.get("videoCompleteCount") or 0),
    }
