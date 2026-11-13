"""The agent: a LangGraph state machine.

    plan -> research (LLM-driven tool loop) -> write -> critic -+-> finalize
              ^                                  ^             |
              +------ revise (missing evidence) -+-------------+  (at most MAX_REVISIONS times)

Every stage appends to a trace that ends up in the API response (the "Research trace"
panel of the UI): plan, tool calls, retrieved passages, critic report, timings.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from app.agent import prompts
from app.agent.grounding import GroundingResult, check_claim
from app.config import DISCLAIMER, Settings
from app.ingestion.aliases import canonical_drug, find_drugs_in_text
from app.ingestion.chunker import Chunk
from app.ingestion.corpus import Corpus
from app.llm import LLM, LLMError
from app.retrieval.bm25 import tokenize
from app.schemas import (
    AnswerBlocks,
    AskResponse,
    CitationOut,
    ClaimOut,
    ClinicalFlag,
    CriticOut,
    CriticReview,
    Draft,
    DroppedClaim,
    Plan,
    RetrievedOut,
    SectionOut,
    StepTiming,
    SubQuestion,
)
from app.tools.registry import TOOL_SCHEMAS, ToolBox, ToolContext

log = logging.getLogger("pharma.agent")
MAX_TOOL_CALLS = 12
MAX_CAVEATS = 4
MAX_RETRIEVE_QUERIES = 3
RETRIEVE_TOP_K = 4


def dedupe_notes(notes: list[str], cap: int = MAX_CAVEATS) -> list[str]:
    """Drop near-duplicate caveats (the writer and the critic often say the same thing in other
    words) and keep the first `cap`. Similarity = word overlap relative to the shorter note."""
    kept: list[str] = []
    kept_words: list[set[str]] = []
    for note in notes:
        words = set(tokenize(note))
        if not words:
            continue
        if any(len(words & other) / min(len(words), len(other)) >= 0.7 for other in kept_words):
            continue
        kept.append(note)
        kept_words.append(words)
    return kept[:cap]


@dataclass
class Checked:
    """A claim that passed the deterministic grounding checks."""

    id: int
    section: int
    text: str
    quote: str
    chunk: Chunk
    grounding: GroundingResult


class AgentState(TypedDict, total=False):
    question: str
    plan: Plan
    ctx: ToolContext
    draft: Draft
    kept: list[Checked]
    bottom_line_ok: bool
    flags: list[ClinicalFlag]
    partial_notes: list[str]
    dropped: list[DroppedClaim]
    missing_aspects: list[str]
    pass_issues: bool
    llm_review: bool
    feedback: str
    revisions: int
    next: Literal["research", "write", "finalize"]
    abstain_reason: str
    steps: list[StepTiming]
    started: float
    result: AskResponse


class PharmaAgent:
    def __init__(self, settings: Settings, llm: LLM, corpus: Corpus, toolbox: ToolBox) -> None:
        self.settings, self.llm, self.corpus, self.tools = settings, llm, corpus, toolbox
        self.graph = self._build()

    # ------------------------------------------------------------------ public
    def run(self, question: str) -> AskResponse:
        state = self.graph.invoke(
            {
                "question": question.strip(),
                "ctx": ToolContext(),
                "revisions": 0,
                "dropped": [],
                "steps": [],
                "feedback": "",
                "started": time.perf_counter(),
            }
        )
        return state["result"]

    # ------------------------------------------------------------------ graph wiring
    def _build(self):
        g = StateGraph(AgentState)
        g.add_node("plan", self.plan_node)
        g.add_node("retrieve", self.retrieve_node)
        g.add_node("research", self.research_node)
        g.add_node("write", self.write_node)
        g.add_node("critic", self.critic_node)
        g.add_node("finalize", self.finalize_node)
        g.add_edge(START, "plan")
        g.add_conditional_edges(
            "plan",
            lambda s: "retrieve" if s["plan"].in_scope else "finalize",
            {"retrieve": "retrieve", "finalize": "finalize"},
        )
        g.add_edge("retrieve", "research")
        g.add_edge("research", "write")
        g.add_edge("write", "critic")
        g.add_conditional_edges(
            "critic",
            lambda s: s["next"],
            {"research": "research", "write": "write", "finalize": "finalize"},
        )
        g.add_edge("finalize", END)
        return g.compile()

    @staticmethod
    def _step(state: AgentState, name: str, started: float, detail: str | None = None):
        ms = int((time.perf_counter() - started) * 1000)
        return [*state.get("steps", []), StepTiming(name=name, ms=ms, detail=detail)]

    # ------------------------------------------------------------------ 1. plan
    def plan_node(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        question = state["question"]
        known = self.corpus.drug_set
        detail = None
        try:
            plan = self.llm.json(
                [
                    {
                        "role": "system",
                        "content": prompts.PLANNER_SYSTEM.format(drugs=", ".join(self.corpus.drugs)),
                    },
                    {"role": "user", "content": question},
                ],
                Plan,
                role="planner",
            )
        except LLMError as exc:  # a broken plan must not block the answer: fall back to 1 step
            log.warning("planner failed, using fallback plan: %s", exc)
            plan, detail = Plan(), "planner output invalid, fallback plan used"

        drugs: list[str] = []
        unsupported: list[str] = []
        for name in plan.drugs:
            canon = canonical_drug(name, known)
            if canon and canon not in drugs:
                drugs.append(canon)
            elif not canon and name.strip().lower() not in unsupported:
                unsupported.append(name.strip().lower())
        for canon in find_drugs_in_text(question, known):  # deterministic safety net
            if canon not in drugs:
                drugs.append(canon)
        plan.drugs, plan.unsupported_drugs = drugs, unsupported
        if not plan.sub_questions:
            plan.sub_questions = [SubQuestion(q=question)]
        if unsupported and not drugs:
            plan.in_scope = False
            plan.out_of_scope_reason = (
                plan.out_of_scope_reason or f"{', '.join(unsupported)} is not covered by the provided corpus."
            )
        if not plan.in_scope and not plan.out_of_scope_reason:
            plan.out_of_scope_reason = "The question is outside the scope of the provided corpus."
        return {
            "plan": plan,
            "steps": self._step(state, "plan", started, detail or f"{len(plan.sub_questions)} sub-questions"),
        }

    # ------------------------------------------------------------------ 2. retrieve
    def retrieve_node(self, state: AgentState) -> dict[str, Any]:
        """Hybrid similarity search (embeddings + BM25 + RRF) for each sub-question.

        This is the retrieval step of the pipeline. It only gathers candidates: which tools
        to call next, and what to read in full, is still decided by the research agent.
        """
        started = time.perf_counter()
        ctx, plan = state["ctx"], state["plan"]
        for sub in plan.sub_questions[:MAX_RETRIEVE_QUERIES]:
            # A drug that is not in the corpus has nothing to retrieve: an unfiltered search
            # would only return passages about other drugs.
            if any(u in sub.q.lower() or u == (sub.drug or "").lower() for u in plan.unsupported_drugs):
                continue
            args: dict[str, Any] = {"query": sub.q, "top_k": RETRIEVE_TOP_K}
            if sub.drug in plan.drugs:
                args["drug"] = sub.drug
            self.tools.run("search_corpus", args, ctx, origin="retrieve")
        n = sum(1 for c in ctx.calls if c.origin == "retrieve")
        return {
            "steps": self._step(
                state, "retrieve", started, f"{n} searches, {len(ctx.evidence.chunks)} candidate passages"
            )
        }

    # ------------------------------------------------------------------ 3. research
    def research_node(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        ctx, plan = state["ctx"], state["plan"]
        calls_before = len(ctx.calls)
        brief = {
            "question": state["question"],
            "plan": plan.model_dump(exclude={"unsupported_drugs", "out_of_scope_reason"}),
        }
        content = json.dumps(brief, ensure_ascii=False)
        found = [c for c in ctx.calls if c.origin == "retrieve" and c.chunk_ids]
        if found:
            lines = []
            for cid in dict.fromkeys(i for c in found for i in c.chunk_ids):
                chunk = ctx.evidence.chunks.get(cid)
                if chunk:
                    lines.append(f"- {chunk.drug} | {chunk.source_file} › {chunk.section_path}")
            content += (
                "\n\nA similarity search already ran for each sub-question; these passages are "
                "candidates only (previews, not yet read in full):\n"
                + "\n".join(lines)
                + "\nUse your tools to read in full whatever the answer needs, or to look elsewhere."
            )
        if state.get("feedback"):
            done = "\n".join(f"- {c.name} {json.dumps(c.args, ensure_ascii=False)}" for c in ctx.calls)
            content += (
                "\n\nThe critic reviewed a first draft and asked for more evidence. Address "
                f"this:\n{state['feedback']}\n\nAlready retrieved in this request (their passages "
                f"are kept; do not repeat these calls):\n{done}\n"
                "Only call a tool if the point above needs a passage that is NOT covered yet; "
                "otherwise reply DONE immediately."
            )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompts.RESEARCH_SYSTEM},
            {"role": "user", "content": content},
        ]
        for _ in range(self.settings.research_max_steps):
            reply = self.llm.chat(messages, role="research", tools=TOOL_SCHEMAS)
            if not reply.tool_calls:
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": reply.content or None,
                    "tool_calls": [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.name, "arguments": c.arguments},
                        }
                        for c in reply.tool_calls
                    ],
                }
            )
            for call in reply.tool_calls:
                if len(ctx.calls) >= MAX_TOOL_CALLS:
                    output = "ERROR: tool call budget exhausted, stop and reply DONE."
                else:
                    output = self.tools.run(call.name, call.arguments, ctx)
                messages.append({"role": "tool", "tool_call_id": call.id, "content": output[:9000]})

        # Safety nets (recorded as origin="auto" in the trace): never write from an empty or
        # one-sided evidence set just because the model stopped early.
        if not ctx.evidence.chunks:
            for sub in plan.sub_questions:
                args = {"query": sub.q, **({"drug": sub.drug} if sub.drug in plan.drugs else {})}
                self.tools.run("search_corpus", args, ctx, origin="auto")
        for drug in plan.drugs:
            if drug not in ctx.evidence.drugs():
                self.tools.run(
                    "search_corpus", {"query": state["question"], "drug": drug}, ctx, origin="auto"
                )
        n_calls = len(ctx.calls) - calls_before
        return {
            "steps": self._step(
                state,
                "research",
                started,
                f"{n_calls} tool calls, {len(ctx.evidence.chunks)} passages",
            )
        }

    # ------------------------------------------------------------------ 3. write
    def write_node(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        ctx, plan = state["ctx"], state["plan"]
        passages = ctx.evidence.select()
        blocks = "\n\n".join(
            f'<evidence id="{c.id}" file="{c.source_file}" section="{c.section_path}" '
            f'drug="{c.drug}" source="{c.source_type}">\n{c.text[:2500]}\n</evidence>'
            for c in passages
        )
        user = f"Question: {state['question']}\n\nPlan: {plan.model_dump_json(exclude={'unsupported_drugs'})}"
        if plan.unsupported_drugs:
            user += (
                f"\n\nNot in the corpus (say so in limitations, never answer about them): "
                f"{', '.join(plan.unsupported_drugs)}"
            )
        user += f"\n\nEvidence:\n{blocks}"
        if state.get("feedback"):
            user += f"\n\nA critic rejected parts of your previous draft. Fix this:\n{state['feedback']}"
        draft = self.llm.json(
            [{"role": "system", "content": prompts.WRITER_SYSTEM}, {"role": "user", "content": user}],
            Draft,
            role="writer",
        )
        n = sum(len(s.claims) for s in draft.sections)
        return {"draft": draft, "steps": self._step(state, "write", started, f"{n} claims drafted")}

    # ------------------------------------------------------------------ 4. critic
    def critic_node(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        ctx, draft, question = state["ctx"], state["draft"], state["question"]

        # Stage A: deterministic grounding (quotes exist, numbers exist). No LLM.
        checked: list[Checked] = []
        dropped: list[DroppedClaim] = []
        for si, section in enumerate(draft.sections):
            for claim in section.claims:
                chunk = ctx.evidence.chunks.get(claim.evidence_id)
                if chunk is None:
                    dropped.append(
                        DroppedClaim(
                            text=claim.text,
                            reason="cites a passage that was never retrieved",
                            evidence_id=claim.evidence_id,
                        )
                    )
                    continue
                result = check_claim(claim.text, claim.quote, chunk.text, question)
                if not result.ok:
                    dropped.append(DroppedClaim(text=claim.text, reason=result.reason, evidence_id=chunk.id))
                    continue
                checked.append(Checked(len(checked) + 1, si, claim.text, claim.quote, chunk, result))

        # Stage B: LLM review of each claim against its own quote + clinical ambiguity flags.
        review: CriticReview | None = None
        llm_review = True
        if checked:
            payload = {
                "question": question,
                "bottom_line": draft.bottom_line,
                "claims": [
                    {
                        "id": c.id,
                        "text": c.text,
                        "quote": c.quote,
                        "source": f"{c.chunk.source_file} › {c.chunk.section_path}",
                    }
                    for c in checked
                ],
            }
            try:
                review = self.llm.json(
                    [
                        {"role": "system", "content": prompts.CRITIC_SYSTEM},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                    ],
                    CriticReview,
                    role="critic",
                )
            except LLMError as exc:
                log.warning("LLM critic unavailable: %s", exc)
                llm_review = False

        flags: list[ClinicalFlag] = list(review.clinical_flags) if review else []
        partial_notes: list[str] = []
        kept = list(checked)
        bottom_line_ok = True
        missing: list[str] = []
        if review:
            verdicts = {v.id: v for v in review.claims}
            kept = []
            for c in checked:
                v = verdicts.get(c.id)
                if v and v.supported == "no":
                    dropped.append(
                        DroppedClaim(
                            text=c.text,
                            reason=v.issue or "the quote does not support the claim",
                            evidence_id=c.chunk.id,
                        )
                    )
                    continue
                if v and v.supported == "partial":
                    partial_notes.append(f"Wording may go slightly beyond its source: “{c.text}”")
                kept.append(c)
            bottom_line_ok = review.bottom_line_ok
            missing = review.missing_aspects
        elif not llm_review:
            flags.append(
                ClinicalFlag(
                    type="other",
                    note="The LLM review step was unavailable; only automatic quote and number "
                    "checks were applied.",
                )
            )

        # Decide: another pass, or finish with what is verified.
        all_dropped = [*state.get("dropped", []), *dropped]
        # A pass needs a revision only for something concrete: a removed claim, a question
        # aspect nobody addressed, or nothing verified. A bare "revise" verdict from the LLM
        # with every claim supported is just caution: its notes become caveats instead.
        issues = bool(dropped or missing or not kept)
        revisions = state.get("revisions", 0)
        can_revise = revisions < self.settings.max_revisions
        update: dict[str, Any] = {
            "kept": kept,
            "flags": flags,
            "partial_notes": partial_notes,
            "dropped": all_dropped,
            "missing_aspects": missing,
            "bottom_line_ok": bottom_line_ok,
            "pass_issues": issues,
            "llm_review": llm_review,
        }
        nxt: Literal["research", "write", "finalize"] = "finalize"
        if issues and can_revise:
            lines = []
            for d in dropped:
                lines.append(f"- Claim rejected ({d.reason}): {d.text}")
                chunk = ctx.evidence.chunks.get(d.evidence_id or "")
                if chunk is not None and "quote not found" in d.reason:
                    # Show the exact passage so the rewrite can copy a quote character for character.
                    lines.append(
                        f"  The quote must be copied exactly from {chunk.id} ({chunk.section_path}):\n"
                        f"  <<<{chunk.text[:1500]}>>>"
                    )
            lines += [f"- Not addressed: {m}" for m in missing]
            if not lines:
                lines.append("- The critic judged the draft unsound; re-check every claim.")
            update["feedback"] = "\n".join(lines)
            update["revisions"] = revisions + 1
            # missing evidence -> search again; unsupported wording -> just rewrite
            nxt = "research" if missing or not checked else "write"
        elif review is not None and review.verdict == "abstain":
            update["kept"] = []  # out of revisions and the critic says the answer is unsupported
        update["next"] = nxt
        update["steps"] = self._step(
            state,
            "critic" if revisions == 0 else "critic (2nd pass)",
            started,
            f"{len(kept)} claims kept, {len(dropped)} dropped",
        )
        return update

    # ------------------------------------------------------------------ 5. finalize
    def finalize_node(self, state: AgentState) -> dict[str, Any]:
        started = time.perf_counter()
        plan = state["plan"]
        kept: list[Checked] = state.get("kept", [])
        draft = state.get("draft")
        revisions = state.get("revisions", 0)

        if not plan.in_scope:
            reason = plan.out_of_scope_reason
            return self._abstain(state, started, reason, scope=True)
        if not kept:
            return self._abstain(
                state,
                started,
                "The retrieved passages did not support a reliable answer to this question.",
                scope=False,
            )

        # Citations: one per distinct (passage, quote), numbered by first appearance.
        citations: list[CitationOut] = []
        index: dict[tuple[str, str], int] = {}
        sections: dict[int, SectionOut] = {}
        assert draft is not None
        for c in kept:
            key = (c.chunk.id, " ".join(c.quote.split()).lower())
            if key not in index:
                span = c.grounding.span
                citations.append(
                    CitationOut(
                        n=len(citations) + 1,
                        evidence_id=c.chunk.id,
                        file=c.chunk.source_file,
                        section=c.chunk.section_path,
                        drug=c.chunk.drug,
                        source_type=c.chunk.source_type,
                        source_url=c.chunk.source_url,
                        quote=c.quote,
                        passage=c.chunk.text,
                        quote_span=list(span) if span else None,
                    )
                )
                index[key] = len(citations)
            sec = sections.setdefault(c.section, SectionOut(heading=draft.sections[c.section].heading))
            sec.claims.append(ClaimOut(text=c.text, citation=index[key]))

        caveats = dedupe_notes(
            [
                *draft.limitations,
                *state.get("partial_notes", []),
                *(f.note for f in state.get("flags", [])),
            ]
        )
        if plan.unsupported_drugs:
            caveats.append(
                f"Not covered by the corpus, so not addressed: {', '.join(plan.unsupported_drugs)}."
            )
        bottom_line = draft.bottom_line if state.get("bottom_line_ok", True) else ""
        blocks = AnswerBlocks(
            bottom_line=bottom_line,
            sections=[sections[i] for i in sorted(sections)],
            caveats=caveats,
        )

        issues_left = state.get("pass_issues", False)
        verdict: Literal["ok", "revised", "caveats"]
        if revisions and not issues_left:
            verdict = "revised"
        elif issues_left or state.get("flags") or state.get("partial_notes"):
            verdict = "caveats"
        else:
            verdict = "ok"
        critic = CriticOut(
            verdict=verdict,
            llm_review=state.get("llm_review", True),
            claims_checked=len(kept) + len(state.get("dropped", [])),
            claims_kept=len(kept),
            quotes_verified=len(kept),
            dropped=state.get("dropped", []),
            flags=state.get("flags", []),
            missing_aspects=state.get("missing_aspects", []),
            revisions=revisions,
        )
        cited = {c.evidence_id for c in citations}
        return {
            "result": self._response(
                state,
                started,
                status="answered_with_caveats" if blocks.caveats else "answered",
                blocks=blocks,
                citations=citations,
                critic=critic,
                cited=cited,
            )
        }

    def _abstain(self, state: AgentState, started: float, reason: str, *, scope: bool):
        available = ", ".join(self.corpus.drugs)
        text = f"I can't answer this from the provided corpus. {reason}" + f" The corpus covers: {available}."
        blocks = AnswerBlocks(bottom_line=text)
        critic = CriticOut(
            verdict="abstain",
            llm_review=state.get("llm_review", True),
            claims_checked=len(state.get("dropped", [])),
            claims_kept=0,
            dropped=state.get("dropped", []),
            flags=state.get("flags", []),
            missing_aspects=state.get("missing_aspects", []),
            revisions=state.get("revisions", 0),
        )
        return {
            "result": self._response(
                state,
                started,
                status="abstained",
                blocks=blocks,
                citations=[],
                critic=critic,
                cited=set(),
            )
        }

    def _response(
        self,
        state: AgentState,
        started: float,
        *,
        status: Literal["answered", "answered_with_caveats", "abstained"],
        blocks: AnswerBlocks,
        citations: list[CitationOut],
        critic: CriticOut,
        cited: set[str],
    ) -> AskResponse:
        ctx = state["ctx"]
        steps = self._step(state, "finalize", started)
        retrieved = [
            RetrievedOut(
                id=c.id,
                file=c.source_file,
                section=c.section_path,
                drug=c.drug,
                source_type=c.source_type,
                category=c.category,
                used=c.id in cited,
            )
            for c in ctx.evidence.chunks.values()
        ]
        index = getattr(self.tools, "index", None)
        return AskResponse(
            request_id=uuid.uuid4().hex[:12],
            question=state["question"],
            status=status,
            answer=render_markdown(blocks, citations),
            blocks=blocks,
            disclaimer=DISCLAIMER,
            plan=state["plan"],
            tool_calls=ctx.calls,
            retrieved=retrieved,
            citations=citations,
            critic=critic,
            steps=steps,
            total_ms=int((time.perf_counter() - state["started"]) * 1000),
            model=getattr(self.llm, "model", ""),
            retrieval_mode=getattr(index, "mode", "hybrid"),
        )


def render_markdown(blocks: AnswerBlocks, citations: list[CitationOut]) -> str:
    """Plain-markdown rendering of the answer for API consumers and the evaluation script."""
    out: list[str] = []
    if blocks.bottom_line:
        out.append(blocks.bottom_line)
    for section in blocks.sections:
        if section.heading:
            out.append(f"\n### {section.heading}")
        out += [f"- {c.text} [{c.citation}]" for c in section.claims]
    if blocks.caveats:
        out.append("\n**Caveats**")
        out += [f"- {c}" for c in blocks.caveats]
    if citations:
        out.append("\n**Sources**")
        out += [f"[{c.n}] {c.file} › {c.section}" for c in citations]
    out.append(f"\n> {DISCLAIMER}")
    return "\n".join(out).strip()
