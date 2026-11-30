"""HTTP API and question page for the filings agent (spec R5, R13-R15, R17).

- `POST /research` answers one question with a fresh agent per request, so each request has its own
  usage counters and concurrent requests never mix tokens (plan-m6).
- `GET /filings/<accession>/pages/<n>` shows a stored page as escaped text with the excerpt marked (R14).
- `POST /invocations` is the AgentCore Runtime entry point: the same body, handler and errors (R3 of the
  AgentCore spec). `GET /ping` is the health check in AgentCore's format (R4).
- `GET /` serves the static question page.

Responses and logs never carry model output in an error, and logs carry no question or filing text (R17).
Nothing identifying the user is sent to OpenRouter (spec concern 6).
"""

import html
import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Body, Depends, FastAPI, HTTPException, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agent import Agent, ScopeError, check_message, check_scope
from app.llm import ModelNotConfigured, ModelOutputError
from app.memory import ChatMemory, get_memory
from app.note import Note
from app.store import DatabaseUnavailable, PageView, page_view

log = logging.getLogger(__name__)
# Uvicorn configures only its own loggers; this shows the app's id/count/timing lines (R17).
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

STATIC = Path(__file__).parent / "static"

AgentFactory = Callable[[], AbstractContextManager[Agent]]
PageLookup = Callable[[str, int], PageView | None]


class ResearchRequest(BaseModel):
    ticker: str
    question: str


