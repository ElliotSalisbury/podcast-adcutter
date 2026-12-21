"""Checks media.speed_up on the synthetic Garden episodes: length, chapters
moved by the time saved, tags and cover art kept, codec unchanged.

    PODCASTS_DIR=/path/to/fixtures python tests/test_speed.py
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import media  # noqa: E402
from app.config import DEFAULT_AD_CHAPTER_PATTERN  # noqa: E402

PODCASTS = os.environ.get("PODCASTS_DIR", "/podcasts")
SPEED = 3.0
failures = 0


def check(cond: bool, msg: str) -> None:
    global failures
    print(("PASS " if cond else "FAIL ") + msg)
    failures += 0 if cond else 1


def audio_codec(info: dict) -> str:
    return next(s["codec_name"] for s in info["streams"] if s["codec_type"] == "audio")


def main() -> None:
    pat = re.compile(DEFAULT_AD_CHAPTER_PATTERN)
    tmp = tempfile.mkdtemp()
    try:
        for name in ("ep1_chapters.mp3", "ep3_chapters.m4a"):
            src = os.path.join(PODCASTS, "Garden", name)
            dst = os.path.join(tmp, name)
            shutil.copyfile(src, dst)
            before = media.probe(src)
            dur = media.duration_of(before)
            chs = media.chapters_of(before)
            ads = [(c.start, c.end) for c in chs if pat.search(c.title)]
            check(len(ads) == 2, f"{name}: 2 ad chapters to speed up")

            media.speed_up(dst, dst, ads, dur, chs, os.path.join(tmp, "work"), SPEED)
            after = media.probe(dst)
            got = media.duration_of(after)
            ad_len = sum(e - s for s, e in ads)
            want = dur - ad_len * (1 - 1 / SPEED)
            check(abs(got - want) < 1.0, f"{name}: {dur:.1f}s -> {got:.1f}s (expected {want:.1f}s; ads {ad_len:.1f}s -> {ad_len / SPEED:.1f}s)")

            new = media.chapters_of(after)
            check([c.title for c in new] == [c.title for c in chs], f"{name}: all {len(chs)} chapters kept, ad chapters included")
            exp = [media.shift_time(c.start, ads, SPEED) for c in chs]
            check(all(abs(a.start - b) < 0.2 for a, b in zip(new, exp)),
                  f"{name}: chapters moved to {[round(c.start, 1) for c in new]}")
            for c_old, c_new in zip(chs, new):
                if pat.search(c_old.title):
                    want_len = (c_old.end - c_old.start) / SPEED
                    check(abs((c_new.end - c_new.start) - want_len) < 0.3,
                          f"{name}: '{c_old.title}' is now {c_new.end - c_new.start:.1f}s (was {c_old.end - c_old.start:.1f}s)")
            check(audio_codec(after) == audio_codec(before), f"{name}: still {audio_codec(after)}")
            tags_b = {k.lower(): v for k, v in (before["format"].get("tags") or {}).items()}
            tags_a = {k.lower(): v for k, v in (after["format"].get("tags") or {}).items()}
            check(tags_a.get("title") == tags_b.get("title") and tags_a.get("artist") == tags_b.get("artist"),
                  f"{name}: tags kept ({tags_a.get('title')!r})")
            had_cover = any(s["codec_type"] == "video" for s in before["streams"])
            has_cover = any(s["codec_type"] == "video" for s in after["streams"])
            check(has_cover == had_cover, f"{name}: cover art {'kept' if has_cover else 'absent before and after'}")

        # Mapping used by the UI and chapters.
        ads = [(10.0, 40.0), (100.0, 130.0)]
        check(media.shift_time(10, ads, 3) == 10 and abs(media.shift_time(40, ads, 3) - 20) < 1e-9
              and abs(media.shift_time(100, ads, 3) - 80) < 1e-9 and abs(media.shift_time(200, ads, 3) - 160) < 1e-9,
              "time mapping at 3x: 10->10, 40->20, 100->80, 200->160")
        check(media.shift_time(200, ads) == 140, "time mapping when cutting unchanged: 200->140")
        try:
            media.speed_up("x.mp3", "x.mp3", ads, 300, [], os.path.join(tmp, "work"), 1.0)
            check(False, "speed 1.0 rejected")
        except ValueError:
            check(True, "speed 1.0 rejected")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nRESULT:", "ALL PASSED" if not failures else f"{failures} FAILED")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
