"""Offline tests for the HTTP API and question page (plan-m6). The agent and page lookup are faked."""

import json
import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from app import api
from app.agent import Agent
from app.api import STATIC, AgentFactory, PageLookup, agent_factory, app, chat_memory, highlight, page_lookup
from app.llm import ModelNotConfigured, ModelOutputError
from app.note import Citation, Claim, Note
from app.sec import SecNotConfigured, SecUnavailable
from app.store import DatabaseUnavailable, PageView

NOTE = Note(
    status="answered",
    summary="Revenue grew.",
    claims=[Claim(text="Revenue grew.", citations=[Citation(accession="a-1", page=3, excerpt="grew")])],
    disclaimer="Analysis, not advice.",
)


CHAT_EVENTS: list[dict[str, Any]] = [
    {"type": "status", "stage": "resolving", "text": "Reading the conversation"},
    {"type": "summary", "text": "Revenue grew."},
    {"type": "claim", "claim": NOTE.claims[0].model_dump()},
    {
        "type": "done",
        "status": "answered",
        "ticker": "NVDA",
        "question": "q",
        "disclaimer": "d",
        "dropped": {},
        "run": None,
    },
]


class FakeAgent:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def answer(self, ticker: str, question: str) -> Note:
        self.calls.append((ticker, question))
        if self.error is not None:
            raise self.error
        return NOTE

    def chat_events(self, conversation_id: str, message: str, memory: Any) -> Iterator[dict[str, Any]]:
        self.calls.append((conversation_id, message))
        yield {"type": "status", "stage": "resolving", "text": "Reading the conversation"}
        if self.error is not None:
            raise self.error
        yield from CHAT_EVENTS[1:]

    def chat_events_v3(self, conversation_id: str, message: str, memory: Any) -> Iterator[dict[str, Any]]:
        self.calls.append(("v3", message))
        yield {"type": "status", "stage": "resolving", "text": "Reading the conversation"}
        if self.error is not None:
            raise self.error
        yield {"type": "done", "status": "answered", "ticker": "TSLA", "tickers": ["TSLA"]}


