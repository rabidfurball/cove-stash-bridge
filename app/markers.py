"""Scene markers from Cove's AI segments.

Cove stores short AI segments per tag. A Stash marker is a run of them: neighbours closer than the tag's
maximum gap are joined, and runs shorter than its minimum duration are dropped. Both numbers can be set per
tag in optional CSV rule files (BRIDGE_RULES directory; columns: anything, tag name, minimum duration in
seconds, maximum gap in seconds); tags without a rule use DEFAULT_RULE.

This module covers one scene at a time (scene page, player, "play all markers" of a scene). Browsing
markers across the library uses the index (marker_index.py), which also issues the ids AI markers keep.
"""
import asyncio
import csv
import logging
import os
import time

from .cove import Cove

log = logging.getLogger("bridge.markers")

RULES_DIR = os.environ.get("BRIDGE_RULES", "/rules")
RULE_FILES = ("actions.csv", "positions.csv")  # later files win
DEFAULT_RULE = (12.0, 6.0)  # (MinMarkerDuration, MaxGap) for tags in no file
AI_SOURCE = "ext:ai.tagging"
USER_SOURCE = "user"

_rules: dict[str, tuple[float, float]] = {}
_rules_loaded = 0.0


def load_rules() -> dict[str, tuple[float, float]]:
    """Per-tag (min duration, max gap), re-read every 10 minutes."""
    global _rules, _rules_loaded
    if time.monotonic() - _rules_loaded < 600 and _rules_loaded:
        return _rules
    rules: dict[str, tuple[float, float]] = {}
    for name in RULE_FILES:
        try:
            with open(os.path.join(RULES_DIR, name), encoding="utf-8", newline="") as fh:
                for row in list(csv.reader(fh))[1:]:
                    if len(row) >= 4 and row[1].strip():
                        try:
                            rules[row[1].strip()] = (float(row[2]), float(row[3]))
                        except ValueError:
                            continue
        except OSError as e:
            log.warning("merge rules %s not readable (%s): defaults %s apply", name, e, DEFAULT_RULE)
    _rules, _rules_loaded = rules, time.monotonic()
    return rules


def merge_spans(spans: list[tuple[float, float, int]], min_dur: float, max_gap: float) -> list[tuple[float, float, int]]:
    """(start, end, segment id) rows of one tag -> merged (start, end, smallest segment id)."""
    merged: list[list] = []
    for start, end, seg_id in sorted(spans):
        if merged and start - merged[-1][1] <= max_gap:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2] = min(merged[-1][2], seg_id)
        else:
            merged.append([start, end, seg_id])
    return [(s, e, i) for s, e, i in merged if e - s >= min_dur]


def from_segments(segments: list[dict], rules: dict[str, tuple[float, float]]) -> list[dict]:
    """Cove segment rows of one video -> marker rows sorted by start time."""
    by_tag: dict[int, list[tuple[float, float, int]]] = {}
    names: dict[int, str] = {}
    stamps: dict[int, tuple[str, str]] = {}
    out: list[dict] = []
    for s in segments:
        tag_id, start = s.get("tagId"), s.get("startSec")
        if not tag_id or start is None:
            continue
        end = s.get("endSec")
        stamps[s["id"]] = (s.get("createdAt"), s.get("updatedAt"))
        if s.get("sourceKey") == AI_SOURCE:
            by_tag.setdefault(tag_id, []).append((float(start), float(end if end is not None else start), s["id"]))
            names[tag_id] = s.get("tagName") or ""
        elif s.get("sourceKey") == USER_SOURCE:  # a marker someone made by hand: shown as it is
            out.append({"id": s["id"], "tag_id": tag_id, "tag_name": s.get("tagName") or "", "title": s.get("title") or "",
                        "seconds": float(start), "end_seconds": float(end) if end is not None else None, "source": "user"})
    for tag_id, spans in by_tag.items():
        min_dur, max_gap = rules.get(names[tag_id], DEFAULT_RULE)
        for start, end, seg_id in merge_spans(spans, min_dur, max_gap):
            out.append({"id": seg_id, "tag_id": tag_id, "tag_name": names[tag_id], "title": names[tag_id],
                        "seconds": start, "end_seconds": end, "source": "ai"})
    for m in out:
        m["segment_id"] = m["id"]  # the index may give the marker another id (marker_index.py); this one stays
        m["created_at"], m["updated_at"] = stamps.get(m["id"], (None, None))
    return sorted(out, key=lambda m: (m["seconds"], m["tag_name"]))


async def for_video(cove: Cove, video_id: int, index=None) -> list[dict]:
    """One video's markers, read live from Cove. With the index they carry its lasting ids (and refresh it)."""
    async def load():
        segments = await cove.get_or_none(f"/api/videos/{video_id}/segments") or []
        rows = from_segments(segments, load_rules())
        if index is not None:
            rows = await asyncio.to_thread(index.replace_video, video_id, rows)
        return rows

    return await cove.cached(f"markers:{video_id}", 120, load)
