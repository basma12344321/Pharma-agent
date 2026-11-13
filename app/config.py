"""Runtime configuration, read from the environment (and a local .env in development).

The graders inject their own .env through `docker run --env-file`. Docker does not strip
quotes from such files, so values are cleaned here instead of trusted blindly.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

DISCLAIMER = (
    "Technical exercise only. This answer is generated from the provided FDA drug labels "
    "and MedlinePlus monographs and is not medical advice. Consult a licensed healthcare "
    "professional for any clinical decision."
)


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value or None


def _env(name: str, default: str | None = None) -> str | None:
    return _clean(os.environ.get(name)) or default


@dataclass(frozen=True)
class Settings:
    api_key: str | None
    base_url: str | None
    chat_model: str
    embedding_model: str
    corpus_dir: Path
    frontend_dir: Path
    cache_dir: Path
    max_revisions: int
    research_max_steps: int
    request_timeout: float

    @property
    def llm_configured(self) -> bool:
        return bool(self.api_key)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # override=False: variables injected by Docker or the grader always win over a local file.
    load_dotenv(ROOT / ".env", override=False)
    base_url = _env("OPENAI_BASE_URL") or _env("OPENAI_BASE_UR")
    return Settings(
        api_key=_env("OPENAI_API_KEY"),
        base_url=base_url,
        chat_model=_env("OPENAI_MODEL", "gpt-4o-mini") or "gpt-4o-mini",
        embedding_model=_env("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small") or "text-embedding-3-small",
        corpus_dir=Path(_env("CORPUS_DIR", str(ROOT / "corpus")) or ROOT / "corpus"),
        frontend_dir=ROOT / "frontend",
        cache_dir=Path(_env("CACHE_DIR", "/tmp/pharma-agent-cache") or "/tmp/pharma-agent-cache"),
        max_revisions=int(_env("MAX_REVISIONS", "1") or 1),
        research_max_steps=int(_env("RESEARCH_MAX_STEPS", "6") or 6),
        request_timeout=float(_env("REQUEST_TIMEOUT", "90") or 90),
    )
