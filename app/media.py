"""Reading chapters and cutting audio with ffprobe/ffmpeg."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

Span = tuple[float, float]


@dataclass
class Chapter:
    start: float
    end: float
    title: str


def _run(cmd: list[str]) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {p.stderr.strip()[-1500:]}")
    return p.stdout


def probe(path: str) -> dict:
    out = _run([
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", path,
    ])
    return json.loads(out)


def duration_of(info: dict) -> float:
    return float(info.get("format", {}).get("duration") or 0)


def chapters_of(info: dict) -> list[Chapter]:
    return [
        Chapter(float(c["start_time"]), float(c["end_time"]), (c.get("tags") or {}).get("title", ""))
        for c in info.get("chapters", [])
    ]


def normalize(spans: list[Span], duration: float, merge_gap: float = 0) -> list[Span]:
    """Clip to the file, sort, and merge overlapping or nearly touching spans."""
    clipped = sorted((max(0.0, s), min(duration, e)) for s, e in spans if e > s)
    merged: list[list[float]] = []
    for s, e in clipped:
        if e - s <= 0:
            continue
        if merged and s - merged[-1][1] <= merge_gap:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def keep_spans(ads: list[Span], duration: float) -> list[Span]:
    keep, pos = [], 0.0
    for s, e in ads:
        if s - pos > 0.05:
            keep.append((pos, s))
        pos = max(pos, e)
    if duration - pos > 0.05:
        keep.append((pos, duration))
    return keep


def saved_fraction(speed: float | None) -> float:
    """Share of each ad's length that disappears: all of it when cutting
    (speed None), two thirds of it at 3x."""
    return 1.0 if not speed else 1.0 - 1.0 / speed


def shift_time(t: float, ads: list[Span], speed: float | None = None) -> float:
    """Where time t of the original lands after the ads are removed, or
    played `speed` times faster."""
    f = saved_fraction(speed)
    removed = sum(max(0.0, min(t, e) - s) for s, e in ads if s < t)
    return t - removed * f


def shifted_chapters(chapters: list[Chapter], ads: list[Span], speed: float | None = None) -> list[Chapter]:
    out = []
    for c in chapters:
        s, e = shift_time(c.start, ads, speed), shift_time(c.end, ads, speed)
        if e - s >= 1.0:
            out.append(Chapter(s, e, c.title))
    return out


def _ffmeta_escape(v: str) -> str:
    for ch in ("\\", "=", ";", "#", "\n"):
        v = v.replace(ch, "\\" + ch)
    return v


def cut(src: str, dst: str, ads: list[Span], duration: float,
        chapters: list[Chapter], workdir: str) -> None:
    """Write src minus the ad spans to dst. Audio is stream-copied, not
    re-encoded, so quality is unchanged and a weak CPU copes fine.
    Tags and cover art are carried over; chapters are shifted to match."""
    work = Path(workdir)
    _clean(work)
    ext = Path(src).suffix.lower() or ".mp3"

    parts = []
    for i, (s, e) in enumerate(keep_spans(ads, duration)):
        part = work / f"part{i:03d}{ext}"
        _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{s:.3f}", "-to", f"{e:.3f}",
              "-i", src, "-map", "0:a:0", "-c", "copy", "-map_metadata", "-1", str(part)])
        parts.append(part)
    if not parts:
        raise RuntimeError("nothing left after removing ads")

    listing = work / "parts.txt"
    listing.write_text("".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8")

    new_chapters = shifted_chapters(chapters, ads)
    meta = _write_chapters(work, new_chapters)

    has_cover = any(st.get("codec_type") == "video" for st in probe(src).get("streams", []))
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y",
           "-f", "concat", "-safe", "0", "-i", str(listing),
           "-i", src,
           "-f", "ffmetadata", "-i", str(meta),
           "-map", "0:a", "-c", "copy", "-map_metadata", "1",
           "-map_chapters", "2" if new_chapters else "-1"]
    if has_cover:
        cmd += ["-map", "1:v:0", "-disposition:v:0", "attached_pic"]
    if ext == ".mp3":
        cmd += ["-id3v2_version", "3"]
    elif ext in (".m4a", ".m4b", ".mp4", ".aac"):
        cmd += ["-movflags", "+faststart"]
    tmp_out = work / f"out{ext}"
    cmd.append(str(tmp_out))
    _run(cmd)
    _finish(work, tmp_out, dst, duration - sum(e - s for s, e in ads))


def _clean(work: Path) -> None:
    work.mkdir(parents=True, exist_ok=True)
    for old in work.glob("*"):
        old.unlink()


def _write_chapters(work: Path, chapters: list[Chapter]) -> Path:
    meta = work / "chapters.txt"
    lines = [";FFMETADATA1"]
    for c in chapters:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={int(c.start * 1000)}",
                  f"END={int(c.end * 1000)}", f"title={_ffmeta_escape(c.title)}"]
    meta.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return meta


def _finish(work: Path, tmp_out: Path, dst: str, expected: float) -> None:
    got = duration_of(probe(str(tmp_out)))
    if abs(got - expected) > max(3.0, expected * 0.01):
        raise RuntimeError(f"new file is {got:.1f}s, expected about {expected:.1f}s; keeping original")
    # Copy rather than move: /data and the podcast folder may be different
    # volumes, and copyfile keeps the original file's owner and permissions.
    shutil.copyfile(tmp_out, dst)
    _clean(work)


# Encoder for each container when audio has to be re-encoded.
ENCODERS = {
    ".mp3": "libmp3lame", ".m4a": "aac", ".m4b": "aac", ".mp4": "aac", ".aac": "aac",
    ".ogg": "libvorbis", ".oga": "libvorbis", ".opus": "libopus",
}


def speed_up(src: str, dst: str, ads: list[Span], duration: float,
             chapters: list[Chapter], workdir: str, speed: float) -> None:
    """Write src to dst with the ad spans played `speed` times faster (pitch
    unchanged). Unlike cut(), this re-encodes the whole episode, at the
    source's bitrate, so there are no clicks where fast and normal parts meet.
    Tags and cover art are carried over; chapters are moved to match."""
    if not 1.0 < speed <= 10.0:
        raise ValueError(f"speed must be between 1 and 10, not {speed}")
    work = Path(workdir)
    _clean(work)
    ext = Path(src).suffix.lower() or ".mp3"
    encoder = ENCODERS.get(ext)
    if not encoder:
        raise RuntimeError(f"don't know how to re-encode {ext} files; use AD_ACTION=cut for these")

    info = probe(src)
    audio = next((st for st in info.get("streams", []) if st.get("codec_type") == "audio"), {})
    bitrate = int(audio.get("bit_rate") or info.get("format", {}).get("bit_rate") or 128000)
    bitrate = max(32000, min(bitrate, 320000))
    has_cover = any(st.get("codec_type") == "video" for st in info.get("streams", []))

    # Split the episode into normal and ad pieces, speed up the ad pieces,
    # and join them again in one filter graph.
    pieces: list[tuple[float, float | None, bool]] = []
    pos = 0.0
    for s, e in ads:
        if s - pos > 0.05:
            pieces.append((pos, s, False))
        pieces.append((s, e, True))
        pos = e
    pieces.append((pos, None, False))  # the rest, to the real end of the stream
    n = len(pieces)
    graph = [f"[0:a]asplit={n}" + "".join(f"[in{i}]" for i in range(n))]
    for i, (s, e, is_ad) in enumerate(pieces):
        trim = f"atrim=start={s:.3f}" + (f":end={e:.3f}" if e is not None else "")
        graph.append(f"[in{i}]{trim},asetpts=PTS-STARTPTS" + (f",atempo={speed:g}" if is_ad else "") + f"[p{i}]")
    graph.append("".join(f"[p{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]")

    new_chapters = shifted_chapters(chapters, ads, speed)
    meta = _write_chapters(work, new_chapters)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-f", "ffmetadata", "-i", str(meta),
           "-filter_complex", ";".join(graph), "-map", "[out]",
           "-c:a", encoder, "-b:a", str(bitrate),
           "-map_metadata", "0", "-map_chapters", "1" if new_chapters else "-1"]
    if audio.get("sample_rate"):
        cmd += ["-ar", str(audio["sample_rate"])]
    if has_cover:
        cmd += ["-map", "0:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"]
    if ext == ".mp3":
        cmd += ["-id3v2_version", "3"]
    elif ext in (".m4a", ".m4b", ".mp4", ".aac"):
        cmd += ["-movflags", "+faststart"]
    tmp_out = work / f"out{ext}"
    cmd.append(str(tmp_out))
    _run(cmd)
    _finish(work, tmp_out, dst, duration - sum(e - s for s, e in ads) * saved_fraction(speed))
