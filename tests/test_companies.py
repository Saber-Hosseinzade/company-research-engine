"""Company registry and mention resolution (XBRL spec R5-R8): code only, synthetic ticker list (A10)."""

import json
from pathlib import Path
from typing import Any

import pytest

from app.companies import (
    NO_MATCH,
    TOO_MANY,
    WHICH_COMPANY,
    NotCovered,
    Registry,
    RegistryProvider,
    Resolved,
    normalise_name,
    resolve,
)
from app.company import Clarify
from app.sec import TickerRow

ROWS = json.loads((Path(__file__).parent / "fixtures" / "company_tickers.json").read_text())


@pytest.fixture
def registry() -> Registry:
    return Registry(TickerRow.model_validate(r) for r in ROWS.values())


def tickers(result: Any) -> tuple[str, ...]:
    assert isinstance(result, Resolved), result
    return tuple(c.ticker for c in result.companies)


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Apple Inc.", "apple"),
        ("The Walt Disney Company", "walt disney"),
        ("Meta Platforms, Inc.", "meta platforms"),
        ("ASML Holding N.V.", "asml"),
        ("AMAZON COM INC", "amazon com"),
        ("Johnson & Johnson", "johnson and johnson"),
        ("TESLA INC /DE/", "tesla"),
        ("McDonald’s Corporation", "mcdonalds"),
        ("Group", "group"),
    ],
)
def test_normalise_name(name: str, expected: str) -> None:
    assert normalise_name(name) == expected


def test_one_company_per_cik_with_all_tickers(registry: Registry) -> None:
    assert len(registry) == 17  # 19 tickers, 17 companies
    brk = registry.ticker("BRK.B")
    assert brk is not None and brk.tickers == ("BRK-B", "BRK-A") and brk.ticker == "BRK-B"
    assert registry.ticker("goog") == registry.ticker("GOOGL")


@pytest.mark.parametrize(
    "mention, expected",
    [
        ("TSLA", ["TSLA"]),
        ("$AAPL", ["AAPL"]),
        ("Apple", ["AAPL"]),
        ("apple inc", ["AAPL"]),
        ("Tesla", ["TSLA"]),
        ("Google", ["GOOGL"]),
        ("Facebook", ["META"]),
        ("AWS", ["AMZN"]),
        ("Amazon", ["AMZN"]),
        ("Berkshire", ["BRK-B"]),
        ("ON", ["ON"]),
        ("Taiwan Semiconductor", ["TSM"]),
        ("Golden Arch", ["GLDA", "GLDB"]),
        ("McDonald's", ["MCD"]),
        ("Exxon Mobil", ["XOM"]),
        ("Disney", ["DIS"]),
        ("Arch", ["GLDA", "GLDB"]),
        ("Hat", []),
        ("tsla", []),
        ("on", []),
        ("Rivian", []),
    ],
)
def test_lookup(registry: Registry, mention: str, expected: list[str]) -> None:
    assert sorted(c.ticker for c in registry.lookup(mention)) == expected


def test_shown_name_is_plain_and_short(registry: Registry) -> None:
    spy = registry.ticker("SPY")
    assert spy is not None and spy.name == "SPDR S&P 500 ETF TRUST"


def run(registry: Registry, mentions: list[str], message: str, **kw: Any) -> Any:
    return resolve(
        registry,
        mentions,
        message,
        kw.get("history", []),
        kw.get("focus", []),
        kw.get("pending"),
        kw.get("question", message),
    )


def test_one_and_two_companies(registry: Registry) -> None:
    assert tickers(run(registry, ["Apple"], "Apple revenue?")) == ("AAPL",)
    assert tickers(run(registry, ["Tesla", "Apple"], "Compare Tesla and Apple")) == ("TSLA", "AAPL")


def test_a_mention_not_in_the_text_is_ignored(registry: Registry) -> None:
    # The model named a company the user never wrote: no company, no focus -> clarify.
    result = run(registry, ["Apple"], "What was revenue?")
    assert result == Clarify(WHICH_COMPANY, "What was revenue?")


def test_a_mention_from_earlier_turns_counts(registry: Registry) -> None:
    result = run(registry, ["Tesla"], "and the year before?", history=["Tesla revenue 2025?", "..."])
    assert tickers(result) == ("TSLA",)


def test_unknown_company_is_not_covered(registry: Registry) -> None:
    assert run(registry, ["Rivian"], "Rivian revenue?") == NotCovered(NO_MATCH)


def test_ambiguous_name_lists_choices(registry: Registry) -> None:
    result = run(registry, ["Golden Arch"], "Golden Arch revenue?")
    assert isinstance(result, Clarify)
    assert "Golden Arch Holdings Inc. (GLDA)" in result.text and "(GLDB)" in result.text
    assert result.pending == "Golden Arch revenue?"


def test_more_than_two_companies(registry: Registry) -> None:
    result = run(registry, ["Apple", "Tesla", "NVDA"], "Apple, Tesla and NVDA revenue")
    assert result == Clarify(TOO_MANY, "Apple, Tesla and NVDA revenue")


def test_focus_and_no_focus(registry: Registry) -> None:
    assert tickers(run(registry, [], "and net income?", focus=["TSLA", "AAPL"])) == ("TSLA", "AAPL")
    assert run(registry, [], "net income?", focus=["XXXX"]) == Clarify(WHICH_COMPANY, "net income?")


def test_company_only_reply_answers_the_pending_question(registry: Registry) -> None:
    result = run(registry, ["Tesla"], "Tesla please", pending="What was revenue in 2025?", question="Tesla?")
    assert isinstance(result, Resolved) and result.question == "What was revenue in 2025?"


def test_a_new_question_replaces_the_pending_one(registry: Registry) -> None:
    result = run(
        registry, ["Tesla"], "Tesla net income 2024", pending="revenue?", question="Tesla net income 2024"
    )
    assert isinstance(result, Resolved) and result.question == "Tesla net income 2024"


def test_yes_after_clarify_asks_again(registry: Registry) -> None:
    assert run(registry, [], "yes", pending="revenue?", focus=["TSLA"]) == Clarify(WHICH_COMPANY, "revenue?")


class FakeSec:
    def __init__(self) -> None:
        self.calls = 0

    def get_json(self, url: str, kind: str) -> Any:
        self.calls += 1
        return ROWS


def test_provider_caches_for_a_day() -> None:
    now = [0.0]
    fake = FakeSec()
    provider = RegistryProvider(fake, clock=lambda: now[0])  # type: ignore[arg-type]
    provider.get()
    now[0] = 3600.0
    provider.get()
    assert fake.calls == 1
    now[0] = 24 * 3600 + 1.0
    provider.get()
    assert fake.calls == 2


def test_provider_keeps_the_registry_when_a_refresh_fails() -> None:
    """R5: 503 only when no registry is held; a failed daily refresh keeps the one in memory."""
    from app.sec import SecUnavailable

    now = [0.0]
    fake = FakeSec()
    provider = RegistryProvider(fake, clock=lambda: now[0])  # type: ignore[arg-type]
    held = provider.get()

    def down(url: str, kind: str) -> Any:
        raise SecUnavailable("down")

    fake.get_json = down  # type: ignore[method-assign]
    now[0] = 24 * 3600 + 1.0
    assert provider.get() is held
