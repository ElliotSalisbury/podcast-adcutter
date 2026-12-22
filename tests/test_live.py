"""Live connection against a small fake of Audiobookshelf's Socket.IO server.

  docker run --rm -v <repo>/tests:/app/tests podcast-adcutter:test python /app/tests/test_live.py
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import socketio  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from app import live  # noqa: E402
from app.abs_client import AbsClient  # noqa: E402
from app.config import Config  # noqa: E402
from app.main import Runner  # noqa: E402

live.SETTLE_SECONDS, live.RETRY_MIN = 0.1, 0.5
failed = False


def check(cond, msg):
    global failed
    print(("PASS " if cond else "FAIL ") + msg)
    failed = failed or not cond


def until(fn, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


def fake_abs():
    """Serves the socket under a sub-path, and accepts the key 'good'."""
    sio = socketio.Server(async_mode="threading")
    authed = []

    @sio.on("auth")
    def auth(sid, token):
        if token == "good":
            authed.append(sid)
            sio.emit("init", {"username": "tester"}, to=sid)
        else:
            sio.emit("auth_failed", {"message": "Invalid token"}, to=sid)

    srv = make_server("127.0.0.1", 0, socketio.WSGIApp(sio, socketio_path="sub/socket.io"), threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return sio, authed, f"http://127.0.0.1:{srv.server_port}/sub"


check(live.split_url("http://h:1/a/b") == ("http://h:1", "a/b/socket.io"), "sub-path address")
check(live.split_url("http://h:1") == ("http://h:1", "socket.io"), "plain address")

sio, authed, url = fake_abs()
r = Runner(Config(abs_url=url, abs_token="bad", data_dir=tempfile.mkdtemp()))
setups = []
r.setup_new_podcasts = lambda: setups.append(1)
threading.Thread(target=r.live.run_forever, daemon=True).start()

check(until(lambda: "rejected" in r.live.error) and not r.live.connected, f"wrong key reported: {r.live.error}")
r.state.set_setting("abs_token", "good")
r.live.reconnect()
check(until(lambda: r.live.connected) and r.live.error == "", "connects once the key is fixed")

r.wake.clear()
sio.emit("episode_added", {"title": "New one"})
check(until(r.wake.is_set, 3), "a downloaded episode wakes the worker")
r.wake.clear()
sio.emit("item_updated", {"mediaType": "podcast"})
sio.emit("item_added", {"mediaType": "book"})
time.sleep(1)
check(not r.wake.is_set() and not setups, "updates and books are ignored")
sio.emit("item_added", {"mediaType": "podcast"})
check(until(lambda: len(setups) == 1, 3), "an added podcast is set up")
sio.emit("items_added", [{"mediaType": "podcast"}])
check(until(lambda: len(setups) == 2, 3), "podcasts found by a scan are set up")

r.wake.clear()
n = len(authed)
sio.disconnect(authed[-1])
check(until(lambda: len(authed) > n and r.live.connected), "reconnects after a drop")
check(until(r.wake.is_set, 3), "and checks for anything missed")

sio2, authed2, url2 = fake_abs()
r.state.set_setting("abs_url", url2)
r.live.reconnect()
check(until(lambda: authed2 and r.live.connected), "moves to a new address")

# Every page of episodes is read, not just the 100 most recently published.
c = AbsClient("http://x", "t")
c._get = lambda path, limit, page: {"episodes": list(range(250))[page * limit:(page + 1) * limit]}
check(len(c.recent_episodes("lib")) == 250, "old episodes past the first 100 are seen")

print("\nRESULT:", "FAILED" if failed else "ALL PASSED")
sys.exit(1 if failed else 0)
