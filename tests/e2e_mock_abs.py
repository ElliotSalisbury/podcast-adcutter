"""End-to-end test against a fake Audiobookshelf server.

Run inside the image with test episodes mounted at /podcasts:
  docker run --rm -v <fixtures>/podcasts:/podcasts -v <repo>/tests:/tests \
      podcast-adcutter:test python /tests/e2e_mock_abs.py

Expects /podcasts/Garden/ep1_chapters.mp3, ep2_nochapters.mp3, ep3_chapters.m4a.
"""
from __future__ import annotations

import json
import re
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PODCASTS = __import__("os").getenv("PODCASTS_DIR", "/podcasts")
from app import media  # noqa: E402
from app.config import Config  # noqa: E402
from app.main import Runner  # noqa: E402

NOW_MS = int(time.time() * 1000)
EPISODES = [
    {"id": "ep1", "title": "Chapters MP3", "file": "ep1_chapters.mp3"},
    {"id": "ep2", "title": "No chapters MP3", "file": "ep2_nochapters.mp3"},
    {"id": "ep3", "title": "Chapters M4A", "file": "ep3_chapters.m4a"},
    {"id": "ep4", "title": "Already started", "file": "ep1_chapters.mp3"},
    {"id": "ep5", "title": "Old episode", "file": "ep1_chapters.mp3", "old": True},
]
scans: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer test-token":
            return self._send({"error": "Unauthorized"}, 401)  # like the real server
        p = self.path.split("?")[0]
        if p == "/api/me":
            return self._send({"username": "tester", "type": "admin", "mediaProgress": []})
        if p == "/api/libraries":
            return self._send({"libraries": [{"id": "lib1", "mediaType": "podcast"},
                                             {"id": "lib2", "mediaType": "book"}]})
        if p == "/api/libraries/lib1/recent-episodes":
            eps = [{
                "id": e["id"], "libraryItemId": "item-" + e["id"], "title": e["title"],
                "addedAt": NOW_MS - (30 * 86400000 if e.get("old") else 3600000),
                "podcast": {"metadata": {"title": "Garden Hour"}},
                "audioFile": {"metadata": {"path": "/abs-podcasts/Garden/" + e["file"]}},
                "chapters": [],
            } for e in EPISODES]
            return self._send({"episodes": eps})
        if p == "/api/users":
            return self._send({"users": [{"id": "u1"}, {"id": "u2"}]})
        if p == "/api/users/u1":
            return self._send({"mediaProgress": []})
        if p == "/api/users/u2":
            return self._send({"mediaProgress": [{"episodeId": "ep4", "currentTime": 120, "isFinished": False}]})
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        m = re.match(r"/api/items/([^/]+)/scan", self.path)
        if m:
            scans.append(m.group(1))
            return self._send({"result": "UPDATED"})
        self._send({}, 404)


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        check.failed = True


check.failed = False


def main():
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    data = tempfile.mkdtemp()

    originals = {e["file"]: media.probe(f"{PODCASTS}/Garden/{e['file']}") for e in EPISODES}

    def cfg(dry):
        return Config(abs_url=f"http://127.0.0.1:{srv.server_port}", abs_token="test-token",
                      abs_path_prefix="/abs-podcasts", local_path_prefix=PODCASTS,
                      dry_run=dry, data_dir=data, poll_interval_seconds=1)

    # 1. Dry run: detects, touches nothing.
    r = Runner(cfg(True))
    r.run_once()
    rows = {row[0]: row[1:] for row in r.state.db.execute("SELECT episode_id, status, method, ads FROM episodes")}
    for e in ("ep1", "ep2", "ep3"):
        check(rows.get(e, [None])[0] == "dry_run", f"dry run flags {e}: {rows.get(e)}")
    check(rows.get("ep4", [None])[0] == "skipped_started", "started episode is skipped")
    check("ep5" not in rows, "old episode is ignored")
    for f, info in originals.items():
        check(media.duration_of(media.probe(f"{PODCASTS}/Garden/{f}")) == media.duration_of(info),
              f"dry run leaves {f} unchanged")
    check(rows["ep1"][1] == "chapters" and rows["ep2"][1] == "transcript",
          "ep1 found via chapters, ep2 via transcript")
    print("ep2 transcript-detected ads:", rows["ep2"][2])
    ads2 = json.loads(rows["ep2"][2])
    # Truth: ad 1 is 22.0-42.1s, ad 2 is 67.3-80.9s.
    ok = (len(ads2) == 2 and abs(ads2[0][0] - 22.0) < 3 and abs(ads2[0][1] - 42.1) < 3
          and abs(ads2[1][0] - 67.3) < 3 and abs(ads2[1][1] - 80.9) < 3)
    check(ok, "transcript detection finds both ads within 3s of their true edges")

    # 2. Real run (fresh state, transcript cache reused).
    r.state.db.execute("DELETE FROM episodes")
    r.state.db.commit()
    r = Runner(cfg(False))
    r.run_once()
    rows = {row[0]: row[1:] for row in r.state.db.execute("SELECT episode_id, status, method, ads FROM episodes")}
    for e in ("ep1", "ep2", "ep3"):
        check(rows.get(e, [None])[0] == "done", f"{e} processed: {rows.get(e)}")
    check(sorted(scans) == ["item-ep1", "item-ep2", "item-ep3"], f"rescans requested: {scans}")

    for f in ("ep1_chapters.mp3", "ep3_chapters.m4a"):
        new = media.probe(f"{PODCASTS}/Garden/{f}")
        before, after = media.duration_of(originals[f]), media.duration_of(new)
        check(abs((before - after) - 33.68) < 1.0, f"{f}: {before:.1f}s -> {after:.1f}s (33.7s of ads removed)")
        titles = [c.title for c in media.chapters_of(new)]
        check(titles == ["Intro: container tomatoes", "Watering", "Feeding"], f"{f} chapters now {titles}")
        chs = media.chapters_of(new)
        check(abs(chs[1].start - 22.0) < 0.5 and abs(chs[2].start - 47.2) < 0.5,
              f"{f} chapters shifted: {[round(c.start, 1) for c in chs]}")
        check((new["format"].get("tags") or {}).get("title", "").startswith("Container"), f"{f} keeps its tags")
    new1 = media.probe(PODCASTS + "/Garden/ep1_chapters.mp3")
    check(any(s["codec_type"] == "video" for s in new1["streams"]), "mp3 keeps its cover art")
    new2 = media.probe(PODCASTS + "/Garden/ep2_nochapters.mp3")
    print(f"ep2: {media.duration_of(originals['ep2_nochapters.mp3']):.1f}s -> {media.duration_of(new2):.1f}s")
    check(len(list(__import__('pathlib').Path(data, 'backups').glob('*'))) == 3, "3 backups kept")

    # 3. Running again does nothing new.
    scans.clear()
    r.run_once()
    check(scans == [], "second poll leaves processed episodes alone")

    print("\nRESULT:", "FAILED" if check.failed else "ALL PASSED")
    sys.exit(1 if check.failed else 0)


if __name__ == "__main__":
    main()
