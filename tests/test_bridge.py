"""Offline tests: the app's own operation documents against the bridge, with Cove faked.

    pytest -q        (from the repository root; also run in the image build)
"""
import glob
import json
import os

import httpx
import pytest
from graphql import parse, validate
from starlette.testclient import TestClient

os.environ.setdefault("COVE_TV_KEY", "testkey")
os.environ.setdefault("COVE_TV_PAT", "cove_pat_test")
os.environ.setdefault("BRIDGE_CONFIG", "/nonexistent")
os.environ.setdefault("BRIDGE_RULES", "/nonexistent")
os.environ.setdefault("BRIDGE_MARKER_INDEX", "0")  # no background indexing in tests
os.environ.setdefault("BRIDGE_FRAMES", "0")  # no ffmpeg in tests, even where one is installed (the image build)
os.environ.setdefault("BRIDGE_CACHE", __import__("tempfile").mkdtemp(prefix="bridge-cache-"))

from app import filters, main, mapping, media, resolvers, schema  # noqa: E402
from app.cove import Cove  # noqa: E402

HERE = os.path.dirname(__file__)
DOCS = "\n".join(open(f, encoding="utf-8").read() for f in sorted(glob.glob(os.path.join(HERE, "operations", "*.graphql"))))

VIDEO = {
    "id": 7, "title": "T", "code": None, "details": None, "director": None, "date": "2020-00-00", "organized": True,
    "studioId": 3, "studioName": "Studio", "urls": [], "tags": [], "tagIds": [5], "primaryFileId": 70,
    "performers": [{"id": 9, "name": "P", "gender": "Male", "favorite": True, "imagePath": "/x", "videoCount": 1}],
    "files": [{"id": 70, "path": "", "basename": "a.mkv", "format": "mkv", "width": 640, "height": 360,
               "duration": 600.0, "videoCodec": "hevc", "audioCodec": "aac", "frameRate": 30, "bitRate": 5_000_000_000,
               "size": 123, "fingerprints": [], "captions": [{"id": 1, "languageCode": "en", "captionType": "srt"}]}],
    "groups": [{"id": 4, "name": "G", "videoIndex": 2}], "galleries": [], "remoteIds": [],
    "createdAt": "2025-04-21T21:28:12.0000000Z", "updatedAt": "2025-06-07T11:16:07.0000000Z",
}  # fmt: skip
TAG = {"id": 5, "name": "Tag", "favorite": False, "aliases": [], "videoCount": 2, "hasImage": False}
STUDIO = {"id": 3, "name": "Studio", "urls": ["http://s"], "aliases": [], "tags": [], "videoCount": 1, "childStudioCount": 0}
GROUP = {"id": 4, "name": "G", "urls": [], "tags": [], "videoCount": 1, "kind": "static"}
PERFORMER = {"id": 9, "name": "P", "gender": "Male", "careerStart": "2006-01-01", "aliases": [], "tags": [], "urls": []}
GALLERY = {"id": 2, "title": "Gal", "urls": [], "tags": [], "performers": [], "imageCount": 3, "videoIds": [7], "files": []}
STATS = {"videoCount": 1, "totalLikes": 2}
IMAGE = {"id": 3, "title": "Pic", "date": "2020-01-02", "galleryIds": [2], "tagIds": [5], "performers": [], "urls": [],
         "files": [{"id": 30, "path": "", "basename": "p.jpg", "format": "jpg", "width": 800, "height": 600, "size": 9}],
         "createdAt": "2025-04-21T21:28:12Z", "updatedAt": "2025-04-21T21:28:12Z"}
ENG = {"hostId": 7, "rating": 80, "resumeTime": 4.5, "playDuration": 9, "playCount": 3, "likeCount": 2, "lastPlayedAt": None}


def _seg(i, tag, start, end, source="ext:ai.tagging"):
    return {"id": i, "hostType": "video", "hostId": 7, "startSec": start, "endSec": end, "tagId": 5 if tag == "Tag" else 6,
            "tagName": tag, "kind": "tag", "sourceKey": source, "title": tag, "createdAt": "2025-08-13T08:29:15.3Z"}


SEGMENTS = [
    _seg(100, "Tag", 0, 5), _seg(101, "Tag", 9, 14),     # gap 4 s <= 6: one marker 0-14 (14 s >= 12)
    _seg(102, "Tag", 40, 45),                             # alone and only 5 s: dropped
    _seg(103, "Other", 20, 40),                           # another tag, 20 s: kept
    _seg(104, "Tag", 60, None, "user"),                   # hand-made marker: kept as it is
    {"id": 105, "hostType": "video", "hostId": 7, "startSec": 1, "endSec": 2, "tagId": None, "sourceKey": "ext:ai.faces"},
]


COVE_FILTERS = [
    {"id": 9, "mode": "videos", "name": "4 stars and up",
     "findFilter": json.dumps({"page": 1, "sort": "rating", "perPage": 40, "direction": "desc"}),
     "objectFilter": json.dumps({"ratingCriterion": {"value": 79, "modifier": "GREATER_THAN"},
                                 "tagsCriterion": {"value": [5], "modifier": "INCLUDES", "_names": {"5": "Tag"}}})},
    {"id": 10, "mode": "videos", "name": "Favorites",  # scene favourites do not exist in Stash: passed as it is
     "findFilter": json.dumps({"page": 1, "sort": "date", "perPage": 40, "direction": "desc"}),
     "objectFilter": json.dumps({"favoriteCriterion": {"value": True},
                                 "tagsCriterion": {"value": [5], "_names": {"5": "Tag"}, "modifier": "INCLUDES_ALL"}})},
]