class Factory:
    """Counts the agents it makes; each request must get a new one."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.agents: list[FakeAgent] = []

    def __call__(self) -> AbstractContextManager[Agent]:
        @contextmanager
        def make() -> Iterator[Agent]:
            agent = FakeAgent(self.error)
            self.agents.append(agent)
            yield cast(Agent, agent)

        return make()


PAGE = PageView(
    accession="0001045810-26-000010",
    page=40,
    ticker="NVDA",
    form="10-K",
    filing_date="2026-02-25",
    label="38",
    text="Data Center revenue\n  was up 142%. <script>alert(1)</script>",
    edgar_url="https://www.sec.gov/Archives/edgar/data/1045810/000104581026000010/nvda.htm",
)


def lookup(accession: str, page: int) -> PageView | None:
    return PAGE if (accession, page) == (PAGE.accession, PAGE.page) else None


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(app)
    app.dependency_overrides.clear()


def use(factory: AgentFactory | None = None, pages: PageLookup | None = None) -> None:
    if factory is not None:
        app.dependency_overrides[agent_factory] = lambda: factory
    if pages is not None:
        app.dependency_overrides[page_lookup] = lambda: pages


# /research (v0) and /invocations (AgentCore) share one handler (spec R3).
ROUTES = pytest.mark.parametrize("route", ["/research", "/invocations"])


def test_ping_follows_the_agentcore_contract(client: TestClient) -> None:
    response = client.get("/ping")
    assert response.status_code == 200
    assert response.json() == {"status": "Healthy"}


@ROUTES
def test_research_returns_the_note(client: TestClient, route: str) -> None:
    factory = Factory()
    use(factory)
    response = client.post(route, json={"ticker": "nvda", "question": "How did revenue change?"})
    assert response.status_code == 200
    assert Note.model_validate(response.json()) == NOTE
    assert factory.agents[0].calls == [("nvda", "How did revenue change?")]


@pytest.mark.parametrize(
    "body",
    [
        {"ticker": "TSLA", "question": "Revenue?"},
        {"ticker": "NVDA", "question": "x" * 1001},
        {"ticker": "NVDA", "question": "   "},
    ],
)
@ROUTES
def test_out_of_scope_is_rejected_before_any_agent(
    client: TestClient, body: dict[str, Any], route: str
) -> None:
    factory = Factory()
    use(factory)
    response = client.post(route, json=body)
    assert response.status_code == 422
    assert factory.agents == []


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (ModelOutputError("secret model text"), 502),
        (ModelNotConfigured("secret config text"), 503),
        (DatabaseUnavailable("secret db text"), 503),
        (RuntimeError("secret filing text"), 500),
    ],
)
@ROUTES
def test_errors_map_to_fixed_messages(client: TestClient, error: Exception, status: int, route: str) -> None:
    use(Factory(error))
    response = client.post(route, json={"ticker": "NVDA", "question": "Revenue?"})
    assert response.status_code == status
    assert "secret" not in response.text


def test_each_request_gets_its_own_agent(client: TestClient) -> None:
    factory = Factory()
    use(factory)
    for _ in range(2):
        client.post("/research", json={"ticker": "NVDA", "question": "Revenue?"})
    assert len(factory.agents) == 2
    assert factory.agents[0] is not factory.agents[1]


def test_page_view_escapes_text_marks_excerpt_and_links_edgar(client: TestClient) -> None:
    use(pages=lookup)
    response = client.get(f"/filings/{PAGE.accession}/pages/40", params={"excerpt": "revenue was UP 142%"})
    assert response.status_code == 200
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text
    assert "<mark id='excerpt'>revenue\n  was up 142%</mark>" in response.text
    assert PAGE.edgar_url in response.text
    assert "printed page 38" in response.text


def test_page_view_unknown_page_is_404(client: TestClient) -> None:
    use(pages=lookup)
    assert client.get(f"/filings/{PAGE.accession}/pages/41").status_code == 404


def test_page_view_database_down_is_503(client: TestClient) -> None:
    def down(accession: str, page: int) -> PageView | None:
        raise DatabaseUnavailable("db")

    use(pages=down)
    assert client.get(f"/filings/{PAGE.accession}/pages/40").status_code == 503


def test_highlight_without_match_is_plain_escaped_text() -> None:
    assert highlight("a <b> c", "missing") == "a &lt;b&gt; c"
    assert highlight("a <b> c", "") == "a &lt;b&gt; c"
    assert highlight("a <b> c", "<B>") == "a <mark id='excerpt'>&lt;b&gt;</mark> c"


def test_index_page_renders_text_only(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert 'id="ticker"' in response.text
    assert "innerHTML" not in (STATIC / "index.html").read_text(encoding="utf-8")


def test_logs_carry_no_question_filing_or_model_text(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    use(Factory(RuntimeError("secret filing text")), pages=lookup)
    client.post("/research", json={"ticker": "NVDA", "question": "secret question"})
    client.get(f"/filings/{PAGE.accession}/pages/40", params={"excerpt": "secret excerpt"})
    assert "research failed error=RuntimeError" in caplog.text
    assert "path=page status=200" in caplog.text
    assert not [r for r in caplog.records if r.exc_info]  # no traceback logged
    app_lines = [r.getMessage() for r in caplog.records if r.name.startswith("app.")]  # not the test client
    assert not [line for line in app_lines if "secret" in line]


def test_startup_starts_the_supabase_check(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from app import supabase

    ran = threading.Event()
    monkeypatch.setattr(supabase, "check_configured", ran.set)
    with TestClient(app) as started:  # runs the lifespan
        assert started.get("/ping").status_code == 200
    assert ran.wait(timeout=5)


@ROUTES
def test_googl_is_accepted_as_an_alias(client: TestClient, route: str) -> None:
    factory = Factory()
    use(factory)
    response = client.post(route, json={"ticker": "GOOGL", "question": "How did revenue change?"})
    assert response.status_code == 200


# --- schema version 2: chat over server-sent events (V1 chat spec R1-R4) ---

CID = "conv-" + "d" * 32


def chat_body(**over: Any) -> dict[str, Any]:
    return {"schema_version": 2, "conversation_id": CID, "message": "NVIDIA revenue?"} | over


def sse(response: Any) -> list[dict[str, Any]]:
    chunks = [c for c in response.text.split("\n\n") if c]
    assert all(c.startswith("data: ") for c in chunks)
    return [json.loads(c.removeprefix("data: ")) for c in chunks]


def test_chat_turn_streams_events_as_sse(client: TestClient) -> None:
    factory = Factory()
    use(factory)
    app.dependency_overrides[chat_memory] = lambda: lambda: object()
    response = client.post("/invocations", json=chat_body())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert sse(response) == CHAT_EVENTS
    assert factory.agents[0].calls == [(CID, "NVIDIA revenue?")]


@pytest.mark.parametrize(
    "body",
    [
        chat_body(conversation_id="short"),
        chat_body(conversation_id="-" + "a" * 40),
        chat_body(conversation_id="a" * 40 + "!"),
        chat_body(conversation_id="a" * 101),
        chat_body(message="   "),
        chat_body(message="x" * 1001),
        chat_body(extra="field"),
        {"schema_version": 3, "ticker": "NVDA", "question": "Revenue?"},
        {"schema_version": 2, "ticker": "NVDA", "question": "Revenue?"},
        chat_body(schema_version=2.0),
        chat_body(schema_version=True),
        {"schema_version": "1", "ticker": "NVDA", "question": "Revenue?"},
        {"schema_version": None, "ticker": "NVDA", "question": "Revenue?"},
    ],
)
def test_invalid_chat_requests_get_422_before_any_agent(client: TestClient, body: dict[str, Any]) -> None:
    factory = Factory()
    use(factory)
    app.dependency_overrides[chat_memory] = lambda: lambda: object()
    assert client.post("/invocations", json=body).status_code == 422
    assert factory.agents == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (ModelOutputError("secret model text"), 502),
        (ModelNotConfigured("x"), 503),
        (DatabaseUnavailable("x"), 503),
        (RuntimeError("secret"), 500),
    ],
)
def test_a_failure_mid_stream_becomes_one_error_event(
    client: TestClient, error: Exception, code: int
) -> None:
    use(Factory(error))
    app.dependency_overrides[chat_memory] = lambda: lambda: object()
    response = client.post("/invocations", json=chat_body())
    assert response.status_code == 200
    events = sse(response)
    assert [e["type"] for e in events] == ["status", "error"]
    assert events[-1]["code"] == code
    assert "secret" not in response.text


def test_schema_version_1_is_still_answered_as_json(client: TestClient) -> None:
    use(Factory())
    response = client.post(
        "/invocations", json={"schema_version": 1, "ticker": "NVDA", "question": "Revenue?"}
    )
    assert response.status_code == 200
    assert Note.model_validate(response.json()) == NOTE


@pytest.mark.parametrize(("body", "field"), [({"ticker": "NVDA"}, "question"), ({}, "ticker")])
def test_schema_version_1_422_keeps_fastapis_body_location(
    client: TestClient, body: dict[str, Any], field: str
) -> None:
    use(Factory())
    response = client.post("/invocations", json=body)
    assert response.status_code == 422
    assert ["body", field] in [e["loc"] for e in response.json()["detail"]]


def test_schema_version_1_never_touches_chat_memory(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> Any:
        raise RuntimeError("memory unavailable")

    monkeypatch.setattr(api, "get_memory", broken)
    api._memory.cache_clear()
    use(Factory())
    assert client.post("/invocations", json={"ticker": "NVDA", "question": "Revenue?"}).status_code == 200
    api._memory.cache_clear()


def test_chat_log_line_carries_no_message_text(client: TestClient, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app.api")
    use(Factory())
    app.dependency_overrides[chat_memory] = lambda: lambda: object()
    client.post("/invocations", json=chat_body(message="NVIDIA secret question"))
    assert "chat=" in caplog.text and "secret" not in caplog.text


def test_a_malformed_chat_body_gets_422_even_when_memory_is_unavailable(client: TestClient) -> None:
    def broken() -> Any:
        raise RuntimeError("memory unavailable")

    use(Factory())
    app.dependency_overrides[chat_memory] = lambda: broken
    assert client.post("/invocations", json=chat_body(conversation_id="short")).status_code == 422


# --- schema version 3 (XBRL spec R1) ---


def test_schema_version_3_streams_the_v3_turn(client: TestClient) -> None:
    factory = Factory()
    use(factory)
    app.dependency_overrides[chat_memory] = lambda: lambda: object()
    response = client.post("/invocations", json=chat_body(schema_version=3, message="Tesla revenue?"))
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    assert sse(response)[-1]["tickers"] == ["TSLA"]
    assert factory.agents[0].calls == [("v3", "Tesla revenue?")]


@pytest.mark.parametrize(
    "body",
    [
        chat_body(schema_version=3, conversation_id="short"),
        chat_body(schema_version=3, message=" "),
        chat_body(schema_version=3, extra=1),
        chat_body(schema_version=4),
        chat_body(schema_version=3.0),
    ],
)
def test_invalid_v3_requests_get_422(client: TestClient, body: dict[str, Any]) -> None:
    factory = Factory()
    use(factory)
    assert client.post("/invocations", json=body).status_code == 422
    assert factory.agents == []


@pytest.mark.parametrize(
    "error, code",
    [
        (SecUnavailable("down"), 503),
        (SecNotConfigured("unset"), 503),
        (ModelOutputError("bad"), 502),
    ],
)
def test_v3_failure_mid_stream_is_an_error_event(client: TestClient, error: Exception, code: int) -> None:
    use(Factory(error))
    app.dependency_overrides[chat_memory] = lambda: lambda: object()
    events = sse(client.post("/invocations", json=chat_body(schema_version=3)))
    assert events[-1]["type"] == "error" and events[-1]["code"] == code


def test_page_lookup_never_reads_the_database_for_other_companies(monkeypatch: pytest.MonkeyPatch) -> None:
    class NoConn:
        def execute(self, *a: Any) -> Any:
            raise AssertionError("database read")

    monkeypatch.setattr(api, "stored_if_loaded", lambda: None)
    assert api._pages(cast(Any, NoConn()), 1318605, "0001628280-26-000001") is None  # Tesla


def test_ingested_ciks_match_the_ingested_tickers() -> None:
    """R20 page citations: the CIK list the API uses comes from the same place as `make fetch`'s tickers."""
    from app.edgar import CIKS, TICKERS

    assert set(CIKS) == set(TICKERS)
    assert api.INGESTED_CIKS == frozenset(CIKS.values())


def test_chat_page_is_served(client: TestClient) -> None:
    response = client.get("/chat")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    page = response.text
    assert "/invocations" in page and "schema_version" in page
    assert "https://www.sec.gov/" in page  # links are limited to SEC and this app's pages
    assert "innerHTML" not in page  # every string is set as text
