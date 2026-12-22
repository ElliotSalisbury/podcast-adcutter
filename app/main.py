"""Poll Audiobookshelf for newly downloaded episodes and cut their ads.

For each new episode:
  1. If its chapters already mark ads (titles like "Ad break", "Sponsor"),
     cut those chapters. No transcription needed.
  2. Otherwise transcribe it locally and cut what the detector finds.
Then the original is backed up, replaced, and Audiobookshelf rescans the item.

A small web UI (app/web.py) shows what happened and can restore or re-check
an episode; it never has to approve anything.
"""
from __future__ import annotations

import collections
import logging
import os
import shutil
import sys
import threading
import time
from pathlib import Path

from . import detect, media
from .abs_client import AbsClient, explain
from .config import Config
from .live import LiveListener
from .state import State
from .transcribe import transcribe

log = logging.getLogger("adcutter")
MODES = ("auto", "dry_run", "paused")
ACTIONS = ("cut", "speed")
STARTED = ("process", "safe", "skip")   # what to do with episodes someone is partway through
IDLE_SECONDS = 600                       # "safe" waits this long after they last listened
SPEEDS = (1.5, 2.0, 2.5, 3.0, 4.0, 5.0)


def fmt(spans: list[media.Span]) -> str:
    return ", ".join(f"{clock(s)}-{clock(e)}" for s, e in spans) or "none"


def clock(t: float) -> str:
    t = int(round(t))
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def find_ads(path: str, cache_id: str, cfg: Config, extra_chapters=None, label: str = "",
             on_step=lambda step: None, on_progress=lambda done, total: None):
    """Decide what to cut from one file. Returns (ads, method, duration,
    chapters, segments); segments is empty when chapters were enough."""
    info = media.probe(path)
    duration = media.duration_of(info)
    chapters = media.chapters_of(info) or list(extra_chapters or [])
    log.info("checking '%s' (%.0f min, %d chapters)", label or path, duration / 60, len(chapters))

    segments: list[detect.Segment] = []
    ads = detect.ad_chapter_spans(chapters, cfg.ad_chapter_pattern)
    method = "chapters"
    if ads:
        log.info("found %d ad chapter(s); no transcription needed", len(ads))
    else:
        method = "transcript"
        on_step("transcribing")
        segments = transcribe(path, cache_id, cfg.whisper_model, cfg.whisper_language,
                              cfg.whisper_threads, cfg.data_dir, on_progress)
        on_step("finding ads")
        ads = detect.transcript_spans(segments, cfg.max_ad_seconds)
        ads = media.normalize(ads, duration, cfg.merge_gap_seconds)
        if ads and cfg.ollama_url:
            on_step("checking with LLM")
            ads = detect.refine_with_llm(ads, segments, cfg.ollama_url, cfg.ollama_model)
        ads = detect.filter_lengths(detect.snap_preroll(ads), cfg.min_ad_seconds, cfg.max_ad_seconds)
    return media.normalize(ads, duration, 0.5), method, duration, chapters, segments


def ad_texts(ads: list[media.Span], segments: list[detect.Segment]) -> list[str]:
    return [" ".join(sg.text for sg in segments if sg.end > s and sg.start < e) for s, e in ads]