class ChatRequest(BaseModel):
    """Schema version 2 (V1 chat spec R1, R2)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2]
    conversation_id: str = Field(min_length=33, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    message: str


@contextmanager
def db_agent() -> Iterator[Agent]:
    """A new agent with its own chat client, embedder and connection, closed after the request."""
    from app.llm import get_chat, get_embedder
    from app.retrieve import DbRetriever
    from app.store import DbSources, connect

    chat, embedder = get_chat(), get_embedder()
    with connect() as conn:
        yield Agent(chat=chat, retriever=DbRetriever(conn, embedder), sources=DbSources(conn))


def db_page(accession: str, page: int) -> PageView | None:
    from app.store import connect

    with connect() as conn:
        return page_view(conn, accession, page)


def agent_factory() -> AgentFactory:
    return db_agent


def page_lookup() -> PageLookup:
    return db_page


@lru_cache(maxsize=1)
def _memory() -> ChatMemory:
    return get_memory()  # AgentCore Memory when MEMORY_ID is set, else process-local


def chat_memory() -> Callable[[], ChatMemory]:
    """The memory, made on first use: schema version 1 requests never touch it."""
    return _memory


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # In the background: /ping answers at once, and the check never blocks or stops startup (R11).
    from app.supabase import check_configured

    threading.Thread(target=check_configured, name="supabase-check", daemon=True).start()
    yield


app = FastAPI(title="company-research-engine", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/ping")
def ping() -> dict[str, str]:
    return {"status": "Healthy"}


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", media_type="text/html")


@app.post("/research")
def research(body: ResearchRequest, factory: Annotated[AgentFactory, Depends(agent_factory)]) -> Note:
    return answer(body, factory, "research")


@app.post("/invocations", response_model=None)
def invocations(
    body: Annotated[dict[str, Any], Body()],
    factory: Annotated[AgentFactory, Depends(agent_factory)],
    memory: Annotated[Callable[[], ChatMemory], Depends(chat_memory)],
) -> Note | StreamingResponse:
    """`schema_version: 2`: a chat turn as server-sent events (V1 chat). Otherwise schema version 1."""
    version = body.get("schema_version", 1)
    if type(version) is not int or version not in (1, 2):  # exactly the integer: not "1", 2.0 or true
        raise HTTPException(422, "schema_version must be the integer 1 or 2")
    if version == 2:
        return chat(_parse(ChatRequest, body), factory, memory())
    return answer(_parse(ResearchRequest, body), factory, "invocations")


def _parse[M: BaseModel](model: type[M], body: dict[str, Any]) -> M:
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        # FastAPI's own shape for body errors: each location starts with "body" (schema version 1 unchanged).
        errors = [
            {**e, "loc": ("body", *e["loc"])} for e in exc.errors(include_url=False, include_context=False)
        ]
        raise RequestValidationError(errors) from None


CHAT_ERRORS: list[tuple[type[Exception], int, str]] = [
    (ModelOutputError, 502, "The model returned output that could not be read."),
    (ModelNotConfigured, 503, "The model is not configured on the server."),
    (DatabaseUnavailable, 503, "The filings database is not reachable."),
]


def chat(body: ChatRequest, factory: AgentFactory, memory: ChatMemory) -> StreamingResponse:
    """A chat turn streamed as SSE (R3, R4, R13). Invalid input is a 422 before the stream starts."""
    try:
        message = check_message(body.message)
    except ScopeError as exc:
        raise HTTPException(422, str(exc)) from None

    def events() -> Iterator[str]:
        began, outcome, sent = time.monotonic(), "done", 0
        try:
            with factory() as agent:
                for event in agent.chat_events(body.conversation_id, message, memory):
                    sent += 1
                    yield _sse(event)
        except Exception as exc:
            code, text = next(
                ((c, t) for kind, c, t in CHAT_ERRORS if isinstance(exc, kind)),
                (500, "The research run failed."),
            )
            if code == 500:
                log.error("chat failed error=%s", type(exc).__name__)  # type only (R17)
            outcome = f"error {code}"
            yield _sse({"type": "error", "code": code, "message": text})
        finally:
            log.info(
                "request path=invocations chat=%s outcome=%s events=%d seconds=%.1f",
                body.conversation_id[:12],
                outcome,
                sent,
                time.monotonic() - began,
            )

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def answer(body: ResearchRequest, factory: AgentFactory, path: str) -> Note:
    began = time.monotonic()
    status = 200
    try:
        try:
            check_scope(body.ticker, body.question)  # before any model call or connection (R1, R12)
        except ScopeError as exc:
            raise HTTPException(422, str(exc)) from None
        try:
            with factory() as agent:
                return agent.answer(body.ticker, body.question)
        except ModelOutputError:
            raise HTTPException(502, "The model returned output that could not be read.") from None
        except ModelNotConfigured:
            raise HTTPException(503, "The model is not configured on the server.") from None
        except DatabaseUnavailable:
            raise HTTPException(503, "The filings database is not reachable.") from None
        except Exception as exc:
            # Type only: a message or traceback could carry model or filing text (R17).
            log.error("research failed error=%s", type(exc).__name__)
            raise HTTPException(500, "The research run failed.") from None
    except HTTPException as exc:
        status = exc.status_code
        raise
    finally:
        log.info("request path=%s status=%d seconds=%.1f", path, status, time.monotonic() - began)


def highlight(text: str, excerpt: str) -> str:
    """Escaped page text with the first match of `excerpt` in <mark>; whitespace and case tolerant."""
    words = excerpt.split()
    match = None
    if words:
        pattern = r"\s+".join(re.escape(w) for w in words)
        match = re.search(pattern, text, flags=re.IGNORECASE)
    if match is None:
        return html.escape(text)
    start, end = match.span()
    return (
        html.escape(text[:start])
        + "<mark id='excerpt'>"
        + html.escape(text[start:end])
        + "</mark>"
        + html.escape(text[end:])
    )


@app.get("/filings/{accession}/pages/{page}", response_class=HTMLResponse)
def filing_page(
    accession: str,
    page: int,
    lookup: Annotated[PageLookup, Depends(page_lookup)],
    excerpt: Annotated[str, Query(max_length=5000)] = "",
) -> HTMLResponse:
    try:
        view = lookup(accession, page)
    except DatabaseUnavailable:
        log.info("request path=page status=503")
        raise HTTPException(503, "The filings database is not reachable.") from None
    if view is None:
        log.info("request path=page status=404")
        raise HTTPException(404, "No such filing page.")
    log.info("request path=page status=200")
    e = html.escape
    label = f", printed page {e(view.label)}" if view.label else ""
    title = f"{e(view.ticker)} {e(view.form)} filed {e(view.filing_date)}, page {view.page}{label}"
    body = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{title}</title>
<style>
body {{ font: 15px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 60rem; padding: 1rem; }}
pre {{ white-space: pre-wrap; font: 13px/1.45 ui-monospace, monospace; background: #f6f6f4;
      padding: 1rem; border-radius: 6px; }}
mark {{ background: #ffe08a; }}
</style></head><body>
<p><a href="/">&larr; Ask a question</a></p>
<h1 style="font-size:1.2rem">{title}</h1>
<p>Accession {e(view.accession)}. Stored text of the filing page (page index {view.page}).
<a href="{e(view.edgar_url)}" rel="noopener noreferrer" target="_blank">Original filing on EDGAR</a></p>
<pre>{highlight(view.text, excerpt)}</pre>
<script>document.getElementById("excerpt")?.scrollIntoView({{block: "center"}});</script>
</body></html>"""
    return HTMLResponse(body)
