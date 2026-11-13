"""Thin wrapper over any OpenAI-compatible endpoint (the grader's LiteLLM proxy included).

Everything the agent needs from an LLM goes through three methods, which makes the whole
pipeline testable with a scripted fake (see tests/fakes.py):

    chat()   chat completion, optional tool calling / JSON mode
    json()   chat + validation against a pydantic model, with one repair retry
    embed()  embeddings for the in-memory index
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import numpy as np
from pydantic import BaseModel, ValidationError

from app.config import Settings

log = logging.getLogger("pharma.llm")
T = TypeVar("T", bound=BaseModel)


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass
class ChatMessage:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMError(RuntimeError):
    """Raised when the model cannot be reached or keeps returning unusable output."""


class LLM(Protocol):
    model: str

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        role: str,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> ChatMessage: ...

    def json(self, messages: list[dict[str, Any]], schema: type[T], *, role: str) -> T: ...

    def embed(self, texts: list[str]) -> np.ndarray: ...


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)


def parse_json_object(raw: str) -> Any:
    """Parse a JSON object from model output, tolerating code fences and stray prose."""
    text = _FENCE.sub("", raw.strip())
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


QUERY_EMBED_TIMEOUT = 8.0  # seconds, per attempt, for single-query embeddings


class OpenAILLM:
    def __init__(self, settings: Settings) -> None:
        from openai import OpenAI  # imported lazily so tests never need the SDK configured

        self.model = settings.chat_model
        self.embedding_model = settings.embedding_model
        self._client = OpenAI(
            api_key=settings.api_key,
            base_url=settings.base_url,
            timeout=settings.request_timeout,
            max_retries=3,
        )
        self._json_mode_supported = True

    # ------------------------------------------------------------------ chat
    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        role: str,
        tools: list[dict[str, Any]] | None = None,
        json_mode: bool = False,
    ) -> ChatMessage:
        kwargs: dict[str, Any] = {"model": self.model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
        if json_mode and self._json_mode_supported:
            kwargs["response_format"] = {"type": "json_object"}
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001 - SDK raises many subclasses
            if json_mode and "response_format" in str(exc).lower() and self._json_mode_supported:
                log.warning("JSON mode rejected by the endpoint, falling back to prompt-only JSON")
                self._json_mode_supported = False
                return self.chat(messages, role=role, tools=tools, json_mode=True)
            raise LLMError(f"LLM call failed ({role}): {exc}") from exc
        msg = resp.choices[0].message
        calls = [
            ToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments or "{}")
            for c in (msg.tool_calls or [])
        ]
        return ChatMessage(content=msg.content or "", tool_calls=calls)

    # ------------------------------------------------------------------ structured output
    def json(self, messages: list[dict[str, Any]], schema: type[T], *, role: str) -> T:
        history = list(messages)
        last_error = ""
        for attempt in range(2):
            reply = self.chat(history, role=role, json_mode=True)
            try:
                return schema.model_validate(parse_json_object(reply.content))
            except (json.JSONDecodeError, ValidationError) as exc:
                last_error = str(exc)[:400]
                log.warning("invalid %s output (attempt %d): %s", role, attempt + 1, last_error)
                history = [
                    *messages,
                    {"role": "assistant", "content": reply.content},
                    {
                        "role": "user",
                        "content": "Your previous reply was not valid for the requested JSON "
                        f"schema ({last_error}). Reply again with only the corrected JSON object.",
                    },
                ]
        raise LLMError(f"{role}: model did not return valid JSON ({last_error})")

    # ------------------------------------------------------------------ embeddings
    def embed(self, texts: list[str]) -> np.ndarray:
        client = self._client
        if len(texts) <= 4:
            # A search query, not an index build: fail fast. The index then falls back to
            # BM25 for that query instead of leaving the user waiting on a stalled endpoint.
            client = client.with_options(timeout=QUERY_EMBED_TIMEOUT, max_retries=1)
        vectors: list[list[float]] = []
        for i in range(0, len(texts), 96):
            try:
                resp = client.embeddings.create(model=self.embedding_model, input=texts[i : i + 96])
            except Exception as exc:  # noqa: BLE001
                raise LLMError(f"embedding call failed: {exc}") from exc
            vectors.extend(d.embedding for d in sorted(resp.data, key=lambda d: d.index))
        return np.asarray(vectors, dtype=np.float32)