def fake_cove(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    page = lambda items: httpx.Response(200, json={"items": items, "totalCount": len(items), "page": 1, "perPage": 25})  # noqa: E731
    body = json.loads(request.content) if request.content else {}
    fake_cove.calls.append((request.method, path, body))
    if path == "/api/videos/find" and body.get("findFilter", {}).get("q") == "nothing by that name":
        return page([])
    if path == "/api/videos/find":
        return page([] if body.get("findFilter", {}).get("perPage") == 0 else [VIDEO]) if body.get("findFilter", {}).get("perPage") else httpx.Response(200, json={"items": [], "totalCount": 1})
    if request.method == "POST" and path in ("/api/tags", "/api/performers", "/api/studios", "/api/groups"):
        return httpx.Response(200, json={"/api/tags": TAG, "/api/performers": PERFORMER, "/api/studios": STUDIO, "/api/groups": GROUP}[path])
    routes = {
        "/api/ext/ai-visual/videos/search": httpx.Response(200, json={"items": [VIDEO], "totalCount": 12, "page": 1, "perPage": 5}),
        "/api/groups/4/items": httpx.Response(200, json=[{"hostType": "video", "hostId": 7}, {"hostType": "image", "hostId": 3}, {"hostType": "video", "hostId": 7}]),
        "/api/jobs": httpx.Response(200, json=[{"id": "j1", "type": "scan", "status": "running", "description": "Scanning", "progress": 0.5, "startedAt": "2025-01-15T10:00:00Z"}]),
        "/api/metadata/scan": httpx.Response(200, json={"jobId": "j1"}), "/api/metadata/clean": httpx.Response(200, json={"jobId": "j2"}),
        "/api/metadata/generate": httpx.Response(200, json={"jobId": "j3"}), "/api/metadata/identify": httpx.Response(200, json={"jobId": "j4"}),
        "/api/videos/7/play/reset": httpx.Response(200), "/api/videos/7/activity/reset": httpx.Response(200),
        "/api/tags/find": page([TAG]), "/api/performers/find": page([PERFORMER]), "/api/studios/find": page([STUDIO]),
        "/api/groups/find": page([GROUP]), "/api/galleries/find": page([GALLERY]),
        "/api/engagement/batch": httpx.Response(200, json=[ENG]), "/api/engagement/video/7": httpx.Response(200, json=ENG),
        "/api/system/stats": httpx.Response(200, json=STATS), "/api/videos/7": httpx.Response(200, json=VIDEO),
        "/api/studios/3": httpx.Response(200, json=STUDIO), "/api/groups/4": httpx.Response(200, json=GROUP),
        "/api/performers/9": httpx.Response(200, json=PERFORMER), "/api/tags/5": httpx.Response(200, json=TAG),
        "/api/galleries/2": httpx.Response(200, json=GALLERY),
        "/api/performers/9/image": httpx.Response(200, content=b"JPEGDATA", headers={"content-type": "image/jpeg"}),
        "/api/videos/7/segments": httpx.Response(200, json=SEGMENTS) if request.method == "GET" else httpx.Response(200, json=SEGMENTS[4]),
        "/api/videos/find-ids": httpx.Response(200, json={"ids": [7]}),
        "/api/performers/9/appears-with": page([PERFORMER]),
        "/api/images/find": page([IMAGE]), "/api/images/3": httpx.Response(200, json=IMAGE),
        "/api/images/3/like": httpx.Response(200, json=4),
        "/api/engagement/performer/9/favorite": httpx.Response(200, json={}),
        "/api/engagement/performer/9": httpx.Response(200, json={"hostId": 9, "rating": 40}),
        "/api/savedfilters": httpx.Response(200, json=COVE_FILTERS if request.method == "GET" else {"id": 77, **body}),
        "/api/savedfilters/9": httpx.Response(200, json=COVE_FILTERS[0] if request.method == "GET" else {"id": 9, **body}),
        "/api/segments/104": httpx.Response(200, json=SEGMENTS[4]),
        "/api/videos/7/segments/104": httpx.Response(200, json=SEGMENTS[4]),
        "/api/savedfilters/10": httpx.Response(200, json=COVE_FILTERS[1]),
        "/api/ext/recommendations/recommenders": httpx.Response(200, json=[{"id": "x.engagement", "targetEntityTypes": ["video"]}]),
        "/api/ext/recommendations/feed": httpx.Response(200, json={"items": [{"entityType": "video", "entityId": 7, "score": 1}]}),
        "/api/ext/ai-visual/videos/7/similar-videos": httpx.Response(200, json={"items": [{"video": VIDEO}]}),
        "/api/playback/intervals": httpx.Response(204), "/api/videos/7/play": httpx.Response(204),
        "/api/videos/7/like": httpx.Response(200, json=3) if request.method == "POST" else httpx.Response(204),
        "/api/videos/7/like/reset": httpx.Response(204), "/api/videos/7/rating": httpx.Response(200, json=60),
        "/api/videos/7/history": httpx.Response(200, json={"playHistory": ["2025-01-15T10:00:00.1Z"], "likeHistory": []}),
        "/api/segments/100": httpx.Response(200, json=SEGMENTS[0]),
        "/api/stream/video/7/vtt/thumbs": httpx.Response(200, text="WEBVTT\n\n00:00:00.000 --> 00:00:06.573\n6140c0591568998c_sprite.jpg#xywh=0,0,160,90\n"),
        "/api/stream/video/7/captions": httpx.Response(200, json=[{"id": 1, "languageCode": "en", "captionType": "srt"}]),
        "/api/stream/video/7/caption/1": httpx.Response(200, text="1\n00:00:01,000 --> 00:00:02,500\nHello\n"),
        "/api/stream/video/7/hls/master.m3u8": httpx.Response(200, text='#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\n/api/stream/video/7/hls/360p.m3u8?fileId=70&access_token=secret\n'),
        "/api/stream/video/7": httpx.Response(206, stream=httpx.ByteStream(b"abc"), headers={"content-range": "bytes 0-2/10", "accept-ranges": "bytes", "content-type": "video/x-matroska", "content-length": "3"}),
    }  # fmt: skip
    return routes.get(path, httpx.Response(404, json={"message": "not found"}))


@pytest.fixture()
def client():
    fake_cove.calls = []
    with TestClient(main.create_app()) as c:
        c.app.state.cove = Cove(base_url="http://cove", token="t", transport=httpx.MockTransport(fake_cove))
        c.headers["ApiKey"] = "testkey"
        yield c


def run(client, operation, variables=None):
    r = client.post("/graphql", json={"query": DOCS, "operationName": operation, "variables": variables or {}})
    assert r.status_code == 200, r.text
    return r.json()


def test_every_app_operation_is_valid_against_the_schema():
    assert validate(schema.build(*resolvers.BINDABLES), parse(DOCS)) == []


def test_requests_need_the_key(client):
    assert client.post("/graphql", json={"query": "{version{version}}"}, headers={"ApiKey": "nope"}).status_code == 401
    assert client.get("/scene/7/stream", headers={"ApiKey": ""}).status_code == 401
    assert client.get("/scene/7/stream?apikey=testkey", headers={"ApiKey": ""}).status_code == 206
    assert client.get("/healthz", headers={"ApiKey": ""}).status_code in (200, 503)


MUST_HAVE = [
    ("ServerInfo", {}), ("Configuration", {}), ("Statistics", {}),
    ("FindScenes", {"filter": {"per_page": 25, "sort": "date", "direction": "DESC"}}), ("CountScenes", {}),
    ("FindVideoScenes", {}), ("GetScene", {"id": "7"}), ("FindPerformers", {"ids": ["9"]}), ("GetPerformer", {"id": "9"}),
    ("FindStudios", {}), ("GetStudio", {"id": "3"}), ("FindGroups", {}), ("FindGroup", {"id": "4"}),
    ("FindGalleries", {"ids": ["2"]}), ("GetGallery", {"id": "2"}), ("FindTags", {"ids": ["5"]}), ("GetTag", {"id": "5"}),
    ("CountTags", {}), ("CountPerformers", {}), ("CountStudios", {}), ("CountGroups", {}), ("CountGalleries", {}),
    ("FindMarkers", {}), ("CountMarkers", {}), ("FindSavedFilters", {"mode": "SCENES"}), ("JobQueue", {}),
]  # fmt: skip


@pytest.mark.parametrize("operation,variables", MUST_HAVE)
def test_operation_answers_without_errors(client, operation, variables):
    body = run(client, operation, variables)
    assert "errors" not in body, body["errors"]
    assert body["data"]


def test_scene_is_shaped_like_stash(client):
    scene = run(client, "GetScene", {"id": "7"})["data"]["findScene"]
    assert scene["date"] == "2020"  # month 00 would crash the app's date parser
    assert scene["files"][0]["bit_rate"] == 2**31 - 1 and scene["files"][0]["path"] == "a.mkv"
    assert scene["files"][0]["format"] == "matroska"  # Cove said "mkv"; the app only direct-plays "matroska"
    assert [s["label"] for s in scene["sceneStreams"]][:2] == ["Direct stream", "HLS"]
    assert scene["paths"]["stream"] == "http://testserver/scene/7/stream?apikey=testkey"
    assert scene["paths"]["sprite"].endswith("/scene/7_sprite.jpg") and scene["paths"]["vtt"].endswith("/scene/7_thumbs.vtt")
    assert (scene["rating100"], scene["o_counter"], scene["play_count"], scene["resume_time"]) == (80, 2, 3, 4.5)
    assert scene["tags"][0]["name"] == "Tag" and scene["studio"]["name"] == "Studio"
    assert scene["groups"][0]["scene_index"] == 2 and scene["captions"] == [{"caption_type": "srt", "language_code": "en"}]
    assert scene["created_at"] == "2025-04-21T21:28:12Z"


def test_count_query_does_not_fetch_items(client):
    run(client, "CountScenes", {})
    find = [c for c in fake_cove.calls if c[1] == "/api/videos/find"]
    assert len(find) == 1 and find[0][2]["findFilter"]["perPage"] == 0
    assert not [c for c in fake_cove.calls if c[1] == "/api/engagement/batch"]


def test_unsupported_things_fail_cleanly(client):
    body = run(client, "MetadataScan", {"input": {}})
    assert "allow_jobs is off" in body["errors"][0]["message"]   # starting jobs is off unless switched on
    body = run(client, "SceneUpdate", {"input": {"id": "7", "cover_image": "data:image/png;base64,AAAA"}})
    assert "cover_image" in body["errors"][0]["message"]
    body = run(client, "CountScenes", {"scene_filter": {"interactive": True}})
    assert "interactive" in body["errors"][0]["message"]


def test_filter_translation():
    q = filters.query("scenes", {"o_counter": {"value": 0, "modifier": "GREATER_THAN"}, "organized": True,
                                 "tags": {"value": ["5"], "modifier": "INCLUDES_ALL", "depth": -1, "excludes": ["6"]}},
                      {"sort": "random_42", "direction": "ASC", "per_page": -1, "q": "x"})  # fmt: skip
    assert q["findFilter"] == {"page": 1, "perPage": 10000, "q": "x", "sort": "random", "seed": 42, "direction": "asc"}
    assert q["objectFilter"] == {
        "likeCounterCriterion": {"value": 0, "modifier": "greaterThan"}, "organizedCriterion": {"value": True},
        "tagsCriterion": {"value": [5], "modifier": "includesAll", "excludes": [6], "depth": -1}}  # fmt: skip
    # the app's "suggestions" on the scene page: not this scene, and (same tags or same performers)
    q = filters.query("scenes", {"id": {"value": 7, "modifier": "NOT_EQUALS"}, "tags": {"value": ["5"], "modifier": "INCLUDES"},
                                 "OR": {"id": {"value": 7, "modifier": "NOT_EQUALS"}, "performers": {"value": ["9"], "modifier": "INCLUDES"}}}, None)  # fmt: skip
    expr = q["filterExpression"]
    assert expr["operator"] == "or" and "objectFilter" not in q
    first = expr["children"][0]["group"]
    assert first["operator"] == "and" and first["children"][1] == {"group": {"operator": "not", "children": [{"filter": {"ids": [7]}}]}}
    with pytest.raises(filters.Unsupported):
        filters.query("scenes", {"interactive_speed": {"value": 1, "modifier": "EQUALS"}}, None)


def test_media_rewrites(client):
    vtt = client.get("/scene/7_thumbs.vtt").text
    assert "7_sprite.jpg#xywh=0,0,160,90" in vtt and "6140c" not in vtt
    cap = client.get("/scene/7/caption?lang=en&type=srt")
    assert cap.text.startswith("WEBVTT") and "00:00:01.000 --> 00:00:02.500" in cap.text
    assert client.get("/scene/7/caption?lang=fr&type=srt").status_code == 404
    hls = client.get("/scene/7/stream.m3u8").text
    assert "hls/360p.m3u8?fileId=70" in hls and "access_token" not in hls and "/api/" not in hls
    r = client.get("/scene/7/stream", headers={"Range": "bytes=0-2"})
    assert (r.status_code, r.content, r.headers["content-range"]) == (206, b"abc", "bytes 0-2/10")
    assert client.get("/scene/7/stream.mpd").status_code == 404
    assert media.srt_to_vtt("1\r\n00:00:01,000 --> 00:00:02,000\r\nx").startswith("WEBVTT\n\n1\n00:00:01.000")


def test_dates():
    assert mapping.clean_date("1990-00-00") == "1990" and mapping.clean_date("1990-05-00") == "1990-05"
    assert mapping.clean_date("1990-05-17") == "1990-05-17" and mapping.clean_date("junk") is None
    assert mapping.clean_time(None) == mapping.EPOCH and mapping.clean_time("2025-01-15T19:19:55.6157720Z") == "2025-01-15T19:19:55Z"


def test_pictures_are_fetched_from_cove_once(client):
    for _ in range(3):
        r = client.get("/performer/9/image?t=20261112")
        assert (r.status_code, r.content, r.headers["content-type"]) == (200, b"JPEGDATA", "image/jpeg")
    assert len([c for c in fake_cove.calls if c[1] == "/api/performers/9/image"]) == 1
    client.get("/performer/9/image?t=20261113")  # a new version stamp is a new picture
    assert len([c for c in fake_cove.calls if c[1] == "/api/performers/9/image"]) == 2
    assert client.get("/performer/12345/image").status_code == 404


def test_requests_are_recorded_without_the_key(client, tmp_path, monkeypatch):
    monkeypatch.setattr(main, "RECORD_PATH", str(tmp_path / "requests.jsonl"))
    run(client, "CountScenes", {"scene_filter": {"organized": True}})
    line = json.loads((tmp_path / "requests.jsonl").read_text().splitlines()[-1])
    assert line["op"] == "CountScenes" and line["variables"] == {"scene_filter": {"organized": True}}
    assert "testkey" not in json.dumps(line)


def test_markers_follow_the_merge_rules(client):
    from app import markers

    assert markers.merge_spans([(0, 5, 2), (9, 14, 1), (40, 45, 3)], 12, 6) == [(0, 14, 1)]
    scene = run(client, "GetScene", {"id": "7"})["data"]["findScene"]
    got = [(m["id"], m["title"], m["seconds"], m["end_seconds"]) for m in scene["scene_markers"]]
    assert got == [("100", "Tag", 0.0, 14.0), ("103", "Other", 20.0, 40.0), ("104", "Tag", 60.0, None)]
    assert scene["scene_markers"][0]["screenshot"] == "http://testserver/marker/100/screenshot?t=0"
    by_scene = {"scene_marker_filter": {"scenes": {"value": ["7"], "modifier": "INCLUDES"}}}
    body = run(client, "FindFullMarkers", {**by_scene, "filter": {"sort": "seconds", "direction": "ASC"}})
    assert "errors" not in body, body
    listed = body["data"]["findSceneMarkers"]["scene_markers"]
    assert [m["id"] for m in listed] == ["100", "103", "104"] and listed[0]["scene"]["id"] == "7"
    assert listed[0]["scene"]["sceneStreams"] and listed[0]["primary_tag"]["name"] == "Tag"
    assert run(client, "CountMarkers", by_scene)["data"]["findSceneMarkers"]["count"] == 3
    assert run(client, "GetMarker", {"ids": ["100"]})["data"]["findSceneMarkers"]["scene_markers"][0]["id"] == "100"
    assert run(client, "CountMarkers", {})["data"]["findSceneMarkers"]["count"] == 0  # no index in this test


def _sent(path, method="POST"):
    return [c[2] for c in fake_cove.calls if c[1] == path and c[0] == method]


def test_play_tracking_goes_to_cove_without_counting_views_twice(client):
    from app import activity

    activity._sessions.clear()
    assert run(client, "SceneSaveActivity", {"scene_id": "7", "resume_time": 30.0, "play_duration": 10.0})["data"]["sceneSaveActivity"] is True
    assert run(client, "SceneSaveActivity", {"scene_id": "7", "resume_time": 33.0, "play_duration": 3.0})["data"]["sceneSaveActivity"] is True
    run(client, "SceneSaveActivity", {"scene_id": "7", "resume_time": 0.0, "play_duration": 5.0})  # reached the end
    first, pause, end = _sent("/api/playback/intervals")
    assert first["intervals"] == [{"startSec": 20.0, "endSec": 30.0}] and first["currentPositionSec"] == 30.0
    assert (first["state"], pause["state"]) == ("active", "paused") and first["surface"] == "androidtv"
    assert first["hostType"] == "video" and first["hostId"] == 7 and first["mediaDurationSec"] == 600.0
    assert first["sessionId"] == pause["sessionId"] == end["sessionId"] and len(first["sessionId"]) == 36
    # finished: position 0, and the watched stretch continues from the last reported position, capped at the length
    assert end["currentPositionSec"] == 0.0 and end["intervals"] == [{"startSec": 33.0, "endSec": 38.0}]
    assert all(body["state"] in ("active", "paused") for body in (first, pause, end))  # never "ended": Cove would count a view

    assert not _sent("/api/videos/7/play")
    played = run(client, "SceneAddPlayCount", {"scene_id": "7"})["data"]["sceneAddPlay"]
    assert len(_sent("/api/videos/7/play")) == 1 and played == {"count": 3, "history": ["2025-01-15T10:00:00Z"]}


def test_o_counter_and_rating(client):
    assert run(client, "SceneAddO", {"scene_id": "7"})["data"]["sceneAddO"]["count"] == 2
    assert len(_sent("/api/videos/7/like")) == 1
    run(client, "SceneDeleteO", {"scene_id": "7"})
    assert len(_sent("/api/videos/7/like", "DELETE")) == 1
    assert run(client, "SceneResetO", {"scene_id": "7"})["data"]["sceneResetO"] == 0
    body = run(client, "SceneUpdate", {"input": {"id": "7", "rating100": 60}})
    assert "errors" not in body, body
    assert _sent("/api/videos/7/rating") == [{"value": 60, "aspect": "overall"}] and body["data"]["sceneUpdate"]["id"] == "7"


def test_library_wide_markers_come_from_the_index(client, tmp_path):
    from app import marker_index, markers

    index = marker_index.MarkerIndex(str(tmp_path / "markers.sqlite"))
    index.replace_video(7, markers.from_segments(SEGMENTS, {}))
    index.replace_video(8, [{"id": 900, "tag_id": 6, "tag_name": "Other", "title": "Other", "seconds": 5.0, "end_seconds": 50.0}])
    client.app.state.marker_index = index
    try:
        assert index.stats()["markers"] == 4 and index.tag_counts() == {5: 2, 6: 2}
        assert run(client, "CountMarkers", {})["data"]["findSceneMarkers"]["count"] == 4
        by_tag = {"scene_marker_filter": {"tags": {"value": ["6"], "modifier": "INCLUDES"}}}
        assert run(client, "CountMarkers", by_tag)["data"]["findSceneMarkers"]["count"] == 2
        body = run(client, "FindMarkers", {**by_tag, "filter": {"sort": "seconds", "direction": "DESC", "per_page": 40}})
        assert "errors" not in body, body
        listed = body["data"]["findSceneMarkers"]["scene_markers"]
        other = str(next(m["id"] for m in index.for_videos([7])[7] if m["tag_id"] == 6))
        assert int(other) >= marker_index.ISSUED_FROM  # an AI marker's id is issued by the index, not a segment id
        assert [m["id"] for m in listed] == [other]  # the one of video 8 is left out: the fake Cove has no video 8
        assert listed[0]["scene"]["id"] == "7" and listed[0]["primary_tag"]["name"] == "Tag" or listed[0]["primary_tag"]["id"] == "6"
        # scene-side criteria are resolved to video ids by Cove, then applied to the index
        by_performer = {"scene_marker_filter": {"performers": {"value": ["9"], "modifier": "INCLUDES_ALL"}}}
        assert run(client, "CountMarkers", by_performer)["data"]["findSceneMarkers"]["count"] == 3
        sent = [c[2] for c in fake_cove.calls if c[1] == "/api/videos/find-ids"][-1]
        assert sent["objectFilter"]["performersCriterion"]["value"] == [9]
        first = [m["id"] for m in index.find(sort="random_42", limit=2, offset=0)[1]]
        again = [m["id"] for m in index.find(sort="random_42", limit=2, offset=0)[1]]
        assert first == again and index.find(sort="random_42", limit=2, offset=2)[1][0]["id"] not in first
        assert run(client, "CountMarkers", {"filter": {"q": "other"}})["data"]["findSceneMarkers"]["count"] == 2
        assert run(client, "CountMarkers", {"filter": {"q": "no such words"}})["data"]["findSceneMarkers"]["count"] == 0
        assert run(client, "GetMarker", {"ids": [other]})["data"]["findSceneMarkers"]["scene_markers"][0]["seconds"] == 20.0
        slim = run(client, "FindScenes", {})["data"]["findScenes"]["scenes"][0]
        assert len(slim["scene_markers"]) == 3  # scene lists get their markers from the index
    finally:
        client.app.state.marker_index = None


def test_saved_filters_translate_or_pass_through(client):
    found = {f["id"]: f for f in run(client, "FindSavedFilters", {"mode": "SCENES"})["data"]["findSavedFilters"]}
    assert set(found) == {"cove-continue", "cove-recommended", "cove-rec-engagement", "cove-group-g", "9", "10"}
    assert found["9"]["find_filter"] == {"q": None, "page": 1, "per_page": 40, "sort": "rating", "direction": "DESC", "__typename": "SavedFindFilterType"}
    assert found["9"]["object_filter"] == {
        "rating100": {"modifier": "GREATER_THAN", "value": {"value": 79}},
        "tags": {"modifier": "INCLUDES", "value": {"items": [{"id": "5", "label": "Tag"}], "excluded": [], "depth": 0}}}
    assert found["10"]["object_filter"] == {"url": {"modifier": "EQUALS", "value": "cove:filter/10"}}
    assert found["10"]["find_filter"]["sort"] == "cove_rank"
    assert run(client, "FindSavedFilter", {"id": "cove-continue"})["data"]["findSavedFilter"]["name"] == "Continue watching"

    # the app sends the opaque criterion back: Cove's stored filter and order are used as they are
    opaque = {"scene_filter": {"url": {"value": "cove:filter/10", "modifier": "EQUALS"}}, "filter": {"sort": "cove_rank", "direction": "ASC"}}
    assert "errors" not in run(client, "FindScenes", opaque)
    sent = [c[2] for c in fake_cove.calls if c[1] == "/api/videos/find"][-1]
    # ...in the form Cove's API takes: camelCase modifier, no "_names" (its UI-stored form gets a 400)
    assert sent["objectFilter"] == {"favoriteCriterion": {"value": True}, "tagsCriterion": {"value": [5], "modifier": "includesAll"}}
    assert sent["findFilter"]["sort"] == "date"
    assert sent["findFilter"]["direction"] == "desc"


def test_cove_only_rows(client):
    feed = {"scene_filter": {"url": {"value": "cove:feed/auto", "modifier": "EQUALS"}}, "filter": {"sort": "cove_rank", "per_page": 25}}
    assert run(client, "CountScenes", feed)["data"]["findScenes"]["count"] == 1
    assert [s["id"] for s in run(client, "FindScenes", feed)["data"]["findScenes"]["scenes"]] == ["7"]
    rows = run(client, "Configuration")["data"]["configuration"]["ui"]["frontPageContent"]
    assert {"__typename": "SavedFilter", "savedFilterId": "cove-recommended"} in rows
    # the scene page's "suggestions" request is answered with Cove's visually similar videos
    suggestions = {"filter": {"page": 1, "per_page": 25, "sort": "random_123", "direction": "ASC"},
                   "scene_filter": {"id": {"value": 7, "modifier": "NOT_EQUALS"}, "tags": {"value": ["5"], "modifier": "INCLUDES"},
                                    "OR": {"id": {"value": 7, "modifier": "NOT_EQUALS"}, "performers": {"value": ["9"], "modifier": "INCLUDES"}}}}
    before = len([c for c in fake_cove.calls if c[1] == "/api/videos/find"])
    assert len(run(client, "FindScenes", suggestions)["data"]["findScenes"]["scenes"]) == 1
    assert len([c for c in fake_cove.calls if c[1] == "/api/videos/find"]) == before
    assert [c for c in fake_cove.calls if c[1] == "/api/ext/ai-visual/videos/7/similar-videos"]


def test_images_and_favourites(client):
    body = run(client, "FindImages", {"image_filter": {"galleries": {"value": ["2"], "modifier": "INCLUDES_ALL"}}})
    assert "errors" not in body, body
    image = body["data"]["findImages"]["images"][0]
    assert image["visual_files"][0] == {"__typename": "ImageFile", "id": "30", "path": "p.jpg", "size": 9, "width": 800, "height": 600}
    assert image["paths"]["thumbnail"].startswith("http://testserver/image/3/thumbnail") and image["tags"][0]["name"] == "Tag"
    sent = [c[2] for c in fake_cove.calls if c[1] == "/api/images/find"][-1]
    assert sent["objectFilter"] == {"galleriesCriterion": {"value": [2], "modifier": "includesAll"}}
    assert "errors" not in run(client, "FindSlimImages", {}) and "errors" not in run(client, "CountImages", {})
    assert run(client, "ImageIncrementO", {"id": "3"})["data"]["imageIncrementO"] == 4
    body = run(client, "UpdatePerformer", {"input": {"id": "9", "favorite": True}})
    assert "errors" not in body, body
    assert [c[2] for c in fake_cove.calls if c[1] == "/api/engagement/performer/9/favorite"] == [{"isFavorite": True}]
    assert "name" in run(client, "UpdatePerformer", {"input": {"id": "9", "name": "X"}})["errors"][0]["message"]


def test_appears_with_tab(client):
    together = {"performer_filter": {"performers": {"value": ["9"], "modifier": "INCLUDES_ALL"}}}
    assert run(client, "CountPerformers", together)["data"]["findPerformers"]["count"] == 1
    assert run(client, "FindPerformers", together)["data"]["findPerformers"]["performers"][0]["id"] == "9"
    assert not [c for c in fake_cove.calls if c[1] == "/api/performers/find"]


def test_saving_a_filter_from_the_tv(client):
    web = {"rating100": {"modifier": "GREATER_THAN", "value": {"value": 60}}, "organized": {"modifier": "EQUALS", "value": "true"},
           "tags": {"modifier": "INCLUDES_ALL", "value": {"items": [{"id": "5", "label": "Tag"}], "excluded": [{"id": "6", "label": "Other"}], "depth": -1}}}
    body = run(client, "SaveFilter", {"input": {"mode": "SCENES", "name": "From the TV", "object_filter": web,
                                                 "find_filter": {"sort": "o_counter", "direction": "DESC", "per_page": 40}}})
    assert "errors" not in body, body
    sent = [c[2] for c in fake_cove.calls if c[1] == "/api/savedfilters" and c[0] == "POST"][-1]
    assert (sent["mode"], sent["name"]) == ("videos", "From the TV")
    assert json.loads(sent["findFilter"]) == {"page": 1, "perPage": 40, "sort": "like_counter", "direction": "desc"}
    assert json.loads(sent["objectFilter"]) == {
        "ratingCriterion": {"value": 60, "modifier": "GREATER_THAN"}, "organizedCriterion": {"value": True},
        "tagsCriterion": {"value": [5], "modifier": "INCLUDES_ALL", "_names": {"5": "Tag", "6": "Other"}, "excludes": [6], "depth": -1}}
    # what Cove stored comes back to the TV in the form it sent
    back = body["data"]["saveFilter"]
    assert back["id"] == "77" and back["object_filter"]["rating100"] == {"modifier": "GREATER_THAN", "value": {"value": 60}}
    assert back["object_filter"]["tags"]["value"]["excluded"] == [{"id": "6", "label": "Other"}]
    # overwriting an existing one, and refusing what cannot be stored
    run(client, "SaveFilter", {"input": {"id": "9", "mode": "SCENES", "name": "4 stars and up", "object_filter": {}}})
    assert [c for c in fake_cove.calls if c[1] == "/api/savedfilters/9" and c[0] == "PUT"]
    assert "interactive" in run(client, "SaveFilter", {"input": {"mode": "SCENES", "name": "x", "object_filter": {"interactive": {"value": "true"}}}})["errors"][0]["message"]


def test_markers_made_on_the_tv(client):
    made = run(client, "CreateMarker", {"input": {"title": "", "seconds": 60.0, "scene_id": "7", "primary_tag_id": "5"}})
    assert "errors" not in made, made
    sent = [c[2] for c in fake_cove.calls if c[1] == "/api/videos/7/segments" and c[0] == "POST"][-1]
    assert sent == {"startSec": 60.0, "endSec": None, "tagId": 5, "kind": "tag", "sourceKey": "user", "title": None}
    assert made["data"]["sceneMarkerCreate"]["id"] == "104" and made["data"]["sceneMarkerCreate"]["seconds"] == 60.0
    moved = run(client, "UpdateMarker", {"input": {"id": "104", "seconds": 62.0, "end_seconds": 70.0}})
    assert "errors" not in moved, moved
    sent = [c[2] for c in fake_cove.calls if c[1] == "/api/videos/7/segments/104" and c[0] == "PUT"][-1]
    assert (sent["startSec"], sent["endSec"], sent["sourceKey"], sent["tagId"]) == (62.0, 70.0, "user", 5)
    assert run(client, "DeleteMarker", {"id": "104"})["data"]["sceneMarkerDestroy"] is True
    # markers the AI made are not editable from the TV
    assert "AI tagger" in run(client, "DeleteMarker", {"id": "100"})["errors"][0]["message"]


def test_marker_ids_survive_a_retag(client, tmp_path):
    from app import marker_index, markers

    index = marker_index.MarkerIndex(str(tmp_path / "markers.sqlite"))
    first = {(m["tag_name"], m["seconds"]): m["id"] for m in index.replace_video(7, markers.from_segments(SEGMENTS, {}))}
    assert first[("Tag", 60.0)] == 104 and all(i >= marker_index.ISSUED_FROM for k, i in first.items() if k != ("Tag", 60.0))
    # a re-tag: Cove replaces the AI segments (new ids, slightly different times) and finds one more marker
    retagged = [_seg(200, "Tag", 1, 6), _seg(201, "Tag", 9, 15), _seg(203, "Other", 22, 41), _seg(204, "Other", 100, 130),
                SEGMENTS[4]]
    second = {(m["tag_name"], m["seconds"]): m["id"] for m in index.replace_video(7, markers.from_segments(retagged, {}))}
    assert second[("Tag", 1.0)] == first[("Tag", 0.0)] and second[("Other", 22.0)] == first[("Other", 20.0)]
    assert second[("Tag", 60.0)] == 104 and second[("Other", 100.0)] not in first.values()
    assert index.by_ids([second[("Other", 22.0)]])[0]["segment_id"] == 203  # where Cove's own small picture is
    # the scene page and the library-wide list hand out the same ids, and an issued id is never editable
    client.app.state.marker_index = index
    try:
        scene = run(client, "GetScene", {"id": "7"})["data"]["findScene"]
        listed = run(client, "FindMarkers", {"filter": {"per_page": 40}})["data"]["findSceneMarkers"]["scene_markers"]
        assert {m["id"] for m in scene["scene_markers"]} == {m["id"] for m in listed} and len(listed) == 3
        issued = next(m["id"] for m in listed if m["id"] != "104")
        assert "AI tagger" in run(client, "DeleteMarker", {"id": issued})["errors"][0]["message"]
    finally:
        client.app.state.marker_index = None


def test_marker_index_made_before_issued_ids_is_converted(tmp_path):
    import sqlite3

    from app import marker_index

    path = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE markers (id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL, tag_id INTEGER NOT NULL,
        tag_name TEXT NOT NULL, title TEXT NOT NULL, seconds REAL NOT NULL, end_seconds REAL, source TEXT NOT NULL,
        created_at TEXT, updated_at TEXT);
        INSERT INTO markers VALUES (100, 7, 5, 'Tag', 'Tag', 0, 14, 'ai', NULL, NULL);
        INSERT INTO markers VALUES (104, 7, 5, 'Tag', '', 60, NULL, 'user', NULL, NULL);""")
    db.commit()
    db.close()
    index = marker_index.MarkerIndex(path)
    rows = {m["id"]: m["segment_id"] for m in index.for_videos([7])[7]}
    assert rows == {marker_index.ISSUED_FROM + 100: 100, 104: 104}
    assert marker_index.MarkerIndex(path).stats()["markers"] == 2  # opening it again changes nothing


def test_marker_filter_includes_sub_tags(client, tmp_path, monkeypatch):
    from app import marker_index, markers

    index = marker_index.MarkerIndex(str(tmp_path / "markers.sqlite"))
    index.replace_video(7, markers.from_segments(SEGMENTS, {}))

    async def children(cove):
        return {5: [6]}  # "Other" (6) is a sub-tag of "Tag" (5)

    monkeypatch.setattr(resolvers, "_tag_children", children)
    client.app.state.marker_index = index
    try:
        def count(depth):
            criterion = {"value": ["5"], "modifier": "INCLUDES_ALL", "depth": depth}
            return run(client, "CountMarkers", {"scene_marker_filter": {"tags": criterion}})["data"]["findSceneMarkers"]["count"]

        assert (count(0), count(-1), count(1)) == (2, 3, 3)
    finally:
        client.app.state.marker_index = None


def test_marker_pictures_are_cut_from_the_video(client, tmp_path, monkeypatch):
    from app import marker_index, markers

    index = marker_index.MarkerIndex(str(tmp_path / "markers.sqlite"))
    rows = index.replace_video(7, markers.from_segments(SEGMENTS, {}))
    marker = next(m for m in rows if m["tag_name"] == "Other")
    client.app.state.marker_index = index
    cut = []

    async def grab(path, seconds):
        cut.append((path, seconds))
        return b"\xff\xd8 a frame"

    try:
        # no ffmpeg (as in these tests): Cove's small tile, asked for by the segment id, not the issued id
        assert client.get(f"/marker/{marker['id']}/screenshot?t=200").status_code == 404
        assert fake_cove.calls[-1][1] == "/api/segments/103/image"
        monkeypatch.setattr(media, "FFMPEG", "/usr/bin/ffmpeg")
        monkeypatch.setattr(media, "grab_frame", grab)
        # Cove gives a viewer token no path, only "a.mkv": the bridge finds the file in its own library mount
        (tmp_path / "library" / "sub").mkdir(parents=True)
        (tmp_path / "library" / "sub" / "a.mkv").write_bytes(b"video")
        monkeypatch.setattr(media, "MEDIA_ROOT", str(tmp_path / "library"))
        for _ in range(2):
            r = client.get(f"/marker/{marker['id']}/screenshot?t=200")
            assert (r.status_code, r.headers["content-type"], r.content) == (200, "image/jpeg", b"\xff\xd8 a frame")
        assert cut == [(str(tmp_path / "library" / "sub" / "a.mkv"), 20.0)]  # cut once, then served from the picture cache
        assert client.get("/marker/987654/screenshot").status_code == 404
    finally:
        client.app.state.marker_index = None


def query(client, text, variables=None):
    r = client.post("/graphql", json={"query": text, "variables": variables or {}})
    assert r.status_code == 200, r.text
    return r.json()


def test_scene_metadata_can_be_edited(client, monkeypatch):
    body = run(client, "SceneUpdate", {"input": {"id": "7", "title": "New", "details": None, "date": None, "studio_id": None,
                                                 "performer_ids": ["9"], "tag_ids": ["5"], "groups": [{"group_id": "4", "scene_index": 2}]}})
    assert "errors" not in body, body
    sent = _sent("/api/videos/7", "PUT")[-1]
    assert sent == {"title": "New", "details": "", "performerIds": [9], "tagIds": [5], "groups": [{"groupId": 4, "videoIndex": 2}],
                    "clearFields": ["date", "studioId"]}
    # only the rating: no metadata write at all
    before = len(_sent("/api/videos/7", "PUT"))
    run(client, "SceneUpdate", {"input": {"id": "7", "rating100": 80}})
    assert len(_sent("/api/videos/7", "PUT")) == before
    # switched off in the config: refused, nothing sent
    monkeypatch.setitem(client.app.state.cfg, "edit_metadata", False)
    assert "edit_metadata" in run(client, "SceneUpdate", {"input": {"id": "7", "title": "x"}})["errors"][0]["message"]
    assert "edit_metadata" in run(client, "CreateTag", {"input": {"name": "x"}})["errors"][0]["message"]
    assert len(_sent("/api/videos/7", "PUT")) == before


def test_tags_cove_derives_from_ai_results_are_never_written_as_hand_set():
    import asyncio

    class Fake:
        async def get_or_none(self, path):
            return {"tagIds": [5], "tags": [{"id": 5, "isDerived": False}, {"id": 6, "isDerived": True}, {"id": 7, "isDerived": True}]}

    # the client shows 5 (hand-set), 6 and 7 (derived); the user removes 7 and adds 8, and the client sends the whole list
    body = asyncio.run(resolvers._scene_edit_body(Fake(), 1, {"tag_ids": ["5", "6", "8"]}))
    assert body == {"tagIds": [5, 8]}


def test_things_can_be_created(client):
    made = run(client, "CreateTag", {"input": {"name": "Tag", "description": "d", "parent_ids": ["6"]}})
    assert "errors" not in made, made
    assert _sent("/api/tags")[-1] == {"name": "Tag", "description": "d", "parentIds": [6]} and made["data"]["tagCreate"]["id"] == "5"
    made = run(client, "CreatePerformer", {"input": {"name": "P", "gender": "MALE", "alias_list": ["Q"]}})
    assert "errors" not in made, made
    assert _sent("/api/performers")[-1] == {"name": "P", "aliases": ["Q"], "gender": "Male"}
    assert "errors" not in run(client, "CreateStudio", {"input": {"name": "Studio", "parent_id": "3"}})
    assert _sent("/api/studios")[-1] == {"name": "Studio", "parentId": 3}
    assert "errors" not in run(client, "CreateGroup", {"input": {"name": "G", "synopsis": "s"}})
    assert _sent("/api/groups")[-1] == {"name": "G", "description": "s"}
    # a field the bridge cannot carry over is refused, not dropped silently
    assert "image" in run(client, "CreateTag", {"input": {"name": "x", "image": "data:image/png;base64,AAAA"}})["errors"][0]["message"]


def test_operations_other_stash_clients_use(client, tmp_path):
    from app import marker_index, markers

    body = query(client, """{ allScenes { id title } allPerformers { id name } allStudios { id } allGalleries { id } allImages { id }
        allMovies { id name scene_count } findMovies { count movies { id name front_image_path } } findMovie(id: 4) { id name }
        sceneStreams(id: 7) { url label } sceneWall(q: "x") { id } latestversion { version }
        findSceneByHash(input: {oshash: "abc"}) { id } findScenesByPathRegex(filter: {q: "a.*mkv"}) { count scenes { id } }
        sceneMarkerTags(scene_id: 7) { tag { name } scene_markers { id seconds } } }""")
    assert "errors" not in body, body
    d = body["data"]
    assert [s["id"] for s in d["allScenes"]] == ["7"] and d["allPerformers"][0]["name"] == "P" and d["allMovies"][0]["name"] == "G"
    assert d["findMovies"]["count"] == 1 and d["findMovie"]["id"] == "4" and d["findSceneByHash"]["id"] == "7"
    assert any(s["label"] == "HLS" for s in d["sceneStreams"]) and d["latestversion"]["version"] == "v0.31.1"
    assert d["findScenesByPathRegex"]["scenes"][0]["id"] == "7"
    regex = [c[2] for c in fake_cove.calls if c[1] == "/api/videos/find" and "pathCriterion" in json.dumps(c[2])][-1]
    assert "a.*mkv" in json.dumps(regex) and "matchesRegex" in json.dumps(regex)
    assert [(g["tag"]["name"], len(g["scene_markers"])) for g in d["sceneMarkerTags"]] == [("Other", 1), ("Tag", 2)]
    assert "page through findSceneMarkers" in query(client, "{ allSceneMarkers { id } }")["errors"][0]["message"]

    index = marker_index.MarkerIndex(str(tmp_path / "markers.sqlite"))
    index.replace_video(7, markers.from_segments(SEGMENTS, {}))
    client.app.state.marker_index = index
    try:
        d = query(client, '{ markerWall { id scene { id } } markerStrings(sort: "count") { title count } }')["data"]
        assert len(d["markerWall"]) == 3 and d["markerWall"][0]["scene"]["id"] == "7"
        assert d["markerStrings"] == [{"title": "Tag", "count": 2}, {"title": "Other", "count": 1}]
    finally:
        client.app.state.marker_index = None

    d = query(client, """mutation { a: sceneIncrementO(id: 7) b: sceneDecrementO(id: 7) c: sceneIncrementPlayCount(id: 7)
        d: sceneResetPlayCount(id: 7) e: sceneResetActivity(id: 7, reset_resume: true, reset_duration: true)
        f: sceneMarkersDestroy(ids: [104]) }""")
    assert "errors" not in d, d
    assert d["data"]["e"] is True and d["data"]["f"] is True
    assert _sent("/api/videos/7/play/reset") and _sent("/api/videos/7/activity/reset") and _sent("/api/videos/7/segments/104", "DELETE")
    assert "AI tagger" in query(client, "mutation { sceneMarkersDestroy(ids: [104, 100]) }")["errors"][0]["message"]
    assert "both together" in query(client, "mutation { sceneResetActivity(id: 7, reset_resume: true) }")["errors"][0]["message"]


def test_review_fixes(client, tmp_path, monkeypatch):
    # an unexpected error never carries its own text to the client (it could hold a header value or an address)
    async def boom(*a, **k):
        raise ValueError("Illegal header value b'Bearer SECRET'")

    monkeypatch.setattr(client.app.state.cove, "get_or_none", boom)
    message = query(client, "{ findTag(id: 5) { id } }")["errors"][0]["message"]
    assert "SECRET" not in message and "Internal bridge error" in message
    monkeypatch.undo()

    # path pieces that would climb out of the HLS folder or add a query never reach Cove
    for bad in ("/scene/7/hls/..", "/scene/7/hls/segment/..", "/scene/7/hls/segment/x%3Finjected=1"):
        before = len(fake_cove.calls)
        assert client.get(bad).status_code == 404 and len(fake_cove.calls) == before, bad

    # a player that sends the key in the URL gets it on the playlist's children too; Cove's own token never passes
    text = media._rewrite_playlist('#EXT-X-MAP:URI="/api/stream/video/7/hls/init.mp4?access_token=s"\n/api/stream/video/7/hls/360p.m3u8?fileId=70&access_token=s\n', 7, "hls/", "k y")
    assert text == '#EXT-X-MAP:URI="hls/init.mp4?apikey=k%20y"\nhls/360p.m3u8?fileId=70&apikey=k%20y\n'

    # the access log masks the key
    record = __import__("logging").LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d', ("1.2.3.4", "GET", "/scene/7/stream?apikey=abc123&x=1", "1.1", 200), None)
    main._MaskKey().filter(record)
    assert "abc123" not in record.getMessage() and "apikey=***&x=1" in record.getMessage()

    # pruning the picture cache leaves the marker index alone
    monkeypatch.setattr(media, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(media, "CACHE_MAX_BYTES", 10)
    (tmp_path / "markers.sqlite").write_bytes(b"x" * 100)
    (tmp_path / "ab").mkdir()
    picture = tmp_path / "ab" / ("ab" + "0" * 38)
    picture.write_bytes(b"y" * 100)
    media._prune()
    assert (tmp_path / "markers.sqlite").exists() and not picture.exists()

    # limits on what one request may fan out into
    too_many = query(client, "query($i:[Int!]){ findPerformers(performer_ids:$i){ count performers { id } } }", {"i": list(range(1, 1002))})
    assert "more than 1000 ids" in too_many["errors"][0]["message"]
    assert "more than 50 times" in query(client, "mutation($t:[Timestamp!]){ sceneAddPlay(id:7, times:$t){ count } }", {"t": ["2025-01-01T00:00:00Z"] * 51})["errors"][0]["message"]

    # the open health page says little; details need the key
    assert set(client.get("/healthz", headers={"ApiKey": ""}).json()) == {"status", "bridge"}
    assert "cove" in client.get("/healthz").json() and client.get("/livez", headers={"ApiKey": ""}).json() == {"status": "ok"}

    # tracking switched off: nothing is written even if a client sends it
    monkeypatch.setitem(client.app.state.cfg, "track_activity", False)
    before = len(_sent("/api/playback/intervals"))
    run(client, "SceneSaveActivity", {"scene_id": "7", "resume_time": 5.0, "playDuration": 1.0})
    assert len(_sent("/api/playback/intervals")) == before


def test_cove_only_extras(client):
    searches = lambda: [c[2] for c in fake_cove.calls if c[1] == "/api/ext/ai-visual/videos/search"]  # noqa: E731
    # "~..." asks for search by description outright: ranked by Cove, the count is Cove's
    body = run(client, "FindScenes", {"filter": {"q": "~a beach at sunset", "per_page": 5, "sort": "date"}})
    assert "errors" not in body, body
    assert body["data"]["findScenes"]["scenes"][0]["id"] == "7"
    assert run(client, "CountScenes", {"filter": {"q": "~a beach at sunset"}})["data"]["findScenes"]["count"] == 12
    assert {"findFilter": {"q": "a beach at sunset", "page": 1, "perPage": 5}} in searches()
    # a plain search that finds nothing by text falls back to it; one that finds something does not
    before = len(searches())
    assert run(client, "CountScenes", {"filter": {"q": "nothing by that name"}})["data"]["findScenes"]["count"] == 12
    assert len(searches()) == before + 1
    run(client, "FindScenes", {"filter": {"q": "T"}})
    assert len(searches()) == before + 1
    # not inside another filter, and not when switched off
    run(client, "CountScenes", {"filter": {"q": "~x"}, "scene_filter": {"organized": True}})
    assert len(searches()) == before + 1

    # a Cove dynamic group as a row, in the group's own order, each video once
    row = run(client, "FindSavedFilter", {"id": "cove-group-g"})["data"]["findSavedFilter"]
    assert row["name"] == "G" and row["object_filter"]["url"]["value"] == "cove:feed/group-4"
    in_group = {"scene_filter": {"url": {"value": "cove:feed/group-4", "modifier": "EQUALS"}}}
    assert run(client, "CountScenes", in_group)["data"]["findScenes"]["count"] == 1
    assert [s["id"] for s in run(client, "FindScenes", in_group)["data"]["findScenes"]["scenes"]] == ["7"]
    # one row per recommender; a row this Cove does not have is an empty row, not an error
    assert run(client, "FindSavedFilter", {"id": "cove-rec-engagement"})["data"]["findSavedFilter"]["name"].startswith("Recommended")
    missing = run(client, "FindSavedFilter", {"id": "cove-group-no-such-group"})
    assert "errors" not in missing and missing["data"]["findSavedFilter"]["object_filter"]["url"]["value"] == "cove:feed/none"


def test_other_tools(client, monkeypatch):
    # stasharr asks "do I have the scene with this StashDB id?"
    body = query(client, '{ findScenes(scene_filter: {stash_id_endpoint: {stash_id: "abc-1", endpoint: "https://stashdb.org/graphql", modifier: EQUALS}}) { scenes { id } } }')
    assert "errors" not in body, body
    sent = [c[2] for c in fake_cove.calls if c[1] == "/api/videos/find"][-1]["objectFilter"]
    assert sent == {"remoteIdValueCriterion": {"value": "abc-1", "modifier": "equals"},
                    "remoteIdCriterion": {"value": "https://stashdb.org/graphql", "modifier": "equals"}}
    assert "errors" not in query(client, '{ findPerformers(performer_filter: {stash_id_endpoint: {stash_id: "p-1", modifier: EQUALS}}) { count } }')

    # Whisparr's connection: test, then scan (+identify) after an import, clean after a delete. Off unless allowed.
    assert "errors" not in query(client, "{ systemStatus { databaseSchema databasePath configPath appSchema status } }")
    scan = 'mutation { metadataScan(input: {paths: ["/data/new"], scanGenerateCovers: true}) }'
    assert "allow_jobs is off" in query(client, scan)["errors"][0]["message"] and not _sent("/api/metadata/scan")
    monkeypatch.setitem(client.app.state.cfg, "allow_jobs", True)
    assert query(client, scan)["data"]["metadataScan"] == "j1"
    assert _sent("/api/metadata/scan")[-1]["paths"] == ["/data/new"] and _sent("/api/metadata/scan")[-1]["scanGenerateCovers"] is True
    assert query(client, 'mutation { metadataClean(input: {paths: ["/data/old"], dryRun: false}) }')["data"]["metadataClean"] == "j2"
    assert _sent("/api/metadata/clean")[-1] == {"paths": ["/data/old"], "dryRun": False}
    # never the whole library
    assert "whole library" in query(client, "mutation { metadataClean(input: {dryRun: false}) }")["errors"][0]["message"]
    assert query(client, "mutation { metadataGenerate(input: {sprites: true, sceneIDs: [7]}) }")["data"]["metadataGenerate"] == "j3"
    assert _sent("/api/metadata/generate")[-1]["videoIds"] == [7] and _sent("/api/metadata/generate")[-1]["sprites"] is True
    assert query(client, "mutation { metadataIdentify(input: {sources: [], sceneIDs: [7]}) }")["data"]["metadataIdentify"] == "j4"
    # the job list comes from Cove
    jobs = query(client, "{ jobQueue { id status description progress } findJob(input: {id: \"j1\"}) { id status } }")["data"]
    assert jobs["jobQueue"] == [{"id": "j1", "status": "RUNNING", "description": "Scanning", "progress": 0.5}] and jobs["findJob"]["id"] == "j1"


def test_browser_access_is_only_for_listed_sites(monkeypatch):
    preflight = {"Origin": "https://stashdb.org", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "apikey,content-type"}
    with TestClient(main.create_app()) as plain:
        assert "access-control-allow-origin" not in plain.options("/graphql", headers=preflight).headers
    monkeypatch.setattr(main.config, "load", lambda: {**main.config.DEFAULTS, "cors_origins": ["https://stashdb.org"]})
    with TestClient(main.create_app()) as allowed:
        ok = allowed.options("/graphql", headers=preflight)
        assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "https://stashdb.org"
        other = allowed.options("/graphql", headers={**preflight, "Origin": "https://example.org"})
        assert "access-control-allow-origin" not in other.headers
