#!/usr/bin/env python3
"""Smoke test against a running bridge: sends the TV app's own operations, as the app would.

    COVE_TV_KEY=... python3 tests/smoke.py http://bridge-host:9997

Prints one line per operation (time, errors, a short summary) and exits 1 if a must-have operation
fails. The operation documents in tests/operations are copied from StashAppAndroidTV v0.9.1.
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import Client, secret  # noqa: E402



def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9997"
    c = Client(base, secret("COVE_TV_KEY"))
    failed = 0
    health_open = json.loads(c.fetch(base + "/healthz", {"ApiKey": ""})[2] or b"{}")
    health_with_key = json.loads(c.fetch(base + "/healthz")[2] or b"{}")
    print(f"bridge {health_open.get('bridge')}, Cove {(health_with_key.get('cove') or {}).get('version')}")

    def op(name, variables=None, must=True, show=lambda d: ""):
        nonlocal failed
        data, errors, ms = c.run(name, variables)
        ok = data is not None and not errors
        if not ok and must:
            failed += 1
        try:
            note = show(data) if data else ""
        except (KeyError, TypeError, IndexError) as e:  # the summary is cosmetic
            note = f"(no summary: {e!r})"
        print(f"{'ok  ' if ok else 'FAIL' if must else 'n/a '} {name:26s} {ms:6.0f} ms  {note}")
        for e in errors[:3]:
            print(f"       ! {e.get('message')} {e.get('path') or ''}")
        return data or {}

    recent = {"page": 1, "per_page": 25, "sort": "date", "direction": "DESC"}
    added = {"page": 1, "per_page": 25, "sort": "created_at", "direction": "DESC"}

    op("ServerInfo", show=lambda d: f"{d['version']['version']}, {d['findScenes']['count']} scenes")
    conf = op("Configuration", show=lambda d: f"{len(d['configuration']['ui']['frontPageContent'])} home rows, menu {d['configuration']['interface']['menuItems']}")
    op("Statistics", show=lambda d: json.dumps(d["stats"]))
    scenes = op("FindScenes", {"filter": recent}, show=lambda d: f"{len(d['findScenes']['scenes'])} scenes")
    op("CountScenes", {"filter": recent}, show=lambda d: f"count {d['findScenes']['count']}")
    op("FindStudios", {"filter": added}, show=lambda d: f"{len(d['findStudios']['studios'])} studios")
    op("FindGroups", {"filter": recent}, show=lambda d: f"{len(d['findGroups']['groups'])} groups")
    op("FindPerformers", {"filter": added}, show=lambda d: f"{len(d['findPerformers']['performers'])} performers")
    op("FindGalleries", {"filter": recent}, show=lambda d: f"{len(d['findGalleries']['galleries'])} galleries")

    first = (scenes.get("findScenes") or {}).get("scenes") or []
    with_people = next((s for s in first if s["performers"] and s["studio"]), first[0] if first else None)
    if not with_people:
        print("no scene to continue with")
        return 1
    sid = with_people["id"]
    scene = op("GetScene", {"id": sid}, show=lambda d: (
        f"'{(d['findScene']['title'] or '')[:30]}' {d['findScene']['files'][0]['video_codec']}/"
        f"{d['findScene']['files'][0]['audio_codec']}/{d['findScene']['files'][0]['format']} "
        f"streams {[s['label'] for s in d['findScene']['sceneStreams']]} tags {len(d['findScene']['tags'])}"))
    scene = scene.get("findScene") or {}
    pids = [p["id"] for p in scene.get("performers") or []]
    tids = [t["id"] for t in scene.get("tags") or []]
    op("FindVideoScenes", {"filter": recent}, show=lambda d: f"{len(d['findScenes']['scenes'])} scenes")
    op("FindPerformers", {"ids": pids}, show=lambda d: f"{len(d['findPerformers']['performers'])} of {len(pids)} by id")
    op("FindGalleries", {"ids": [g["id"] for g in scene.get("galleries") or []] or ["0"]}, show=lambda d: f"{len(d['findGalleries']['galleries'])} by id")
    suggestion = {"id": {"value": int(sid), "modifier": "NOT_EQUALS"}, "tags": {"value": tids[:5], "modifier": "INCLUDES"}}
    if pids:
        suggestion["OR"] = {"id": suggestion["id"], "performers": {"value": pids, "modifier": "INCLUDES"}}
    op("FindScenes", {"filter": {"per_page": 25, "sort": "random_1234567", "direction": "ASC"}, "scene_filter": suggestion},
       show=lambda d: f"{len(d['findScenes']['scenes'])} suggestions")

    if pids:
        pid = pids[0]
        op("GetPerformer", {"id": pid}, show=lambda d: f"{d['findPerformer']['name']}, {d['findPerformer']['scene_count']} scenes")
        by_performer = {"performers": {"value": [pid], "modifier": "INCLUDES_ALL"}}
        op("CountScenes", {"scene_filter": by_performer}, show=lambda d: f"count {d['findScenes']['count']}")
        op("FindScenes", {"filter": recent, "scene_filter": by_performer}, show=lambda d: f"{len(d['findScenes']['scenes'])} scenes")
        op("FindStudios", {"filter": {"per_page": 25}, "studio_filter": {"scenes_filter": by_performer}},
           show=lambda d: f"{len(d['findStudios']['studios'])} studios of performer")
        op("CountGalleries", {"gallery_filter": by_performer}, show=lambda d: f"count {d['findGalleries']['count']}")
        op("CountGroups", {"group_filter": by_performer}, show=lambda d: f"count {d['findGroups']['count']}")
    if tids:
        op("FindTags", {"ids": tids}, show=lambda d: f"{len(d['findTags']['tags'])} of {len(tids)} by id")
        op("GetTag", {"id": tids[0]}, show=lambda d: f"{d['findTag']['name']}, {d['findTag']['scene_count']} scenes")
        by_tag = {"tags": {"value": [tids[0]], "modifier": "INCLUDES_ALL", "depth": -1}}
        op("CountScenes", {"scene_filter": by_tag}, show=lambda d: f"count {d['findScenes']['count']}")
        op("CountPerformers", {"performer_filter": by_tag}, show=lambda d: f"count {d['findPerformers']['count']}")
    if scene.get("studio"):
        st = scene["studio"]["id"]
        op("GetStudio", {"id": st}, show=lambda d: f"{d['findStudio']['name']}, {d['findStudio']['scene_count']} scenes")
        by_studio = {"studios": {"value": [st], "modifier": "INCLUDES", "depth": 0}}
        op("CountScenes", {"scene_filter": by_studio}, show=lambda d: f"count {d['findScenes']['count']}")
        op("CountPerformers", {"performer_filter": by_studio}, show=lambda d: f"count {d['findPerformers']['count']}")
    op("FindTags", {"filter": {"per_page": 50, "sort": "name", "direction": "ASC"}}, show=lambda d: f"{len(d['findTags']['tags'])} tags")
    op("CountTags", {}, show=lambda d: f"count {d['findTags']['count']}")
    op("CountMarkers", {}, show=lambda d: f"count {d['findSceneMarkers']['count']}")
    op("FindSavedFilters", {"mode": "SCENES"}, show=lambda d: f"{len(d['findSavedFilters'])}")
    # No write operations here: this script runs against the live library. Play tracking, O-counter and rating
    # are covered by the offline tests (tests/test_bridge.py).

    # ---- media, as the player and the image loader ask for it ----
    print("-- media")
    paths = scene.get("paths") or {}

    def media(label, url, headers=None, expect=(200,), check=None):
        nonlocal failed
        if not url:
            print(f"n/a  {label}")
            return None
        status, hdrs, body, ms = c.fetch(url, headers)
        good = status in expect and (check(hdrs, body) if check and status in (200, 206) else True)
        if not good:
            failed += 1
        print(f"{'ok  ' if good else 'FAIL'} {label:26s} {ms:6.0f} ms  {status} {hdrs.get('Content-Type') or hdrs.get('content-type')} "
              f"{hdrs.get('Content-Range') or hdrs.get('content-range') or ''} {len(body)} B")
        return body

    stream = paths.get("stream")
    media("direct stream, first bytes", stream, {"Range": "bytes=0-65535"}, (206,),
          lambda h, b: len(b) == 65536 and (h.get("Accept-Ranges") or h.get("accept-ranges")) == "bytes")
    size = int(scene["files"][0]["size"])
    media("direct stream, seek to middle", stream, {"Range": f"bytes={size // 2}-{size // 2 + 65535}"}, (206,))
    media("screenshot", paths.get("screenshot"))
    media("preview clip", paths.get("preview"), {"Range": "bytes=0-65535"}, (200, 206, 404))
    media("sprite sheet", paths.get("sprite"), expect=(200, 404))
    media("scrub thumbnails (vtt)", paths.get("vtt"), expect=(200, 404),
          check=lambda h, b: all(re.fullmatch(rb"\w+\.\w+#xywh=\d+,\d+,\d+,\d+", line.strip())
                                 for line in b.splitlines() if b"#xywh" in line))
    if scene.get("captions"):
        cap = scene["captions"][0]
        media("caption", f"{paths['caption']}?lang={cap['language_code']}&type={cap['caption_type']}",
              check=lambda h, b: b.lstrip(b"\xef\xbb\xbf").startswith(b"WEBVTT"))
    if scene.get("performers"):
        media("performer image", scene["performers"][0].get("image_path"), expect=(200, 404))
    if scene.get("studio"):
        media("studio image", scene["studio"].get("image_path"), expect=(200, 404))
    status, _, _, _ = c.fetch(stream.split("?")[0], {"ApiKey": "wrong"})
    print(f"{'ok  ' if status == 401 else 'FAIL'} wrong key refused            {status}")
    failed += status != 401

    def check(label, good, detail=""):
        nonlocal failed
        failed += not good
        print(f"{'ok  ' if good else 'FAIL'} {label:38s} {detail}")

    # ---- marker pictures: cut by the bridge from the video file (larger than Cove's 160x90 tile) ----
    print("-- markers")
    data, errors = c.query('{ findSceneMarkers(filter: {per_page: 3, sort: "random_1"}) { count scene_markers { id screenshot scene { id } } } }')
    found = ((data or {}).get("findSceneMarkers") or {}).get("scene_markers") or []
    check("library-wide markers", not errors, f"{(data or {}).get('findSceneMarkers', {}).get('count')} markers")
    for marker in found[:2]:
        status, hdrs, picture, ms = c.fetch(marker["screenshot"], limit=1 << 20)
        frames = bool(health_with_key.get("marker_frames"))
        check("marker picture", status == 200 and (len(picture) > 8000 or not frames),
              f"{ms:5.0f} ms  {len(picture)} B{'' if frames else ' (small tile: no ffmpeg or media mount)'}")

    # ---- operations other Stash clients use ----
    print("-- other clients")
    data, errors = c.query("""query($id: ID!) { latestversion { version } sceneStreams(id: $id) { label }
        findMovies { count } markerStrings(sort: "count") { title count } sceneMarkerTags(scene_id: $id) { tag { name } }
        sceneWall { id } markerWall { id } }""", {"id": scene["id"]})
    check("extra queries answer", not errors and bool(data), (errors or [{}])[0].get("message", "")[:80])
    if data:
        check("stream labels include HLS", any(s["label"] == "HLS" for s in data["sceneStreams"]))
        check("walls", len(data["sceneWall"]) > 0, f"{len(data['sceneWall'])} scenes, {len(data['markerWall'])} markers")

    # ---- Cove-only extras: rows from Cove's groups and recommenders, search by description ----
    print("-- Cove extras")
    data, errors = c.query("{ findSavedFilters(mode: SCENES) { id name object_filter } }")
    rows = {f["id"]: f for f in (data or {}).get("findSavedFilters") or [] if str(f["id"]).startswith("cove-")}
    check("bridge rows", not errors and "cove-continue" in rows, ", ".join(sorted(rows)))
    for row_id in [r for r in rows if r.startswith(("cove-group-", "cove-rec-"))][:6]:
        data, errors = c.query("query($f: SceneFilterType) { findScenes(scene_filter: $f, filter: {per_page: 3}) { count scenes { id } } }",
                               {"f": rows[row_id]["object_filter"]})
        check(f"row {row_id[:32]}", not errors, f"{((data or {}).get('findScenes') or {}).get('count')} videos")
    data, errors = c.query('{ findScenes(filter: {q: "~people outdoors", per_page: 3}) { count scenes { id title } } }')
    found = ((data or {}).get("findScenes") or {}).get("count") or 0
    check("search by description", not errors, f"{found} videos" + ("" if found else " (no AI visual extension, or no match)"))

    # ---- things that must be refused or kept quiet ----
    print("-- guards")
    for path in (f"/scene/{scene['id']}/hls/..", f"/scene/{scene['id']}/hls/segment/..", f"/scene/{scene['id']}/hls/segment/x%3Fa=1"):
        status, _, _, _ = c.fetch(base + path)
        check(f"refused: {path[-22:]}", status == 404, str(status))
    check("open health page says little", set(health_open) <= {"status", "bridge"}, ",".join(sorted(health_open)))
    check("health details with the key", "cove" in health_with_key)
    status, _, text, _ = c.fetch(base + "/livez", {"ApiKey": ""})
    check("liveness", status == 200)
    status, _, playlist, _ = c.fetch(f"{base}/scene/{scene['id']}/stream.m3u8?apikey={c.key}", {"ApiKey": ""})
    check("HLS children carry a URL key", status == 200 and b"apikey=" in playlist, str(status))

    print(f"\n{'ALL GOOD' if not failed else str(failed) + ' FAILED'} against {base}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
