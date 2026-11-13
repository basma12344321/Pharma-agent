"""Loads the corpus directory into chunks plus lookup structures."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from app.ingestion.chunker import Chunk, GlossaryEntry, glossary_entries, parse_file

log = logging.getLogger("pharma.corpus")


@dataclass
class Corpus:
    chunks: list[Chunk] = field(default_factory=list)
    by_id: dict[str, Chunk] = field(default_factory=dict)
    drugs: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    glossary: list[GlossaryEntry] = field(default_factory=list)

    @property
    def drug_set(self) -> set[str]:
        return set(self.drugs)

    def sections_of(self, drug: str, source_type: str | None = None) -> list[Chunk]:
        return [
            c
            for c in self.chunks
            if c.drug == drug and (source_type in (None, "any") or c.source_type == source_type)
        ]

    def categories_of(self, drug: str) -> list[str]:
        return sorted({c.category for c in self.sections_of(drug) if c.category != "other"})


def load_corpus(directory: Path) -> Corpus:
    paths = sorted(p for p in directory.glob("*") if p.suffix.lower() in {".md", ".txt"})
    if not paths:
        raise FileNotFoundError(f"no .md/.txt files found in corpus directory {directory}")
    corpus = Corpus()
    for path in paths:
        chunks = parse_file(path, counter_start=len(corpus.chunks))
        corpus.chunks.extend(chunks)
        corpus.files.append(path.name)
        if path.stem.upper() == "GLOSSARY":
            corpus.glossary = glossary_entries(chunks, path)
    corpus.by_id = {c.id: c for c in corpus.chunks}
    corpus.drugs = sorted({c.drug for c in corpus.chunks if c.drug})
    log.info(
        "corpus loaded: %d files, %d chunks, %d drugs, %d glossary terms",
        len(corpus.files),
        len(corpus.chunks),
        len(corpus.drugs),
        len(corpus.glossary),
    )
    return corpus
