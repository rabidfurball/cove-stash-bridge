"""Stash FindFilterType + per-type filter inputs -> Cove's findFilter / objectFilter / filterExpression.

Cove's filter model mirrors Stash's, so this is mostly renaming. A criterion with no Cove counterpart
raises Unsupported: a clear error beats a silently wrong list.
"""
import re


class Unsupported(Exception):
    pass


MODIFIER = {
    "EQUALS": "equals",
    "NOT_EQUALS": "notEquals",
    "GREATER_THAN": "greaterThan",
    "LESS_THAN": "lessThan",
    "IS_NULL": "isNull",
    "NOT_NULL": "notNull",
    "INCLUDES_ALL": "includesAll",
    "INCLUDES": "includes",
    "EXCLUDES": "excludes",
    "MATCHES_REGEX": "matchesRegex",
    "NOT_MATCHES_REGEX": "notMatchesRegex",
    "BETWEEN": "between",
    "NOT_BETWEEN": "notBetween",
}

RESOLUTION = {
    "VERY_LOW": 144, "LOW": 240, "R360P": 360, "STANDARD": 480, "WEB_HD": 540, "STANDARD_HD": 720,
    "FULL_HD": 1080, "QUAD_HD": 1440, "VR_HD": 1920, "FOUR_K": 2160, "FIVE_K": 2880, "SIX_K": 3384,
    "SEVEN_K": 4032, "EIGHT_K": 4320, "HUGE": 9999,
}  # fmt: skip

# ---- sorting ------------------------------------------------------------------------------------

_SAME = lambda *keys: {k: k for k in keys}  # noqa: E731

SORTS = {
    "scenes": {
        **_SAME("date", "title", "rating", "play_count", "last_played_at", "play_duration", "resume_time",
                "duration", "file_mod_time", "file_count", "path", "bitrate", "framerate", "tag_count",
                "performer_count", "performer_age", "studio", "code", "organized", "created_at", "updated_at",
                "perceptual_similarity"),
        "o_counter": "like_counter", "last_o_at": "last_like_at", "filesize": "file_size",
    },
    "performers": {
        **_SAME("name", "birthdate", "rating", "play_count", "last_played_at", "tag_count", "height", "weight",
                "measurements", "career_length", "created_at", "updated_at"),
        "scenes_count": "video_count", "images_count": "image_count", "galleries_count": "gallery_count",
        "o_counter": "like_counter", "last_o_at": "last_like_at",
    },
    "studios": {
        **_SAME("name", "rating", "child_count", "tag_count", "created_at", "updated_at"),
        "scenes_count": "video_count", "images_count": "image_count", "galleries_count": "gallery_count",
    },
    "tags": {
        **_SAME("name", "created_at", "updated_at"),
        "scenes_count": "video_count", "images_count": "image_count", "galleries_count": "gallery_count",
        "performers_count": "performer_count",
    },
    "groups": {**_SAME("name", "date", "rating", "created_at", "updated_at"), "scenes_count": "video_count"},
    "galleries": {
        **_SAME("date", "title", "path", "rating", "file_mod_time", "file_count", "tag_count", "performer_count",
                "created_at", "updated_at"),
        "images_count": "image_count",
    },
    "images": {
        **_SAME("title", "date", "rating", "path", "file_mod_time", "tag_count", "performer_count", "created_at"),
        "o_counter": "like_counter", "filesize": "file_size",
    },
}  # fmt: skip

MAX_PER_PAGE = {"scenes": 10000}


def find_filter(f: dict | None, kind: str, count_only: bool = False) -> dict:
    f = f or {}
    cap = MAX_PER_PAGE.get(kind, 1000)
    per_page = f.get("per_page")
    per_page = 25 if per_page is None else per_page
    if per_page < 0:  # Stash: -1 = everything
        per_page = cap
    out: dict = {"page": max(1, f.get("page") or 1), "perPage": 0 if count_only else min(per_page, cap)}
    if f.get("q"):
        out["q"] = f["q"]
    sort = f.get("sort")
    if sort:
        if sort.startswith("random"):
            out["sort"] = "random"
            digits = re.sub(r"\D", "", sort)
            if digits:
                out["seed"] = int(digits) % (2**31 - 1)
        elif sort in SORTS[kind]:
            out["sort"] = SORTS[kind][sort]
        # An unknown sort key falls back to Cove's default order rather than failing the page.
    if f.get("direction"):
        out["direction"] = "desc" if f["direction"] == "DESC" else "asc"
    return out


