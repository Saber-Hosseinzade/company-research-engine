"""Chat memory (V1 chat spec R10): AgentCore Memory through a fake boto3 client, and the in-memory fake."""

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.memory import ACTOR, AgentCoreMemory, ChatHistory, ChatMemory, InMemoryChatMemory, agentcore_client

CID = "conv-" + "a" * 32
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
CLARIFY: dict[str, Any] = {"ticker": None, "status": "clarify", "pending": "Compare"}


def said(text: str, role: str) -> list[dict[str, Any]]:
    return [{"conversational": {"content": {"text": text}, "role": role}}]


class FakeAgentCore:
    """Stores events like AgentCore Memory; returns them newest first, `page` at a time."""

    def __init__(self, page: int = 100) -> None:
        self.events: list[dict[str, Any]] = []
        self.created: list[dict[str, Any]] = []
        self.listed: list[dict[str, Any]] = []
        self.page = page

    def create_event(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        self.events.append({**kwargs, "eventId": f"e{len(self.events)}"})
        return {"event": self.events[-1]}

    def list_events(self, **kwargs: Any) -> dict[str, Any]:
        self.listed.append(kwargs)
        mine = [
            e
            for e in self.events
            if (e["memoryId"], e["actorId"], e["sessionId"])
            == (kwargs["memoryId"], kwargs["actorId"], kwargs["sessionId"])
        ]
        if not mine:
            raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "ListEvents")
        mine.sort(key=lambda e: e["eventTimestamp"], reverse=True)
        start = int(kwargs.get("nextToken", 0))
        chunk = mine[start : start + min(self.page, kwargs["maxResults"])]
        more = start + len(chunk) < len(mine)
        return {"events": chunk, **({"nextToken": str(start + len(chunk))} if more else {})}


def memories() -> list[ChatMemory]:
    return [AgentCoreMemory(FakeAgentCore(page=3), "mem-1234567890"), InMemoryChatMemory()]


@pytest.mark.parametrize("memory", memories())
def test_new_conversation_has_no_history(memory: ChatMemory) -> None:
    assert memory.history(CID) == ChatHistory()


@pytest.mark.parametrize("memory", memories())
def test_turns_come_back_in_order_last_three_only(memory: ChatMemory) -> None:
    for i in range(5):
        memory.record(CID, f"q{i}", f"a{i}", ticker="AMD", status="answered", pending=None)
    history = memory.history(CID)
    assert history.turns == (("q2", "a2"), ("q3", "a3"), ("q4", "a4"))
    assert history.focus == "AMD"
    assert history.pending is None


@pytest.mark.parametrize("memory", memories())
def test_focus_is_the_latest_resolved_company_and_survives_a_clarify(memory: ChatMemory) -> None:
    memory.record(CID, "NVIDIA revenue?", "a", ticker="NVDA", status="answered", pending=None)
    memory.record(CID, "AMD capex?", "b", ticker="AMD", status="not_found", pending=None)
    memory.record(
        CID, "Compare Meta and Amazon", "Which one?", ticker=None, status="clarify", pending="Compare"
    )
    history = memory.history(CID)
    assert history.focus == "AMD"
    assert history.pending == "Compare"


@pytest.mark.parametrize("memory", memories())
def test_pending_only_follows_a_clarify(memory: ChatMemory) -> None:
    memory.record(
        CID, "Compare Meta and Amazon", "Which one?", ticker=None, status="clarify", pending="Compare"
    )
    memory.record(CID, "Meta", "answer", ticker="META", status="answered", pending=None)
    assert memory.history(CID).pending is None


@pytest.mark.parametrize("memory", memories())
def test_conversations_are_separate(memory: ChatMemory) -> None:
    memory.record(CID, "q", "a", ticker="AMD", status="answered", pending=None)
    assert memory.history("conv-" + "b" * 32) == ChatHistory()


def test_agentcore_record_writes_user_then_assistant_with_metadata() -> None:
    client = FakeAgentCore()
    AgentCoreMemory(client, "mem-1234567890").record(CID, "Compare Meta and Amazon", "Which one?", **CLARIFY)
    user, assistant = client.created
    for event in (user, assistant):
        assert (event["memoryId"], event["actorId"], event["sessionId"]) == ("mem-1234567890", ACTOR, CID)
        assert event["clientToken"]
    assert user["payload"] == [
        {"conversational": {"content": {"text": "Compare Meta and Amazon"}, "role": "USER"}}
    ]
    assert assistant["payload"] == [
        {"conversational": {"content": {"text": "Which one?"}, "role": "ASSISTANT"}}
    ]
    assert assistant["metadata"] == {
        "status": {"stringValue": "clarify"},
        "pending": {"stringValue": "Compare"},
    }
    assert assistant["eventTimestamp"] > user["eventTimestamp"]
    assert user["clientToken"] != assistant["clientToken"]


def test_agentcore_history_reads_all_pages_with_payloads() -> None:
    client = FakeAgentCore(page=2)
    memory = AgentCoreMemory(client, "mem-1234567890")
    for i in range(3):
        memory.record(CID, f"q{i}", f"a{i}", ticker="AMD", status="answered", pending=None)
    memory.history(CID)
    assert len(client.listed) == 3  # 6 events, 2 per page
    assert all(call["includePayloads"] and call["actorId"] == ACTOR for call in client.listed)


