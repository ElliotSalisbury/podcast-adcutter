"""Try the detector on a folder of episodes, without Audiobookshelf.

Never modifies the input folder (mount it read-only to be sure). Writes a
report, and optionally cut copies to listen to, into the output folder.

  python -m app.scan /podcasts --out /out --limit 10 [--cut] [--chapters-only]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

from . import detect, media
from .config import Config
from .main import clock, find_ads

AUDIO = {".mp3", ".m4a", ".m4b", ".aac", ".ogg", ".opus", ".mp4"}
log = logging.getLogger("scan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--out", default="/out")
    ap.add_argument("--limit", type=int, default=10, help="newest N files (0 = all)")
    ap.add_argument("--per-show", type=int, default=0, help="at most N newest files per show folder")
    ap.add_argument("--cut", action="store_true", help="also write cut copies to --out/cut")
    ap.add_argument("--chapters-only", action="store_true", help="skip files that would need transcription")
    ap.add_argument("--match", default="", help="only paths containing this text")
    args = ap.parse_args()

    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config(
        data_dir=os.getenv("DATA_DIR", "/data"),
        whisper_model=os.getenv("WHISPER_MODEL", "tiny.en"),
        whisper_language=os.getenv("WHISPER_LANGUAGE", "en"),
        whisper_threads=int(os.getenv("WHISPER_THREADS", "2")),
        ollama_url=os.getenv("OLLAMA_URL", "").rstrip("/"),
    )

    files = [p for p in Path(args.root).rglob("*")
             if p.suffix.lower() in AUDIO and p.is_file() and args.match.lower() in str(p).lower()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if args.per_show:
        seen: dict[Path, int] = {}
        picked = []
        for p in files:
            if seen.get(p.parent, 0) < args.per_show:
                picked.append(p)
                seen[p.parent] = seen.get(p.parent, 0) + 1
        files = picked
    if args.limit:
        files = files[: args.limit]
    log.info("scanning %d file(s) under %s", len(files), args.root)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for p in files:
        rel = str(p.relative_to(args.root))
        cache_id = hashlib.sha1(rel.encode()).hexdigest()[:16]
        row = {"file": rel}
        t0 = time.time()
        try:
            if args.chapters_only:
                info = media.probe(str(p))
                if not detect.ad_chapter_spans(media.chapters_of(info), cfg.ad_chapter_pattern):
                    row.update(status="skipped (no ad chapters)")
                    results.append(row)
                    continue
            ads, method, duration, chapters, segments = find_ads(str(p), cache_id, cfg, label=rel)
            row.update(status="ok", method=method, minutes=round(duration / 60, 1),
                       chapters=[c.title for c in chapters], ads=[[round(s, 1), round(e, 1)] for s, e in ads],
                       removed_seconds=round(sum(e - s for s, e in ads)), took_seconds=round(time.time() - t0))
            # What was said inside each cut, so you can judge it without listening.
            if segments:
                row["ad_text"] = [" ".join(sg.text for sg in segments if sg.end > s and sg.start < e)
                                  for s, e in ads]
            if args.cut and ads:
                dst = out / "cut" / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                media.cut(str(p), str(dst), ads, duration, chapters, str(Path(cfg.data_dir) / "work"))
                row["cut_copy"] = str(dst.relative_to(out))
        except Exception as exc:  # noqa: BLE001
            log.exception("failed on %s", rel)
            row.update(status=f"error: {exc}")
        results.append(row)
        (out / "report.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    lines = ["# Ad scan report", ""]
    for r in results:
        lines.append(f"## {r['file']}")
        if r.get("status") != "ok":
            lines += [f"- {r['status']}", ""]
            continue
        lines.append(f"- {r['minutes']} min, found via **{r['method']}**, "
                     f"{len(r['ads'])} ad(s), {r['removed_seconds']}s removed, took {r['took_seconds']}s")
        for i, (s, e) in enumerate(r["ads"]):
            text = (r.get("ad_text") or [""] * len(r["ads"]))[i]
            lines.append(f"  - {clock(s)}-{clock(e)}" + (f": \"{text[:300]}\"" if text else ""))
        lines.append("")
    (out / "report.md").write_text("\n".join(lines), encoding="utf-8")
    log.info("report written to %s", out / "report.md")


if __name__ == "__main__":
    main()
