"""Remembers which episodes were handled and what was done to them, plus
settings changed from the web UI. Shared by the worker and the web server."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

# Statuses that mean "leave this episode alone from now on".
FINAL = {"done", "no_ads", "dry_run", "skipped_started", "skipped_finished", "gave_up", "restored"}

COLUMNS = {
    "episode_id": "TEXT PRIMARY KEY",
    "item_id": "TEXT",
    "title": "TEXT",
    "podcast": "TEXT",
    "path": "TEXT",
    "status": "TEXT",
    "method": "TEXT",
    "ads": "TEXT",
    "ad_text": "TEXT",
    "removed_seconds": "REAL",  # listening time saved: whole ads when cut, part when sped up
    "action": "TEXT",           # "cut" or "speed"
    "speed": "REAL",
    "duration": "REAL",
    "backup": "TEXT",
    "error": "TEXT",
    "attempts": "INTEGER DEFAULT 0",
    "added_at": "REAL",
    "updated_at": "REAL",
}


class State:
    def __init__(self, data_dir: str):
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(Path(data_dir) / "state.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS episodes (episode_id TEXT PRIMARY KEY)")
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(episodes)")}
            for col, kind in COLUMNS.items():
                if col not in have:
                    self.db.execute(f"ALTER TABLE episodes ADD COLUMN {col} {kind}")
            self.db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
            self.db.commit()

    # ---- episodes ----
    def get(self, episode_id: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM episodes WHERE episode_id = ?", (episode_id,)).fetchone()
        return self._row(row) if row else None

    def is_final(self, episode_id: str) -> bool:
        row = self.get(episode_id)
        return bool(row and row["status"] in FINAL)

    def record(self, episode_id: str, status: str, count_attempt: bool = False, **fields) -> None:
        """Insert or update an episode. Only the fields given are changed."""
        with self.lock:
            prev = self.get(episode_id)
            vals = dict(fields, status=status, updated_at=time.time())
            if "ads" in vals:
                ads = vals["ads"] or []
                frac = 1.0 - 1.0 / vals["speed"] if vals.get("action") == "speed" and vals.get("speed") else 1.0
                vals["removed_seconds"] = sum(e - s for s, e in ads) * frac
                vals["ads"] = json.dumps([[round(s, 2), round(e, 2)] for s, e in ads])
            if "ad_text" in vals:
                vals["ad_text"] = json.dumps(vals["ad_text"] or [])
            if "error" in vals:
                vals["error"] = (vals["error"] or "")[:2000]
            vals["attempts"] = (prev["attempts"] if prev else 0) + (1 if count_attempt else 0)
            if prev is None:
                vals["episode_id"] = episode_id
                cols = ", ".join(vals)
                self.db.execute(f"INSERT INTO episodes ({cols}) VALUES ({', '.join('?' * len(vals))})",
                                list(vals.values()))
            else:
                sets = ", ".join(f"{k} = ?" for k in vals)
                self.db.execute(f"UPDATE episodes SET {sets} WHERE episode_id = ?",
                                [*vals.values(), episode_id])
            self.db.commit()

    def reset_attempts(self, episode_id: str) -> None:
        with self.lock:
            self.db.execute("UPDATE episodes SET attempts = 0 WHERE episode_id = ?", (episode_id,))
            self.db.commit()

    def forget(self, episode_id: str) -> None:
        with self.lock:
            self.db.execute("DELETE FROM episodes WHERE episode_id = ?", (episode_id,))
            self.db.commit()

    def list(self, limit: int = 500) -> list[dict]:
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM episodes ORDER BY COALESCE(added_at, updated_at) DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row(r) for r in rows]

    def stats(self) -> dict:
        with self.lock:
            rows = self.db.execute(
                "SELECT status, COUNT(*) n, COALESCE(SUM(removed_seconds), 0) s FROM episodes GROUP BY status"
            ).fetchall()
        return {r["status"]: {"count": r["n"], "removed_seconds": r["s"]} for r in rows}

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        d = dict(row)
        for k in ("ads", "ad_text"):
            d[k] = json.loads(d[k]) if d.get(k) else []
        d["attempts"] = d.get("attempts") or 0
        return d

    # ---- settings changed in the UI (override the .env values) ----
    def setting(self, key: str, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value) -> None:
        with self.lock:
            self.db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )
            self.db.commit()
