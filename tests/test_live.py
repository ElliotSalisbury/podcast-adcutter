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

from app import live, main, media  # noqa: E402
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

# An episode that arrives while another is being worked on is listed right away.
def fake_ep(i):
    return {"id": i, "libraryItemId": "it", "title": i, "addedAt": time.time() * 1000,
            "audioFile": {"metadata": {"path": f"/p/{i}.mp3"}, "duration": 1200}, "podcast": {"metadata": {"title": "Show"}}}


class FakeAbs:
    eps = [fake_ep("one")]
    podcast_library_ids = staticmethod(lambda: ["lib"])
    library_items = staticmethod(lambda lib: [])
    listening = staticmethod(lambda: {})

    def recent_episodes(self, lib):
        return list(self.eps)


r2 = Runner(Config(abs_url="http://x", abs_token="t", data_dir=tempfile.mkdtemp(), poll_interval_seconds=3600))
r2._abs, r2._abs_key = FakeAbs(), ("http://x", "t")
gate, handled = threading.Event(), []


def slow(ep):
    r2._busy("working", ep["title"], "transcribing", ep["id"])
    gate.wait(10)
    handled.append(ep["id"])
    r2.state.record(ep["id"], "no_ads")


r2.process = slow
threading.Thread(target=r2.run_forever, daemon=True).start()
check(until(lambda: r2.activity.get("episode_id") == "one"), "the status says which episode is being worked on")
FakeAbs.eps = [fake_ep("one"), fake_ep("two")]
r2.episode_arrived()
check((r2.state.get("two") or {}).get("status") == "queued" and not handled, "a second episode is listed while the first is busy")
gate.set()
check(until(lambda: handled == ["one", "two"], 5), f"and follows straight after, once each: {handled}")
r2.episode_arrived()
time.sleep(0.5)
check(handled == ["one", "two"] and r2.state.get("one")["status"] == "no_ads", "finished episodes are left alone")

# Episodes someone has already started. Detection and editing are faked.
heard, edited = {}, []


class HeardAbs(FakeAbs):
    eps = []
    listening = staticmethod(lambda: heard)
    scan_item = staticmethod(lambda i: None)


def started_case(policy, position, idle=3600, partway=True):
    """Runs one check on an episode with an ad at 300s; returns (runner, status)."""
    d = tempfile.mkdtemp()
    f = Path(d) / "e.mp3"
    f.write_bytes(b"x")
    e = fake_ep("e")
    e["audioFile"]["metadata"]["path"] = str(f)
    HeardAbs.eps = [e]
    heard.clear()
    heard["e"] = {"position": position, "updated": time.time() - idle, "partway": partway}
    edited.clear()
    run = Runner(Config(abs_url="http://x", abs_token="t", data_dir=d, started_episodes=policy))
    run._abs, run._abs_key = HeardAbs(), ("http://x", "t")
    run.run_once()
    return run, run.state.get("e")["status"]


main.find_ads = lambda *a, **k: ([(300.0, 360.0)], "transcript", 1200.0, [], [])
media.cut = lambda *a: edited.append(1)
check(Config().started_episodes == "process", "processing started episodes is the default")
check(started_case("process", 900)[1] == "done" and edited, "process: edited even past the ad")
check(started_case("process", 1200, partway=False)[1] == "skipped_finished" and not edited, "process: finished ones are left alone")
run, st = started_case("skip", 10)
check(st == "skipped_started" and not edited, "skip: left alone")
run.run_once()
check(not edited, "skip: still left alone at the next check")
run.set_started_policy("process")
run.run_once()
check(run.state.get("e")["status"] == "done" and len(edited) == 1, "switching the setting picks up skipped episodes")
run, st = started_case("skip", 900)
run.recheck("e")
run.run_once()
check(run.state.get("e")["status"] == "done" and len(edited) == 1, "'Process anyway' on one episode overrides the setting")
check(run.state.setting("forced") == [], "and only once")
check(started_case("safe", 100)[1] == "done", "safe: edited when stopped before the ad")
check(started_case("safe", 900)[1] == "skipped_started" and not edited, "safe: left alone past the ad")
run, st = started_case("safe", 100, idle=5)
check(st == "skipped_started" and not edited, "safe: left alone while listening")
heard["e"]["updated"] -= 3600
run.run_once()
check(run.state.get("e")["status"] == "done", "safe: edited once they've stopped")
c0 = AbsClient("http://x", "t")
prog = [{"episodeId": "a", "currentTime": 50, "lastUpdate": 9000}, {"episodeId": "a", "isFinished": True, "currentTime": 99},
        {"episodeId": "b", "isFinished": True}, {"episodeId": "c", "currentTime": 3}]
c0._get = lambda path, **k: {"users": [{"id": "u"}]} if path == "/api/users" else {"mediaProgress": prog}
check(c0.listening() == {"a": {"position": 50, "updated": 9.0, "partway": True},
                         "b": {"position": 0.0, "updated": 0.0, "partway": False}}, "listening progress is combined")

# Time estimates.
r3 = Runner(Config(abs_url="http://x", abs_token="t", data_dir=tempfile.mkdtemp()))
near = lambda got, want: set(got) == set(want) and all(abs(got[k] - want[k]) < 2 for k in want)
r3._enqueue(r3.queue, "a", 1000, published=1)
r3._enqueue(r3.queue, "b", 800, published=9)
r3._enqueue(r3.queue, "late-old", 400, published=2, late=True)
r3._enqueue(r3.queue, "late-new", 80, published=3, late=True)
r3._busy("working", "a", "transcribing", "a")
check(r3.estimates() == {}, "no estimate before the speed is known")
r3.state.set_setting("transcribe_speed", 8.0)
check(near(r3.estimates(), {"a": 125, "b": 225, "late-new": 235, "late-old": 285}), "estimates from earlier episodes, in order")
r3.activity["since"] -= 100
r3._on_progress(400, 1000)
check(near(r3.estimates(), {"a": 150, "b": 350, "late-new": 370, "late-old": 470}), f"then from the current one: {r3.estimates()}")
r3._enqueue(r3.queue, "b", 800, [media.Chapter(0, 60, "Ad break")])
check(near({"b": r3.estimates()["b"]}, {"b": 150}), "marked ad chapters need no transcription time")
r3._busy("working", "a", "speeding up ads", "a")
check(r3.estimates()["a"] == 0, "nothing left to transcribe")
r3.state.set_setting("mode", "paused")
check(set(r3.estimates()) == {"a"}, "paused: only the current episode is estimated")
r3._busy("idle")
check(r3.estimates() == {}, "idle: no estimates")
check(r2.state.get("two")["duration"] == 1200 and not r2.queue, "length is recorded, and the queue empties")

# Every page of episodes is read, not just the 100 most recently published.
c = AbsClient("http://x", "t")
c._get = lambda path, limit, page: {"episodes": list(range(250))[page * limit:(page + 1) * limit]}
check(len(c.recent_episodes("lib")) == 250, "old episodes past the first 100 are seen")

print("\nRESULT:", "FAILED" if failed else "ALL PASSED")
sys.exit(1 if failed else 0)
