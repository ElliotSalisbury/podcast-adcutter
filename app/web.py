"""Web UI: shows what the service did and lets you restore or re-check an
episode. It never needs to approve anything: processing is automatic.

No login. Keep the port on your home network only.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"


def create_app(runner, ring) -> Flask:
    app = Flask(__name__, static_folder=None)
    shows_cache: dict = {"at": 0.0, "titles": []}

    def ok(**extra):
        return jsonify({"ok": True, **extra})

    def fail(msg: str, code: int = 400):
        return jsonify({"ok": False, "error": msg}), code

    @app.get("/")
    def index():
        return send_from_directory(STATIC, "index.html")

    @app.get("/api/status")
    def status():
        return jsonify({
            "mode": runner.mode,
            "action": runner.action,
            "speed": runner.speed,
            "started_episodes": runner.started_policy,
            "activity": runner.activity,
            "progress": runner.progress[0] / runner.progress[1]
            if runner.activity.get("step") == "transcribing" and runner.progress and runner.progress[1] else None,
            "eta": runner.estimates(),
            "last_poll": runner.last_poll,
            "next_poll": runner.next_poll,
            "last_error": runner.last_error,
            "live": {"enabled": runner.cfg.live_updates, "connected": runner.live.connected,
                     "error": runner.live.error},
            "poll_minutes": runner.cfg.poll_interval_seconds // 60,
            "max_age_days": runner.cfg.max_episode_age_days,
            "backup_days": runner.cfg.backup_days,
            "max_attempts": runner.cfg.max_attempts,
            "stats": runner.state.stats(),
            "now": time.time(),
        })

    @app.get("/api/episodes")
    def episodes():
        rows = runner.state.list()
        for r in rows:
            r["has_backup"] = bool(r.get("backup") and os.path.exists(r["backup"]))
        return jsonify(rows)

    @app.get("/api/episodes/<ep_id>")
    def episode(ep_id):
        row = runner.state.get(ep_id)
        if not row:
            abort(404)
        row["has_backup"] = bool(row.get("backup") and os.path.exists(row["backup"]))
        row["has_file"] = bool(row.get("path") and os.path.exists(row["path"]))
        return jsonify(row)

    @app.get("/api/episodes/<ep_id>/transcript")
    def transcript(ep_id):
        if not runner.state.get(ep_id):
            abort(404)
        # Transcripts are cached per episode; timestamps refer to the original (uncut) file.
        path = os.path.join(runner.cfg.data_dir, "transcripts", f"{os.path.basename(ep_id)}.json")
        if not os.path.exists(path):
            return jsonify(segments=None)
        with open(path, encoding="utf-8") as f:
            return jsonify(segments=json.load(f))

    @app.get("/audio/<ep_id>/<which>")
    def audio(ep_id, which):
        row = runner.state.get(ep_id)
        if not row:
            abort(404)
        path = row.get("backup") if which == "original" else row.get("path")
        if not path or not os.path.exists(path):
            abort(404)
        # conditional=True enables range requests, so the player can seek.
        return send_file(path, conditional=True)

    @app.post("/api/check-now")
    def check_now():
        runner.wake.set()
        return ok()

    @app.post("/api/mode")
    def mode():
        try:
            runner.set_mode((request.get_json(silent=True) or {}).get("mode", ""))
        except ValueError:
            return fail("mode must be auto, dry_run or paused")
        return ok(mode=runner.mode)

    # ---- Audiobookshelf connection. The key is write-only: never sent back. ----
    @app.get("/api/connection")
    def connection():
        return jsonify(runner.connection_info())

    @app.post("/api/connection/test")
    def connection_test():
        body = request.get_json(silent=True) or {}
        try:
            result = runner.test_connection(body.get("url"), body.get("token"))
        except ValueError as e:
            return fail(str(e))
        return ok(**result)

    @app.post("/api/connection")
    def connection_save():
        body = request.get_json(silent=True) or {}
        try:
            result = runner.set_connection(body.get("url"), body.get("token"))
        except ValueError as e:
            return fail(str(e))
        return ok(**result, **runner.connection_info())

    # ---- download settings given to newly added podcasts ----
    @app.get("/api/podcast-defaults")
    def podcast_defaults():
        return jsonify(runner.podcast_defaults())

    @app.post("/api/podcast-defaults")
    def podcast_defaults_save():
        body = request.get_json(silent=True) or {}
        try:
            d = runner.set_podcast_defaults(body.get("enabled"), body.get("hour"),
                                            body.get("download"), body.get("keep"))
        except (ValueError, TypeError) as e:
            return fail(str(e))
        return ok(**d)

    @app.post("/api/action")
    def action():
        body = request.get_json(silent=True) or {}
        try:
            runner.set_action(body.get("action", ""), body.get("speed"))
        except (ValueError, TypeError):
            return fail("action must be cut or speed, and speed between 1 and 10")
        return ok(action=runner.action, speed=runner.speed)

    @app.post("/api/started-episodes")
    def started_episodes():
        body = request.get_json(silent=True) or {}
        try:
            runner.set_started_policy(body.get("policy", ""))
        except ValueError:
            return fail("policy must be process, safe or skip")
        return ok(started_episodes=runner.started_policy)

    @app.post("/api/episodes/<ep_id>/restore")
    def restore(ep_id):
        try:
            runner.restore(ep_id)
        except ValueError as e:
            return fail(str(e))
        return ok()

    @app.post("/api/episodes/<ep_id>/recheck")
    def recheck(ep_id):
        try:
            runner.recheck(ep_id)
        except ValueError as e:
            return fail(str(e))
        return ok()

    @app.get("/api/shows")
    def shows():
        if time.time() - shows_cache["at"] > 300:
            titles = set()
            try:
                for lib in runner.cfg.library_ids or runner.abs.podcast_library_ids():
                    data = runner.abs._get(f"/api/libraries/{lib}/items", limit=500)
                    for it in data.get("results", []):
                        t = ((it.get("media") or {}).get("metadata") or {}).get("title")
                        if t:
                            titles.add(t)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not list shows from Audiobookshelf: %s", exc)
            titles |= {r["podcast"] for r in runner.state.list() if r.get("podcast")}
            shows_cache.update(at=time.time(), titles=sorted(titles, key=str.lower))
        excluded = runner.excluded()
        counts: dict[str, dict] = {}
        for r in runner.state.list():
            c = counts.setdefault(r.get("podcast") or "", {"episodes": 0, "removed_seconds": 0.0})
            c["episodes"] += 1
            if r["status"] == "done":
                c["removed_seconds"] += r.get("removed_seconds") or 0
        return jsonify([
            {"title": t, "excluded": t.lower() in excluded,
             "locked": t.lower() in runner.cfg.exclude_podcasts,
             **counts.get(t, {"episodes": 0, "removed_seconds": 0})}
            for t in shows_cache["titles"]
        ])

    @app.post("/api/shows")
    def set_show():
        body = request.get_json(silent=True) or {}
        if not body.get("title"):
            return fail("title required")
        runner.set_excluded(body["title"], bool(body.get("excluded")))
        return ok()

    @app.get("/api/log")
    def logs():
        return jsonify(list(ring.lines))

    return app


def serve(runner, ring, port: int) -> None:
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    create_app(runner, ring).run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
