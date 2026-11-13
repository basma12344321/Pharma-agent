"""The local tools the agent can call, and the per-request evidence store they fill.

The LLM decides which tool to call and with what arguments (OpenAI function calling).
Every chunk a tool returns is registered in the `EvidenceStore`; the writer may only cite
chunks that are in that store, which is what makes citations checkable later.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from app.ingestion.aliases import canonical_drug
from app.ingestion.chunker import CATEGORIES, Chunk
from app.ingestion.corpus import Corpus
from app.retrieval.bm25 import tokenize
from app.retrieval.index import SearchIndex
from app.schemas import HitTrace, ToolCallTrace

PREVIEW_CHARS = 700
SECTION_CAP = 7000

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_corpus",
            "description": (
                "Semantic + keyword search over the drug-label corpus. Returns the best matching "
                "passages (id, file, section, preview). Use it to find where something is "
                "mentioned. For a COMPLETE list (all contraindications, all interactions...) "
                "prefer get_section, because top-k search can miss list items."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to look for, in English."},
                    "drug": {
                        "type": "string",
                        "description": "Restrict to one drug (generic name) when known.",
                    },
                    "section": {
                        "type": "string",
                        "enum": list(CATEGORIES),
                        "description": "Restrict to one canonical section category.",
                    },
                    "source": {
                        "type": "string",
                        "enum": ["dailymed", "medlineplus", "any"],
                        "description": "dailymed = FDA label (authoritative); medlineplus = "
                        "plain-language monograph. Default any.",
                    },
                    "top_k": {"type": "integer", "minimum": 1, "maximum": 10},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_section",
            "description": (
                "Return a COMPLETE section of one drug's label: by canonical category "
                "(e.g. 'contraindications', 'drug_interactions', 'dosage'), by section number "
                "as written in DailyMed labels (e.g. '4', '5.7', '7.3'), or by words from the "
                "section title (e.g. 'renal impairment'). Use it for full lists and to follow "
                "cross-references such as 'see Warnings and Precautions (5.7)'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "drug": {"type": "string", "description": "Generic drug name."},
                    "section": {"type": "string"},
                    "source": {
                        "type": "string",
                        "enum": ["dailymed", "medlineplus", "any"],
                        "description": "Default dailymed.",
                    },
                },
                "required": ["drug", "section"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_glossary",
            "description": (
                "Define a pharmacology term or abbreviation (INR, eGFR, CYP, DOAC, SSRI, boxed "
                "warning...) from GLOSSARY.md."
            ),
            "parameters": {
                "type": "object",
                "properties": {"term": {"type": "string"}},
                "required": ["term"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_drugs",
            "description": "List the drugs covered by the corpus and the section categories "
            "available for each. Use it to check whether a drug is in scope.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


@dataclass
class EvidenceStore:
    """Chunks gathered during one request, in discovery order."""

    chunks: dict[str, Chunk] = field(default_factory=dict)
    whole_section: set[str] = field(default_factory=set)  # chunk ids fetched via get_section
    best_rank: dict[str, int] = field(default_factory=dict)

    def add(self, chunk: Chunk, *, rank: int | None = None, whole: bool = False) -> None:
        self.chunks.setdefault(chunk.id, chunk)
        if whole:
            self.whole_section.add(chunk.id)
        if rank is not None:
            self.best_rank[chunk.id] = min(rank, self.best_rank.get(chunk.id, rank))

    def drugs(self) -> set[str]:
        return {c.drug for c in self.chunks.values() if c.drug}

    def select(self, budget_chars: int = 30000, per_chunk: int = 2500) -> list[Chunk]:
        """Pick what the writer sees: whole sections first, then best-ranked hits."""

        def priority(cid: str) -> tuple[int, int]:
            return (0 if cid in self.whole_section else 1, self.best_rank.get(cid, 99))

        chosen: list[str] = []
        used = 0
        for cid in sorted(self.chunks, key=priority):
            size = min(len(self.chunks[cid].text), per_chunk)
            if used + size > budget_chars:
                continue
            chosen.append(cid)
            used += size
        return [self.chunks[cid] for cid in self.chunks if cid in chosen]


@dataclass
class ToolContext:
    evidence: EvidenceStore = field(default_factory=EvidenceStore)
    calls: list[ToolCallTrace] = field(default_factory=list)
    cache: dict[str, str] = field(default_factory=dict)  # identical call -> earlier output
    pending_hits: list[HitTrace] = field(default_factory=list)  # filled by search_corpus


class ToolBox:
    def __init__(self, corpus: Corpus, index: SearchIndex) -> None:
        self.corpus = corpus
        self.index = index

    # ------------------------------------------------------------------ dispatcher
    def run(self, name: str, raw_args: str | dict[str, Any], ctx: ToolContext, origin: str = "agent") -> str:
        started = time.perf_counter()
        trace = ToolCallTrace(step=len(ctx.calls) + 1, name=name, args={}, origin=origin)  # type: ignore[arg-type]
        key: str | None = None
        try:
            args = json.loads(raw_args or "{}") if isinstance(raw_args, str) else dict(raw_args)
            trace.args = args
            # An identical call (same tool, same arguments) in the same request returns the same
            # passages: answer from the cache and keep the trace free of duplicates. The
            # evidence is already in the store, so nothing is lost.
            key = name + json.dumps(args, sort_keys=True, default=str)
            if key in ctx.cache:
                return ctx.cache[key]
            handler = {
                "search_corpus": self.search_corpus,
                "get_section": self.get_section,
                "lookup_glossary": self.lookup_glossary,
                "list_drugs": self.list_drugs,
            }.get(name)
            if handler is None:
                raise ValueError(f"unknown tool '{name}'")
            ctx.pending_hits = []
            output, chunk_ids = handler(ctx, **args)
            trace.chunk_ids, trace.results = chunk_ids, len(chunk_ids)
            trace.hits, ctx.pending_hits = ctx.pending_hits, []
            ctx.cache[key] = output
        except Exception as exc:  # noqa: BLE001 - tool errors go back to the model, not the user
            trace.error = f"{type(exc).__name__}: {exc}"
            output = f"ERROR: {trace.error}"
        trace.ms = int((time.perf_counter() - started) * 1000)
        ctx.calls.append(trace)
        return output

    # ------------------------------------------------------------------ helpers
    def _resolve_drug(self, drug: str | None) -> str | None:
        if not drug:
            return None
        canon = canonical_drug(drug, self.corpus.drug_set)
        if canon is None:
            raise ValueError(
                f"'{drug}' is not in the corpus. Available drugs: {', '.join(self.corpus.drugs)}"
            )
        return canon

    @staticmethod
    def _preview(text: str, limit: int = PREVIEW_CHARS) -> str:
        text = re.sub(r"\s+", " ", text).strip()
        return text if len(text) <= limit else text[:limit].rstrip() + " …"

    # ------------------------------------------------------------------ tools
    def search_corpus(
        self,
        ctx: ToolContext,
        query: str,
        drug: str | None = None,
        section: str | None = None,
        source: str | None = None,
        top_k: int = 6,
    ) -> tuple[str, list[str]]:
        canon = self._resolve_drug(drug)
        if section and section not in CATEGORIES:
            raise ValueError(f"section must be one of {', '.join(CATEGORIES)}")
        hits = self.index.search(
            query, k=max(1, min(int(top_k), 10)), drug=canon, category=section, source=source
        )
        if not hits:
            return "No passages matched. Try another query or relax the filters.", []
        lines = []
        for rank, hit in enumerate(hits, start=1):
            ctx.evidence.add(hit.chunk, rank=rank)
            c = hit.chunk
            ctx.pending_hits.append(
                HitTrace(
                    rank=rank,
                    id=c.id,
                    file=c.source_file,
                    section=c.section_path,
                    rrf_score=hit.score,
                    dense_score=hit.dense_score,
                    dense_rank=hit.dense_rank,
                    bm25_score=hit.bm25_score,
                    bm25_rank=hit.bm25_rank,
                )
            )
            lines.append(
                f"[{c.id}] {c.drug} | {c.source_file} | {c.section_path} ({c.category})\n"
                f"{self._preview(c.text)}"
            )
        return "\n\n".join(lines), [h.chunk.id for h in hits]

    def get_section(
        self, ctx: ToolContext, drug: str, section: str, source: str | None = "dailymed"
    ) -> tuple[str, list[str]]:
        canon = self._resolve_drug(drug)
        assert canon is not None
        source = source or "dailymed"
        pool = self.corpus.sections_of(canon, source)
        if not pool and source != "any":  # e.g. the drug has no label of that type
            pool = self.corpus.sections_of(canon, "any")
        wanted = section.strip().lower()

        # A leading section number ("5.1 Hemorrhage", "2.3 Recommendations ...") selects that
        # exact subsection; the rest of the words only decorate the request.
        number = re.match(r"(\d+(?:\.\d+)?)\b", wanted)
        matched: list = []
        if wanted in CATEGORIES:
            matched = [c for c in pool if c.category == wanted]
        elif number:
            num = re.escape(number.group(1))
            matched = [c for c in pool if re.match(rf"^(.* › )?{num}\b", c.section_path)]
        if not matched and wanted not in CATEGORIES:
            terms = set(tokenize(wanted))
            best: dict[str, float] = {}
            for c in pool:  # score by subsection title: section_id is the whole top-level chapter
                overlap = len(terms & set(tokenize(c.section_path)))
                if overlap:
                    best[c.section_path] = max(best.get(c.section_path, 0), overlap / len(terms))
            top = max(best.values(), default=0)
            paths = {sp for sp, v in best.items() if v == top and top > 0}
            matched = [c for c in pool if c.section_path in paths]

        if not matched:
            available = sorted({c.section_path.split(" › ")[0] for c in pool})
            return (
                f"No section matching '{section}' for {canon} ({source}). "
                f"Available sections: {'; '.join(available)}",
                [],
            )

        out, used, ids = [], 0, []
        for c in matched:
            if used + len(c.text) > SECTION_CAP:
                out.append(f"[section truncated at {SECTION_CAP} characters]")
                break
            ctx.evidence.add(c, whole=True)
            ids.append(c.id)
            used += len(c.text)
            out.append(f"[{c.id}] {c.source_file} | {c.section_path}\n{c.text}")
        return "\n\n".join(out), ids

    def lookup_glossary(self, ctx: ToolContext, term: str) -> tuple[str, list[str]]:
        needle = term.strip().lower()
        wanted = set(tokenize(needle))
        scored = []
        for entry in self.corpus.glossary:
            name = entry.term.lower()
            if needle == name or needle in name or name in needle:
                scored.append((2.0, entry))
            elif wanted & set(tokenize(entry.term)):
                scored.append((1.0, entry))
        scored.sort(key=lambda s: -s[0])
        if not scored:
            return f"'{term}' is not defined in GLOSSARY.md.", []
        out, ids = [], []
        for _, entry in scored[:3]:
            chunk = self.corpus.by_id[entry.chunk_id]
            ctx.evidence.add(chunk)
            ids.append(chunk.id)
            out.append(f"[{chunk.id}] GLOSSARY.md | {entry.term}: {entry.definition}")
        return "\n".join(out), ids

    def list_drugs(self, ctx: ToolContext) -> tuple[str, list[str]]:
        lines = []
        for drug in self.corpus.drugs:
            kinds = sorted({c.source_type for c in self.corpus.sections_of(drug)})
            lines.append(f"- {drug} ({', '.join(kinds)}): {', '.join(self.corpus.categories_of(drug))}")
        return "\n".join(lines), []
