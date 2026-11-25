"""Saved filters and Cove-only rows, as Stash saved filters.

The TV shows Cove's own saved filters (the ones its web UI shows). The app parses a saved filter's
`object_filter` in the JSON form Stash's web UI stores (not the GraphQL input form), turns it into filter
inputs and sends those back with every list request. So:

* A Cove filter made only of criteria Stash also has is translated criterion by criterion.
* Anything else (Cove-only criteria, or something this table does not know) is passed as one opaque criterion
  the app sends back unchanged: `url EQUALS "cove:filter/<id>"` (tags: `sort_name`). The bridge recognises it
  and runs Cove's stored filter as it is. The TV shows "URL equals cove:filter/…" for such a filter.
* Rows that are not filters at all (recommendations) use the same trick: `url EQUALS "cove:feed/<recommender>"`.
"""
import json

from . import filters

MODES = {  # Stash FilterMode -> (Cove saved-filter mode, table in filters.TABLES)
    "SCENES": ("videos", "scenes"), "PERFORMERS": ("performers", "performers"), "STUDIOS": ("studios", "studios"),
    "TAGS": ("tags", "tags"), "GROUPS": ("groups", "groups"), "GALLERIES": ("galleries", "galleries"),
    "IMAGES": ("images", "images"), "SCENE_MARKERS": ("segments", None),
}  # fmt: skip
STASH_MODE = {cove: stash for stash, (cove, _) in MODES.items()}
CARRIER = {"scenes": "url", "performers": "url", "studios": "url", "groups": "url", "galleries": "url", "images": "url",
           "tags": "sort_name"}
FILTER_PREFIX, FEED_PREFIX = "cove:filter/", "cove:feed/"
RANK_SORT = "cove_rank"  # an unknown sort key: the app passes it through untouched (never name one "random…")

_UPPER = {cove: stash for stash, cove in filters.MODIFIER.items()}
_REVERSE = {kind: {cove: (stash, crit) for stash, (cove, crit) in table.items() if stash != "movies"}
            for kind, table in filters.TABLES.items()}
_REVERSE_SORT = {kind: {cove: stash for stash, cove in table.items()} for kind, table in filters.SORTS.items()}

# Rows that exist only in the bridge. Continue watching is an ordinary Stash filter; the recommendation row is a feed.
VIRTUAL = {
    "cove-continue": {
        "id": "cove-continue", "mode": "SCENES", "name": "Continue watching",
        "find_filter": {"q": None, "page": 1, "per_page": 40, "sort": "last_played_at", "direction": "DESC"},
        "object_filter": {"resume_time": {"modifier": "GREATER_THAN", "value": {"value": 0}}},
        "ui_options": {},
    },
    "cove-recommended": {
        "id": "cove-recommended", "mode": "SCENES", "name": "Recommended (Cove)",
        "find_filter": {"q": None, "page": 1, "per_page": 40, "sort": RANK_SORT, "direction": "ASC"},
        "object_filter": {"url": {"modifier": "EQUALS", "value": FEED_PREFIX + "auto"}},
        "ui_options": {},
    },
}  # fmt: skip


def _modifier(criterion: dict, default: str = "EQUALS") -> str:
    value = criterion.get("modifier") or default
    return _UPPER.get(value, str(value).upper())


def _items(ids, names: dict, labels: dict) -> list[dict]:
    return [{"id": str(i), "label": str(names.get(str(i)) or labels.get(int(i)) or i)} for i in ids or []]


def _criterion(kind: str, value, labels: dict):
    """One stored Cove criterion as web-UI JSON, or None when it cannot be said in Stash terms."""
    if not isinstance(value, dict):
        return None
    if kind in ("int",):
        if not isinstance(value.get("value"), (int, float)):
            return None
        inner = {"value": int(value["value"])}
        if value.get("value2") is not None:
            inner["value2"] = int(value["value2"])
        return {"modifier": _modifier(value), "value": inner}
    if kind == "str":
        return {"modifier": _modifier(value), "value": str(value.get("value") or "")}
    if kind == "bool":
        return {"modifier": "EQUALS", "value": "true" if value.get("value") else "false"}
    if kind == "date":
        inner = {"value": str(value.get("value") or "")}
        if value.get("value2"):
            inner["value2"] = str(value["value2"])
        return {"modifier": _modifier(value), "value": inner}
    if kind == "multi":
        if value.get("requiredIds"):
            return None
        names = value.get("_names") or {}
        return {"modifier": _modifier(value, "INCLUDES"),
                "value": {"items": _items(value.get("value"), names, labels),
                          "excluded": _items(value.get("excludes"), names, labels), "depth": int(value.get("depth") or 0)}}
    return None  # resolution, orientation, gender: label vocabularies differ; use the opaque form


