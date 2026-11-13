from __future__ import annotations

from app.ingestion.corpus import Corpus
from app.retrieval.index import SearchIndex
from app.tools.registry import ToolBox, ToolContext


def test_bm25_finds_the_metformin_renal_threshold(bm25_index: SearchIndex) -> None:
    hits = bm25_index.search("metformin contraindicated eGFR below 30", k=5, source="dailymed")
    assert hits and hits[0].chunk.drug == "metformin"
    assert any("below 30" in h.chunk.text for h in hits)


def test_filters_are_applied(bm25_index: SearchIndex) -> None:
    hits = bm25_index.search("bleeding", k=10, drug="warfarin", category="drug_interactions")
    assert hits and all(h.chunk.drug == "warfarin" for h in hits)
    assert all(h.chunk.category == "drug_interactions" for h in hits)


def test_glossary_is_excluded_from_default_search(bm25_index: SearchIndex) -> None:
    hits = bm25_index.search("INR International Normalized Ratio", k=10)
    assert all(h.chunk.source_type != "glossary" for h in hits)


def test_hybrid_mode_fuses_dense_and_bm25(hybrid_index: SearchIndex) -> None:
    assert hybrid_index.mode == "hybrid"
    hits = hybrid_index.search("apixaban active pathological bleeding contraindicated", k=5)
    assert hits and hits[0].chunk.drug == "apixaban"
    assert any(h.dense_rank for h in hits) and any(h.bm25_rank for h in hits)
    assert any(h.dense_score is not None for h in hits) and any(h.bm25_score for h in hits)


def test_index_degrades_to_bm25_when_embeddings_fail(corpus: Corpus) -> None:
    class Broken:
        model = "x"

        def embed(self, texts):  # noqa: ANN001
            raise RuntimeError("endpoint down")

    index = SearchIndex(corpus, Broken())  # type: ignore[arg-type]
    index.build()
    assert index.status == "ready" and index.mode == "bm25" and "BM25" in (index.error or "")
    assert index.search("warfarin contraindications", k=3)


def _toolbox(corpus: Corpus, index: SearchIndex) -> tuple[ToolBox, ToolContext]:
    return ToolBox(corpus, index), ToolContext()


def test_get_section_returns_the_complete_contraindication_list(
    corpus: Corpus, bm25_index: SearchIndex
) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    out = tb.run("get_section", {"drug": "Coumadin", "section": "contraindications"}, ctx)
    assert "Malignant hypertension" in out and "Pregnancy" in out
    assert ctx.calls[0].results >= 1 and ctx.calls[0].error is None
    assert set(ctx.evidence.chunks) == set(ctx.calls[0].chunk_ids)
    assert ctx.evidence.whole_section == set(ctx.evidence.chunks)


def test_get_section_by_number_and_by_title(corpus: Corpus, bm25_index: SearchIndex) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    by_number = tb.run("get_section", {"drug": "warfarin", "section": "7.3"}, ctx)
    assert "7.3" in by_number
    by_title = tb.run("get_section", {"drug": "metformin", "section": "renal impairment"}, ctx)
    assert "eGFR" in by_title


def test_tools_reject_unknown_drugs_and_unknown_tools(corpus: Corpus, bm25_index: SearchIndex) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    out = tb.run("search_corpus", {"query": "dose", "drug": "lisinopril"}, ctx)
    assert out.startswith("ERROR") and "not in the corpus" in out
    assert tb.run("rm_rf", {}, ctx).startswith("ERROR")
    assert tb.run("search_corpus", "not json", ctx).startswith("ERROR")
    assert all(c.error for c in ctx.calls)


def test_glossary_lookup_registers_citable_evidence(corpus: Corpus, bm25_index: SearchIndex) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    out = tb.run("lookup_glossary", {"term": "INR"}, ctx)
    assert "International Normalized Ratio" in out
    assert any(c.source_type == "glossary" for c in ctx.evidence.chunks.values())


def test_list_drugs(corpus: Corpus, bm25_index: SearchIndex) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    out = tb.run("list_drugs", {}, ctx)
    assert "warfarin" in out and "contraindications" in out


def test_evidence_selection_prefers_whole_sections(corpus: Corpus, bm25_index: SearchIndex) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    for _ in range(3):
        tb.run("search_corpus", {"query": "bleeding risk anticoagulant", "top_k": 10}, ctx)
    tb.run("get_section", {"drug": "warfarin", "section": "contraindications"}, ctx)
    chosen = ctx.evidence.select(budget_chars=2000)
    assert chosen and any(c.id in ctx.evidence.whole_section for c in chosen)


def test_search_corpus_trace_carries_the_hybrid_scores(corpus: Corpus, hybrid_index: SearchIndex) -> None:
    tb, ctx = _toolbox(corpus, hybrid_index)
    tb.run("search_corpus", {"query": "apixaban active pathological bleeding", "drug": "apixaban"}, ctx)
    hits = ctx.calls[0].hits
    assert hits and [h.rank for h in hits] == list(range(1, len(hits) + 1))
    assert all(h.rrf_score > 0 for h in hits)
    assert any(h.dense_score is not None and h.dense_rank for h in hits)
    assert any(h.bm25_score and h.bm25_rank for h in hits)
    tb.run("get_section", {"drug": "apixaban", "section": "contraindications"}, ctx)
    assert ctx.calls[1].hits == []  # only the search tool has scores


def test_get_section_with_number_and_title_returns_only_that_subsection(
    corpus: Corpus, bm25_index: SearchIndex
) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    tb.run("get_section", {"drug": "warfarin", "section": "5.1 Hemorrhage"}, ctx)
    paths = {ctx.evidence.chunks[i].section_path for i in ctx.calls[0].chunk_ids}
    assert paths == {"5 WARNINGS AND PRECAUTIONS › 5.1 Hemorrhage"}


def test_get_section_by_title_words_stays_within_the_matching_subsection(
    corpus: Corpus, bm25_index: SearchIndex
) -> None:
    tb, ctx = _toolbox(corpus, bm25_index)
    tb.run("get_section", {"drug": "metformin", "section": "renal impairment"}, ctx)
    paths = {ctx.evidence.chunks[i].section_path for i in ctx.calls[0].chunk_ids}
    assert paths and all("Renal Impairment" in p for p in paths)
