"""End-to-end tests of the agent and the HTTP API, driven by the scripted FakeLLM."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import DISCLAIMER, ROOT, Settings
from app.main import create_app
from tests.fakes import FakeLLM, Messages, evidence_in, quote_from


def settings(tmp_path) -> Settings:  # noqa: ANN001
    return Settings(
        api_key="test",
        base_url=None,
        chat_model="fake-model",
        embedding_model="fake-embedding",
        corpus_dir=ROOT / "corpus",
        frontend_dir=ROOT / "frontend",
        cache_dir=tmp_path,
        max_revisions=1,
        research_max_steps=4,
        request_timeout=5,
    )


def client_for(llm: FakeLLM, tmp_path) -> Iterator[TestClient]:  # noqa: ANN001
    with TestClient(create_app(settings(tmp_path), llm=llm)) as c:
        yield c


@pytest.fixture
def make_client(tmp_path):  # noqa: ANN001
    clients: list[TestClient] = []

    def _make(llm: FakeLLM) -> TestClient:
        cm = TestClient(create_app(settings(tmp_path), llm=llm))
        clients.append(cm)
        cm.__enter__()
        return cm

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def warfarin_writer(messages: Messages) -> dict[str, Any]:
    ev = dict(evidence_in(messages))
    cid, text = next((i, t) for i, t in ev.items() if "Pregnancy" in t and "contraindicated" in t)
    return {
        "bottom_line": "Warfarin is contraindicated in pregnancy (with one exception) and in bleeding states.",
        "sections": [
            {
                "heading": "Main contraindications",
                "claims": [
                    {
                        "text": "Warfarin is contraindicated in pregnancy, except in women with mechanical heart valves at high risk of thromboembolism.",
                        "evidence_id": cid,
                        "quote": quote_from(text, "contraindicated in women who are pregnant", 140),
                    }
                ],
            }
        ],
        "limitations": [],
    }


def test_health_is_200_and_reports_state(make_client) -> None:  # noqa: ANN001
    c = make_client(FakeLLM())
    body = c.get("/health").json()
    assert c.get("/health").status_code == 200
    assert body["status"] == "ok" and body["llm_configured"] is True
    assert "warfarin" in body["drugs"] and body["index"]["chunks"] > 400


def test_ask_full_pipeline_returns_cited_answer_with_trace(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(
        plan={
            "in_scope": True,
            "drugs": ["warfarin"],
            "sub_questions": [{"q": "main contraindications of warfarin", "drug": "warfarin"}],
        },
        tool_turns=[[("get_section", {"drug": "warfarin", "section": "contraindications"})]],
        writer=warfarin_writer,
    )
    r = make_client(llm).post("/ask", json={"question": "What are the main contraindications for warfarin?"})
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "answered"
    assert data["disclaimer"] == DISCLAIMER and DISCLAIMER in data["answer"]
    assert {c["file"] for c in data["citations"]} == {"dailymed-warfarin.md"}
    cite = data["citations"][0]
    assert cite["quote_span"] and cite["passage"][cite["quote_span"][0] : cite["quote_span"][1]]
    # the retrieval step runs first (similarity search); the tools are then the agent's choice
    assert data["tool_calls"][0]["origin"] == "retrieve" and data["tool_calls"][0]["hits"]
    assert [t["name"] for t in data["tool_calls"] if t["origin"] == "agent"] == ["get_section"]
    assert data["critic"]["verdict"] == "ok" and data["critic"]["claims_kept"] == 1
    assert [s["name"] for s in data["steps"]] == [
        "plan",
        "retrieve",
        "research",
        "write",
        "critic",
        "finalize",
    ]
    used = [x for x in data["retrieved"] if x["used"]]
    assert len(used) == 1 and used[0]["file"] == "dailymed-warfarin.md"


def test_fabricated_quote_is_dropped_then_writer_revises(make_client) -> None:  # noqa: ANN001
    calls = {"n": 0}

    def writer(messages: Messages) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            cid = evidence_in(messages)[0][0]
            return {
                "bottom_line": "Warfarin is contraindicated in everyone over 90.",
                "sections": [
                    {
                        "claims": [
                            {
                                "text": "Warfarin is contraindicated in patients over 90.",
                                "evidence_id": cid,
                                "quote": "warfarin must never be given to anyone older than ninety years",
                            }
                        ]
                    }
                ],
            }
        feedback = " ".join(str(m["content"]) for m in messages)
        assert "rejected" in feedback  # feedback reached the writer
        # ...with the exact passage, so the rewrite can copy a verbatim quote
        assert "must be copied exactly from" in feedback and "<<<" in feedback
        return warfarin_writer(messages)

    llm = FakeLLM(
        plan={"in_scope": True, "drugs": ["warfarin"]},
        tool_turns=[[("get_section", {"drug": "warfarin", "section": "contraindications"})]],
        writer=writer,
    )
    data = make_client(llm).post("/ask", json={"question": "warfarin contraindications?"}).json()
    assert calls["n"] == 2
    assert data["critic"]["revisions"] == 1 and data["critic"]["verdict"] == "revised"
    assert [d["reason"] for d in data["critic"]["dropped"]] == ["quote not found in the cited passage"]
    assert "over 90" not in data["answer"]


def test_llm_critic_rejects_a_swapped_threshold(make_client) -> None:  # noqa: ANN001
    """The passage contains both 30 and 45, so only the LLM stage can see that the claim and
    its own quote disagree. The claim must not reach the user."""

    def writer(messages: Messages) -> dict[str, Any]:
        cid, text = next((i, t) for i, t in evidence_in(messages) if "below 30" in t and "45" in t)
        return {
            "bottom_line": "Metformin is contraindicated below 45.",
            "sections": [
                {
                    "claims": [
                        {
                            "text": "Metformin is contraindicated when eGFR is below 45.",
                            "evidence_id": cid,
                            "quote": quote_from(text, "contraindicated in patients with an estimated", 120),
                        }
                    ]
                }
            ],
        }

    llm = FakeLLM(
        plan={"in_scope": True, "drugs": ["metformin"]},
        tool_turns=[[("get_section", {"drug": "metformin", "section": "2.3"})]],
        writer=writer,
        critic=lambda m: {
            "verdict": "abstain",
            "claims": [{"id": 1, "supported": "no", "issue": "quote says below 30, not 45"}],
            "bottom_line_ok": False,
        },
    )
    data = make_client(llm).post("/ask", json={"question": "eGFR 25 and metformin: contraindicated?"}).json()
    assert data["status"] == "abstained" and data["citations"] == []
    assert "45" not in data["answer"] and data["critic"]["verdict"] == "abstain"
    assert any("below 30" in d["reason"] for d in data["critic"]["dropped"])


def test_out_of_scope_question_abstains_without_searching(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(plan={"in_scope": False, "out_of_scope_reason": "not about medications"})
    data = make_client(llm).post("/ask", json={"question": "What is the capital of France?"}).json()
    assert data["status"] == "abstained" and data["tool_calls"] == []
    assert DISCLAIMER in data["answer"] and "warfarin" in data["answer"]
    assert llm.roles == ["planner"]


def test_drug_outside_the_corpus_abstains(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(plan={"in_scope": True, "drugs": ["Lisinopril"]})
    data = make_client(llm).post("/ask", json={"question": "Max dose of lisinopril?"}).json()
    assert data["status"] == "abstained"
    assert data["plan"]["unsupported_drugs"] == ["lisinopril"] and data["tool_calls"] == []


def test_agent_that_forgets_a_drug_gets_an_auto_search(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(
        plan={
            "in_scope": True,
            "drugs": ["warfarin", "sertraline"],
            "sub_questions": [{"q": "warfarin bleeding", "drug": "warfarin"}],
        },
        tool_turns=[[("search_corpus", {"query": "warfarin bleeding", "drug": "warfarin"})]],
        writer=lambda m: {"bottom_line": "", "sections": []},
    )
    data = make_client(llm).post("/ask", json={"question": "Warfarin plus sertraline: bleeding risk?"}).json()
    origins = [(t["origin"], t["args"].get("drug")) for t in data["tool_calls"]]
    assert ("agent", "warfarin") in origins and ("auto", "sertraline") in origins
    assert data["status"] == "abstained"  # empty draft => nothing verified => no invented answer


def test_ask_validates_input_and_missing_llm(make_client, tmp_path) -> None:  # noqa: ANN001
    c = make_client(FakeLLM())
    assert c.post("/ask", json={"question": ""}).status_code == 422
    assert c.post("/ask", json={"question": "   "}).status_code == 422
    assert c.post("/ask", json={}).status_code == 422
    from dataclasses import replace

    with TestClient(create_app(replace(settings(tmp_path), api_key=None))) as bare:
        assert bare.get("/health").status_code == 200
        assert bare.get("/health").json()["llm_configured"] is False
        assert bare.post("/ask", json={"question": "warfarin?"}).status_code == 503


def test_identical_tool_call_is_served_from_cache_and_not_traced_twice(corpus, bm25_index) -> None:  # noqa: ANN001
    from app.tools.registry import ToolBox, ToolContext

    tb, ctx = ToolBox(corpus, bm25_index), ToolContext()
    args = {"drug": "warfarin", "section": "contraindications"}
    first = tb.run("get_section", args, ctx)
    again = tb.run("get_section", dict(reversed(list(args.items()))), ctx)  # same args, other order
    assert again == first and len(ctx.calls) == 1
    tb.run("get_section", {"drug": "apixaban", "section": "contraindications"}, ctx)
    assert len(ctx.calls) == 2


def test_bare_revise_verdict_with_supported_claims_does_not_trigger_a_second_pass(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(
        plan={"in_scope": True, "drugs": ["warfarin"]},
        tool_turns=[[("get_section", {"drug": "warfarin", "section": "contraindications"})]],
        writer=warfarin_writer,
        critic=lambda m: {
            "verdict": "revise",
            "clinical_flags": [{"type": "scope", "note": "Check the label for the current version."}],
        },
    )
    data = make_client(llm).post("/ask", json={"question": "warfarin contraindications?"}).json()
    assert data["critic"]["revisions"] == 0 and llm.roles.count("writer") == 1
    assert data["status"] == "answered_with_caveats" and data["critic"]["verdict"] == "caveats"
    assert any("current version" in c for c in data["blocks"]["caveats"])


def test_critic_sees_the_source_section_of_each_claim(make_client) -> None:  # noqa: ANN001
    seen: list[str] = []

    def critic(messages: Messages) -> dict[str, Any]:
        seen.append(str(messages[-1]["content"]))
        return {"verdict": "ok"}

    llm = FakeLLM(
        plan={"in_scope": True, "drugs": ["warfarin"]},
        tool_turns=[[("get_section", {"drug": "warfarin", "section": "contraindications"})]],
        writer=warfarin_writer,
        critic=critic,
    )
    make_client(llm).post("/ask", json={"question": "warfarin contraindications?"})
    assert seen and "dailymed-warfarin.md" in seen[0] and "CONTRAINDICATIONS" in seen[0]


def test_near_duplicate_caveats_are_merged_and_capped() -> None:
    from app.agent.graph import dedupe_notes

    notes = [
        "The bleeding contraindications are not worded equivalently: warfarin lists bleeding tendencies, apixaban lists active pathological bleeding.",
        "Bleeding contraindications are not worded equivalently between warfarin (bleeding tendencies) and apixaban (active pathological bleeding).",
        "The pregnancy exception applies to mechanical heart valves.",
        "A",
        "Units differ: mL/min versus mL/min/1.73 m2.",
        "Another distinct caveat about thresholds.",
        "Yet another unrelated remark regarding populations.",
    ]
    out = dedupe_notes(notes)
    assert len(out) == 4 and out[0] == notes[0] and notes[1] not in out and "A" not in out


def test_partially_supported_claim_gets_a_short_plain_caveat(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(
        plan={"in_scope": True, "drugs": ["warfarin"]},
        tool_turns=[[("get_section", {"drug": "warfarin", "section": "contraindications"})]],
        writer=warfarin_writer,
        critic=lambda m: {
            "claims": [{"id": 1, "supported": "partial", "issue": "overreach in the plural"}],
            "verdict": "ok",
        },
    )
    data = make_client(llm).post("/ask", json={"question": "warfarin contraindications?"}).json()
    notes = [c for c in data["blocks"]["caveats"] if "slightly beyond" in c]
    assert len(notes) == 1 and "overreach" not in notes[0]  # critic jargon stays out of the answer
    assert not any("Partially supported" in c for c in data["blocks"]["caveats"])


def test_research_prompt_points_patient_questions_to_medlineplus() -> None:
    from app.agent import prompts

    assert "patient's side" in prompts.RESEARCH_SYSTEM and "source 'medlineplus'" in prompts.RESEARCH_SYSTEM
    assert "get_section directly" in prompts.RESEARCH_SYSTEM  # clinical-list rule kept


def test_out_of_scope_question_skips_the_retrieve_step(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(plan={"in_scope": False, "out_of_scope_reason": "Not about drugs."})
    data = make_client(llm).post("/ask", json={"question": "What is the capital of France?"}).json()
    assert data["status"] == "abstained" and data["tool_calls"] == []
    assert [s["name"] for s in data["steps"]] == ["plan", "finalize"]


def test_retrieve_skips_sub_questions_about_drugs_outside_the_corpus(make_client) -> None:  # noqa: ANN001
    llm = FakeLLM(
        plan={
            "in_scope": True,
            "drugs": ["warfarin", "lisinopril"],
            "sub_questions": [
                {"q": "contraindications of warfarin", "drug": "warfarin"},
                {"q": "contraindications of lisinopril", "drug": "lisinopril"},
            ],
        },
        tool_turns=[[("get_section", {"drug": "warfarin", "section": "contraindications"})]],
        writer=warfarin_writer,
    )
    data = make_client(llm).post("/ask", json={"question": "Compare warfarin and lisinopril."}).json()
    queries = [t["args"]["query"] for t in data["tool_calls"] if t["origin"] == "retrieve"]
    assert queries == ["contraindications of warfarin"]


def test_writer_prompt_asks_for_self_contained_claims_and_a_bottom_line():
    from app.agent import prompts

    assert "Self-contained claims" in prompts.WRITER_SYSTEM
    assert '"the listed conditions"' in prompts.WRITER_SYSTEM
    assert "never empty when you write claims" in prompts.WRITER_SYSTEM
    # the deliberate comparison rule (same category = shared, disclosed once) is untouched
    assert 'belong in "Shared by both"' in prompts.WRITER_SYSTEM
