"""The small part of the Audiobookshelf API this service needs."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)


class AbsClient:
    def __init__(self, url: str, token: str, timeout: float = 30):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def _get(self, path: str, **params) -> dict:
        r = self.s.get(f"{self.url}{path}", params=params, timeout=self.timeout)
        r.raise_for_status()
        return r.json()

    def podcast_library_ids(self) -> list[str]:
        libs = self._get("/api/libraries").get("libraries", [])
        return [lib["id"] for lib in libs if lib.get("mediaType") == "podcast"]

    def recent_episodes(self, library_id: str, limit: int = 100) -> list[dict]:
        """Newest episodes in a library, each with libraryItemId and audioFile."""
        try:
            data = self._get(f"/api/libraries/{library_id}/recent-episodes", limit=limit, page=0)
            return data.get("episodes", [])
        except requests.HTTPError as e:
            log.warning("recent-episodes failed (%s); falling back to per-item listing", e)
            return self._episodes_via_items(library_id)

    def _episodes_via_items(self, library_id: str, items: int = 25) -> list[dict]:
        data = self._get(
            f"/api/libraries/{library_id}/items", limit=items, sort="updatedAt", desc=1
        )
        episodes: list[dict] = []
        for it in data.get("results", []):
            full = self._get(f"/api/items/{it['id']}", expanded=1)
            media = full.get("media", {})
            for ep in media.get("episodes", []):
                ep.setdefault("libraryItemId", it["id"])
                ep.setdefault("podcast", {"metadata": media.get("metadata", {})})
                episodes.append(ep)
        return episodes

    def started_episode_ids(self) -> set[str]:
        """Episodes any user has started or finished. These are never cut,
        so nobody's position jumps mid-listen."""
        progress: list[dict] = []
        try:
            for u in self._get("/api/users").get("users", []):
                progress += self._get(f"/api/users/{u['id']}").get("mediaProgress", [])
        except requests.HTTPError:
            # Token isn't an admin's: only this user's progress is visible.
            progress = self._get("/api/me").get("mediaProgress", [])
        return {
            p["episodeId"]
            for p in progress
            if p.get("episodeId") and (p.get("isFinished") or (p.get("currentTime") or 0) > 5)
        }

    def scan_item(self, item_id: str) -> None:
        r = self.s.post(f"{self.url}/api/items/{item_id}/scan", timeout=120)
        r.raise_for_status()
