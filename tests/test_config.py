from __future__ import annotations

import pytest

from app.config import _clean, get_settings


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch: pytest.MonkeyPatch):
    for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_BASE_UR", "OPENAI_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.config.load_dotenv", lambda *a, **k: None)  # ignore a real .env
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_clean_strips_docker_env_file_quotes() -> None:
    assert _clean("'https://x.example'") == "https://x.example"
    assert _clean('"key"') == "key"
    assert _clean("''") is None and _clean("  ") is None and _clean(None) is None


def test_quoted_values_are_cleaned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "'sk-123'")
    monkeypatch.setenv("OPENAI_BASE_URL", "'https://llm.example/v1'")
    s = get_settings()
    assert s.api_key == "sk-123" and s.base_url == "https://llm.example/v1" and s.llm_configured


def test_empty_key_means_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "''")
    assert get_settings().llm_configured is False


def test_misspelled_base_url_variable_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_UR", "'https://llm.example'")
    assert get_settings().base_url == "https://llm.example"


def test_correct_spelling_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_UR", "https://typo.example")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://right.example")
    assert get_settings().base_url == "https://right.example"
