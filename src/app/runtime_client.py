"""Call the deployed agent on AgentCore Runtime (`InvokeAgentRuntime`, SigV4) (AgentCore spec R16, R19).

`RuntimeAnswerer` is the eval's remote answerer: one runtime session per eval run, each reply parsed as
`Note` (S11: a reply that is not a valid note is an error, never trusted). `make invoke` uses `main`.
`chat_stream` sends a schema version 2 chat turn and reads its server-sent events; `make chat-smoke` runs the
V1 chat spec R15 script against the deployed agent.
"""

import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

from app.eval_v0 import AnswerResult
from app.note import Note

READ_TIMEOUT = 300  # seconds; a cold first request (runtime start plus Aurora resume) can take ~45 s


class RemoteError(RuntimeError):
    pass


def runtime_client(region: str) -> Any:
    import boto3
    from botocore.config import Config

    config = Config(read_timeout=READ_TIMEOUT, retries={"mode": "standard", "max_attempts": 2})
    return boto3.client("bedrock-agentcore", region_name=region, config=config)


def session_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"  # AgentCore needs at least 33 characters


class RuntimeAnswerer:
    def __init__(self, client: Any, runtime_arn: str, session: str | None = None) -> None:
        self.client, self.runtime_arn = client, runtime_arn
        self.session = session or session_id("eval")

    def note(self, ticker: str, question: str) -> Note:
        response = self.client.invoke_agent_runtime(
            agentRuntimeArn=self.runtime_arn,
            runtimeSessionId=self.session,
            payload=json.dumps({"ticker": ticker, "question": question}).encode(),
            contentType="application/json",
            accept="application/json",
        )
        status = int(response.get("statusCode", 200))
        if status != 200:
            raise RemoteError(f"runtime answered HTTP {status}")
        return Note.model_validate_json(response["response"].read())

    def answer(self, ticker: str, question: str) -> AnswerResult:
        note = self.note(ticker, question)
        return AnswerResult(note, retrieved=note.run.retrieved if note.run else [])


@dataclass
class ChatResult:
    events: list[dict[str, Any]]
    first_event_seconds: float
    done_seconds: float


def chat_stream(
    client: Any, runtime_arn: str, conversation_id: str, message: str, schema_version: int = 2
) -> ChatResult:
    """One chat turn, schema version 2 or 3 (V1 chat spec R1-R3, XBRL spec R1); the runtime session is the
    conversation."""
    from botocore.exceptions import ClientError

    began = time.monotonic()
    payload = {"schema_version": schema_version, "conversation_id": conversation_id, "message": message}
    try:
        response = client.invoke_agent_runtime(
            agentRuntimeArn=runtime_arn,
            runtimeSessionId=conversation_id,
            payload=json.dumps(payload).encode(),
            contentType="application/json",
            accept="text/event-stream",
        )
    except ClientError as exc:  # a container 4xx/5xx arrives as RuntimeClientError (measured for 422)
        raise RemoteError(f"runtime error: {exc.response.get('Error', {}).get('Code', 'unknown')}") from None
    status = int(response.get("statusCode", 200))
    if status != 200:
        raise RemoteError(f"runtime answered HTTP {status}")
    events: list[dict[str, Any]] = []
    first = done = 0.0
    # chunk_size=1: botocore's default (1,024 bytes) would hold small events back until 1 KB had arrived.
    for line in response["response"].iter_lines(chunk_size=1):
        text = line.decode() if isinstance(line, bytes) else line
        if not text.startswith("data:"):
            continue  # blank separators and keep-alives
        events.append(json.loads(text.removeprefix("data:").strip()))
        now = time.monotonic() - began
        first = first or now
        if events[-1].get("type") in ("done", "error"):
            done = now
    return ChatResult(events, first, done or time.monotonic() - began)


# V1 chat spec R15: a follow-up that needs memory, a company switch, a clarify and its answer.
SMOKE_TURNS: list[tuple[str, str]] = [
    ("What was NVIDIA's total revenue in fiscal 2026?", "NVDA"),
    ("And the year before?", "NVDA"),
    ("What about AMD?", "AMD"),
    ("Compare Meta and Amazon", "clarify"),
    ("Meta", "META"),
]


def check_turn(events: list[dict[str, Any]], expected: str) -> str | None:
    """None when the turn is right; otherwise what is wrong. Answered and not_found both pass (R15)."""
    errors = [e for e in events if e.get("type") == "error"]
    if errors:
        return f"error event {errors[0].get('code')}"
    done = next((e for e in events if e.get("type") == "done"), None)
    if done is None:
        return "no done event"
    if expected == "clarify":
        return None if done.get("status") == "clarify" else f"expected clarify, got {done.get('status')}"
    if done.get("status") == "clarify":
        return f"unexpected clarify (expected {expected})"
    return None if done.get("ticker") == expected else f"ticker {done.get('ticker')}, expected {expected}"


