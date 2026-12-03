"""The only module that calls SEC at question time (XBRL spec R12).

- User-Agent from SEC_USER_AGENT (SEC requires a name and contact); unset: `SecNotConfigured`.
- At most one request per MIN_INTERVAL seconds per process (SEC allows 10 per second; we stay at 5).
- 10 s timeout, RETRIES retries with backoff on 429, 5xx and network errors, then `SecUnavailable`.
- 404 is `SecNotFound` (an ETF or fund has no XBRL figures).
- Bodies are capped at MAX_BYTES (JPMorgan's companyfacts is 8.2 MB, measured 2026-12-03) and parsed into
  Pydantic models by the caller (S10, S11). Logs carry the URL kind, status and timings only.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

log = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
MAX_BYTES = 20_000_000
MIN_INTERVAL = 0.2
TIMEOUT = 10.0
RETRIES = 2
BACKOFF = 1.0  # seconds, doubled per retry


class SecNotConfigured(RuntimeError):
    """SEC_USER_AGENT is not set."""


class SecUnavailable(RuntimeError):
    """SEC did not answer usefully after the retries."""


class SecNotFound(LookupError):
    """SEC answered 404."""


class TickerRow(BaseModel):
    """One row of company_tickers.json."""

    model_config = ConfigDict(extra="ignore")

    cik_str: int
    ticker: str
    title: str


class Fact(BaseModel):
    """One reported value in companyfacts (fields as SEC names them). Dates and the accession number are
    checked here, so a malformed row skips its concept instead of failing later (S10)."""

    model_config = ConfigDict(extra="ignore")

    start: str | None = None  # absent for a balance-sheet date (instant)
    end: str
    val: Decimal
    accn: str = Field(pattern=r"^\d{10}-\d{2}-\d{6}$")  # goes into a sec.gov URL
    fy: int | None = None
    fp: str | None = None
    form: str
    filed: str
    frame: str | None = None

    @field_validator("start", "end", "filed")
    @classmethod
    def _iso_date(cls, value: str | None) -> str | None:
        if value is not None:
            date.fromisoformat(value)  # ValueError: not a date
        return value


class Concept(BaseModel):
    model_config = ConfigDict(extra="ignore")

    label: str | None = None
    units: dict[str, list[Fact]] = {}


class SecClient:
    def __init__(
        self,
        user_agent: str | None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._user_agent = (user_agent or "").strip()
        self._client = httpx.Client(timeout=TIMEOUT, transport=transport, follow_redirects=False)
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._last: float | None = None

    def _wait(self) -> None:
        with self._lock:
            now = self._clock()
            if self._last is not None and now - self._last < MIN_INTERVAL:
                self._sleep(MIN_INTERVAL - (now - self._last))
                now = self._clock()
            self._last = now

    def get_json(self, url: str, kind: str) -> Any:
        """GET a JSON document from SEC. `kind` names it in logs ("tickers", "facts")."""
        if not self._user_agent:
            raise SecNotConfigured("SEC_USER_AGENT is not set")
        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}
        for attempt in range(RETRIES + 1):
            if attempt:
                self._sleep(BACKOFF * 2 ** (attempt - 1))
            self._wait()
            began = time.monotonic()
            try:
                with self._client.stream("GET", url, headers=headers) as response:
                    status = response.status_code
                    if status == 404:
                        log.info("sec kind=%s status=404 seconds=%.2f", kind, time.monotonic() - began)
                        raise SecNotFound(kind)
                    if status == 429 or status >= 500:
                        log.warning("sec kind=%s status=%d attempt=%d", kind, status, attempt + 1)
                        continue
                    if status != 200:
                        log.warning("sec kind=%s status=%d", kind, status)
                        raise SecUnavailable(f"SEC answered {status}")
                    body = _read_capped(response)
            except httpx.HTTPError as exc:
                log.warning("sec kind=%s error=%s attempt=%d", kind, type(exc).__name__, attempt + 1)
                continue
            log.info(
                "sec kind=%s status=200 bytes=%d seconds=%.2f", kind, len(body), time.monotonic() - began
            )
            try:
                return json.loads(body)
            except ValueError:
                raise SecUnavailable("SEC answered with invalid JSON") from None
        raise SecUnavailable("SEC not reachable after retries")


def _read_capped(response: httpx.Response) -> bytes:
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        raise SecUnavailable("SEC response too large")
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > MAX_BYTES:
            raise SecUnavailable("SEC response too large")
        chunks.append(chunk)
    return b"".join(chunks)


_client: SecClient | None = None
_client_lock = threading.Lock()


def get_sec_client() -> SecClient:
    """The process-wide client, so the rate limit holds across requests."""
    global _client
    with _client_lock:
        if _client is None:
            from app.config import get_settings

            _client = SecClient(get_settings().sec_user_agent)
        return _client
