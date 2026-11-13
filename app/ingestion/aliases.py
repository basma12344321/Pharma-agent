"""Brand / alternative names for the drugs of the corpus.

Used for (1) normalising what the planner or a tool call says ("Coumadin" -> "warfarin")
and (2) a deterministic scan of the question, so a drug is never silently missed.
Drugs that are NOT in the corpus are never guessed here: the planner reports them and the
agent abstains instead of answering from the model's own memory.
"""

from __future__ import annotations

import re

ALIASES: dict[str, tuple[str, ...]] = {
    "warfarin": ("coumadin", "jantoven"),
    "apixaban": ("eliquis",),
    "sertraline": ("zoloft",),
    "metformin": ("glucophage",),
    "atorvastatin": ("lipitor",),
    "ibuprofen": ("advil", "motrin"),
    "aspirin": ("acetylsalicylic acid",),
    "acetaminophen": ("paracetamol", "tylenol"),
    "amoxicillin": ("amoxil",),
    "albuterol": ("salbutamol", "ventolin", "proair"),
}

_TO_CANON = {alias: drug for drug, names in ALIASES.items() for alias in names}


def canonical_drug(name: str | None, known: set[str]) -> str | None:
    """Return the corpus drug name for `name`, or None if it is not in the corpus."""
    if not name:
        return None
    key = re.sub(r"\s+", " ", name.strip().lower())
    key = re.sub(r"\b(hydrochloride|hcl|sodium|tablets?|usp)\b", "", key).strip()
    if key in known:
        return key
    mapped = _TO_CANON.get(key)
    return mapped if mapped in known else None


def find_drugs_in_text(text: str, known: set[str]) -> list[str]:
    """Corpus drugs mentioned in `text`, by generic or brand name, in order of appearance."""
    lowered = text.lower()
    found: list[tuple[int, str]] = []
    for drug in known:
        for name in (drug, *ALIASES.get(drug, ())):
            m = re.search(rf"\b{re.escape(name)}\b", lowered)
            if m:
                found.append((m.start(), drug))
                break
    return [d for _, d in sorted(found)]
