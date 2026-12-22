"""The small part of the Audiobookshelf API this service needs."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)


def explain(exc: Exception, url: str = "") -> str:
    """A plain-language reason for a failed Audiobookshelf request."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        if code == 401:
            return "Audiobookshelf rejected the API key (401). Check it on the Settings tab."
        if code == 403:
            return "The API key works but isn't an admin's (403). Use a key for an admin user."
        if code == 404:
            return (f"Reached {url or 'the server'}, but there's no Audiobookshelf API there (404). "
                    "Check the address, including any sub-path such as /audiobookshelf.")
        return f"Audiobookshelf answered {code}: {exc.response.reason}"
    if isinstance(exc, requests.exceptions.MissingSchema) or isinstance(exc, requests.exceptions.InvalidURL):
        return f"'{url}' isn't a valid address. It should look like http://192.168.1.10:13378"
    if isinstance(exc, requests.ConnectionError):
        return (f"Can't reach Audiobookshelf at {url or 'that address'}. Check the address and port, "
                "and that this container can reach it (same Docker network, or the NAS's LAN IP).")
    if isinstance(exc, requests.Timeout):
        return f"Audiobookshelf at {url or 'that address'} didn't answer in time."
    if isinstance(exc, ValueError) and "JSON" in str(exc):
        return (f"Something answered at {url}, but it isn't the Audiobookshelf API. "
                "Check the address, including any sub-path such as /audiobookshelf.")
    return str(exc)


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

    def check(self) -> dict:
        """Who the key belongs to, and how many podcast libraries it can see.
        Raises on any failure; pass the exception to explain()."""
        me = self._get("/api/me")
        libs = self._get("/api/libraries").get("libraries", [])
        return {
            "user": me.get("username", "?"),
            "admin": me.get("type") in ("admin", "root"),
            "podcast_libraries": sum(1 for lib in libs if lib.get("mediaType") == "podcast"),
        }

    def podcast_library_ids(self) -> list[str]:
        libs = self._get("/api/libraries").get("libraries", [])
        return [lib["id"] for lib in libs if lib.get("mediaType") == "podcast"]

    def recent_episodes(self, library_id: str, limit: int = 100, max_pages: int = 50) -> list[dict]:
        """Episodes in a library, each with libraryItemId and audioFile.
        Audiobookshelf sorts them by publish date, so an old episode downloaded
        just now can be on any page: read them all."""
        try:
            episodes: list[dict] = []
            for page in range(max_pages):
                batch = self._get(f"/api/libraries/{library_id}/recent-episodes",
                                  limit=limit, page=page).get("episodes", [])
                episodes += batch
                if len(batch) < limit:
                    break
            return episodes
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

    def listening(self) -> dict[str, dict]:
        """Episodes any user has started or finished: {episode id: {position,
        updated, partway}}. Position is the furthest anyone partway through has
        got; partway is False if everyone who started it has finished it."""
        progress: list[dict] = []
        try:
            for u in self._get("/api/users").get("users", []):
                progress += self._get(f"/api/users/{u['id']}").get("mediaProgress", [])
        except requests.HTTPError:
            # Token isn't an admin's: only this user's progress is visible.
            progress = self._get("/api/me").get("mediaProgress", [])
        out: dict[str, dict] = {}
        for p in progress:
            pos, finished = p.get("currentTime") or 0, bool(p.get("isFinished"))
            if not p.get("episodeId") or not (finished or pos > 5):
                continue
            e = out.setdefault(p["episodeId"], {"position": 0.0, "updated": 0.0, "partway": False})
            if not finished:
                e["partway"] = True
                e["position"] = max(e["position"], pos)
                e["updated"] = max(e["updated"], (p.get("lastUpdate") or 0) / 1000)
        return out

    def scan_item(self, item_id: str) -> None:
        r = self.s.post(f"{self.url}/api/items/{item_id}/scan", timeout=120)
        r.raise_for_status()

    # ---- podcast subscriptions ----
    def _send(self, method: str, path: str, body) -> requests.Response:
        r = self.s.request(method, f"{self.url}{path}", json=body, timeout=120)
        r.raise_for_status()
        return r

    def library_items(self, library_id: str) -> list[dict]:
        return self._get(f"/api/libraries/{library_id}/items").get("results", [])

    def item(self, item_id: str) -> dict:
        return self._get(f"/api/items/{item_id}", expanded=1)

    def update_podcast(self, item_id: str, settings: dict) -> None:
        self._send("PATCH", f"/api/items/{item_id}/media", settings)

    def feed_episodes(self, feed_url: str) -> list[dict]:
        """Episodes listed in a podcast's RSS feed, as Audiobookshelf parses them."""
        r = self._send("POST", "/api/podcasts/feed", {"rssFeed": feed_url})
        return (r.json().get("podcast") or {}).get("episodes", [])

    def download_episodes(self, item_id: str, episodes: list[dict]) -> None:
        # Answers a plain "OK", not JSON.
        self._send("POST", f"/api/podcasts/{item_id}/download-episodes", episodes)
