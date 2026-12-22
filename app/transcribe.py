"""Local speech-to-text with faster-whisper, CPU only."""
from __future__ import annotations

import json
import logging
import subprocess
import time
from pathlib import Path

from .detect import Segment

log = logging.getLogger(__name__)
_model = None


def _load(model_name: str, threads: int, data_dir: str):
    global _model
    if _model is None:
        from faster_whisper import WhisperModel

        log.info("loading Whisper model %s (first run downloads it)", model_name)
        _model = WhisperModel(
            model_name, device="cpu", compute_type="int8", cpu_threads=threads,
            download_root=str(Path(data_dir) / "models"),
        )
    return _model


def _decode(path: str):
    """16 kHz mono float samples via ffmpeg. Avoids faster-whisper's PyAV
    decoder, whose options break between PyAV releases. An hour of audio is
    about 230 MB in memory."""
    import numpy as np

    p = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-ac", "1", "-ar", "16000",
         "-f", "f32le", "-"],
        capture_output=True,
    )
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg could not decode {path}: {p.stderr.decode()[-500:]}")
    return np.frombuffer(p.stdout, dtype=np.float32)


def to_sentences(segments) -> list[Segment]:
    """Regroup Whisper's words into sentences. Whisper's own segments are
    fixed-size chunks that often straddle the line between show and ad."""
    out: list[Segment] = []
    cur: list = []

    def flush():
        out.append(Segment(float(cur[0].start), float(cur[-1].end), "".join(x.word for x in cur).strip()))

    for seg in segments:
        for w in seg.words or []:
            cur.append(w)
            if w.word.strip().endswith((".", "?", "!")) or (w.end - cur[0].start) > 20:
                flush()
                cur = []
    if cur:
        flush()
    return out


def transcribe(path: str, episode_id: str, model_name: str, language: str,
               threads: int, data_dir: str, on_progress=lambda done, total: None) -> list[Segment]:
    cache = Path(data_dir) / "transcripts" / f"{episode_id}.json"
    if cache.exists():
        return [Segment(**s) for s in json.loads(cache.read_text(encoding="utf-8"))]

    model = _load(model_name, threads, data_dir)
    t0 = time.time()
    segments, info = model.transcribe(
        _decode(path),
        language=language or None,
        beam_size=1,                      # greedy: much faster, little accuracy lost
        vad_filter=True,                  # skip silence and music beds
        condition_on_previous_text=False,  # avoids runaway repetition on long files
        word_timestamps=True,             # so cuts land on sentence edges, not Whisper's chunks
    )

    def watched():
        for seg in segments:  # Whisper works as we read, so this follows its progress
            on_progress(seg.end, info.duration)
            yield seg

    out = to_sentences(watched())
    took = time.time() - t0
    log.info("transcribed %.0f min of audio in %.0f min (%.1fx real time)",
             info.duration / 60, took / 60, info.duration / max(took, 1))

    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps([s.__dict__ for s in out]), encoding="utf-8")
    return out