# ---- criteria -----------------------------------------------------------------------------------


def _mod(c: dict, default: str = "EQUALS") -> str:
    return MODIFIER[c.get("modifier") or default]


def _int(c: dict) -> dict:
    out = {"value": int(c.get("value") or 0), "modifier": _mod(c)}
    if c.get("value2") is not None:
        out["value2"] = int(c["value2"])
    return out


def _str(c: dict) -> dict:
    return {"value": c.get("value") or "", "modifier": _mod(c)}


def _date(c: dict) -> dict:
    out = {"value": c.get("value") or "", "modifier": _mod(c)}
    if c.get("value2"):
        out["value2"] = c["value2"]
    return out


def _multi(c: dict) -> dict:
    out = {"value": [int(x) for x in c.get("value") or []], "modifier": _mod(c, "INCLUDES")}
    if c.get("excludes"):
        out["excludes"] = [int(x) for x in c["excludes"]]
    if c.get("depth") is not None:
        out["depth"] = int(c["depth"])
    return out


def _bool(v) -> dict:
    if isinstance(v, str):
        v = v.lower() == "true"
    return {"value": bool(v)}


def _resolution(c: dict) -> dict:
    return {"value": RESOLUTION[c["value"]], "modifier": _mod(c)}


def _orientation(c: dict) -> dict:
    values = c.get("value") or []
    if len(values) != 1:
        raise Unsupported("orientation with several values")
    return {"value": values[0].lower(), "modifier": "equals"}


def _gender(c: dict) -> dict:
    value = c.get("value") or (c.get("value_list") or [None])[0]
    return {"value": (value or "").replace("_", " ").title(), "modifier": _mod(c)}


def _remote_id(c: dict) -> dict:
    """Stash's stash-box id criterion -> Cove's remote-id criteria (endpoint and id are separate there)."""
    modifier = c.get("modifier") or "EQUALS"
    wanted = [i for i in ([c.get("stash_id")] + list(c.get("stash_ids") or [])) if i]
    if modifier in ("IS_NULL", "NOT_NULL"):
        return {"remoteIdCriterion": {"value": c.get("endpoint") or "", "modifier": MODIFIER[modifier]}}
    if modifier not in ("EQUALS", "NOT_EQUALS", "INCLUDES", "EXCLUDES") or len(wanted) != 1:
        raise Unsupported("a stash id filter other than one id that equals / does not equal")
    out = {"remoteIdValueCriterion": {"value": wanted[0], "modifier": "equals" if modifier in ("EQUALS", "INCLUDES") else "notEquals"}}
    if c.get("endpoint"):
        out["remoteIdCriterion"] = {"value": c["endpoint"], "modifier": "equals"}
    return out


KINDS = {
    "int": _int, "str": _str, "date": _date, "multi": _multi, "bool": _bool,
    "resolution": _resolution, "orientation": _orientation, "gender": _gender,
}  # fmt: skip


def _table(**groups) -> dict[str, tuple[str, str]]:
    """{'int': {'stash_name': 'coveName', ...}} -> {'stash_name': ('coveName', 'int')}"""
    out = {}
    for kind, names in groups.items():
        for stash, cove in names.items():
            out[stash] = (cove, kind)
    return out


def _crit(*names) -> dict[str, str]:
    """snake_case Stash names whose Cove name is the camelCase form + 'Criterion'."""
    out = {}
    for n in names:
        head, *rest = n.split("_")
        out[n] = head + "".join(p.title() for p in rest) + "Criterion"
    return out


