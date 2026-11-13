# Pharma Label Agent

An agentic research assistant that answers compound pharmacology questions from a closed local
corpus (FDA DailyMed labels and MedlinePlus monographs for 10 drugs). Every statement in an
answer carries a verbatim quote from a label, and that quote is checked by code before the
answer is shown.

> Technical exercise, not medical advice.

## Run it

**Docker (as required by the assignment)**

```bash
cp .env.example .env        # then fill in the credentials provided with the assignment
docker build -t agent . && docker run -p 8000:8000 --env-file .env agent
```

Open <http://localhost:8000> for the UI. `GET /health` returns 200 immediately; the embedding
index is built in the background at startup (about 20 to 30 seconds on a cold start) and
`POST /ask` waits for it.

**Locally**

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                                    # fill in the credentials
uvicorn app.main:app --reload --port 8000
```

**API**

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/ask -H 'Content-Type: application/json' \
     -d '{"question": "What are the main contraindications for warfarin?"}'
```

The `/ask` response contains the answer (`answer` as markdown, `blocks` as structured data), the
`citations` (file, section, quote, full passage, quote position), and the whole trace: `plan`,
`tool_calls`, `retrieved`, `critic`, `steps` (timings). The UI's "Research trace" panel renders
exactly these fields.

Configuration (all via environment): `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`,
`OPENAI_EMBEDDING_MODEL`. Nothing is hard-coded to a provider.

## How it works

```
question
   |
 PLAN        LLM decomposes the question; drugs are normalised (Coumadin -> warfarin) and checked
   |         against the corpus. Out-of-corpus or off-topic -> abstain, no search at all.
   v
 RETRIEVE    hybrid similarity search (embeddings + BM25 + RRF, in memory, no vector DB) for each
   |         sub-question; candidates and their scores are shown in the trace
   v
 RESEARCH    LLM-driven tool loop (function calling). The model chooses the tools and arguments:
   |           search_corpus   hybrid search (embeddings + BM25), optional drug/section filters
   |           get_section     a COMPLETE section of a label, by category, number ("7.3") or title
   |           lookup_glossary GLOSSARY.md definitions
   |           list_drugs      what the corpus covers
   v
 WRITE       structured JSON: every claim = text + evidence_id + verbatim quote
   |
 CRITIC      A. code: quote really occurs in the cited passage? every number present in the source
   |            (or in the question)?  Failing claims are removed.
   |         B. LLM: does each quote support its claim (yes / partial / no)? clinical ambiguities
   |            (units, "not recommended" vs "contraindicated", populations)? missing aspects?
   |         -> unsupported or incomplete: one revision round (more retrieval and/or rewrite)
   v
 ANSWER      only verified claims, numbered citations, caveats, disclaimer
```

Orchestration is a LangGraph state machine (`app/agent/graph.py`): the critic-driven revision
loop is a natural graph cycle, and every node writes to the trace that the API returns.

### Design decisions

| Decision                                                                                                   | Why                                                                                                                                                                                                                                                                                                               |
| ---------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Chunk by label section**, with a breadcrumb (`warfarin (dailymed) > 4 CONTRAINDICATIONS`) in every chunk | Labels are structured; questions are about sections. Oversized sections (one sertraline paragraph is 13.8k characters) fall back to sentence splitting with overlap.                                                                                                                                              |
| **`get_section` tool next to similarity search**                                                           | Top-k search can miss items of a list: warfarin has ~12 contraindications, apixaban 2. Returning the whole section is what makes "compare contraindications" reliable. It also follows cross-references such as "see 5.7".                                                                                        |
| **Hybrid retrieval** (cosine + BM25, Reciprocal Rank Fusion) in plain numpy                                | Embeddings blur exact tokens ("eGFR", "INR", "30"); BM25 keeps them. No vector DB, as required ("in-memory similarity"). Falls back to BM25 only if the embedding endpoint fails, and reports it.                                                                                                                 |
| **Quote-per-claim + deterministic critic stage**                                                           | "LLM, please re-read your answer" is weak. Checking that a quote literally exists in the cited passage, and that every number comes from the source, is cheap, explainable and cannot be argued with. The LLM critic then judges meaning (e.g. a swapped threshold whose number exists elsewhere in the passage). |
| **Abstention is a feature**                                                                                | Drugs or topics not in the corpus are refused instead of answered from the model's memory; an answer with no verified claim is refused too.                                                                                                                                                                       |
| **Retrieval is a pipeline step, tool choice stays with the agent**                                         | Every in-scope question first gets a hybrid similarity search per sub-question (`origin="retrieve"` in the trace). The research agent then decides which tools to call to read in full what the answer needs.                                                                                                     |
| **Safety nets are recorded, not hidden**                                                                   | If the agent never retrieved anything for a planned drug, a search is added and flagged `auto` in the trace. Tool choice stays model-driven; the net only prevents writing from one-sided evidence.                                                                                                               |
| **Index built at startup, not at image build**                                                             | The grader injects its own credentials at `docker run`, so embeddings cannot be computed during `docker build`.                                                                                                                                                                                                   |

### Known limitations

- The numeric check proves a number _appears_ in the cited passage, not that it is the right one;
  catching a swapped threshold is the LLM critic's job (tested with a scripted critic).
- "Shared vs unique" comparisons across labels that word a condition differently are a judgment;
  the answer says so in its caveats.
- A single revision round (`MAX_REVISIONS`) keeps latency bounded. Latency still depends on the
  LLM endpoint: typically 5 to 30 s, with occasional slower calls on the provider side.
- The wording and grouping of an answer can vary between runs; the verified quotes cannot
  (they are checked by code every time).
- `get_section` by category (e.g. "warnings") returns the whole chapter; by number ("5.1") or
  title it returns only that subsection.
- Only the provided corpus is used. No web access, no medical knowledge from the model.

## Tests and evaluation

```bash
pytest                                      # 55 tests, no key and no network (scripted fake LLM)
ruff check .
python eval/run_eval.py --url http://localhost:8000     # live evaluation, writes eval/report.md
python eval/run_eval.py --inproc                          # same, without starting a server
```

`eval/questions.json` holds 20 cases: the four public questions, extra lookups, patient-side
questions, drug interactions, and adversarial cases (a drug that is not in the corpus, one drug
in the corpus and one not, an off-topic question, a request for a personal dose, a prompt
injection). Each case checks the disclaimer, expected source files, key facts, forbidden
statements and the expected status.

## Layout

```
app/main.py            FastAPI: /health, /ask, UI
app/agent/             graph.py (LangGraph), prompts.py, grounding.py (deterministic checks)
app/ingestion/         chunker.py (section-aware), corpus.py, aliases.py
app/retrieval/         bm25.py, index.py (hybrid search, embedding cache)
app/tools/registry.py  tool schemas + implementations + per-request evidence store
app/llm.py             OpenAI-compatible client (works with the LiteLLM proxy)
frontend/index.html    UI with the Research trace panel and the passage viewer
eval/                  questions.json, run_eval.py
tests/                 unit and end-to-end tests with a scripted fake LLM
corpus/                the provided documents (copied into the image)
AGENTS.md              conventions for AI coding assistants (see below)
.gitlab-ci.yml         lint + tests, then builds the image and checks /health
```

## AI assistance

This project was built with an AI coding assistant, as the assignment allows. Its working
conventions are versioned in `AGENTS.md` (and `CLAUDE.md`, which points to it).
