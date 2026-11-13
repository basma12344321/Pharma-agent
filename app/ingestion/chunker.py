"""Structure-aware chunking of the corpus.

Why not fixed-size windows? Drug labels are built from numbered sections ("4 CONTRAINDICATIONS",
"7.3 Drugs that Increase Bleeding Risk") and the answer to most questions is "the whole
section X of drug Y". So the unit of indexing is the section, every chunk carries a
breadcrumb (drug / source / section path / canonical category), and oversized sections are
split on paragraph then sentence boundaries. A `section_id` ties the pieces back together so
a tool can return a complete section instead of the top-k fragments.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

MAX_CHARS = 1800
OVERLAP_MAX = 400

CATEGORIES = (
    "boxed_warning",
    "indications",
    "dosage",
    "contraindications",
    "warnings",
    "adverse_reactions",
    "drug_interactions",
    "specific_populations",
    "overdosage",
    "clinical_pharmacology",
    "patient_info",
    "other",
)


@dataclass
class Chunk:
    id: str
    drug: str  # "" for the glossary
    source_file: str
    source_type: str  # dailymed | medlineplus | glossary
    source_url: str | None
    section_id: str  # shared by every chunk of one top-level section
    section_title: str  # top-level (## ) heading
    section_path: str  # "2 DOSAGE AND ADMINISTRATION › 2.5 Renal Impairment"
    category: str
    text: str

    @property
    def label(self) -> str:
        return f"{self.source_file} › {self.section_path}"

    @property
    def embed_text(self) -> str:
        name = self.drug or "glossary"
        return f"{name} ({self.source_type}) › {self.section_path}\n{self.text}"


@dataclass
class GlossaryEntry:
    term: str
    definition: str
    chunk_id: str


_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[“\"])")


def categorize(title: str) -> str:
    """Map a section heading (DailyMed or MedlinePlus wording) to a canonical category."""
    t = title.lower()
    if t.startswith("warning:") or t.startswith("important warning"):
        return "boxed_warning"
    rules = (
        ("contraindication", "contraindications"),
        ("interaction", "drug_interactions"),
        ("indication", "indications"),
        ("why is this medication prescribed", "indications"),
        ("adverse", "adverse_reactions"),
        ("side effects", "adverse_reactions"),
        ("overdos", "overdosage"),
        ("emergency", "overdosage"),
        ("specific populations", "specific_populations"),
        ("clinical pharmacology", "clinical_pharmacology"),
        ("patient counseling", "patient_info"),
        ("patient information", "patient_info"),
        ("dosage", "dosage"),
        ("how should this medicine", "dosage"),
        ("directions", "dosage"),
        ("warning", "warnings"),
        ("precaution", "warnings"),
    )
    for needle, category in rules:
        if needle in t:
            return category
    if t.strip() in {"uses", "use"}:
        return "indications"
    if any(w in t for w in ("pregnan", "lactation", "pediatric", "geriatric")):
        return "specific_populations"
    if any(w in t for w in ("mechanism", "pharmacokinetic", "pharmacodynamic")):
        return "clinical_pharmacology"
    return "other"


def split_text(body: str, max_chars: int = MAX_CHARS) -> list[str]:
    """Pack paragraphs into pieces <= max_chars; oversized paragraphs fall back to sentences."""
    units: list[tuple[str, bool]] = []  # (text, is_sentence_unit)
    for para in re.split(r"\n\s*\n", body.strip()):
        para = para.strip()
        if not para:
            continue
        if len(para) <= max_chars:
            units.append((para, False))
            continue
        for sent in _SENTENCE.split(para):
            sent = sent.strip()
            while len(sent) > max_chars:  # pathological: no sentence boundary at all
                cut = sent.rfind(" ", 0, max_chars)
                cut = cut if cut > max_chars // 2 else max_chars
                units.append((sent[:cut].strip(), True))
                sent = sent[cut:].strip()
            if sent:
                units.append((sent, True))

    pieces: list[str] = []
    current: list[str] = []
    size = 0
    for text, is_sentence in units:
        if current and size + len(text) + 2 > max_chars:
            pieces.append("\n\n".join(current))
            # keep one sentence of overlap inside a long paragraph so context is not cut mid-thought
            carry = current[-1] if is_sentence and len(current[-1]) <= OVERLAP_MAX else None
            current, size = ([carry], len(carry)) if carry else ([], 0)
        current.append(text)
        size += len(text) + 2
    if current:
        pieces.append("\n\n".join(current))
    return pieces


def _normalize(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")


def parse_file(path: Path, counter_start: int = 0) -> list[Chunk]:
    stem = path.stem  # e.g. dailymed-warfarin
    source_type, _, drug = stem.partition("-")
    if stem.upper() == "GLOSSARY":
        source_type, drug = "glossary", ""

    lines = _normalize(path.read_text(encoding="utf-8", errors="replace")).split("\n")
    source_url: str | None = None
    h2 = h3 = ""
    h2_index = -1
    buf: list[str] = []
    chunks: list[Chunk] = []
    counter = counter_start

    def flush() -> None:
        nonlocal counter, buf
        body = "\n".join(buf).strip()
        buf = []
        if not body:
            return
        title = h2 or "Overview"
        path_label = f"{h2} › {h3}" if h2 and h3 else title
        category = categorize(h2) if h2 else "other"
        if category == "other" and h3:
            category = categorize(h3)
        for piece in split_text(body):
            counter += 1
            chunks.append(
                Chunk(
                    id=f"C{counter:04d}",
                    drug=drug,
                    source_file=path.name,
                    source_type=source_type,
                    source_url=source_url,
                    section_id=f"{path.stem}#{max(h2_index, 0)}",
                    section_title=title,
                    section_path=path_label,
                    category=category,
                    text=piece,
                )
            )

    for line in lines:
        m = _HEADING.match(line)
        if m and len(m.group(1)) == 1:
            continue  # document title
        if m and len(m.group(1)) == 2:
            flush()
            h2, h3 = m.group(2).strip(), ""
            h2_index += 1
        elif m and len(m.group(1)) == 3:
            flush()
            h3 = m.group(2).strip()
        else:
            if m:  # h4+ stays in the body as a plain line
                line = m.group(2)
            if source_url is None and not h2:
                src = re.match(r"^Source:\s*(\S+)", line)
                if src:
                    source_url = src.group(1)
                    continue
            buf.append(line)
    flush()
    return chunks


_GLOSSARY_ITEM = re.compile(r"^-\s+\*\*(.+?)\*\*:\s*(.+)$")


def glossary_entries(chunks: list[Chunk], path: Path) -> list[GlossaryEntry]:
    """One entry per `- **Term**: definition` bullet, linked to the chunk that contains it."""
    entries: list[GlossaryEntry] = []
    text = _normalize(path.read_text(encoding="utf-8", errors="replace"))
    # join continuation lines (indented) onto their bullet
    joined = re.sub(r"\n\s{2,}(?=\S)", " ", text)
    for line in joined.split("\n"):
        m = _GLOSSARY_ITEM.match(line.strip())
        if not m:
            continue
        term, definition = m.group(1).strip(), m.group(2).strip()
        head = definition[:40]
        owner = next((c.id for c in chunks if head in re.sub(r"\s+", " ", c.text)), chunks[0].id)
        entries.append(GlossaryEntry(term=term, definition=definition, chunk_id=owner))
    return entries
