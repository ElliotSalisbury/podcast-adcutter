"""Keeps a live connection to Audiobookshelf (the Socket.IO one its own web
page uses), so new episodes and podcasts are handled within seconds.

This only shortens the wait: the regular check still runs, so nothing is lost
while the connection is down.
"""
from __future__ import annotations

import logging
import threading
import time
from urllib.parse import urlsplit

import socketio

log = logging.getLogger("adcutter")

SETTLE_SECONDS = 2      # let Audiobookshelf finish saving before we look
AUTH_TIMEOUT = 20
RETRY_MIN, RETRY_MAX = 5, 300


def split_url(url: str) -> tuple[str, str]:
    """('http://host:port', 'sub/path/socket.io') for an Audiobookshelf address."""
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}", f"{u.path.strip('/')}/socket.io".lstrip("/")


class LiveListener:
    def __init__(self, runner):
        self.runner = runner
        self.connected = False
        self.error = ""
        self._was_connected = False
        self._poke = threading.Event()

    def reconnect(self) -> None:
        """The address or key changed: drop the connection and use the new one now."""
        self._poke.set()

    def run_forever(self) -> None:
        delay = RETRY_MIN
        while True:
            self._poke.clear()
            url, token = self.runner.abs_url, self.runner.abs_token
            if not url or not token:
                self._poke.wait(30)
                continue
            worked = False
            try:
                worked = self._session(url, token)
            except Exception as exc:  # noqa: BLE001
                self._failed(str(exc) or type(exc).__name__)
            finally:
                self.connected = False
            delay = RETRY_MIN if worked else min(delay * 2, RETRY_MAX)
            if self._poke.wait(delay):
                delay = RETRY_MIN

    def _failed(self, reason: str) -> None:
        if reason != self.error:  # say it once, not on every retry
            log.warning("no live connection to Audiobookshelf (%s); still checking every %d min",
                        reason, self.runner.cfg.poll_interval_seconds // 60)
        self.error = reason

    def _session(self, url: str, token: str) -> bool:
        """One connection, until it drops. True if it was ever authenticated."""
        origin, path = split_url(url)
        sio = socketio.Client(reconnection=False)
        ready, refused = threading.Event(), threading.Event()

        @sio.event
        def connect():
            sio.emit("auth", token)

        @sio.on("init")
        def on_init(*_):
            ready.set()

        @sio.on("auth_failed")
        def on_auth_failed(*_):
            refused.set()

        @sio.on("episode_added")
        def on_episode(ep=None, *_):
            log.info("Audiobookshelf downloaded '%s'", (ep or {}).get("title", "an episode"))
            self._later(self.runner.episode_arrived)

        @sio.on("item_added")
        def on_item(item=None, *_):
            self._items([item])

        @sio.on("items_added")
        def on_items(items=None, *_):
            self._items(items)

        try:
            sio.connect(origin, socketio_path=path, wait_timeout=15)
            deadline = time.time() + AUTH_TIMEOUT
            while not ready.wait(0.2):
                if refused.is_set():
                    self._failed("the API key was rejected")
                    return False
                if time.time() > deadline or not sio.connected:
                    self._failed("it didn't accept the connection")
                    return False
            self.connected, self.error = True, ""
            log.info("live connection to Audiobookshelf is up")
            if self._was_connected:
                self.runner.wake.set()  # catch up on anything missed while it was down
            self._was_connected = True
            while sio.connected and not self._poke.wait(1):
                pass
            if not self._poke.is_set():
                self._failed("connection lost")
            return True
        finally:
            self.connected = False
            sio.disconnect()

    def _items(self, items) -> None:
        if any((it or {}).get("mediaType") == "podcast" for it in items or []):
            # Not left to the main loop: that may be busy transcribing for a while.
            self._later(self.runner.setup_new_podcasts)

    @staticmethod
    def _later(fn) -> None:
        t = threading.Timer(SETTLE_SECONDS, fn)
        t.daemon = True
        t.start()
