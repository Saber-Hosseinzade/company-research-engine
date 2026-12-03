"""The SEC client (XBRL spec R12): offline, with an httpx mock transport (A10)."""

import json
from collections.abc import Callable

import httpx
import pytest

from app import sec
from app.sec import SecClient, SecNotConfigured, SecNotFound, SecUnavailable


class Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds


AGENT = "test-client test@example.com"
Handler = Callable[[httpx.Request], httpx.Response]


def client(handler: Handler, clock: Clock | None = None, agent: str | None = AGENT) -> SecClient:
    clock = clock or Clock()
    return SecClient(agent, transport=httpx.MockTransport(handler), clock=clock, sleep=clock.sleep)


def test_sends_user_agent_and_parses_json() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": 1})

    assert client(handler).get_json("https://data.sec.gov/x.json", "facts") == {"ok": 1}
    assert seen[0].headers["User-Agent"] == "test-client test@example.com"


def test_missing_user_agent_makes_no_request() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={})

    with pytest.raises(SecNotConfigured):
        client(handler, agent="  ").get_json("https://data.sec.gov/x.json", "facts")
    assert calls == []


def test_404_is_not_found_without_retry() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404)

    with pytest.raises(SecNotFound):
        client(handler).get_json("https://data.sec.gov/x.json", "facts")
    assert len(calls) == 1


@pytest.mark.parametrize("status", [429, 500, 503])
def test_retries_then_succeeds(status: int) -> None:
    answers = [httpx.Response(status), httpx.Response(200, json=[1])]
    clock = Clock()
    got = client(lambda r: answers.pop(0), clock).get_json("https://data.sec.gov/x.json", "facts")
    assert got == [1]
    assert sec.BACKOFF in clock.slept


def test_gives_up_after_retries() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectTimeout("slow")

    with pytest.raises(SecUnavailable):
        client(handler).get_json("https://data.sec.gov/x.json", "facts")
    assert len(calls) == sec.RETRIES + 1


def test_other_status_is_unavailable() -> None:
    with pytest.raises(SecUnavailable, match="403"):
        client(lambda r: httpx.Response(403)).get_json("https://data.sec.gov/x.json", "facts")


def test_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sec, "MAX_BYTES", 10)
    body = json.dumps({"x": "y" * 50}).encode()
    with pytest.raises(SecUnavailable, match="too large"):
        client(lambda r: httpx.Response(200, content=body)).get_json("https://data.sec.gov/x.json", "facts")


def test_invalid_json_is_unavailable() -> None:
    with pytest.raises(SecUnavailable, match="invalid JSON"):
        client(lambda r: httpx.Response(200, content=b"<html>")).get_json(
            "https://data.sec.gov/x.json", "facts"
        )


def test_rate_limit_spaces_requests() -> None:
    clock = Clock()
    c = client(lambda r: httpx.Response(200, json={}), clock)
    c.get_json("https://data.sec.gov/a.json", "facts")
    c.get_json("https://data.sec.gov/b.json", "facts")
    assert clock.slept == [sec.MIN_INTERVAL]