TABLES = {
    "scenes": _table(
        str=_crit("title", "code", "details", "director", "url", "path", "video_codec", "audio_codec", "captions"),
        int={**_crit("play_count", "play_duration", "resume_time", "duration", "file_count", "tag_count",
                     "performer_count", "performer_age"),
             "rating100": "ratingCriterion", "o_counter": "likeCounterCriterion"},
        bool={"organized": "organizedCriterion", "performer_favorite": "performerFavoriteCriterion",
              "has_markers": "hasSegmentsCriterion"},
        multi={**_crit("tags", "performers", "studios", "groups", "galleries", "performer_tags"),
               "movies": "groupsCriterion"},
        date={**_crit("date", "created_at", "updated_at", "last_played_at")},
        resolution={"resolution": "resolutionCriterion"},
        orientation={"orientation": "orientationCriterion"},
    ),
    "performers": _table(
        str={**_crit("name", "ethnicity", "eye_color", "hair_color", "measurements", "details", "aliases",
                     "piercings", "url", "disambiguation"), "tattoos": "tattooCriterion"},
        int={**_crit("age", "weight", "tag_count", "play_count", "image_count", "gallery_count"),
             "rating100": "ratingCriterion", "scene_count": "videoCountCriterion",
             "o_counter": "likeCounterCriterion", "height_cm": "heightCriterion"},
        bool={"filter_favorites": "favoriteCriterion"},
        multi=_crit("tags", "studios", "groups"),
        date=_crit("birthdate", "death_date", "created_at", "updated_at"),
        gender={"gender": "genderCriterion"},
    ),
    "studios": _table(
        str=_crit("name", "details", "aliases", "url"),
        int={**_crit("image_count", "gallery_count", "child_count", "tag_count"),
             "rating100": "ratingCriterion", "scene_count": "videoCountCriterion"},
        bool={"favorite": "favoriteCriterion"},
        multi=_crit("parents", "tags"),
        date=_crit("created_at", "updated_at"),
    ),
    "tags": _table(
        str=_crit("name", "aliases", "description", "sort_name"),
        int={**_crit("performer_count", "image_count", "gallery_count", "studio_count", "parent_count", "child_count"),
             "scene_count": "videoCountCriterion"},
        bool={"favorite": "favoriteCriterion"},
        multi=_crit("parents", "children"),
        date=_crit("created_at", "updated_at"),
    ),
    "groups": _table(
        str=_crit("name", "director", "synopsis", "url"),
        int={**_crit("duration", "tag_count", "sub_group_count", "containing_group_count"),
             "rating100": "ratingCriterion"},
        multi=_crit("studios", "tags", "performers"),
        date=_crit("date", "created_at", "updated_at"),
    ),
    "galleries": _table(
        str=_crit("title", "details", "code", "photographer", "path", "url"),
        int={**_crit("image_count", "file_count", "tag_count", "performer_count", "performer_age"),
             "rating100": "ratingCriterion"},
        bool={"organized": "organizedCriterion", "performer_favorite": "performerFavoriteCriterion"},
        multi={**_crit("tags", "performers", "studios", "performer_tags"), "scenes": "videosCriterion"},
        date=_crit("date", "created_at", "updated_at"),
    ),
    "images": _table(
        str=_crit("title", "details", "code", "photographer", "path", "url"),
        int={**_crit("file_count", "tag_count", "performer_count", "performer_age"),
             "rating100": "ratingCriterion", "o_counter": "likeCounterCriterion"},
        bool={"organized": "organizedCriterion", "performer_favorite": "performerFavoriteCriterion"},
        multi=_crit("tags", "performers", "studios", "galleries", "performer_tags"),
        date=_crit("date", "created_at", "updated_at"),
        resolution={"resolution": "resolutionCriterion"},
        orientation={"orientation": "orientationCriterion"},
    ),
}  # fmt: skip

