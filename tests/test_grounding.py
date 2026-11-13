from __future__ import annotations

from app.agent.grounding import check_claim, locate_quote

PASSAGE = (
    "- Metformin hydrochloride tablets are contraindicated in patients with an estimated "
    "glomerular filtration rate (eGFR) below 30 mL/minute/1.73 m 2.\n"
    "- Initiation of metformin in patients with an eGFR between 30 to 45 mL/minute/1.73 m 2 "
    "is not recommended."
)


def test_exact_quote_is_located_with_span() -> None:
    quote = "contraindicated in patients with an estimated glomerular filtration rate"
    start, end, ratio = locate_quote(quote, PASSAGE) or (0, 0, 0)
    assert ratio == 1.0 and PASSAGE[start:end].lower().startswith("contraindicated in patients")


def test_quote_tolerates_whitespace_case_and_markdown() -> None:
    quote = "Initiation  of METFORMIN\nin patients with an **eGFR** between 30 to 45"
    assert locate_quote(quote, PASSAGE) is not None


def test_fabricated_quote_is_rejected() -> None:
    assert locate_quote("metformin is contraindicated below 45 mL/min in all adults", PASSAGE) is None


def test_supported_claim_passes() -> None:
    r = check_claim(
        "Metformin is contraindicated when eGFR is below 30.",
        "eGFR) below 30 mL/minute/1.73 m 2",
        PASSAGE,
        "Is metformin contraindicated at eGFR 25?",
    )
    assert r.ok and r.unsupported_numbers == []


def test_wrong_number_that_exists_elsewhere_passes_the_programmatic_check() -> None:
    """Known limit of the deterministic stage: 45 appears in the passage (initiation advice),
    so this swapped threshold is NOT caught here. The LLM critic compares the claim to its
    own quote ('below 30') and must reject it; see test_agent_flow for that path."""
    r = check_claim(
        "Metformin is contraindicated when eGFR is below 45.",
        "eGFR) below 30 mL/minute/1.73 m 2",
        PASSAGE,
        "Is metformin ok?",
    )
    assert r.quote_found and r.ok


def test_number_absent_from_source_and_question_is_caught() -> None:
    r = check_claim(
        "Metformin is contraindicated when eGFR is below 60.",
        "eGFR) below 30 mL/minute/1.73 m 2",
        PASSAGE,
        "Is metformin ok?",
    )
    assert not r.ok and r.unsupported_numbers == ["60"]


def test_number_from_the_question_is_allowed() -> None:
    r = check_claim(
        "An eGFR of 25 is below the threshold of 30.",
        "eGFR) below 30 mL/minute/1.73 m 2",
        PASSAGE,
        "A patient with an eGFR of 25 mL/min is considered for metformin.",
    )
    assert r.ok