class Runner:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.state = State(cfg.data_dir)
        self._abs: AbsClient | None = None
        self._abs_key: tuple[str, str] | None = None
        self.data = Path(cfg.data_dir)
        self.wake = threading.Event()
        self.file_lock = threading.Lock()   # one file operation at a time
        self.activity = {"state": "starting", "since": time.time()}
        self.last_poll: float | None = None
        self.next_poll: float | None = None
        self.last_error = ""
        self.setup_lock = threading.Lock()  # new podcasts: main loop or live listener
        self.scan_lock = threading.Lock()   # listing episodes: same two threads
        # Episodes still to do, in order: {id: {audio, published, late}}. See estimates().
        self.queue: dict[str, dict] = {}
        self.progress: tuple[float, float, float] | None = None  # audio done, total, seconds taken
        self.live = LiveListener(self)

    # ---- settings the UI can change ----
    @property
    def mode(self) -> str:
        return self.state.setting("mode") or ("dry_run" if self.cfg.dry_run else "auto")

    # ---- Audiobookshelf connection (UI settings override the environment) ----
    @property
    def abs_url(self) -> str:
        return self.state.setting("abs_url") or self.cfg.abs_url

    @property
    def abs_token(self) -> str:
        return self.state.setting("abs_token") or self.cfg.abs_token

    @property
    def abs(self) -> AbsClient:
        key = (self.abs_url, self.abs_token)
        if self._abs is None or self._abs_key != key:
            self._abs, self._abs_key = AbsClient(*key), key
        return self._abs

    def connection_info(self) -> dict:
        token = self.abs_token
        return {
            "url": self.abs_url,
            "url_from": "ui" if self.state.setting("abs_url") else ("env" if self.cfg.abs_url else ""),
            "token_set": bool(token),
            "token_hint": token[-4:] if len(token) >= 12 else "",
            "token_from": "ui" if self.state.setting("abs_token") else ("env" if self.cfg.abs_token else ""),
        }

    def test_connection(self, url: str | None = None, token: str | None = None) -> dict:
        """Try an address and key (blank means the current one). Raises
        ValueError with a plain-language reason if it doesn't work."""
        url = (url or "").strip().rstrip("/") or self.abs_url
        token = (token or "").strip() or self.abs_token
        if not url:
            raise ValueError("Enter the Audiobookshelf address.")
        if not url.startswith(("http://", "https://")):
            raise ValueError("The address should start with http:// or https://")
        if not token:
            raise ValueError("Enter an API key.")
        try:
            return AbsClient(url, token, timeout=15).check()
        except Exception as exc:  # noqa: BLE001
            raise ValueError(explain(exc, url)) from exc

    def set_connection(self, url: str | None = None, token: str | None = None) -> dict:
        """Test, then save. Nothing is saved if the test fails."""
        result = self.test_connection(url, token)
        if (url or "").strip():
            self.state.set_setting("abs_url", url.strip().rstrip("/"))
        if (token or "").strip():
            self.state.set_setting("abs_token", token.strip())
        self.last_error = ""
        log.info("connected to Audiobookshelf at %s as %s", self.abs_url, result["user"])
        self.live.reconnect()
        self.wake.set()
        return result

    @property
    def action(self) -> str:
        a = self.state.setting("ad_action") or self.cfg.ad_action
        return a if a in ACTIONS else "cut"

    @property
    def speed(self) -> float:
        return float(self.state.setting("ad_speed") or self.cfg.ad_speed)

    def set_action(self, action: str, speed: float | None = None) -> None:
        if action not in ACTIONS:
            raise ValueError(action)
        if speed is not None and not 1.0 < float(speed) <= 10.0:
            raise ValueError(speed)
        self.state.set_setting("ad_action", action)
        if speed is not None:
            self.state.set_setting("ad_speed", float(speed))
        log.info("ads will be %s", "cut" if action == "cut" else f"sped up {self.speed:g}x")

    # ---- episodes someone has already started ----
    @property
    def started_policy(self) -> str:
        p = self.state.setting("started_episodes") or self.cfg.started_episodes
        return p if p in STARTED else "process"

    def set_started_policy(self, policy: str) -> None:
        if policy not in STARTED:
            raise ValueError(policy)
        self.state.set_setting("started_episodes", policy)
        log.info("episodes already started: %s", {"process": "processed anyway", "safe": "processed when nobody's "
                 "place would move", "skip": "left alone"}[policy])
        self.wake.set()

    def _force(self, ep_id: str, on: bool) -> None:
        """Remember that the user asked for this episode, whoever has started it."""
        ids = set(self.state.setting("forced", []))
        if (ep_id in ids) != on:
            (ids.add if on else ids.discard)(ep_id)
            self.state.set_setting("forced", sorted(ids))

    def why_skip(self, ep_id: str, listening: dict[str, dict], first_ad: float | None = None) -> str:
        """The status to give an episode that should be left alone because of
        who has listened to it, or "" to go ahead. first_ad is when its first
        ad starts, once known: editing doesn't move anything before that."""
        who = listening.get(ep_id)
        if not who or ep_id in self.state.setting("forced", []):
            return ""
        if not who["partway"]:
            return "skipped_finished"
        policy = self.started_policy
        if policy == "process":
            return ""
        if policy == "safe" and (first_ad is None or (
                who["position"] < first_ad and time.time() - who["updated"] >= IDLE_SECONDS)):
            return ""
        return "skipped_started"

    # ---- download settings for newly added podcasts ----
    def podcast_defaults(self) -> dict:
        cfg, saved = self.cfg, self.state.setting("podcast_defaults") or {}
        return {
            "enabled": bool(saved.get("enabled", cfg.new_podcast_defaults)),
            "hour": int(saved.get("hour", cfg.new_podcast_hour)),
            "download": int(saved.get("download", cfg.new_podcast_download)),
            "keep": int(saved.get("keep", cfg.new_podcast_keep)),
        }

    def set_podcast_defaults(self, enabled=None, hour=None, download=None, keep=None) -> dict:
        d = self.podcast_defaults()
        for key, val, lo, hi in (("hour", hour, 0, 23), ("download", download, 0, 50), ("keep", keep, 0, 1000)):
            if val is not None:
                if not lo <= int(val) <= hi:
                    raise ValueError(f"{key} should be between {lo} and {hi}")
                d[key] = int(val)
        if enabled is not None:
            d["enabled"] = bool(enabled)
        self.state.set_setting("podcast_defaults", d)
        log.info("new podcasts: %s", self._describe_defaults(d) if d["enabled"] else "left as they are")
        if d["enabled"]:
            self.wake.set()
        return d

    @staticmethod
    def _describe_defaults(d: dict) -> str:
        keep = "all episodes" if d["keep"] == 0 else f"{d['keep']} episodes"
        return f"auto-download on, checked daily at {d['hour']:02d}:00, keeping {keep}"

    def setup_new_podcasts(self) -> None:
        """Called when Audiobookshelf says a podcast was added."""
        if self.mode == "paused":
            return
        try:
            self.apply_podcast_defaults(self.cfg.library_ids or self.abs.podcast_library_ids())
        except Exception as exc:  # noqa: BLE001
            log.warning("couldn't set up the new podcast yet, will retry at the next check: %s",
                        explain(exc, self.abs_url))

    def apply_podcast_defaults(self, library_ids: list[str]) -> None:
        with self.setup_lock:
            self._apply_podcast_defaults(library_ids)

    def _apply_podcast_defaults(self, library_ids: list[str]) -> None:
        """Give each podcast the service hasn't seen before the default download
        settings, if auto-download is off, and download its latest episodes if
        it has none. A podcast is only handled once, so later changes made in
        Audiobookshelf (like keeping every episode of one show) are left alone."""
        d = self.podcast_defaults()
        if not d["enabled"]:
            return
        seen = set(self.state.setting("podcasts_seen", []))
        settings = {"autoDownloadEpisodes": True, "autoDownloadSchedule": f"0 {d['hour']} * * *",
                    "maxNewEpisodesToDownload": d["download"], "maxEpisodesToKeep": d["keep"]}
        for lib in library_ids:
            for it in self.abs.library_items(lib):
                if it["id"] in seen:
                    continue
                try:
                    pod = self.abs.item(it["id"]).get("media", {})
                    meta = pod.get("metadata") or {}
                    title = meta.get("title") or it["id"]
                    if not pod.get("autoDownloadEpisodes"):
                        self.abs.update_podcast(it["id"], settings)
                        log.info("new podcast '%s': %s", title, self._describe_defaults(d))
                    if d["download"] and meta.get("feedUrl") and not pod.get("episodes"):
                        eps = sorted(self.abs.feed_episodes(meta["feedUrl"]),
                                     key=lambda e: e.get("publishedAt") or 0, reverse=True)[:d["download"]]
                        if eps:
                            self.abs.download_episodes(it["id"], eps)
                            log.info("downloading the latest %d episode(s) of '%s'", len(eps), title)
                except Exception as exc:  # noqa: BLE001
                    log.warning("couldn't set up new podcast %s, will retry: %s", it["id"], explain(exc, self.abs_url))
                    continue
                seen.add(it["id"])
                self.state.set_setting("podcasts_seen", sorted(seen))

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(mode)
        self.state.set_setting("mode", mode)
        log.info("mode changed to %s", mode)
        self.wake.set()

    def excluded(self) -> set[str]:
        return set(self.cfg.exclude_podcasts) | {t.lower() for t in self.state.setting("excluded_shows", [])}

    def set_excluded(self, show: str, excluded: bool) -> None:
        shows = set(self.state.setting("excluded_shows", []))
        (shows.add if excluded else shows.discard)(show)
        self.state.set_setting("excluded_shows", sorted(shows))
        log.info("%s '%s'", "excluded" if excluded else "included", show)

    def _busy(self, state: str, episode: str = "", step: str = "", episode_id: str = "") -> None:
        self.activity = {"state": state, "episode": episode, "episode_id": episode_id, "step": step,
                         "since": time.time()}

    # ---- time estimates for the UI ----
    def _enqueue(self, queue: dict, ep_id: str, duration, chapters=(), published=0, late=False) -> None:
        """Note how much audio this episode needs transcribed: none if its ads
        are marked by chapters or it already has a transcript."""
        audio = duration
        if (detect.ad_chapter_spans(chapters, self.cfg.ad_chapter_pattern)
                or (self.data / "transcripts" / f"{ep_id}.json").exists()):
            audio = 0
        queue[ep_id] = {"audio": audio, "published": published or 0, "late": late}

    def _on_progress(self, done: float, total: float) -> None:
        self.progress = (done, total, time.time() - self.activity["since"])

    def transcribe_speed(self) -> float | None:
        """Seconds of audio transcribed per second: measured on the current
        episode once it's far enough in, otherwise from earlier episodes."""
        past = self.state.setting("transcribe_speed")
        p = self.progress
        if p and p[2] > 0 and p[0] >= p[1] * (0.1 if past else 0.02):
            return p[0] / p[2]
        return past

    def estimates(self) -> dict[str, float]:
        """{episode id: seconds until it's finished}, for the current episode
        and those waiting behind it. Leaves out what can't be estimated yet."""
        act, p, speed = self.activity, self.progress, self.transcribe_speed()
        if act["state"] != "working" or not speed:
            return {}
        now_id = act["episode_id"]
        queue = list(self.queue.items())
        this = dict(queue).get(now_id, {}).get("audio")
        if act["step"] == "transcribing" and p:
            # Count down smoothly between progress reports.
            left = (p[1] - p[0]) / speed - (time.time() - act["since"] - p[2])
        elif act["step"] == "transcribing":
            left = None if this is None else this / speed - (time.time() - act["since"])
        elif act["step"] == "reading file":
            left = None if this is None else this / speed
        else:
            left = 0.0
        if left is None:
            return {}
        total = max(left, 0.0)
        out = {now_id: total}
        if self.mode == "paused":
            return out
        # Late arrivals join the next round, which goes newest first.
        waiting = [(i, q) for i, q in queue if i != now_id]
        waiting.sort(key=lambda x: (x[1]["late"], -x[1]["published"] if x[1]["late"] else 0))
        for ep_id, q in waiting:
            if q["audio"] is None:
                break
            total += q["audio"] / speed
            out[ep_id] = total
        return out

    def episode_arrived(self) -> None:
        """Called when Audiobookshelf says an episode was downloaded. Lists it
        as waiting now, since the main loop may be transcribing for a while."""
        try:
            if self.mode != "paused":
                self.collect(self.cfg.library_ids or self.abs.podcast_library_ids(), only_unseen=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("couldn't list the new episode yet, will retry at the next check: %s",
                        explain(exc, self.abs_url))
        finally:
            self.wake.set()

    # ---- loop ----
    def run_forever(self) -> None:
        log.info("watching %s every %d min (mode: %s)", self.abs_url or "(not set yet)",
                 self.cfg.poll_interval_seconds // 60, self.mode)
        while True:
            if self.mode != "paused":
                try:
                    self.run_once()
                    self.last_error = ""
                except Exception as exc:  # noqa: BLE001
                    self.last_error = explain(exc, self.abs_url)
                    log.warning("check failed, will retry next round: %s", self.last_error)
                    log.debug("details", exc_info=True)
            self.next_poll = time.time() + self.cfg.poll_interval_seconds
            self._busy("paused" if self.mode == "paused" else "idle")
            self.wake.wait(self.cfg.poll_interval_seconds)
            self.wake.clear()

    def run_once(self) -> None:
        if not self.abs_url or not self.abs_token:
            raise RuntimeError("Not connected yet: enter the Audiobookshelf address and API key on the Settings tab.")
        self._busy("checking")
        self.last_poll = time.time()
        self.prune_backups()
        library_ids = self.cfg.library_ids or self.abs.podcast_library_ids()
        self.apply_podcast_defaults(library_ids)
        todo = self.collect(library_ids)
        if not todo:
            return
        self.work_through(todo)

    def collect(self, library_ids: list[str], only_unseen: bool = False) -> list[dict]:
        """The episodes that need processing, recorded as waiting. With
        only_unseen, episodes already on record are left untouched, so this is
        safe to call while the main loop is working on one of them."""
        with self.scan_lock:
            return self._collect(library_ids, only_unseen)

    def _collect(self, library_ids: list[str], only_unseen: bool) -> list[dict]:
        cutoff = time.time() - self.cfg.max_episode_age_days * 86400
        excluded = self.excluded()
        todo, queue, listening = [], {}, None
        for lib in library_ids:
            for ep in self.abs.recent_episodes(lib):
                if not ep.get("audioFile"):
                    continue
                prev = self.state.get(ep["id"])
                if prev and only_unseen:
                    continue
                queued = bool(prev and prev["status"] == "queued")
                added = (ep.get("addedAt") or 0) / 1000
                if prev and not prev["podcast"]:
                    # Rows recorded by older versions lack show details; fill them in.
                    self.state.record(
                        ep["id"], prev["status"], item_id=ep["libraryItemId"],
                        title=ep.get("title", ep["id"]),
                        podcast=((ep.get("podcast") or {}).get("metadata") or {}).get("title", ""),
                        path=self.cfg.to_local_path(ep["audioFile"]["metadata"]["path"]), added_at=added)
                if not queued and (added < cutoff or (prev and prev["status"] in
                                                      ("done", "no_ads", "dry_run", "skipped_finished",
                                                       "gave_up", "restored"))):
                    continue
                if prev and prev["status"] == "skipped_started":
                    # Skipped earlier, but the setting or the listening may have changed.
                    if self.started_policy == "skip":
                        continue
                    if listening is None:
                        listening = self.abs.listening()
                    if self.why_skip(ep["id"], listening, prev["ads"][0][0] if prev["ads"] else None) == "skipped_started":
                        continue
                if prev and prev["attempts"] >= self.cfg.max_attempts:
                    if prev["status"] != "gave_up":
                        self.state.record(ep["id"], "gave_up")
                    continue
                podcast = ((ep.get("podcast") or {}).get("metadata") or {}).get("title", "")
                if podcast.lower() in excluded:
                    continue
                length = ep["audioFile"].get("duration")
                self._enqueue(queue, ep["id"], length, self._chapters(ep), ep.get("publishedAt"), only_unseen)
                self.state.record(
                    ep["id"], "queued" if not prev or prev["status"] != "failed" else "failed",
                    **({"duration": length} if length else {}),
                    item_id=ep["libraryItemId"], title=ep.get("title", ep["id"]), podcast=podcast,
                    path=self.cfg.to_local_path(ep["audioFile"]["metadata"]["path"]), added_at=added)
                todo.append(ep)
        if only_unseen:
            self.queue.update(queue)
        else:
            self.queue = queue
        return todo

    @staticmethod
    def _chapters(ep: dict) -> list[media.Chapter]:
        return [media.Chapter(float(c["start"]), float(c["end"]), c.get("title", ""))
                for c in ep.get("chapters") or [] if None not in (c.get("start"), c.get("end"))]

    def work_through(self, todo: list[dict]) -> None:
        listening = self.abs.listening()
        for ep in todo:
            if self.mode == "paused":
                log.info("paused; stopping this round")
                return
            title = ep.get("title", ep["id"])
            skip = self.why_skip(ep["id"], listening)
            if skip:
                log.info("skipping '%s': someone has already %s it", title, skip.removeprefix("skipped_"))
                self.state.record(ep["id"], skip)
                self.queue.pop(ep["id"], None)
                continue
            try:
                with self.file_lock:
                    self.process(ep)
            except Exception as exc:  # noqa: BLE001
                log.exception("failed on '%s'", title)
                self.state.record(ep["id"], "failed", error=str(exc), count_attempt=True)
            else:
                self._force(ep["id"], False)
            finally:
                self.queue.pop(ep["id"], None)

    def process(self, ep: dict) -> None:
        cfg = self.cfg
        ep_id, item_id, title = ep["id"], ep["libraryItemId"], ep.get("title", ep["id"])
        path = cfg.to_local_path(ep["audioFile"]["metadata"]["path"])
        self._busy("working", title, "reading file", ep_id)
        if not os.path.exists(path):
            raise FileNotFoundError(
                f"{path} not found. Mount the podcast folder at the same path Audiobookshelf "
                "uses, or set ABS_PATH_PREFIX / LOCAL_PATH_PREFIX.")

        self.progress = None
        ads, method, duration, chapters, segments = find_ads(
            path, ep_id, cfg, self._chapters(ep), label=title,
            on_step=lambda s: self._busy("working", title, s, ep_id), on_progress=self._on_progress)
        if self.progress and duration >= 300:  # short ones say little about the usual speed
            self.state.set_setting("transcribe_speed", self.progress[0] / max(self.progress[2], 1))
        action, speed = self.action, self.speed
        # Never re-encode a file we can't re-encode; cutting always works.
        if action == "speed" and Path(path).suffix.lower() not in media.ENCODERS:
            action = "cut"
        details = dict(method=method, duration=duration, ads=ads, ad_text=ad_texts(ads, segments), error="",
                       action=action, speed=speed if action == "speed" else None)
        verb = "cut" if action == "cut" else f"speed up {speed:g}x"
        if not ads:
            log.info("no ads found in '%s'", title)
            self.state.record(ep_id, "no_ads", **details)
            return

        removed = sum(e - s for s, e in ads)
        if self.mode == "dry_run":
            log.info("[dry run] would %s %.0fs of ads in '%s': %s", verb, removed, title, fmt(ads))
            self.state.record(ep_id, "dry_run", **details)
            return

        # Listening may have started while we were transcribing.
        skip = self.why_skip(ep_id, self.abs.listening(), ads[0][0])
        if skip:
            log.info("not editing '%s': someone has already %s it", title, skip.removeprefix("skipped_"))
            self.state.record(ep_id, skip, **details)
            return

        self._busy("working", title, "cutting" if action == "cut" else "speeding up ads", ep_id)
        backup = self.data / "backups" / f"{ep_id}{Path(path).suffix}"
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, backup)
        try:
            if action == "speed":
                media.speed_up(path, path, ads, duration, chapters, str(self.data / "work"), speed)
            else:
                media.cut(path, path, ads, duration, chapters, str(self.data / "work"))
        except Exception:
            shutil.copyfile(backup, path)  # never leave a half-written episode behind
            raise
        log.info("%s %.0fs of ads in '%s' (%s) via %s", "cut" if action == "cut" else f"sped up {speed:g}x",
                 removed, title, fmt(ads), method)
        self.state.record(ep_id, "done", backup=str(backup), **details)
        self._rescan(item_id)

    def _rescan(self, item_id: str) -> None:
        try:
            self.abs.scan_item(item_id)
        except Exception as exc:  # noqa: BLE001
            log.warning("rescan request failed (%s); Audiobookshelf will pick up the change on its next scan", exc)

    # ---- actions from the UI ----
    def restore(self, ep_id: str) -> None:
        """Put the original file back and stop processing this episode."""
        row = self.state.get(ep_id)
        if not row or not row.get("backup") or not os.path.exists(row["backup"]):
            raise ValueError("no backup for this episode (it may be older than BACKUP_DAYS)")
        with self.file_lock:
            shutil.copyfile(row["backup"], row["path"])
        log.info("restored original of '%s'", row["title"])
        self.state.record(ep_id, "restored")
        self._rescan(row["item_id"])

    def recheck(self, ep_id: str) -> None:
        """Run detection again (restoring the original first if it was cut),
        even if someone has started the episode: the user asked for it."""
        row = self.state.get(ep_id)
        if not row:
            raise ValueError("unknown episode")
        if row["status"] == "done" and row.get("backup") and os.path.exists(row["backup"]):
            with self.file_lock:
                shutil.copyfile(row["backup"], row["path"])
            self._rescan(row["item_id"])
        self.state.record(ep_id, "queued", error="")
        self.state.reset_attempts(ep_id)
        self._force(ep_id, True)
        self._enqueue(self.queue, ep_id, row.get("duration"), published=(row.get("added_at") or 0) * 1000, late=True)
        log.info("queued '%s' to be checked again", row["title"])
        self.wake.set()

    def prune_backups(self) -> None:
        cutoff = time.time() - self.cfg.backup_days * 86400
        for f in (self.data / "backups").glob("*"):
            if f.stat().st_mtime < cutoff:
                f.unlink()


class QuietLibraries(logging.Filter):
    """Drops chatter from HTTP and model-download libraries (they reconfigure
    their own loggers when first imported, so setting levels isn't enough).
    Their real warnings and errors still get through."""
    NOISY = ("httpx", "httpcore", "urllib3", "huggingface_hub", "filelock", "faster_whisper", "werkzeug",
             "socketio", "engineio", "websocket")

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name.startswith(self.NOISY):
            if record.levelno < logging.WARNING:
                return False
            if "unauthenticated requests to the HF Hub" in record.getMessage():
                return False  # harmless: the model is public
        return True


class RingLog(logging.Handler):
    """Keeps the latest log lines for the UI."""

    def __init__(self, size: int = 500):
        super().__init__()
        self.lines: collections.deque[str] = collections.deque(maxlen=size)

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def main() -> None:
    fmt_ = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "urllib3", "huggingface_hub", "faster_whisper", "werkzeug"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ring = RingLog()
    ring.setFormatter(fmt_)
    logging.getLogger().addHandler(ring)
    quiet = QuietLibraries()
    for h in logging.getLogger().handlers:
        h.addFilter(quiet)

    runner = Runner(Config.from_env())
    port = int(os.getenv("WEB_PORT", "8095"))
    if port:
        from .web import serve
        threading.Thread(target=serve, args=(runner, ring, port), daemon=True).start()
        log.info("web UI on port %d", port)
    if runner.cfg.live_updates:
        threading.Thread(target=runner.live.run_forever, daemon=True).start()
    runner.run_forever()


if __name__ == "__main__":
    main()