# Stash is_missing: {scene field name -> Cove criterion that says "has none"}
_MISSING = {
    "title": ("titleCriterion", {"value": "", "modifier": "isNull"}),
    "date": ("dateCriterion", {"value": "", "modifier": "isNull"}),
    "studio": ("studiosCriterion", {"value": [], "modifier": "isNull"}),
    "performers": ("performerCountCriterion", {"value": 0, "modifier": "equals"}),
    "tags": ("tagCountCriterion", {"value": 0, "modifier": "equals"}),
    "galleries": ("galleriesCriterion", {"value": [], "modifier": "isNull"}),
    "group": ("groupsCriterion", {"value": [], "modifier": "isNull"}),
    "movie": ("groupsCriterion", {"value": [], "modifier": "isNull"}),
}

_NESTED = ("AND", "OR", "NOT")
# Filter inputs that reach across to another type. Handled by the resolvers that can, refused otherwise.
RELATED = {"scenes_filter", "scene_filter", "performers_filter", "studios_filter", "tags_filter", "groups_filter",
           "galleries_filter", "images_filter", "markers_filter", "files_filter"}  # fmt: skip


def leaf(kind: str, f: dict) -> tuple[dict, list[dict]]:
    """One level of a Stash filter -> (Cove filter, [Cove filters that must NOT match])."""
    table = TABLES[kind]
    out: dict = {}
    negated: list[dict] = []
    for key, value in f.items():
        if value is None or key in _NESTED:
            continue
        if key == "id":
            ids = [int(value["value"])]
            modifier = value.get("modifier") or "EQUALS"
            if modifier == "EQUALS":
                out["ids"] = ids
            elif modifier == "NOT_EQUALS":
                negated.append({"ids": ids})
            else:
                raise Unsupported(f"id with modifier {modifier}")
        elif key == "is_missing":
            if kind != "scenes" or value not in _MISSING:
                raise Unsupported(f"is_missing '{value}'")
            cove_key, criterion = _MISSING[value]
            out[cove_key] = criterion
        elif key in ("stash_id_endpoint", "stash_ids_endpoint") and kind in ("scenes", "performers", "studios"):
            out.update(_remote_id(value))
        elif key in table:
            cove_key, crit_kind = table[key]
            out[cove_key] = KINDS[crit_kind](value)
        else:
            raise Unsupported(f"filter '{key}' on {kind}")
    return out, negated


def _node(kind: str, f: dict) -> dict:
    """A Stash filter (with AND / OR / NOT nesting) as a Cove expression node: {'filter'} or {'group'}."""
    own, negated = leaf(kind, f)
    children: list[dict] = [{"filter": own}] if own else []
    children += [{"group": {"operator": "not", "children": [{"filter": n}]}} for n in negated]
    node = children[0] if len(children) == 1 else {"group": {"operator": "and", "children": children}}
    for op in _NESTED:
        if f.get(op):
            sub = _node(kind, f[op])
            if op == "NOT":
                sub = {"group": {"operator": "not", "children": [sub]}}
            if "group" in node and not node["group"]["children"]:
                node = sub
            else:
                node = {"group": {"operator": "or" if op == "OR" else "and", "children": [node, sub]}}
    return node


def query(kind: str, object_filter: dict | None, find: dict | None, ids=None, count_only: bool = False) -> dict:
    """The body for Cove's POST /api/<kind>/find."""
    body: dict = {"findFilter": find_filter(find, kind, count_only)}
    node = _node(kind, object_filter or {})
    if "filter" in node:
        body["objectFilter"] = node["filter"]
    elif node["group"]["children"]:
        body["filterExpression"] = node["group"]
    if ids:
        if "filterExpression" in body:
            body["filterExpression"] = {
                "operator": "and",
                "children": [{"filter": {"ids": [int(i) for i in ids]}}, {"group": body["filterExpression"]}],
            }
        else:
            body.setdefault("objectFilter", {})["ids"] = [int(i) for i in ids]
        if not count_only and (find or {}).get("per_page") is None:
            # no page size asked for: a list of ids means "these", all of them
            body["findFilter"]["perPage"] = max(body["findFilter"]["perPage"], len(ids))
    return body
