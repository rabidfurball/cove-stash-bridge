"""Library-wide marker index.

Stash can list, filter, sort and count markers across the whole library; Cove's equivalent (span search)
re-reads every video's segments per request and filters differently. So the bridge keeps its own small
table: one row per marker, built per video with the merge rules in markers.py.

* Storage: SQLite in the cache volume. Rebuildable: delete the file and it is built again.
* First build: one Cove request per video, throttled (about half an hour for 3,200 videos).
* Upkeep: every few minutes, videos whose segments changed since the last look are re-read (the AI re-tag
  replaces a video's segments, which shows up as newer segment rows); new videos are added; and a few of
  the longest-unchecked videos are re-read each round, so anything missed heals within a day.

Marker ids. A marker made by hand keeps its Cove segment id (the id the bridge needs to edit it). An AI
marker gets an id issued here (from ISSUED_FROM upwards, far above any segment id): Cove replaces a video's
segments when it is re-tagged, so a segment id would not survive that. When a video is read again, each new
marker takes over the id of the old marker of the same tag it overlaps most; only markers with no such
predecessor get a new id.
"""
import asyncio
import logging
import os
import sqlite3
import threading
import time

from . import markers
from .cove import Cove

log = logging.getLogger("bridge.marker_index")

PATH = os.environ.get("BRIDGE_MARKER_DB") or os.path.join(os.environ.get("BRIDGE_CACHE", "/cache"), "markers.sqlite")
BUILD_DELAY = float(os.environ.get("BRIDGE_INDEX_DELAY", "0.35"))  # pause between videos: keeps Cove's load low
ROUND_SECONDS = 300
REFRESH_PER_ROUND = 30
ISSUED_FROM = 1_000_000_000  # ids below this are Cove segment ids (below 2^31: the app may hold ids as Int)
SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS markers (
  id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL, tag_id INTEGER NOT NULL, tag_name TEXT NOT NULL,
  title TEXT NOT NULL, seconds REAL NOT NULL, end_seconds REAL, source TEXT NOT NULL,
  created_at TEXT, updated_at TEXT, segment_id INTEGER);
