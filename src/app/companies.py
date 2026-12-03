"""Every SEC filer with a ticker, and which of them a chat message is about (XBRL spec R5-R8). Code only.

The registry comes from SEC's company_tickers.json (10,348 tickers for 7,956 companies, measured 2026-12-03),
kept for REGISTRY_SECONDS per process. A company is one CIK; its first ticker in SEC's list is the main one.

The model only proposes mentions (`TurnPlan.companies`); code accepts a mention only if it is written in the
message or the earlier turns (S10), then resolves it: exact ticker written in upper case, the alias table,
the normalised SEC title, or a title prefix that fits exactly one company.
"""

import logging
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from app.company import REPLY_FILLER, Clarify
from app.sec import TICKERS_URL, SecClient, TickerRow

log = logging.getLogger(__name__)

REGISTRY_SECONDS = 24 * 3600
RETRY_SECONDS = 600  # after a failed refresh, while the old registry is kept
MAX_COMPANIES = 2  # per turn: one company, or a comparison of two (R7)
MAX_CHOICES = 5  # companies listed in an ambiguity clarify (R6)
MAX_SHOWN = 60  # characters of an SEC title shown in text
MIN_WORDS_MATCH = 4  # a name found as whole words inside a title must be at least this long
MIN_PREFIX = 3  # a shorter name only matches exactly ("on" is not ON Semiconductor)

WHICH_COMPANY = "Which company? Give its name or ticker."
TOO_MANY = "I can compare at most two companies at a time. Which ones?"
NO_MATCH = "No SEC filer matches that name."

# Names people use that SEC titles don't start with (R6 step 2). Keys are normalised names.
ALIASES = {
    "nvidia": "NVDA",
    "advanced micro devices": "AMD",
    "meta": "META",
    "meta platforms": "META",
    "facebook": "META",
    "alphabet": "GOOGL",
    "google": "GOOGL",
    "amazon": "AMZN",
    "amazon web services": "AMZN",
    "aws": "AMZN",
}

_SUFFIXES = frozenset(
    "inc incorporated corp corporation co company ltd limited plc holdings holding group".split()
    + "nv sa ag se llc lp".split()
)
_SHOWN_RE = re.compile(r"[^A-Za-z0-9 .,&'()-]")
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class Company:
    cik: int
    ticker: str  # the main ticker
    title: str  # as SEC writes it
    tickers: tuple[str, ...]

    @property
    def name(self) -> str:
        """The title as shown to users: plain characters only, cut to MAX_SHOWN (SEC data, shown as text)."""
        return _SPACE_RE.sub(" ", _SHOWN_RE.sub(" ", self.title)).strip()[:MAX_SHOWN] or self.ticker


def clean(text: str) -> str:
    return _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", text)).strip()


def normalise_name(name: str) -> str:
    """Case, punctuation, a leading "The" and company suffixes ignored ("Apple Inc." -> "apple")."""
    text = clean(name).casefold().replace("&", " and ")
    text = re.sub(r"/[a-z]{2}/", " ", text)  # SEC's state marks, e.g. "/DE/"
    text = re.sub(r"[.'’]", "", text)  # "N.V." -> "nv", "McDonald's" -> "mcdonalds"
    words = re.sub(r"[^\w]+", " ", text).split()
    if words and words[0] == "the":
        words = words[1:]
    while len(words) > 1 and words[-1] in _SUFFIXES:
        words = words[:-1]
    return " ".join(words)


def _ticker_key(text: str) -> str:
    return clean(text).lstrip("$").replace(".", "-").upper()


class Registry:
    def __init__(self, rows: Iterable[TickerRow]) -> None:
        by_cik: dict[int, list[TickerRow]] = {}
        for row in rows:
            by_cik.setdefault(row.cik_str, []).append(row)
        self._by_ticker: dict[str, Company] = {}
        self._by_name: dict[str, list[Company]] = {}
        for cik, group in by_cik.items():
            company = Company(
                cik, _ticker_key(group[0].ticker), group[0].title, tuple(_ticker_key(r.ticker) for r in group)
            )
            for t in company.tickers:
                self._by_ticker[t] = company
            self._by_name.setdefault(normalise_name(company.title), []).append(company)
        self._names = sorted(self._by_name)
        self._compact: dict[str, list[Company]] = {}
        for name, found in self._by_name.items():
            self._compact.setdefault(name.replace(" ", ""), []).extend(found)

    def __len__(self) -> int:
        return len({c.cik for c in self._by_ticker.values()})

    def ticker(self, ticker: str) -> Company | None:
        return self._by_ticker.get(_ticker_key(ticker))

    def lookup(self, mention: str) -> list[Company]:
        """The companies a mention can mean (R6 steps 1-4, plus spacing and whole-word matches added in the
        build); empty when none."""
        written = clean(mention).lstrip("$")
        if written and written.upper() == written and any(ch.isalpha() for ch in written):
            company = self.ticker(written)
            if company:
                return [company]
        key = normalise_name(mention)
        if not key:
            return []
        if key in ALIASES and (company := self.ticker(ALIASES[key])):
            return [company]
        if key in self._by_name:
            return _unique(self._by_name[key])
        if key.replace(" ", "") in self._compact:  # "Exxon Mobil" -> "ExxonMobil Holdings Corp"
            return _unique(self._compact[key.replace(" ", "")])
        if len(key) < MIN_PREFIX:
            return []
        found = [c for name in self._names if name.startswith(key + " ") for c in self._by_name[name]]
        if found or len(key) < MIN_WORDS_MATCH:
            return _unique(found)
        # Whole words inside a title ("Disney" -> "Walt Disney Co"); several matches become a clarify.
        return _unique(c for name in self._names if f" {key} " in f" {name} " for c in self._by_name[name])


