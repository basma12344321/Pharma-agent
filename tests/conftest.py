from __future__ import annotations

from pathlib import Path

import pytest

from app.config import ROOT
from app.ingestion.corpus import Corpus, load_corpus
from app.retrieval.index import SearchIndex
from tests.fakes import FakeLLM

CORPUS_DIR = ROOT / "corpus"


@pytest.fixture(scope="session")
def corpus() -> Corpus:
    return load_corpus(CORPUS_DIR)


@pytest.fixture(scope="session")
def bm25_index(corpus: Corpus) -> SearchIndex:
    index = SearchIndex(corpus, None)
    index.build()
    return index


@pytest.fixture(scope="session")
def hybrid_index(corpus: Corpus, tmp_path_factory: pytest.TempPathFactory) -> SearchIndex:
    index = SearchIndex(corpus, FakeLLM(), Path(tmp_path_factory.mktemp("cache")))
    index.build()
    return index
