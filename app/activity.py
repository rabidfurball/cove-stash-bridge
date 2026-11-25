"""Play tracking from the TV, written to Cove.

What the app sends while a scene plays (TrackActivityPlaybackListener in the app):

* sceneSaveActivity(id, resume_time, playDuration) about every 10 s of playing, on pause and at the end.
  resume_time is the position in seconds (0 once 98% has played), playDuration the seconds played since
  the previous save.
* sceneAddPlay(id) once per scene per session, when the played share reaches ui.minimumPlayPercent.

Cove side:

* POST /api/playback/intervals stores the resume position, the watched seconds and which parts were
  watched. With state "active" or "paused" it never counts a view (checked in Cove's
  UserEngagementService), so the play count comes only from
* POST /api/videos/{id}/play, which adds one view and one dated play-history row. That keeps
  "view count = number of history rows" true, as for plays imported from Stash.

The bridge never sends "ended": Cove would then count a second view by its own rule.
"""
import time
import uuid

IDLE_SECONDS = 1800  # Cove starts a new viewing session after 30 idle minutes; so does the bridge
SURFACE = "androidtv"

_sessions: dict[tuple[str, int], dict] = {}


def session(key: str, video_id: int) -> dict:
    """The current viewing session of one TV key on one video: {"id": guid, "last": last position}."""
    now = time.monotonic()
    for stale in [k for k, v in _sessions.items() if now - v["seen"] > IDLE_SECONDS]:
        del _sessions[stale]
    entry = _sessions.get((key, video_id))
    if entry is None:
        entry = _sessions[(key, video_id)] = {"id": str(uuid.uuid4()), "last": 0.0, "seen": now}
    entry["seen"] = now
    return entry


def intervals_body(entry: dict, video_id: int, duration: float, resume_time, play_duration) -> dict:
    """The body for POST /api/playback/intervals for one sceneSaveActivity call."""
    played = max(0.0, float(play_duration or 0))
    position = float(resume_time) if resume_time is not None else -1.0  # negative: Cove keeps its position
    watched: list[dict] = []
    if played > 0:
        if position > 0:
            start, end = max(0.0, position - played), position
        else:
            # The app reports position 0 when the scene has finished: the watched part is the stretch after
            # the last position it reported.
            start = entry["last"]
            end = start + played
        if duration > 0:
            end = min(end, duration)
        if end > start:
            watched.append({"startSec": round(start, 3), "endSec": round(end, 3)})
    if position > 0:
        entry["last"] = position
    return {
        "hostType": "video",
        "hostId": video_id,
        "sessionId": entry["id"],
        "mediaDurationSec": round(duration, 3),
        "currentPositionSec": round(position, 3),
        # Saves arrive every ~10 s while playing; a shorter one is a pause or stop. Cosmetic in Cove.
        "state": "active" if played >= 9 else "paused",
        "intervals": watched,
        "surface": SURFACE,
    }
