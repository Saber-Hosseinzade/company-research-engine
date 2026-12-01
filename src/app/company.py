"""Which covered company a chat message is about (V1 chat spec R6-R8). Code only: no model call (A4).

Names are matched on word boundaries. Company names match in any case; "Meta" only capitalised (so "meta" and
"metadata" don't match) and ticker symbols only in upper case. A message with no company follows the
conversation's focus company; several companies, or none with no focus, get a fixed clarify question.
"""

import re
import unicodedata
from dataclasses import dataclass

from app.edgar import ALIASES, TICKERS
from app.prompts import COMPANY_NAMES

_SPACE_RE = re.compile(r"\s+")


def _words(*names: str, case: bool = False) -> re.Pattern[str]:
    # \b fails before or after a non-word character such as the dot in "Amazon.com", so look at the
    # neighbouring characters instead: no letter or digit may touch the name.
    alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![\w])(?:{alternatives})(?![\w])", 0 if case else re.IGNORECASE)


# Names that match in any case (R6). "Meta" alone is matched only capitalised, with the symbols below.
_NAMES = {
    "NVDA": ("NVIDIA", "Nvidia Corporation"),
    "AMD": ("AMD", "Advanced Micro Devices"),
    "META": ("Meta Platforms", "Facebook"),
    "GOOG": ("Alphabet", "Google"),
    "AMZN": ("Amazon", "Amazon.com", "Amazon Web Services"),
}
assert set(_NAMES) == set(TICKERS)


def _symbols(ticker: str) -> tuple[str, ...]:
    """The ticker and its aliases (GOOGL for GOOG), matched only in upper case."""
    extra = {"META": ("Meta",), "AMZN": ("AWS",)}.get(ticker, ())
    return (ticker, *(a for a, t in ALIASES.items() if t == ticker), *extra)


NAME_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    t: (_words(*_NAMES[t]), _words(*_symbols(t), case=True)) for t in TICKERS
}
# Words that may surround a company in a reply to a clarify ("for AMD please", "I mean NVIDIA", "AMD's").
# Any other word makes the message a new question (R8).
REPLY_FILLER = frozenset(
    "s i mean for please the company about with then first ok okay yes sure".split()
    + "lets let us go start one and or".split()
)

COVERED_NAMES = ", ".join(COMPANY_NAMES[t] for t in TICKERS[:-1]) + f" and {COMPANY_NAMES[TICKERS[-1]]}"
_COVERED = COVERED_NAMES
WHICH_COMPANY = f"Which company do you mean? I can answer from the 10-K filings of {_COVERED}."
ONE_COMPANY = f"I can answer about one company at a time. Which one first? I cover {_COVERED}."


@dataclass(frozen=True)
class Resolved:
    ticker: str
    question: str


@dataclass(frozen=True)
class Clarify:
    text: str  # fixed text, never model output
    pending: str  # the question to answer once the company is known (R8)


def _clean(message: str) -> str:
    return _SPACE_RE.sub(" ", unicodedata.normalize("NFKC", message)).strip()


def companies_in(message: str) -> set[str]:
    """The covered companies a message names (R6)."""
    text = _clean(message)
    return {ticker for ticker, patterns in NAME_PATTERNS.items() if any(p.search(text) for p in patterns)}


def _is_company_reply(message: str) -> bool:
    """True when the message is only company names and filler words ("NVIDIA", "for AMD please")."""
    rest = _clean(message)
    for patterns in NAME_PATTERNS.values():
        for p in patterns:
            rest = p.sub(" ", rest)
    return all(w in REPLY_FILLER for w in re.findall(r"\w+", rest.casefold()))


def resolve(message: str, focus: str | None, pending: str | None) -> Resolved | Clarify:
    """The company and question for this turn, or a clarify question (R7, R8).

    `focus` is the ticker of the conversation's latest answered turn; `pending` the question a previous
    clarify turn left open. A reply that is only a company answers the pending question; a full new
    question replaces it.
    """
    named = companies_in(message)
    focus = focus if focus in TICKERS else None
    if pending and not named and _is_company_reply(message):
        return Clarify(WHICH_COMPANY, pending)  # "yes", "ok": not a question, so ask again (C2)
    if pending and not (named and _is_company_reply(message)) and (named or focus):
        pending = None  # a new question: the user moved on
    if len(named) == 1:
        (ticker,) = named
        return Resolved(ticker, pending or message)
    if len(named) > 1:
        return Clarify(ONE_COMPANY, pending or message)
    if focus:
        return Resolved(focus, message)
    return Clarify(WHICH_COMPANY, pending or message)