def test_agentcore_history_sorts_events_returned_out_of_order() -> None:
    client = FakeAgentCore()
    # Three USER events stored out of time order, then the ASSISTANT event: the pair uses the latest USER.
    for i, ts in enumerate([T0 + timedelta(seconds=2), T0, T0 + timedelta(seconds=1)]):
        client.events.append(
            {
                "memoryId": "m",
                "actorId": ACTOR,
                "sessionId": CID,
                "eventTimestamp": ts,
                "payload": said(f"t{i}", "USER"),
            }
        )
    client.events.append(
        {
            "memoryId": "m",
            "actorId": ACTOR,
            "sessionId": CID,
            "eventTimestamp": T0 + timedelta(seconds=3),
            "payload": said("answer", "ASSISTANT"),
            "metadata": {"ticker": {"stringValue": "NVDA"}, "status": {"stringValue": "answered"}},
        }
    )
    history = AgentCoreMemory(client, "m").history(CID)
    assert history.turns == (("t0", "answer"),)  # the latest USER before the ASSISTANT event
    assert history.focus == "NVDA"


def test_memory_logs_carry_no_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="app.memory")
    memory = AgentCoreMemory(FakeAgentCore(), "mem-1234567890")
    memory.record(
        CID, "secret question text", "secret answer text", ticker="AMD", status="answered", pending=None
    )
    memory.history(CID)
    assert "secret" not in caplog.text


def test_a_turn_with_tied_timestamps_still_pairs_question_then_answer() -> None:
    # If the service kept only second precision, a turn's two events would tie; newest-first listing
    # would then return the answer before the question.
    client = FakeAgentCore()
    for role, text in (("ASSISTANT", "answer"), ("USER", "question")):
        client.events.append(
            {
                "memoryId": "m",
                "actorId": ACTOR,
                "sessionId": CID,
                "eventTimestamp": T0,
                "payload": said(text, role),
            }
        )
    assert AgentCoreMemory(client, "m").history(CID).turns == (("question", "answer"),)


def test_history_reads_at_most_five_pages(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="app.memory")
    client = FakeAgentCore(page=1)
    memory = AgentCoreMemory(client, "mem-1234567890")
    for i in range(4):
        memory.record(CID, f"q{i}", f"a{i}", ticker="AMD", status="answered", pending=None)
    memory.history(CID)
    assert len(client.listed) == 5  # 8 events, 1 per page, capped
    assert "memory read capped" in caplog.text


def test_two_tickers_round_trip_as_the_focus() -> None:
    """Schema version 3 stores a comparison's tickers comma-separated in the ticker key (XBRL R21)."""
    memory = InMemoryChatMemory()
    memory.record(
        "c" * 40,
        "Compare Tesla and Apple revenue",
        "...",
        ticker="TSLA,AAPL",
        status="answered",
        pending=None,
    )
    assert memory.history("c" * 40).focus == "TSLA,AAPL"


# --- Bugs found on the deployed agent, 2026-12-03 (XBRL feature) ---

METADATA_RE = re.compile(r"[a-zA-Z0-9\s._:/=+@-]*")  # botocore model: CreateEvent metadata stringValue


class StrictAgentCore(FakeAgentCore):
    """Rejects metadata as AgentCore Memory does: the value pattern above, at most 256 characters."""

    def create_event(self, **kwargs: Any) -> dict[str, Any]:
        for value in (kwargs.get("metadata") or {}).values():
            text = value["stringValue"]
            if len(text) > 256 or not METADATA_RE.fullmatch(text):
                raise ClientError({"Error": {"Code": "ValidationException", "Message": "x"}}, "CreateEvent")
        return super().create_event(**kwargs)


def test_two_tickers_and_a_punctuated_pending_question_are_remembered() -> None:
    """Bug A: "AAPL,MSFT" and "What was Apple's revenue, in 2025?" broke CreateEvent (ValidationException)."""
    memory = AgentCoreMemory(StrictAgentCore(), "mem-1234567890")
    memory.record(
        CID, "Compare Apple and Microsoft", "a", ticker="AAPL,MSFT", status="answered", pending=None
    )
    assert memory.history(CID).focus == "AAPL,MSFT"
    pending = 'What was Apple\'s revenue, in 2025? (the "latest" one)'
    memory.record(CID, "revenue?", "Which company?", ticker=None, status="clarify", pending=pending)
    assert memory.history(CID).pending == pending


def test_a_very_long_pending_question_is_kept_cut_not_lost() -> None:
    memory = AgentCoreMemory(StrictAgentCore(), "mem-1234567890")
    pending = "Ünïcode question? " * 40
    memory.record(CID, "q", "Which company?", ticker=None, status="clarify", pending=pending)
    kept = memory.history(CID).pending
    assert kept and pending.startswith(kept) and len(kept) >= 150


def test_agentcore_client_fails_fast() -> None:
    """Bug B: one deployed memory read hung 300 s on botocore's default timeouts and retries."""
    config = agentcore_client("eu-central-1").meta.config
    assert config.connect_timeout <= 5 and config.read_timeout <= 15
    assert config.retries["total_max_attempts"] <= 3  # botocore keeps the total (calls, not retries)
