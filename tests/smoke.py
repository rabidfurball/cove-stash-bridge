#!/usr/bin/env python3
"""Smoke test against a running bridge: sends the TV app's own operations, as the app would.

    COVE_TV_KEY=... python3 tests/smoke.py http://bridge-host:9997

Prints one line per operation (time, errors, a short summary) and exits 1 if a must-have operation
fails. The operation documents in tests/operations are copied from StashAppAndroidTV v0.9.1.
"""
import glob
import json
import os
import re
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = "\n".join(open(f, encoding="utf-8").read() for f in sorted(glob.glob(os.path.join(HERE, "operations", "*.graphql"))))


def secret(name: str) -> str:
    if os.environ.get(name):
        return os.environ[name]
    env_file = os.environ.get("BRIDGE_ENV_FILE", ".env")  # optional KEY=value file, e.g. the one docker compose reads
    try:
        for line in open(env_file):
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip("'\"")
    except FileNotFoundError:
        pass
    sys.exit(f"{name} is not set (environment variable, or a line in {env_file})")


class Client:
    def __init__(self, base: str, key: str, strip_client_directives: bool = False):
        self.base, self.key = base.rstrip("/"), key
        # Apollo removes its client-only @catch directive before sending; a real Stash rejects it.
        self.docs = re.sub(r"@catch\([^)]*\)", "", DOCS) if strip_client_directives else DOCS

    def run(self, operation: str, variables: dict | None = None):
        req = urllib.request.Request(
            self.base + "/graphql",
            data=json.dumps({"query": self.docs, "operationName": operation, "variables": variables or {}}).encode(),
            headers={"ApiKey": self.key, "Content-Type": "application/json", "User-Agent": "bridge-smoke"},
        )
        started = time.time()
        try:
            body = json.load(urllib.request.urlopen(req, timeout=120))
        except urllib.error.HTTPError as e:
            body = {"errors": [{"message": f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}"}]}
        return body.get("data"), body.get("errors") or [], (time.time() - started) * 1000

    def fetch(self, url: str, headers: dict | None = None, limit: int = 1 << 16):
        req = urllib.request.Request(url, headers={"ApiKey": self.key, **(headers or {})})
        started = time.time()
        try:
            r = urllib.request.urlopen(req, timeout=60)
            return r.status, dict(r.headers), r.read(limit), (time.time() - started) * 1000
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), b"", (time.time() - started) * 1000


def main() -> int:
    base = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:9997"
    c = Client(base, secret("COVE_TV_KEY"))
    failed = 0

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

    print(f"\n{'ALL GOOD' if not failed else str(failed) + ' FAILED'} against {base}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