def _find_filter(kind: str | None, stored: dict) -> dict:
    sort = stored.get("sort")
    if sort == "random":
        sort = f"random_{int(stored.get('seed') or 1)}"
    elif kind:
        sort = _REVERSE_SORT[kind].get(sort)
    else:
        sort = None
    return {"q": stored.get("q") or None, "page": 1, "per_page": int(stored.get("perPage") or 40), "sort": sort,
            "direction": "DESC" if str(stored.get("direction") or "").lower() == "desc" else "ASC"}


def _loads(text) -> dict:
    try:
        value = json.loads(text) if isinstance(text, str) and text else (text or {})
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def to_stash(saved: dict, tag_labels: dict[int, str]) -> dict | None:
    """A Cove SavedFilterDto as a Stash SavedFilter, or None when the TV cannot use it at all."""
    mode = STASH_MODE.get(saved.get("mode"))
    if mode is None:
        return None
    kind = MODES[mode][1]
    stored_filter, stored_find = _loads(saved.get("objectFilter")), _loads(saved.get("findFilter"))
    out = {"id": str(saved["id"]), "mode": mode, "name": saved.get("name") or f"Filter {saved['id']}",
           "find_filter": _find_filter(kind, stored_find), "ui_options": {}}
    if mode == "SCENE_MARKERS":  # Cove "segments" filters: only "these tags" translates to a marker filter
        if set(stored_filter) - {"rawTagsCriterion", "tagsCriterion"}:
            return None
        criterion = stored_filter.get("rawTagsCriterion") or stored_filter.get("tagsCriterion")
        out["object_filter"] = {"tags": _criterion("multi", criterion, tag_labels)} if criterion else {}
        out["find_filter"]["sort"] = "title"
        return out
    translated: dict = {}
    for key, value in stored_filter.items():
        if value in (None, [], {}):
            continue
        known = _REVERSE[kind].get(key)
        web = _criterion(known[1], value, tag_labels if known and known[0] in ("tags", "performer_tags", "parents", "children") else {}) if known else None
        if web is None:
            translated = None
            break
        translated[known[0]] = web
    if translated is None or out["find_filter"]["sort"] is None and stored_find.get("sort"):
        # Run it as Cove stored it. The sort key is unknown to the app on purpose: Cove's own order is kept.
        out["object_filter"] = {CARRIER[kind]: {"modifier": "EQUALS", "value": f"{FILTER_PREFIX}{saved['id']}"}}
        out["find_filter"]["sort"] = RANK_SORT
    else:
        out["object_filter"] = translated
    return out


def api_filter(stored):
    """A filter as Cove's UI stores it, in the form Cove's own search API accepts.

    The UI stores modifiers as GREATER_THAN and keeps display names under "_names"; the API wants greaterThan
    and rejects the rest with a 400 (measured). Cove's UI makes the same conversion before it searches."""
    if isinstance(stored, dict):
        return {k: (filters.MODIFIER.get(v, v) if k == "modifier" and isinstance(v, str) else api_filter(v))
                for k, v in stored.items() if not k.startswith("_")}
    if isinstance(stored, list):
        return [api_filter(i) for i in stored]
    return stored


def take_sentinel(kind: str, object_filter: dict | None) -> tuple[dict, str | None]:
    """Splits the opaque criterion off a filter the app sent: (the rest, "cove:…" value or None)."""
    rest = dict(object_filter or {})
    carrier = CARRIER.get(kind)
    criterion = rest.get(carrier) if carrier else None
    if isinstance(criterion, dict) and str(criterion.get("value") or "").startswith("cove:"):
        del rest[carrier]
        return rest, str(criterion["value"])
    return rest, None


