"""FastAPI entry point.

GET  /health   always 200 (liveness); reports index and LLM state
POST /ask      {"question": "..."} -> answer + citations + research trace
GET  /         the web UI
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.agent.graph import PharmaAgent
from app.config import Settings, get_settings
from app.ingestion.corpus import load_corpus
from app.llm import LLM, LLMError, OpenAILLM
from app.retrieval.index import SearchIndex
from app.schemas import AskRequest, AskResponse
from app.tools.registry import ToolBox

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pharma.api")

INDEX_WAIT_SECONDS = 90


def create_app(settings: Settings | None = None, llm: LLM | None = None) -> FastAPI:
    """App factory. `llm` can be injected (tests use a scripted fake)."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        corpus = load_corpus(settings.corpus_dir)
        client: LLM | None = llm or (OpenAILLM(settings) if settings.llm_configured else None)
        if client is None:
            log.warning("OPENAI_API_KEY is not set: /ask will answer 503 until it is configured")
        index = SearchIndex(corpus, client, settings.cache_dir)
        toolbox = ToolBox(corpus, index)
        app.state.corpus, app.state.index = corpus, index
        app.state.agent = PharmaAgent(settings, client, corpus, toolbox) if client else None
        app.state.model = getattr(client, "model", None)
        # Embeddings need the runtime key (injected at `docker run`), so the index is built at
        # startup in the background: /health answers immediately, /ask waits if needed.
        threading.Thread(target=index.build, name="index-build", daemon=True).start()
        yield

    app = FastAPI(title="Pharma Label Research Agent", version="1.0.0", lifespan=lifespan)

    @app.get("/health")
    def health() -> dict[str, Any]:
        index: SearchIndex = app.state.index
        return {
            "status": "ok",
            "index": {
                "status": index.status,
                "mode": index.mode,
                "chunks": len(index.corpus.chunks),
                "note": index.error,
            },
            "drugs": index.corpus.drugs,
            "llm_configured": app.state.agent is not None,
            "model": app.state.model,
        }

    @app.post("/ask", response_model=AskResponse)
    def ask(req: AskRequest) -> AskResponse:
        question = req.question.strip()
        if len(question) < 3:
            raise HTTPException(status_code=422, detail="The question is empty.")
        agent: PharmaAgent | None = app.state.agent
        if agent is None:
            raise HTTPException(
                status_code=503,
                detail="LLM not configured: provide OPENAI_API_KEY (and OPENAI_BASE_URL, "
                "OPENAI_MODEL) through the environment or a .env file.",
            )
        index: SearchIndex = app.state.index
        deadline = time.monotonic() + INDEX_WAIT_SECONDS
        while index.status == "building" and time.monotonic() < deadline:
            time.sleep(0.25)
        if index.status != "ready":
            raise HTTPException(status_code=503, detail="The search index is still building.")
        try:
            return agent.run(question)
        except LLMError as exc:
            log.error("LLM failure while answering: %s", exc)
            raise HTTPException(status_code=502, detail=f"The language model failed: {exc}") from exc

    frontend: Path = settings.frontend_dir

    @app.get("/", include_in_schema=False)
    def home() -> FileResponse:
        return FileResponse(frontend / "index.html")

    if frontend.exists():
        app.mount("/static", StaticFiles(directory=frontend), name="static")
    return app


app = create_app()
