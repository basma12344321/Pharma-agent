# AGENTS.md

Guidance for AI coding assistants working in this repository (Claude Code, Copilot, Cursor...).

## What this project is

An agentic research assistant over a closed pharmacology corpus (`corpus/`). A LangGraph agent
plans, retrieves with LLM-chosen tools, writes claims that each carry a verbatim quote, and a
critic verifies them before the answer is shown. Read `README.md` for the architecture.

## Commands

```bash
pip install -r requirements-dev.txt
pytest                                   # must stay green; needs no key and no network
ruff check . && ruff format .
uvicorn app.main:app --reload --port 8000
python eval/run_eval.py --url http://localhost:8000
docker build -t agent . && docker run -p 8000:8000 --env-file .env agent
```

## Rules that must not be broken

1. **No secrets in Git.** `.env` is ignored; only `.env.example` is committed. Never print keys.
2. **No provider hard-coding.** Credentials, base URL and model names come from the environment
   (`app/config.py`). The grader injects its own `.env` into the container.
3. **Answers come only from the corpus.** Never add medical facts to prompts, code or tests from
   model memory. A claim without a verbatim quote in a retrieved passage must not reach the user.
4. **The disclaimer is mandatory** in every answer, including abstentions (`app/config.py`).
5. **Do not weaken the critic.** `app/agent/grounding.py` is deterministic on purpose. Changes
   there need a test in `tests/test_grounding.py`.
6. **Tool choice stays model-driven.** Do not hard-code which tool runs for which question. The
   only automatic searches are the retrieval step (`origin="retrieve"`, one hybrid search per
   sub-question, candidates only) and the recorded safety nets (`origin="auto"`).
7. **The container must stay self-contained**: corpus copied into the image, `GET /health`
   always 200, index built in the background at startup, listening on `0.0.0.0:8000`.
8. Python 3.11+, dependencies pinned in `requirements.txt` (runtime) and
   `requirements-dev.txt` (tests, lint).

## Conventions

- Every LLM call goes through `app/llm.py` and carries a `role` ("planner", "research", "writer",
  "critic"). Tests script these roles with `tests/fakes.py`; add new stages the same way.
- Structured LLM outputs are pydantic models in `app/schemas.py` (null-tolerant `Lenient` base).
- Anything the UI shows is a field of `AskResponse`; do not make the frontend parse text.
- The frontend builds DOM with `textContent`/`createElement` only (answers are untrusted text).
- Prompts live in `app/agent/prompts.py` and are reviewed as a unit.
- A new behaviour needs a test. Prefer end-to-end tests in `tests/test_agent_flow.py`.

## Layout

See the "Layout" section of `README.md`.
