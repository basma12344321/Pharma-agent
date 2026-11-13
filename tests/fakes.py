"""A scripted LLM for tests: no network, no key, deterministic.

Each pipeline stage is identified by the `role` the agent passes ("planner", "research",
"writer", "critic"); a test overrides only the stages it cares about.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import Any

import numpy as np

from app.llm import ChatMessage, ToolCall

Messages = list[dict[str, Any]]
EVIDENCE = re.compile(r'<evidence id="(C\d+)"[^>]*>\n(.*?)\n</evidence>', re.S)


def evidence_in(messages: Messages) -> list[tuple[str, str]]:
    """(id, text) of every <evidence> block the writer was shown."""
    text = "\n".join(str(m.get("content", "")) for m in messages)
    return EVIDENCE.findall(text)


def quote_from(passage: str, start: str, length: int = 90) -> str:
    """A verbatim excerpt of `passage` beginning at `start`."""
    pos = passage.find(start)
    assert pos != -1, f"{start!r} not in passage"
    return passage[pos : pos + length]


class FakeLLM:
    model = "fake-model"
    embedding_model = "fake-embedding"

    def __init__(
        self,
        *,
        plan: dict[str, Any] | None = None,
        tool_turns: list[list[tuple[str, dict[str, Any]]]] | None = None,
        writer: Callable[[Messages], dict[str, Any]] | None = None,
        critic: Callable[[Messages], dict[str, Any]] | None = None,
    ) -> None:
        self.plan = plan or {"in_scope": True, "drugs": [], "sub_questions": []}
        self.tool_turns = list(tool_turns or [])
        self.writer = writer
        self.critic = critic or (lambda m: {"verdict": "ok", "claims": []})
        self.roles: list[str] = []

    # ------------------------------------------------------------------ LLM protocol
    def chat(
        self,
        messages: Messages,
        *,
        role: str,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> ChatMessage:
        self.roles.append(role)
        assert role == "research", f"unexpected chat role {role}"
        if not self.tool_turns:
            return ChatMessage(content="DONE")
        turn = self.tool_turns.pop(0)
        calls = [
            ToolCall(id=f"call_{i}_{len(self.roles)}", name=n, arguments=json.dumps(a))
            for i, (n, a) in enumerate(turn)
        ]
        return ChatMessage(tool_calls=calls)

    def json(self, messages: Messages, schema: type, *, role: str):
        self.roles.append(role)
        if role == "planner":
            return schema.model_validate(self.plan)
        if role == "writer":
            assert self.writer, "writer not scripted"
            return schema.model_validate(self.writer(messages))
        if role == "critic":
            payload = json.loads(messages[-1]["content"])
            raw = self.critic(messages)
            if not raw.get("claims"):
                raw = {**raw, "claims": [{"id": c["id"], "supported": "yes"} for c in payload["claims"]]}
            return schema.model_validate(raw)
        raise AssertionError(f"unexpected json role {role}")

    def embed(self, texts: list[str]) -> np.ndarray:
        """Hashed bag-of-words vectors: enough for deterministic dense retrieval in tests."""
        out = np.zeros((len(texts), 256), dtype=np.float32)
        for row, text in enumerate(texts):
            for tok in re.findall(r"[a-z0-9]+", text.lower()):
                out[row, int(hashlib.md5(tok.encode()).hexdigest(), 16) % 256] += 1.0
        return out / np.clip(np.linalg.norm(out, axis=1, keepdims=True), 1e-9, None)
