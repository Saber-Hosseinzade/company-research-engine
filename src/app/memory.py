"""Chat memory: the earlier turns of a conversation (V1 chat spec R10), in AgentCore Memory.

Short-term memory only: events per conversation (session = conversation ID) under one constant actor, `chat`,
so no user identity is stored. Each turn is two events, the user's message then the assistant's text; the
assistant event carries metadata: the turn's ticker, its status and, after a clarify, the pending question.
Events expire after 30 days (set on the memory resource in infra/). Logs carry IDs, counts and timings only.
"""

import base64
import logging
import re
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

log = logging.getLogger(__name__)

ACTOR = "chat"
HISTORY_TURNS = 3  # earlier turns given to the planner (R10: the last 6 events)
PAGE_SIZE = 100  # ListEvents maximum
MAX_PAGES = 5
MAX_TEXT = 20_000  # characters per event; longer text is cut (an answer is a few claims)


@dataclass(frozen=True)
class ChatHistory:
    turns: tuple[tuple[str, str], ...] = ()  # (user, assistant), oldest first, at most HISTORY_TURNS
    focus: str | None = None  # ticker of the latest turn that resolved a company
    pending: str | None = None  # question left open by the latest turn, when it was a clarify


class ChatMemory(Protocol):
    def history(self, conversation_id: str) -> ChatHistory: ...

    def record(
        self,
        conversation_id: str,
        user: str,
        assistant: str,
        *,
        ticker: str | None,
        status: str,
        pending: str | None,
    ) -> None: ...


@dataclass(frozen=True)
class _Event:
    at: datetime
    role: str  # USER or ASSISTANT
    text: str
    metadata: Mapping[str, str] = field(default_factory=dict)


def _history(events: Iterable[_Event]) -> ChatHistory:
    # Time order; on a tie (a service keeping coarser timestamps) a turn's question comes before its answer.
    ordered = sorted(events, key=lambda e: (e.at, 0 if e.role == "USER" else 1))
    turns: list[tuple[str, str]] = []
    user: str | None = None
    for e in ordered:
        if e.role == "USER":
            user = e.text  # the latest message before an answer pairs with it
        elif e.role == "ASSISTANT" and user is not None:
            turns.append((user, e.text))
            user = None
    answers = [e for e in ordered if e.role == "ASSISTANT"]
    focus = next((e.metadata["ticker"] for e in reversed(answers) if e.metadata.get("ticker")), None)
    last = answers[-1] if answers else None
    pending = last.metadata.get("pending") if last and last.metadata.get("status") == "clarify" else None
    return ChatHistory(tuple(turns[-HISTORY_TURNS:]), focus, pending or None)


class _Clock:
    """Strictly increasing event times, so a turn's two events and the next turn never share a timestamp."""

    def __init__(self) -> None:
        self._last = datetime.min.replace(tzinfo=UTC)

    def pair(self) -> tuple[datetime, datetime]:
        first = max(datetime.now(UTC), self._last + timedelta(milliseconds=1))
        self._last = first + timedelta(milliseconds=1)
        return first, self._last


def _metadata(ticker: str | None, status: str, pending: str | None) -> dict[str, str]:
    values = {"ticker": ticker, "status": status, "pending": pending}
    return {k: _encode(v) for k, v in values.items() if v}


# AgentCore Memory metadata values: this pattern, at most 256 characters (botocore model for CreateEvent). A
# comparison's "AAPL,MSFT" and a pending question with ? ' , failed with ValidationException (2026-12-03).
_METADATA_RE = re.compile(r"[a-zA-Z0-9\s._:/=+@-]*")
METADATA_MAX = 256
_B64 = "b64:"  # prefix of a value stored base64-encoded (its alphabet fits the pattern)


def _encode(value: str) -> str:
    """The value as is when AgentCore accepts it; otherwise base64, cut on a character to fit."""
    if len(value) <= METADATA_MAX and _METADATA_RE.fullmatch(value) and not value.startswith(_B64):
        return value
    room = (METADATA_MAX - len(_B64)) // 4 * 3  # bytes that encode to the space left
    data = value.encode()[:room].decode(errors="ignore").encode()  # no half character at the cut
    return _B64 + base64.b64encode(data).decode()


def _decode(value: str) -> str:
    if not value.startswith(_B64):
        return value
    try:
        return base64.b64decode(value[len(_B64) :], validate=True).decode()
    except ValueError:
        return ""


class InMemoryChatMemory:
    """Process-local memory: tests and local runs (MEMORY_ID unset)."""

    def __init__(self) -> None:
        self._events: dict[str, list[_Event]] = {}
        self._clock = _Clock()

    def history(self, conversation_id: str) -> ChatHistory:
        return _history(self._events.get(conversation_id, []))

    def record(
        self,
        conversation_id: str,
        user: str,
        assistant: str,
        *,
        ticker: str | None,
        status: str,
        pending: str | None,
    ) -> None:
        asked, answered = self._clock.pair()
        self._events.setdefault(conversation_id, []).extend(
            [
                _Event(asked, "USER", user[:MAX_TEXT]),
                _Event(
                    answered,
                    "ASSISTANT",
                    assistant[:MAX_TEXT],
                    {k: _decode(v) for k, v in _metadata(ticker, status, pending).items()},  # as read back
                ),
            ]
        )


