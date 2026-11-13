"""A search query must not wait on a stalled embedding endpoint."""

from __future__ import annotations

from types import SimpleNamespace

from app.config import ROOT, Settings
from app.llm import QUERY_EMBED_TIMEOUT, OpenAILLM


def make_llm(tmp_path) -> OpenAILLM:  # noqa: ANN001
    settings = Settings(
        api_key="test",
        base_url=None,
        chat_model="m",
        embedding_model="e",
        corpus_dir=ROOT / "corpus",
        frontend_dir=ROOT / "frontend",
        cache_dir=tmp_path,
        max_revisions=1,
        research_max_steps=4,
        request_timeout=90,
    )
    return OpenAILLM(settings)


def test_single_query_uses_a_short_timeout_and_batches_do_not(tmp_path) -> None:  # noqa: ANN001
    llm = make_llm(tmp_path)
    options: list[dict] = []

    def fake_embed(**kw):  # noqa: ANN003
        n = len(kw["input"])
        return SimpleNamespace(data=[SimpleNamespace(index=i, embedding=[1.0, 0.0]) for i in range(n)])

    fast = SimpleNamespace(embeddings=SimpleNamespace(create=fake_embed))
    slow = SimpleNamespace(
        embeddings=SimpleNamespace(create=fake_embed),
        with_options=lambda **kw: (options.append(kw), fast)[1],
    )
    llm._client = slow  # noqa: SLF001

    llm.embed(["warfarin"])
    assert options == [{"timeout": QUERY_EMBED_TIMEOUT, "max_retries": 1}]
    llm.embed([f"chunk {i}" for i in range(50)])  # index build: default client, no override
    assert len(options) == 1


def test_search_falls_back_to_bm25_when_the_query_embedding_stalls(hybrid_index, monkeypatch) -> None:  # noqa: ANN001
    import time

    from app.retrieval import index as index_module

    def stalled(texts):  # noqa: ANN001
        time.sleep(2)
        raise AssertionError("the search should not wait for this")

    monkeypatch.setattr(index_module, "QUERY_EMBED_DEADLINE", 0.1)
    monkeypatch.setattr(hybrid_index.llm, "embed", stalled)
    started = time.perf_counter()
    hits = hybrid_index.search("warfarin contraindications", k=3)
    assert time.perf_counter() - started < 1.5
    assert hits and all(h.dense_score is None for h in hits)  # lexical results only