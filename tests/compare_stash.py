#!/usr/bin/env python3
"""Compare the bridge's answers with the real Stash, operation by operation.

    python3 tests/compare_stash.py [bridge_url] [stash_url]

Both servers hold the same files, so the same app operation should give the same shape and, for the
same file, the same values. Scenes are matched by file name (ids differ between Stash and Cove).
Reports: fields where one side is null/empty and the other is not, type differences, and value
differences on the fields that should agree. Read-only on both sides.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Client, secret  # noqa: E402

# Values expected to differ (ids, URLs, bridge-supplied constants, things not built yet).
IGNORE = {"id", "paths", "sceneStreams", "image_path", "front_image_path", "back_image_path", "created_at",
          "updated_at", "mod_time", "scene_markers", "path", "o_counter_performer", "url", "stream", "screenshot",
          "preview", "scene_marker_count", "parent_count", "child_count"}  # fmt: skip


def shape(a, b, where, out):
    if type(a) is not type(b) and not (isinstance(a, (int, float)) and isinstance(b, (int, float))):
        if a is None or b is None:
            out.append(f"{where}: stash={_short(a)} bridge={_short(b)}")
        else:
            out.append(f"{where}: TYPE stash={type(a).__name__} bridge={type(b).__name__}")
        return
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{where}.{k}: only in {'stash' if k in a else 'bridge'}")
            elif k not in IGNORE or isinstance(a[k], (dict, list)) and k not in ("paths", "sceneStreams", "scene_markers"):
                shape(a[k], b[k], f"{where}.{k}", out)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{where}: {len(a)} items in stash, {len(b)} in bridge")
        key = lambda x: (x.get("name") or x.get("title") or "") if isinstance(x, dict) else str(x)  # noqa: E731
        for i, (x, y) in enumerate(zip(sorted(a, key=key), sorted(b, key=key))):
            if i < 3:
                shape(x, y, f"{where}[{i}]", out)
    elif a != b and where.rsplit(".", 1)[-1] not in IGNORE:
        if not (isinstance(a, float) and abs(a - b) < 0.51):
            out.append(f"{where}: stash={_short(a)} bridge={_short(b)}")


def _short(v):
    s = repr(v)
    return s if len(s) < 60 else s[:57] + "..."


def main() -> int:
    bridge = Client(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9997", secret("COVE_TV_KEY"))
    stash = Client(sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:9999", secret("STASH_API_KEY"), strip_client_directives=True)
    total = 0

    def report(title, diffs):
        nonlocal total
        total += len(diffs)
        print(f"{'same' if not diffs else str(len(diffs)) + ' differences':16s} {title}")
        for d in diffs[:25]:
            print("     ", d)

    recent = {"page": 1, "per_page": 40, "sort": "date", "direction": "DESC"}
    b, be, _ = bridge.run("FindScenes", {"filter": recent})
    s, se, _ = stash.run("FindScenes", {"filter": recent})
    names = lambda d: [x["files"][0]["basename"] if "basename" in x["files"][0] else x["files"][0]["path"].rsplit("/", 1)[-1] for x in d["findScenes"]["scenes"]]  # noqa: E731
    bn, sn = names(b), names(s)
    same_order = sum(1 for x, y in zip(bn, sn) if x == y)
    print(f"newest-40 list: {len(set(bn) & set(sn))} of 40 files in common, {same_order} at the same position")

    by_name = {n: x for n, x in zip(sn, s["findScenes"]["scenes"])}
    checked = 0
    for name, scene in zip(bn, b["findScenes"]["scenes"]):
        if name not in by_name or checked >= 6:
            continue
        checked += 1
        diffs = []
        shape(by_name[name], scene, "slim", diffs)
        bf, _, _ = bridge.run("GetScene", {"id": scene["id"]})
        sf, _, _ = stash.run("GetScene", {"id": by_name[name]["id"]})
        shape(sf["findScene"], bf["findScene"], "full", diffs)
        report(f"scene {name[:50]}", diffs)

    for op, key, variables in [
        ("Configuration", "configuration", {}),
        ("FindPerformers", "findPerformers", {"filter": {"per_page": 5, "sort": "name", "direction": "ASC"}}),
        ("FindStudios", "findStudios", {"filter": {"per_page": 5, "sort": "name", "direction": "ASC"}}),
        ("FindGroups", "findGroups", {"filter": {"per_page": 5, "sort": "name", "direction": "ASC"}}),
        ("FindGalleries", "findGalleries", {"filter": {"per_page": 5, "sort": "title", "direction": "ASC"}}),
        ("FindTags", "findTags", {"filter": {"per_page": 5, "sort": "name", "direction": "ASC"}}),
        ("Statistics", "stats", {}),
    ]:
        b, be, _ = bridge.run(op, variables)
        s, se, _ = stash.run(op, variables)
        diffs = [f"bridge error: {e['message']}" for e in be] + [f"stash error: {e['message']}" for e in se]
        if b and s:
            if op == "Configuration":  # the ui map is the web UI's own; compare only the keys the app reads
                keep = ("frontPageContent", "trackActivity", "minimumPlayPercent", "ratingSystemOptions", "abbreviateCounters")
                for side in (b, s):
                    side[key]["ui"] = {k: type(v).__name__ for k, v in side[key]["ui"].items() if k in keep}
            shape(s[key], b[key], op, diffs)
        report(op, diffs)
    print(f"\n{total} differences in total")
    return 0


if __name__ == "__main__":
    sys.exit(main())