class AgentCoreMemory:
    """AgentCore Memory data plane (boto3 `bedrock-agentcore`): CreateEvent and ListEvents only (R12)."""

    def __init__(self, client: Any, memory_id: str) -> None:
        self.client, self.memory_id = client, memory_id
        self._clock = _Clock()

    def _key(self, conversation_id: str) -> dict[str, str]:
        return {"memoryId": self.memory_id, "actorId": ACTOR, "sessionId": conversation_id}

    def history(self, conversation_id: str) -> ChatHistory:
        from botocore.exceptions import ClientError

        began = time.monotonic()
        events: list[_Event] = []
        token: str | None = None
        for _ in range(MAX_PAGES):
            args: dict[str, Any] = {
                **self._key(conversation_id),
                "includePayloads": True,
                "maxResults": PAGE_SIZE,
            }
            if token:
                args["nextToken"] = token
            try:
                page = self.client.list_events(**args)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                    break  # a new conversation has no session yet
                raise
            events.extend(e for e in map(_parse, page.get("events", [])) if e is not None)
            token = page.get("nextToken")
            if not token:
                break
        if token:
            # ListEvents returns newest first (measured 2026-11-30), so the latest turns are in what was read.
            log.warning("memory read capped conversation=%s events=%d", conversation_id[:12], len(events))
        history = _history(events)
        log.info(
            "memory read conversation=%s events=%d turns=%d seconds=%.2f",
            conversation_id[:12],
            len(events),
            len(history.turns),
            time.monotonic() - began,
        )
        return history

    def record(
        self,
        conversation_id: str,
        user: str,
        assistant: str,
        *,
        ticker: str | None,
        status: str,
        pending: str | None,
    ) -> None:
        began = time.monotonic()
        asked, answered = self._clock.pair()
        for at, role, text, metadata in (
            (asked, "USER", user, {}),
            (answered, "ASSISTANT", assistant, _metadata(ticker, status, pending)),
        ):
            args: dict[str, Any] = {
                **self._key(conversation_id),
                "eventTimestamp": at,
                "payload": [{"conversational": {"content": {"text": text[:MAX_TEXT]}, "role": role}}],
                "clientToken": str(uuid.uuid4()),
            }
            if metadata:
                args["metadata"] = {k: {"stringValue": v} for k, v in metadata.items()}
            self.client.create_event(**args)
        log.info(
            "memory write conversation=%s status=%s seconds=%.2f",
            conversation_id[:12],
            status,
            time.monotonic() - began,
        )


def _parse(event: Mapping[str, Any]) -> _Event | None:
    for item in event.get("payload", []):
        said = item.get("conversational")
        if said:
            metadata = {
                k: _decode(v.get("stringValue", "")) for k, v in (event.get("metadata") or {}).items()
            }
            return _Event(event["eventTimestamp"], said["role"], said["content"]["text"], metadata)
    return None


def agentcore_client(region: str) -> Any:
    """Fails fast: botocore's defaults (60 s timeouts, retries) once held a deployed turn for 300 s."""
    import boto3
    from botocore.config import Config

    config = Config(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "total_max_attempts": 3})
    return boto3.client("bedrock-agentcore", region_name=region, config=config)


def get_memory() -> ChatMemory:
    """AgentCore Memory when MEMORY_ID is set (deployed), otherwise process-local memory."""
    from app.config import get_settings

    settings = get_settings()
    if settings.memory_id:
        return AgentCoreMemory(agentcore_client(settings.aws_region), settings.memory_id)
    return InMemoryChatMemory()


def check(memory: AgentCoreMemory) -> int:
    """`make memory-check`: write one synthetic turn to a new session and read it back."""
    conversation = f"check-{uuid.uuid4().hex}"
    began = time.monotonic()
    memory.record(
        conversation,
        "memory check question",
        "memory check answer",
        ticker="NVDA",
        status="answered",
        pending=None,
    )
    wrote = time.monotonic() - began
    raw = memory.client.list_events(**memory._key(conversation), includePayloads=True, maxResults=PAGE_SIZE)
    stamps = [e["eventTimestamp"] for e in raw.get("events", [])]
    order = (
        "ascending"
        if stamps == sorted(stamps)
        else "descending"
        if stamps == sorted(stamps, reverse=True)
        else "mixed"
    )
    history = memory.history(conversation)
    ok = history.turns == (("memory check question", "memory check answer"),) and history.focus == "NVDA"
    print(
        f"session={conversation} events={len(stamps)} list_order={order} turns={len(history.turns)} "
        f"focus={history.focus} write_seconds={wrote:.2f} total_seconds={time.monotonic() - began:.2f} "
        f"{'OK' if ok else 'FAIL'}"
    )
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    from app.config import get_settings

    args = sys.argv[1:] if argv is None else argv
    settings = get_settings()
    if args != ["--check"] or not settings.memory_id:
        print("usage: MEMORY_ID=<id> python -m app.memory --check", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    return check(AgentCoreMemory(agentcore_client(settings.aws_region), settings.memory_id))


if __name__ == "__main__":
    raise SystemExit(main())