def is_suggestions(scene_filter: dict | None, find: dict | None) -> int | None:
    """The app's "suggestions" request on the scene page: returns that scene's id.

    Shape (util/FilterUtils.kt in the app): `id NOT_EQUALS x` at every level, tags / performers / studios /
    groups chained with OR, random sort, first page only."""
    f = scene_filter or {}
    criterion = f.get("id")
    if not (isinstance(criterion, dict) and criterion.get("modifier") == "NOT_EQUALS"):
        return None
    if not str((find or {}).get("sort") or "").startswith("random") or ((find or {}).get("page") or 1) != 1:
        return None
    level = f
    while level:
        if (level.get("id") or {}).get("value") != criterion.get("value"):
            return None
        if set(level) - {"id", "tags", "performers", "studios", "groups", "OR"}:
            return None
        level = level.get("OR")
    return int(criterion["value"])


# ---- saving a filter from the TV ----------------------------------------------------------------------


def _cove_criterion(kind: str, web) -> dict:
    """One criterion as the app wrote it (web-UI JSON) in the form Cove's own UI stores."""
    if not isinstance(web, dict):
        raise filters.Unsupported("a filter criterion in an unknown form")
    modifier = str(web.get("modifier") or "EQUALS").upper()
    value = web.get("value")
    if kind == "bool":
        return {"value": str(value).lower() == "true"}
    if kind == "str":
        return {"value": str(value or ""), "modifier": modifier}
    if kind in ("int", "date"):
        inner = value if isinstance(value, dict) else {"value": value}
        out = {"value": inner.get("value"), "modifier": modifier}
        if kind == "int":
            out["value"] = int(out["value"] or 0)
        if inner.get("value2") not in (None, ""):
            out["value2"] = int(inner["value2"]) if kind == "int" else inner["value2"]
        return out
    if kind == "multi":
        inner = value if isinstance(value, dict) else {"items": value or []}
        items = [i if isinstance(i, dict) else {"id": i} for i in inner.get("items") or []]
        excluded = [i if isinstance(i, dict) else {"id": i} for i in inner.get("excluded") or []]
        out = {"value": [int(i["id"]) for i in items], "modifier": modifier,
               "_names": {str(i["id"]): i.get("label") or str(i["id"]) for i in items + excluded}}
        if excluded:
            out["excludes"] = [int(i["id"]) for i in excluded]
        if inner.get("depth"):
            out["depth"] = int(inner["depth"])
        return out
    raise filters.Unsupported(f"a '{kind}' criterion in a saved filter")


def to_cove(mode: str, name: str, find: dict | None, object_filter: dict | None, opaque_base: dict | None) -> dict:
    """What the TV wants saved, as the body for Cove's saved-filter API.

    `opaque_base` is the stored Cove filter behind a "cove:filter/<id>" criterion, when the TV's filter was built
    on one: its criteria are kept and the TV's own are added."""
    if mode not in MODES:
        raise filters.Unsupported(f"saving {mode} filters")
    cove_mode, kind = MODES[mode]
    find = find or {}
    stored: dict = dict(_loads((opaque_base or {}).get("objectFilter")))
    base_find = _loads((opaque_base or {}).get("findFilter"))
    for key, web in (object_filter or {}).items():
        if web is None or key == CARRIER.get(kind or ""):
            continue
        if mode == "SCENE_MARKERS":
            if key != "tags":
                raise filters.Unsupported(f"marker filter '{key}' in a saved filter")
            stored["rawTagsCriterion"] = _cove_criterion("multi", web)
            continue
        if key not in filters.TABLES[kind]:
            raise filters.Unsupported(f"filter '{key}' in a saved filter")
        cove_key, crit_kind = filters.TABLES[kind][key]
        stored[cove_key] = _cove_criterion(crit_kind, web)
    sort = find.get("sort")
    cove_find: dict = {"page": 1, "perPage": 40}
    if sort and str(sort).startswith("random"):
        cove_find["sort"] = "random"
    elif sort == RANK_SORT or not sort:
        if base_find.get("sort"):
            cove_find["sort"] = base_find["sort"]
    elif kind and sort in filters.SORTS[kind]:
        cove_find["sort"] = filters.SORTS[kind][sort]
    elif mode == "SCENE_MARKERS":
        cove_find["sort"] = "segment_confidence"
    cove_find["direction"] = "desc" if find.get("direction") == "DESC" else "asc"
    if sort == RANK_SORT and base_find.get("direction"):
        cove_find["direction"] = str(base_find["direction"]).lower()
    if find.get("q"):
        cove_find["q"] = find["q"]
    return {"mode": cove_mode, "name": name, "findFilter": json.dumps(cove_find), "objectFilter": json.dumps(stored),
            "uiOptions": "{}"}
