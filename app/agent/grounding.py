"""Deterministic grounding checks (no LLM involved).

Two cheap, explainable guarantees run before any LLM critic:

1. Quote check: the verbatim quote attached to a claim must really occur in the cited
   passage (after whitespace / quote-style normalisation, with a small fuzzy tolerance).
2. Number check: every number in a claim must appear in the cited passage or in the user's
   own question. This is what catches a hallucinated threshold ("eGFR below 45").
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

FUZZY_MIN_RATIO = 0.88
_TRANSLATE = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-", " ": " "})
_NUMBER = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?(?![\w])")


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """Lowercase, collapse whitespace, drop markdown emphasis; keep a map back to `text`."""
    chars: list[str] = []
    index: list[int] = []
    prev_space = True
    for i, ch in enumerate(text.translate(_TRANSLATE)):
        if ch in "*_`":
            continue
        if ch.isspace():
            if prev_space:
                continue
            ch, prev_space = " ", True
        else:
            prev_space = False
        chars.append(ch.lower())
        index.append(i)
    return "".join(chars).strip(), index


def locate_quote(quote: str, passage: str) -> tuple[int, int, float] | None:
    """Find `quote` in `passage`. Returns (start, end, ratio) in passage coordinates."""
    q, _ = _normalize_with_map(quote)
    p, idx = _normalize_with_map(passage)
    if len(q) < 8 or not p:
        return None
    pos = p.find(q)
    if pos != -1:
        return idx[pos], idx[pos + len(q) - 1] + 1, 1.0
    match = SequenceMatcher(None, p, q, autojunk=False).find_longest_match(0, len(p), 0, len(q))
    ratio = match.size / len(q)
    if ratio >= FUZZY_MIN_RATIO:
        return idx[match.a], idx[match.a + match.size - 1] + 1, round(ratio, 3)
    return None


def _numbers(text: str) -> set[str]:
    out: set[str] = set()
    for raw in _NUMBER.findall(text.replace(" ", " ")):
        value = float(raw.replace(",", "."))
        out.add(f"{value:g}")
    return out


@dataclass
class GroundingResult:
    quote_found: bool
    span: tuple[int, int] | None
    ratio: float
    unsupported_numbers: list[str]

    @property
    def ok(self) -> bool:
        return self.quote_found and not self.unsupported_numbers

    @property
    def reason(self) -> str:
        if not self.quote_found:
            return "quote not found in the cited passage"
        if self.unsupported_numbers:
            return "number(s) not present in the source: " + ", ".join(self.unsupported_numbers)
        return "ok"


def check_claim(claim_text: str, quote: str, passage: str, question: str) -> GroundingResult:
    hit = locate_quote(quote, passage)
    allowed = _numbers(passage) | _numbers(question)
    # Small integers ("both", "2 drugs", list counts) are not clinical figures.
    unsupported = sorted(
        n for n in _numbers(claim_text) if n not in allowed and not (n.isdigit() and int(n) <= 10)
    )
    return GroundingResult(
        quote_found=hit is not None,
        span=(hit[0], hit[1]) if hit else None,
        ratio=hit[2] if hit else 0.0,
        unsupported_numbers=unsupported,
    )