CREATE INDEX IF NOT EXISTS markers_video ON markers(video_id);
CREATE INDEX IF NOT EXISTS markers_tag ON markers(tag_id);
CREATE TABLE IF NOT EXISTS videos (video_id INTEGER PRIMARY KEY, indexed_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

SORTS = {
    "title": "tag_name COLLATE NOCASE {d}, video_id, seconds",
    "seconds": "seconds {d}, id",
    "duration": "(COALESCE(end_seconds, seconds) - seconds) {d}, id",
    "scene_id": "video_id {d}, seconds",
    "scenes_updated_at": "video_id {d}, seconds",
    "created_at": "created_at {d}, id",
    "updated_at": "updated_at {d}, id",
}
_COLUMNS = "id, video_id, tag_id, tag_name, title, seconds, end_seconds, source, created_at, updated_at, segment_id"


class MarkerIndex:
    def __init__(self, path: str = PATH):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        self._migrate()
        self.building = False
        # One connection shared by worker threads: every use is serialised (find() also fills a temp table).
        self.lock = threading.RLock()

    # ---- writing ----------------------------------------------------------------------------------

    def _migrate(self) -> None:
        """Version 1 used the first segment id as every marker's id. Keep the rows; move AI markers to issued ids."""
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(markers)")}
        with self.db:
            self.db.execute("BEGIN")
            if "segment_id" not in columns:
                self.db.execute("ALTER TABLE markers ADD COLUMN segment_id INTEGER")
            self.db.execute("UPDATE markers SET segment_id = id WHERE segment_id IS NULL")
            self.db.execute(f"UPDATE markers SET id = id + {ISSUED_FROM} WHERE source = 'ai' AND id < {ISSUED_FROM}")
            self.db.execute("COMMIT")
        self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        log.info("marker index: schema version %d", SCHEMA_VERSION)

    def _next_id(self) -> int:
        row = self.db.execute("SELECT value FROM meta WHERE key = 'next_id'").fetchone()
        if row:
            return int(row["value"])
        top = self.db.execute("SELECT MAX(id) AS top FROM markers").fetchone()["top"] or 0
        return max(ISSUED_FROM, top + 1)

    def replace_video(self, video_id: int, rows: list[dict]) -> list[dict]:
        """Store one video's markers (rows from markers.from_segments) and return them with their lasting ids."""
        with self.lock:
            old: dict[int, list[tuple[float, float, int]]] = {}
            query = "SELECT id, tag_id, seconds, end_seconds FROM markers WHERE video_id = ? AND source = 'ai'"
            for r in self.db.execute(query, (video_id,)):
                old.setdefault(r["tag_id"], []).append((r["seconds"], r["end_seconds"] if r["end_seconds"] is not None else r["seconds"], r["id"]))
            next_id = self._next_id()
            taken: set[int] = set()
            out = []
            for m in rows:
                m = dict(m)
                m["segment_id"] = m.get("segment_id", m["id"])
                if m.get("source", "ai") == "ai":
                    start, end = m["seconds"], m["end_seconds"] if m.get("end_seconds") is not None else m["seconds"]
                    best, best_overlap = None, 0.0
                    for old_start, old_end, old_id in old.get(m["tag_id"], ()):
                        overlap = min(end, old_end) - max(start, old_start)
                        if old_id not in taken and (overlap > best_overlap or (best is None and abs(start - old_start) < 1.0)):
                            best, best_overlap = old_id, max(overlap, 0.0)
                    if best is None:
                        best, next_id = next_id, next_id + 1
                    taken.add(best)
                    m["id"] = best
                out.append(m)
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("DELETE FROM markers WHERE video_id = ?", (video_id,))
                self.db.executemany(
                    f"INSERT OR REPLACE INTO markers ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [(m["id"], video_id, m["tag_id"], m["tag_name"], m.get("title") or "", m["seconds"], m.get("end_seconds"),
                      m.get("source", "ai"), m.get("created_at"), m.get("updated_at"), m["segment_id"]) for m in out],
                )
                self.db.execute("INSERT OR REPLACE INTO videos (video_id, indexed_at) VALUES (?, ?)", (video_id, time.time()))
                self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('next_id', ?)", (str(next_id),))
                self.db.execute("COMMIT")
            return out

    def forget_videos(self, video_ids) -> None:
        with self.lock:
            for video_id in video_ids:
                self.db.execute("DELETE FROM markers WHERE video_id = ?", (video_id,))
                self.db.execute("DELETE FROM videos WHERE video_id = ?", (video_id,))

    def get(self, key: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def put(self, key: str, value: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # ---- reading ----------------------------------------------------------------------------------

    def known_videos(self) -> dict[int, float]:
        with self.lock:
            return {r["video_id"]: r["indexed_at"] for r in self.db.execute("SELECT video_id, indexed_at FROM videos")}

    def stats(self) -> dict:
        with self.lock:
            row = self.db.execute("SELECT (SELECT COUNT(*) FROM markers) AS m, (SELECT COUNT(*) FROM videos) AS v").fetchone()
            return {"markers": row["m"], "videos": row["v"], "building": self.building}

    def tag_counts(self) -> dict[int, int]:
        with self.lock:
            return {r["tag_id"]: r["n"] for r in self.db.execute("SELECT tag_id, COUNT(*) AS n FROM markers GROUP BY tag_id")}

    def by_ids(self, ids: list[int]) -> list[dict]:
        with self.lock:
            if not ids:
                return []
            marks = ",".join("?" * len(ids))
            return [dict(r) for r in self.db.execute(f"SELECT {_COLUMNS} FROM markers WHERE id IN ({marks})", ids)]

    def for_videos(self, video_ids: list[int]) -> dict[int, list[dict]]:
        with self.lock:
            out: dict[int, list[dict]] = {}
            if video_ids:
                marks = ",".join("?" * len(video_ids))
                query = f"SELECT {_COLUMNS} FROM markers WHERE video_id IN ({marks}) ORDER BY video_id, seconds"
                for r in self.db.execute(query, video_ids):
                    out.setdefault(r["video_id"], []).append(dict(r))
            return out

    def titles(self, q: str | None = None, by_count: bool = False) -> list[dict]:
        """Distinct marker titles with how often each occurs (Stash's markerStrings)."""
        with self.lock:
            where, args = "WHERE title <> ''", []
            if q:
                where += " AND title LIKE ?"
                args.append(f"%{q}%")
            order = "n DESC, title COLLATE NOCASE" if by_count else "title COLLATE NOCASE"
            query = f"SELECT title, COUNT(*) AS n, MIN(id) AS id FROM markers {where} GROUP BY title ORDER BY {order}"
            return [{"id": str(r["id"]), "title": r["title"], "count": r["n"]} for r in self.db.execute(query, args)]

    def find(self, *, tags_in=None, tags_out=None, video_ids=None, duration=None, text=None, sort="title",
             descending=False, limit=25, offset=0) -> tuple[int, list[dict]]:
        """(total, one page of rows). `video_ids` None = any video; `duration` = (sql operator, seconds[, seconds2])."""
        with self.lock:
            where, args = [], []
            if tags_in:
                where.append(f"tag_id IN ({','.join('?' * len(tags_in))})")
                args += list(tags_in)
            if tags_out:
                where.append(f"tag_id NOT IN ({','.join('?' * len(tags_out))})")
                args += list(tags_out)
            if text:  # the app's search box: markers whose tag or title contains the words
                for word in str(text).split()[:6]:
                    where.append("(tag_name LIKE ? OR title LIKE ?)")
                    args += [f"%{word}%", f"%{word}%"]
            if duration:
                where.append(f"(COALESCE(end_seconds, seconds) - seconds) {duration[0]}")
                args += list(duration[1:])
            if video_ids is not None:
                self.db.execute("CREATE TEMP TABLE IF NOT EXISTS wanted (video_id INTEGER PRIMARY KEY)")
                self.db.execute("DELETE FROM wanted")
                self.db.executemany("INSERT OR IGNORE INTO wanted VALUES (?)", [(v,) for v in video_ids])
                where.append("video_id IN (SELECT video_id FROM wanted)")
            clause = ("WHERE " + " AND ".join(where)) if where else ""
            total = self.db.execute(f"SELECT COUNT(*) AS n FROM markers {clause}", args).fetchone()["n"]
            if limit == 0:
                return total, []
            if sort.startswith("random"):
                seed = int("".join(c for c in sort if c.isdigit()) or 1) % 2147483647
                order = f"((id * 1103515245 + {seed}) % 2147483647), id"  # same seed = same order on every page
            else:
                order = SORTS.get(sort, SORTS["title"]).format(d="DESC" if descending else "ASC")
            page = "" if limit < 0 else f"LIMIT {int(limit)} OFFSET {int(offset)}"
            rows = self.db.execute(f"SELECT {_COLUMNS} FROM markers {clause} ORDER BY {order} {page}", args)
            return total, [dict(r) for r in rows]


# ---- keeping it current -----------------------------------------------------------------------------


async def _index_video(index: MarkerIndex, cove: Cove, video_id: int) -> int:
    segments = await cove.get_or_none(f"/api/videos/{video_id}/segments") or []
    rows = markers.from_segments(segments, markers.load_rules())
    await asyncio.to_thread(index.replace_video, video_id, rows)
    return len(rows)


async def _changed_videos(index: MarkerIndex, cove: Cove) -> tuple[set[int], str | None]:
    """(videos with segment rows newer than the last look, the newest stamp seen). The caller stores the stamp
    once those videos have been read, so a failed round does not lose them."""
    since = index.get("segments_seen")
    if not since:
        return set(), None
    changed: set[int] = set()
    newest = since
    for page in range(1, 21):
        res = await cove.post("/api/segments/find", {
            "findFilter": {"page": page, "perPage": 1000, "sort": "updated_at", "direction": "desc", "skipCount": True},
            "objectFilter": {"hostType": "video", "updatedAtCriterion": {"value": since, "modifier": "greaterThan"}},
        })
        items = res.get("items") or []
        for s in items:
            changed.add(int(s["hostId"]))
            newest = max(newest, s.get("updatedAt") or since)
        if len(items) < 1000:
            break
    return changed, newest


async def run(index: MarkerIndex, cove: Cove) -> None:
    """Background task: first build, then upkeep rounds. Never raises; a failed round is retried."""
    await asyncio.sleep(5)
    while True:
        try:
            started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            ids = {int(i) for i in (await cove.post("/api/videos/find-ids", {})).get("ids") or []}
            known = index.known_videos()
            await asyncio.to_thread(index.forget_videos, [v for v in known if v not in ids])
            todo = sorted(ids - set(known))
            newest = None
            index.building = bool(todo) and len(todo) > len(ids) // 2
            if index.get("segments_seen") is None:
                index.put("segments_seen", started)
            else:
                changed, newest = await _changed_videos(index, cove)
                todo += [v for v in changed if v in ids and v not in todo]
            oldest = sorted(known.items(), key=lambda kv: kv[1])[:REFRESH_PER_ROUND]
            todo += [v for v, _ in oldest if v in ids and v not in todo]
            done = found = failed = 0
            for video_id in todo:
                try:
                    found += await _index_video(index, cove, video_id)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - one unreadable video must not hold up all the others
                    failed += 1
                    log.warning("marker index: video %s skipped this round: %s", video_id, e)
                done += 1
                if done % 250 == 0:
                    log.info("marker index: %d of %d videos read this round", done, len(todo))
                await asyncio.sleep(BUILD_DELAY)
            index.building = False
            if newest and not failed:
                index.put("segments_seen", newest)
            log.info("marker index round: %d videos read (%d markers, %d skipped); totals %s", done, found, failed, index.stats())
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - keep the bridge serving; try again next round
            log.warning("marker index round failed: %s", e)
        await asyncio.sleep(ROUND_SECONDS)