def _unique(companies: Iterable[Company]) -> list[Company]:
    seen: dict[int, Company] = {}
    for c in companies:
        seen.setdefault(c.cik, c)
    return list(seen.values())


class RegistryProvider:
    """The registry for this process, loaded from SEC and refreshed after REGISTRY_SECONDS (R5)."""

    def __init__(self, client: SecClient, clock: Callable[[], float] = time.monotonic) -> None:
        self._client, self._clock = client, clock
        self._lock = threading.Lock()
        self._registry: Registry | None = None
        self._loaded = 0.0

    def get(self) -> Registry:
        with self._lock:
            if self._registry is None or self._clock() - self._loaded > REGISTRY_SECONDS:
                try:
                    raw = self._client.get_json(TICKERS_URL, "tickers")
                    rows = raw.values() if isinstance(raw, dict) else []
                    self._registry = Registry(TickerRow.model_validate(r) for r in rows)
                    self._loaded = self._clock()
                except Exception as exc:
                    if self._registry is None:
                        raise  # nothing held: the turn ends with 503 (R5)
                    # Keep the registry held and try again in RETRY_SECONDS.
                    log.warning("registry refresh failed error=%s", type(exc).__name__)
                    self._loaded = self._clock() - REGISTRY_SECONDS + RETRY_SECONDS
            return self._registry


@dataclass(frozen=True)
class Resolved:
    companies: tuple[Company, ...]  # one or two
    question: str


@dataclass(frozen=True)
class NotCovered:
    text: str  # fixed text


def _visible(mention: str, texts: Sequence[str]) -> bool:
    needle = clean(mention).casefold()
    return bool(needle) and any(needle in clean(t).casefold() for t in texts)


def is_company_reply(message: str, mentions: Sequence[str]) -> bool:
    """True when the message is only the mentions and filler words ("for AMD please")."""
    rest = clean(message).casefold()
    for m in sorted(mentions, key=len, reverse=True):
        rest = rest.replace(clean(m).casefold(), " ")
    return all(w in REPLY_FILLER for w in re.findall(r"\w+", rest))


def choices(companies: Sequence[Company]) -> str:
    listed = "; ".join(f"{c.name} ({c.ticker})" for c in companies[:MAX_CHOICES])
    return f"Which company do you mean: {listed}?"


def resolve(
    registry: Registry,
    mentions: Sequence[str],
    message: str,
    history: Sequence[str],
    focus: Sequence[str],
    pending: str | None,
    question: str,
) -> Resolved | Clarify | NotCovered:
    """The companies and question for this turn (R6-R8).

    `history` holds the earlier turns' texts given to the model; `focus` the tickers of the latest answered
    turn; `pending` the question a clarify left open; `question` the model's standalone question.
    """
    kept = list(dict.fromkeys(m.strip() for m in mentions if _visible(m, [message, *history])))
    found: dict[int, Company] = {}
    for mention in kept:
        candidates = registry.lookup(mention)
        if not candidates:
            return NotCovered(NO_MATCH)
        if len(candidates) > 1:
            return Clarify(choices(candidates), pending or question)
        found.setdefault(candidates[0].cik, candidates[0])
    if len(found) > MAX_COMPANIES:
        return Clarify(TOO_MANY, pending or question)
    if found:
        named_only = pending is not None and is_company_reply(message, kept)
        return Resolved(tuple(found.values()), pending if named_only and pending else question)
    if pending and is_company_reply(message, []):
        return Clarify(WHICH_COMPANY, pending)  # "yes", "ok": not a question, so ask again
    focused = _unique(c for t in focus if (c := registry.ticker(t)))
    if focused:
        return Resolved(tuple(focused[:MAX_COMPANIES]), question)
    return Clarify(WHICH_COMPANY, pending or question)
