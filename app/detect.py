"""Finding ads: first from chapter titles, otherwise from the transcript.

Transcript detection is phrase-based. A host read usually opens with a line
like "this episode is brought to you by..." and closes with a call to action
like "go to example.com/show and use code SHOW". The detector looks for
those opening and closing lines and cuts what sits between them. An optional
local LLM (Ollama) can then confirm or tighten each guess.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

import requests

from .media import Chapter, Span

log = logging.getLogger(__name__)


@dataclass
class Segment:
    start: float
    end: float
    text: str


def ad_chapter_spans(chapters: list[Chapter], pattern: str) -> list[Span]:
    rx = re.compile(pattern)
    return [(c.start, c.end) for c in chapters if c.title and rx.search(c.title)]


# Lines that open an ad read.
OPEN_CUES = [
    r"brought to you by", r"sponsored by", r"today'?s sponsor", r"our sponsors?\b",
    r"support for (this|the) (podcast|show|episode) comes from",
    r"this (episode|show|podcast|message|segment) is (sponsored|brought|presented|supported)",
    r"(is|are) (sponsored|presented|supported) by",
    r"a (quick|short) (word|message|break) from",
    r"word from our", r"we'?ll be right back", r"after (this|these) (short |quick )?(break|messages?)",
    r"take a (quick|short) break", r"thanks (again )?to our sponsors?",
]
# Calls to action that close an ad read.
CLOSE_CUES = [
    r"promo code", r"offer code", r"discount code", r"use (the )?code", r"enter (the )?code",
    r"dot com slash", r"\.com/\w+", r"slash \w+ (to|and|for) ",
    r"terms (and conditions )?apply", r"free trial", r"\d+ ?(%|percent) off",
    r"first (month|box|order) (is )?free", r"at checkout", r"free shipping",
    r"(go|head|visit) (to|over to) \w+ ?(dot com|\.com)",
    r"sign up (today |now )?at", r"download (the|it) (app )?(today|now|free)",
    r"\bspelled\s+[A-Za-z](\s*-\s*[A-Za-z]){2,}",  # "that's acme, spelled A-C-M-E"
    r"money[- ]back guarantee", r"risk[- ]free", r"book a (free )?demo",
    r"\$\s?\d[\d,]* off", r"\bwith (the )?code \w+",
]
# Spoken URLs with a vanity path ("acme.com slash show", "x dot com forward
# slash y"). They end a read, but shows also say their own URLs in intros and
# outros, so URLs alone never make an ad without an opening line.
URL_CUES = [
    r"\w\.(com|net|org|io|co|ai|fm|tv|app)\s*((forward )?slash\b|/)",
    r"\bdot (com|net|org|io|co|ai) (forward )?slash\b",
]
# Lines that mark the return to the show.
RETURN_CUES = [r"back to the (show|episode|interview|conversation)", r"and we'?re back", r"let'?s get back"]

_open = re.compile("|".join(OPEN_CUES), re.I)
_offer = re.compile("|".join(CLOSE_CUES), re.I)
_close = re.compile("|".join(CLOSE_CUES + URL_CUES), re.I)
_return = re.compile("|".join(RETURN_CUES), re.I)


def transcript_spans(segments: list[Segment], max_ad: float = 240, window: float = 150) -> list[Span]:
    """Guess ad spans from transcript segments."""
    opens = [i for i, s in enumerate(segments) if _open.search(s.text)]
    closes = [i for i, s in enumerate(segments) if _close.search(s.text)]
    returns = [i for i, s in enumerate(segments) if _return.search(s.text)]
    used_close: set[int] = set()
    spans: list[Span] = []
    # Back-to-back reads: an opener whose call-to-action we couldn't find
    # before the next opener still counts if that next read is a real ad and
    # starts soon after. Walk backwards so each opener knows about the next.
    has_close: dict[int, bool] = {}

    for n in range(len(opens) - 1, -1, -1):
        oi = opens[n]
        o = segments[oi]
        nxt = segments[opens[n + 1]].start if n + 1 < len(opens) else None
        limit = o.start + window if nxt is None else min(o.start + window, nxt)
        own = any(ci >= oi and (segments[ci].start < limit or ci == oi) for ci in closes)
        chained = nxt is not None and nxt - o.start <= window and has_close.get(n + 1, False)
        has_close[n] = own or chained
        if not own and chained:
            spans.append((o.start, nxt))

    for n, oi in enumerate(opens):
        o = segments[oi]
        # A read runs from its opening line to its last call-to-action, but
        # never past the next opening line or a "back to the show": those
        # belong to the next read or to the show. Back-to-back reads become
        # separate spans that are merged later.
        limit = o.start + window
        if n + 1 < len(opens):
            limit = min(limit, segments[opens[n + 1]].start)
        for ri in returns:
            if segments[ri].start > o.start:
                limit = min(limit, segments[ri].start)
                break
        last = None
        for ci in closes:
            c = segments[ci]
            if ci < oi:
                continue
            if c.start >= limit and ci != oi:
                break
            last = ci
        if last is None:
            continue  # an opening line alone is too weak (could be a plain mention)
        end_seg = segments[last]
        end = end_seg.end
        # If the host says "back to the show" right after, cut that line too.
        for ri in returns:
            r = segments[ri]
            if end_seg.end <= r.start <= end_seg.end + 5:
                end = r.end
                break
        used_close.update(ci for ci in closes if o.start <= segments[ci].start <= end)
        spans.append((o.start, end))

    # Calls-to-action with no opening line: likely a read whose opener the
    # transcript missed. Only cut if two or more cluster within a minute.
    loose = [ci for ci in closes if ci not in used_close]
    i = 0
    while i < len(loose):
        j = i
        while j + 1 < len(loose) and segments[loose[j + 1]].start - segments[loose[j]].end < 60:
            j += 1
        if j > i and any(_offer.search(segments[k].text) for k in loose[i:j + 1]):
            first, last_seg = segments[loose[i]], segments[loose[j]]
            spans.append((max(0.0, first.start - 20), last_seg.end))
        i = j + 1

    return [(s, e) for s, e in spans if e - s <= max_ad * 1.5]


def snap_preroll(spans: list[Span], threshold: float = 15) -> list[Span]:
    """An ad that starts within the first few seconds starts at 0."""
    return [(0.0 if s <= threshold else s, e) for s, e in spans]


def filter_lengths(spans: list[Span], min_ad: float, max_ad: float) -> list[Span]:
    out = []
    for s, e in spans:
        if e - s < min_ad:
            log.info("ignoring %.0fs candidate at %.0fs: shorter than MIN_AD_SECONDS", e - s, s)
        elif e - s > max_ad:
            log.info("ignoring %.0fs candidate at %.0fs: longer than MAX_AD_SECONDS", e - s, s)
        else:
            out.append((s, e))
    return out


def refine_with_llm(spans: list[Span], segments: list[Segment], url: str, model: str) -> list[Span]:
    """Ask a local Ollama model to confirm each guess and tighten its edges.
    If the model can't be reached, the guesses are kept as they are."""
    out = []
    for s, e in spans:
        ctx = [(i, seg) for i, seg in enumerate(segments) if seg.end >= s - 30 and seg.start <= e + 30]
        if not ctx:
            out.append((s, e))
            continue
        lines = "\n".join(f"[{i}] {seg.text.strip()}" for i, seg in ctx)
        prompt = (
            "Below are numbered lines from a podcast transcript. Some of them may be an "
            "advertisement or sponsor read. Reply with JSON only: "
            '{"is_ad": true|false, "first": <number of the first ad line>, "last": <number of the last ad line>}.'
            "\n\n" + lines
        )
        try:
            r = requests.post(
                f"{url}/api/generate",
                json={"model": model, "prompt": prompt, "format": "json", "stream": False,
                      "options": {"temperature": 0}},
                timeout=600,
            )
            r.raise_for_status()
            ans = json.loads(r.json()["response"])
            if not ans.get("is_ad"):
                log.info("LLM says %.0f-%.0fs is not an ad; keeping it", s, e)
                continue
            idx = {i: seg for i, seg in ctx}
            first, last = idx.get(int(ans["first"])), idx.get(int(ans["last"]))
            if first and last and last.end > first.start:
                out.append((first.start, last.end))
            else:
                out.append((s, e))
        except Exception as exc:  # noqa: BLE001
            log.warning("LLM check failed (%s); using phrase-based guess", exc)
            out.append((s, e))
    return out