def chat_smoke(client: Any, runtime_arn: str) -> int:
    conversation = session_id("smoke")
    failures = 0
    total_cost = 0.0
    for i, (message, expected) in enumerate(SMOKE_TURNS, 1):
        result = chat_stream(client, runtime_arn, conversation, message)
        done = next((e for e in result.events if e.get("type") == "done"), {})
        cost = float((done.get("run") or {}).get("cost") or 0.0)
        total_cost += cost
        problem = check_turn(result.events, expected)
        failures += problem is not None
        claims = sum(e.get("type") == "claim" for e in result.events)
        verdict = "OK" if problem is None else f"FAIL: {problem}"
        statuses = sum(e.get("type") == "status" for e in result.events)
        print(
            f"turn={i} expected={expected} status={done.get('status')} ticker={done.get('ticker')} "
            f"claims={claims} status_events={statuses} first_event={result.first_event_seconds:.1f}s "
            f"done={result.done_seconds:.1f}s cost=${cost:.4f} {verdict}"
        )
    print(
        f"conversation={conversation[:14]} turns={len(SMOKE_TURNS)} failures={failures} "
        f"cost=${total_cost:.4f}"
    )
    return 1 if failures else 0


# XBRL spec, Evaluation: a figure question outside the five, a follow-up from memory, a comparison, a text
# question about a company whose filings are not loaded, and an ETF without XBRL figures.
# (message, expected status, expected tickers); "answered" also accepts not_found (wiring, not quality).
SMOKE_TURNS_V3: list[tuple[str, str, str]] = [
    ("What was Tesla's revenue in fiscal 2025?", "answered", "TSLA"),
    ("And the year before?", "answered", "TSLA"),
    ("Compare Apple and Microsoft net income in their latest fiscal year", "answered", "AAPL,MSFT"),
    ("What are Tesla's main risk factors?", "not_covered", "TSLA"),
    ("What was SPY's revenue last year?", "not_found", "SPY"),
]


def check_turn_v3(events: list[dict[str, Any]], status: str, tickers: str) -> str | None:
    errors = [e for e in events if e.get("type") == "error"]
    if errors:
        return f"error event {errors[0].get('code')}"
    done = next((e for e in events if e.get("type") == "done"), None)
    if done is None:
        return "no done event"
    allowed = {"answered", "not_found"} if status == "answered" else {status}
    if done.get("status") not in allowed:
        return f"status {done.get('status')}, expected {status}"
    got = ",".join(done.get("tickers") or [])
    return None if got == tickers else f"tickers {got or '-'}, expected {tickers}"


def chat_smoke_v3(client: Any, runtime_arn: str) -> int:
    conversation = session_id("smoke3")
    failures, total_cost = 0, 0.0
    for i, (message, status, tickers) in enumerate(SMOKE_TURNS_V3, 1):
        result = chat_stream(client, runtime_arn, conversation, message, schema_version=3)
        done = next((e for e in result.events if e.get("type") == "done"), {})
        cost = float((done.get("run") or {}).get("cost") or 0.0)
        total_cost += cost
        problem = check_turn_v3(result.events, status, tickers)
        failures += problem is not None
        claims = sum(e.get("type") == "claim" for e in result.events)
        print(
            f"turn={i} expected={status} {tickers} status={done.get('status')} "
            f"tickers={','.join(done.get('tickers') or []) or '-'} claims={claims} "
            f"first_event={result.first_event_seconds:.1f}s done={result.done_seconds:.1f}s cost=${cost:.4f} "
            f"{'OK' if problem is None else 'FAIL: ' + problem}"
        )
    print(
        f"conversation={conversation[:15]} turns={len(SMOKE_TURNS_V3)} failures={failures} "
        f"cost=${total_cost:.4f}"
    )
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    from app.config import get_settings

    parser = argparse.ArgumentParser(description="Ask the deployed agent one question.")
    parser.add_argument("--runtime-arn", required=True)
    parser.add_argument("--chat-smoke", action="store_true", help="run the V1 chat smoke conversation")
    parser.add_argument(
        "--chat-smoke-v3", action="store_true", help="run the schema version 3 smoke conversation"
    )
    parser.add_argument("ticker", nargs="?")
    parser.add_argument("question", nargs="?")
    args = parser.parse_args(argv)
    if args.chat_smoke:
        return chat_smoke(runtime_client(get_settings().aws_region), args.runtime_arn)
    if args.chat_smoke_v3:
        return chat_smoke_v3(runtime_client(get_settings().aws_region), args.runtime_arn)
    if not (args.ticker and args.question):
        parser.error("ticker and question are required without --chat-smoke")
    answerer = RuntimeAnswerer(
        runtime_client(get_settings().aws_region), args.runtime_arn, session_id("invoke")
    )
    began = time.monotonic()
    note = answerer.note(args.ticker, args.question)
    print(note.model_dump_json(indent=1))
    print(f"seconds={time.monotonic() - began:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
