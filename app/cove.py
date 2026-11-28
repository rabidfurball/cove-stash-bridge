"""Thin async client for Cove's REST API, plus two small caches."""
import asyncio
import logging
import time
from typing import Any

import httpx

from . import config

log = logging.getLogger("bridge.cove")


class CoveError(Exception):
    def __init__(self, status: int, path: str, body: str = ""):
        super().__init__(f"Cove answered {status} for {path}: {body[:200]}")
        self.status = status


CACHE_ENTRIES = 5000


class Cove:
    def __init__(self, base_url: str | None = None, token: str | None = None, transport=None):
        self.client = httpx.AsyncClient(
            base_url=base_url or config.COVE_URL,
            headers={"Authorization": f"Bearer {(token if token is not None else config.COVE_PAT).strip()}"},
            timeout=httpx.Timeout(30.0, read=120.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
            follow_redirects=True,
            transport=transport,
        )
        self._cache: dict[str, tuple[float, Any]] = {}
        self._refreshing: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    async def close(self) -> None:
        await self.client.aclose()

    async def get(self, path: str, **params) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        r = await self.client.get(path, params=params)
        return self._json(r, path)

    async def post(self, path: str, body: dict) -> Any:
        r = await self.client.post(path, json=body)
        return self._json(r, path)

    async def send(self, method: str, path: str, body: dict | None = None, **params) -> Any:
        """Any verb; for Cove's write endpoints, most of which answer 204 with no body."""
        params = {k: v for k, v in params.items() if v is not None}
        r = await self.client.request(method, path, json=body, params=params)
        return self._json(r, path)

    async def get_or_none(self, path: str, **params) -> Any:
        """GET that turns "not found" into None (a missing entity is not an error for the app)."""
        try:
            return await self.get(path, **params)
        except CoveError as e:
            if e.status == 404:
                return None
            raise

    @staticmethod
    def _json(r: httpx.Response, path: str) -> Any:
        if r.status_code >= 400:
            raise CoveError(r.status_code, path, r.text)
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return r.text

    async def cached(self, key: str, ttl: float, loader, stale_ok: bool = False) -> Any:
        """Value from memory for `ttl` seconds. With stale_ok an expired value is still returned at once
        and refreshed in the background, so no request waits for a slow Cove query twice."""
        hit = self._cache.get(key)
        now = time.monotonic()
        if hit and hit[0] > now:
            return hit[1]
        if hit and stale_ok:
            if key not in self._refreshing:
                self._refreshing.add(key)
                task = asyncio.create_task(self._refresh(key, ttl, loader))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
            return hit[1]
        value = await loader()
        self._store(key, ttl, value)
        return value

    def _store(self, key: str, ttl: float, value) -> None:
        """Keys can come from client-chosen ids, so the cache is bounded: expired entries go first, then the
        ones closest to expiring."""
        now = time.monotonic()
        if len(self._cache) >= CACHE_ENTRIES:
            for stale in [k for k, (expires, _) in self._cache.items() if expires <= now]:
                del self._cache[stale]
            for old in sorted(self._cache, key=lambda k: self._cache[k][0])[: max(0, len(self._cache) - CACHE_ENTRIES * 3 // 4)]:
                del self._cache[old]
        self._cache[key] = (now + ttl, value)

    async def _refresh(self, key: str, ttl: float, loader) -> None:
        try:
            self._store(key, ttl, await loader())
        except Exception as e:  # noqa: BLE001 - keep serving the old value
            log.warning("refresh of %s failed: %s", key, e)
        finally:
            self._refreshing.discard(key)

    # ---- shared lookups ------------------------------------------------------------------

    async def video(self, video_id: int) -> dict | None:
        """One video record. A page of the app asks for the same video several times within seconds (scene page,
        its markers, its streams, the player's duration), and each question costs Cove a token check."""
        return await self.cached(f"video:{video_id}", 20, lambda: self.get_or_none(f"/api/videos/{video_id}"))

    def forget(self, *keys: str) -> None:
        """Drop cached answers after a write, so the next read shows the change."""
        for key in keys:
            self._cache.pop(key, None)

    async def tags_by_id(self) -> dict[int, dict]:
        """Every tag with its counts, keyed by id (Cove video lists carry tag ids only)."""

        async def load() -> dict[int, dict]:
            out: dict[int, dict] = {}
            page = 1
            while True:
                res = await self.post(
                    "/api/tags/find",
                    {"findFilter": {"page": page, "perPage": 1000, "sort": "name", "direction": "asc"}},
                )
                for t in res.get("items", []):
                    out[int(t["id"])] = t
                if len(out) >= res.get("totalCount", 0) or not res.get("items"):
                    return out
                page += 1

        # The query with counts takes Cove 0.7-2 s, so it is refreshed in the background (and warmed at start).
        return await self.cached("tags", 300, load, stale_ok=True)

    async def engagement(self, host_type: str, ids: list[int]) -> dict[int, dict]:
        """Per-user plays, likes, rating and resume position for a page of entities."""
        if not ids:
            return {}
        rows = await self.post("/api/engagement/batch", {"hostType": host_type, "hostIds": ids})
        return {int(r["hostId"]): r for r in rows or []}
