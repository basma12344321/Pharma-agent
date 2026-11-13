"""In-memory hybrid index: dense cosine similarity + BM25, fused with Reciprocal Rank Fusion.

No vector database (the assignment asks for in-memory similarity): embeddings live in one
numpy matrix. The index degrades gracefully to BM25-only if the embedding endpoint is
unavailable, and says so (`mode`), instead of failing the whole service.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from app.ingestion.chunker import Chunk
from app.ingestion.corpus import Corpus
from app.llm import LLM
from app.retrieval.bm25 import BM25

log = logging.getLogger("pharma.index")
RRF_K = 60
POOL = 40
# Hard ceiling (seconds) on the wait for a query embedding. HTTP timeouts alone do not give
# one: a proxy that keeps the connection alive can stall a request far beyond them.
QUERY_EMBED_DEADLINE = 6.0
_EMBED_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="query-embed")


def _rounded(value: float, digits: int) -> float | None:
    return round(float(value), digits) if np.isfinite(value) else None


@dataclass
class Hit:
    chunk: Chunk
    score: float
    dense_rank: int | None = None
    bm25_rank: int | None = None
    dense_score: float | None = None  # cosine similarity of the query and the passage
    bm25_score: float | None = None  # raw BM25 score


class SearchIndex:
    def __init__(self, corpus: Corpus, llm: LLM | None, cache_dir: Path | None = None) -> None:
        self.corpus = corpus
        self.llm = llm
        self.cache_dir = cache_dir
        self.bm25 = BM25([c.embed_text for c in corpus.chunks])
        self.matrix: np.ndarray | None = None
        self.mode = "bm25"  # becomes "hybrid" once embeddings are available
        self.status = "building"  # building | ready | failed
        self.error: str | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ build
    def build(self) -> None:
        """Embed every chunk (cached on disk). Safe to run in a background thread."""
        try:
            if self.llm is not None:
                self.matrix = self._embeddings()
                self.mode = "hybrid"
        except Exception as exc:  # noqa: BLE001 - any failure must degrade, not crash
            self.error = f"embeddings unavailable, using BM25 only: {exc}"
            log.warning(self.error)
            self.matrix, self.mode = None, "bm25"
        self.status = "ready"

    def _embeddings(self) -> np.ndarray:
        assert self.llm is not None
        texts = [c.embed_text for c in self.corpus.chunks]
        key = hashlib.sha256(
            (getattr(self.llm, "embedding_model", "") + "\x00" + "\x00".join(texts)).encode()
        ).hexdigest()[:20]
        cache = self.cache_dir / f"emb-{key}.npy" if self.cache_dir else None
        if cache and cache.exists():
            log.info("embeddings loaded from cache %s", cache)
            return np.load(cache)
        matrix = self.llm.embed(texts)
        matrix = matrix / np.clip(np.linalg.norm(matrix, axis=1, keepdims=True), 1e-9, None)
        if cache:
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                np.save(cache, matrix)
            except OSError as exc:  # read-only filesystem is fine
                log.info("embedding cache not written: %s", exc)
        return matrix

    # ------------------------------------------------------------------ search
    def _mask(self, drug: str | None, category: str | None, sources: set[str]) -> np.ndarray:
        return np.array(
            [
                (not drug or c.drug == drug)
                and (not category or c.category == category)
                and c.source_type in sources
                for c in self.corpus.chunks
            ]
        )

    def search(
        self,
        query: str,
        *,
        k: int = 6,
        drug: str | None = None,
        category: str | None = None,
        source: str | None = None,
    ) -> list[Hit]:
        sources = {"dailymed", "medlineplus"} if source in (None, "any") else {source}
        if source == "glossary":
            sources = {"glossary"}
        mask = self._mask(drug, category, sources)
        if not mask.any():
            return []

        lexical = np.where(mask, self.bm25.scores(query), -np.inf)
        rankings: dict[str, np.ndarray] = {"bm25": lexical}
        if self.matrix is not None and self.llm is not None:
            try:
                q = _EMBED_POOL.submit(self.llm.embed, [query]).result(timeout=QUERY_EMBED_DEADLINE)[0]
                q = q / max(float(np.linalg.norm(q)), 1e-9)
                rankings["dense"] = np.where(mask, self.matrix @ q, -np.inf)
            except Exception as exc:  # noqa: BLE001
                log.warning("query embedding failed, BM25 only for this query: %s", exc)

        fused: dict[int, float] = {}
        ranks: dict[str, dict[int, int]] = {}
        for name, scores in rankings.items():
            order = np.argsort(-scores)[:POOL]
            ranks[name] = {}
            for rank, idx in enumerate(order, start=1):
                if not np.isfinite(scores[idx]) or (name == "bm25" and scores[idx] <= 0):
                    continue
                ranks[name][int(idx)] = rank
                fused[int(idx)] = fused.get(int(idx), 0.0) + 1.0 / (RRF_K + rank)

        top = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)[:k]
        dense = rankings.get("dense")
        return [
            Hit(
                chunk=self.corpus.chunks[i],
                score=round(score, 5),
                dense_rank=ranks.get("dense", {}).get(i),
                bm25_rank=ranks["bm25"].get(i),
                dense_score=_rounded(dense[i], 3) if dense is not None else None,
                bm25_score=_rounded(lexical[i], 2),
            )
            for i, score in top
        ]