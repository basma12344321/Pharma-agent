from __future__ import annotations

from app.ingestion.chunker import CATEGORIES, categorize, split_text
from app.ingestion.corpus import Corpus


def test_corpus_loads_all_files(corpus: Corpus) -> None:
    assert len(corpus.files) == 21
    assert len(corpus.drugs) == 10
    assert {"warfarin", "apixaban", "sertraline", "metformin"} <= set(corpus.drugs)


def test_ids_are_unique_and_chunks_are_bounded(corpus: Corpus) -> None:
    assert len({c.id for c in corpus.chunks}) == len(corpus.chunks)
    assert max(len(c.text) for c in corpus.chunks) < 2300
    assert all(c.category in CATEGORIES for c in corpus.chunks)


def test_every_dailymed_label_has_a_contraindication_or_warning_section(corpus: Corpus) -> None:
    for drug in corpus.drugs:
        cats = {c.category for c in corpus.sections_of(drug, "dailymed")}
        assert cats & {"contraindications", "warnings"}, drug


def test_warfarin_contraindications_are_complete_and_reassemblable(corpus: Corpus) -> None:
    chunks = [c for c in corpus.sections_of("warfarin", "dailymed") if c.category == "contraindications"]
    assert len({c.section_id for c in chunks}) == 1  # one section, possibly several chunks
    text = " ".join(c.text for c in chunks)
    for item in ("Pregnancy", "Hemorrhagic tendencies", "Malignant hypertension", "Hypersensitivity"):
        assert item in text


def test_giant_sertraline_paragraph_is_split(corpus: Corpus) -> None:
    sertraline = corpus.sections_of("sertraline", "dailymed")
    assert len(sertraline) > 50
    assert max(len(c.text) for c in sertraline) < 2300


def test_metformin_threshold_lives_in_dosage_and_contraindications(corpus: Corpus) -> None:
    hits = [
        c
        for c in corpus.sections_of("metformin", "dailymed")
        if "below 30" in c.text and c.category in {"contraindications", "dosage"}
    ]
    assert {c.category for c in hits} == {"contraindications", "dosage"}


def test_glossary_entries_are_parsed(corpus: Corpus) -> None:
    terms = {g.term for g in corpus.glossary}
    assert any(t.startswith("INR") for t in terms)
    assert "Contraindication" in terms
    assert all(g.chunk_id in corpus.by_id for g in corpus.glossary)


def test_source_url_is_captured(corpus: Corpus) -> None:
    c = corpus.sections_of("warfarin", "dailymed")[0]
    assert c.source_url and c.source_url.startswith("https://dailymed")


def test_categorize_handles_both_label_styles() -> None:
    assert categorize("4 CONTRAINDICATIONS") == "contraindications"
    assert categorize("7 DRUG INTERACTIONS") == "drug_interactions"
    assert categorize("Why is this medication prescribed?") == "indications"
    assert categorize("What side effects can this medication cause?") == "adverse_reactions"
    assert categorize("WARNING: BLEEDING RISK") == "boxed_warning"
    assert categorize("Uses") == "indications"


def test_split_text_respects_limit_and_keeps_all_words() -> None:
    sentence = "Sertraline may increase the risk of bleeding events. "
    body = sentence * 200
    pieces = split_text(body, max_chars=500)
    assert len(pieces) > 5 and all(len(p) <= 520 for p in pieces)
    assert sum(p.count("bleeding events") for p in pieces) >= 200
