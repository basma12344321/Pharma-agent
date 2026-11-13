"""Pydantic models: LLM structured outputs and the public API contract."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class Lenient(BaseModel):
    """LLMs sometimes return null for optional fields: drop those so defaults apply."""

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if v is not None}
        return data


# --------------------------------------------------------------------------- LLM outputs
class SubQuestion(Lenient):
    q: str
    drug: str | None = None
    section_hint: str | None = None


class Plan(Lenient):
    in_scope: bool = True
    out_of_scope_reason: str = ""
    drugs: list[str] = Field(default_factory=list)
    unsupported_drugs: list[str] = Field(default_factory=list)  # filled by code, not the LLM
    question_type: str = "other"
    sub_questions: list[SubQuestion] = Field(default_factory=list)


class Claim(Lenient):
    text: str
    evidence_id: str
    quote: str


class DraftSection(Lenient):
    heading: str = ""
    claims: list[Claim] = Field(default_factory=list)


class Draft(Lenient):
    bottom_line: str = ""
    sections: list[DraftSection] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class CriticClaimVerdict(Lenient):
    id: int
    supported: Literal["yes", "partial", "no"] = "yes"
    issue: str = ""


class ClinicalFlag(Lenient):
    type: str = "other"
    note: str


class CriticReview(Lenient):
    claims: list[CriticClaimVerdict] = Field(default_factory=list)
    clinical_flags: list[ClinicalFlag] = Field(default_factory=list)
    bottom_line_ok: bool = True
    missing_aspects: list[str] = Field(default_factory=list)
    verdict: Literal["ok", "revise", "abstain"] = "ok"


# --------------------------------------------------------------------------- API contract
class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


class CitationOut(BaseModel):
    n: int
    evidence_id: str
    file: str
    section: str
    drug: str
    source_type: str
    source_url: str | None = None
    quote: str
    passage: str
    quote_span: list[int] | None = None


class ClaimOut(BaseModel):
    text: str
    citation: int


class SectionOut(BaseModel):
    heading: str = ""
    claims: list[ClaimOut] = Field(default_factory=list)


class AnswerBlocks(BaseModel):
    bottom_line: str = ""
    sections: list[SectionOut] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)


class HitTrace(BaseModel):
    """One search result with the scores that explain its position (hybrid retrieval)."""

    rank: int  # position after Reciprocal Rank Fusion
    id: str
    file: str
    section: str
    rrf_score: float
    dense_score: float | None = None  # cosine similarity
    dense_rank: int | None = None
    bm25_score: float | None = None
    bm25_rank: int | None = None


class ToolCallTrace(BaseModel):
    step: int
    name: str
    args: dict[str, Any]
    origin: Literal["agent", "auto", "retrieve"] = "agent"
    results: int = 0
    chunk_ids: list[str] = Field(default_factory=list)
    hits: list[HitTrace] = Field(default_factory=list)
    ms: int = 0
    error: str | None = None


class RetrievedOut(BaseModel):
    id: str
    file: str
    section: str
    drug: str
    source_type: str
    category: str
    used: bool = False


class DroppedClaim(BaseModel):
    text: str
    reason: str
    evidence_id: str | None = None


class CriticOut(BaseModel):
    verdict: Literal["ok", "revised", "caveats", "abstain"]
    llm_review: bool = True
    claims_checked: int = 0
    claims_kept: int = 0
    quotes_verified: int = 0
    dropped: list[DroppedClaim] = Field(default_factory=list)
    flags: list[ClinicalFlag] = Field(default_factory=list)
    missing_aspects: list[str] = Field(default_factory=list)
    revisions: int = 0


class StepTiming(BaseModel):
    name: str
    ms: int
    detail: str | None = None


class AskResponse(BaseModel):
    request_id: str
    question: str
    status: Literal["answered", "answered_with_caveats", "abstained"]
    answer: str
    blocks: AnswerBlocks
    disclaimer: str
    plan: Plan
    tool_calls: list[ToolCallTrace] = Field(default_factory=list)
    retrieved: list[RetrievedOut] = Field(default_factory=list)
    citations: list[CitationOut] = Field(default_factory=list)
    critic: CriticOut
    steps: list[StepTiming] = Field(default_factory=list)
    total_ms: int = 0
    model: str = ""
    retrieval_mode: str = "hybrid"
