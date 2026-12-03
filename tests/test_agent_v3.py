"""Schema version 3 chat turns (XBRL spec R1-R3, R9-R11, R18-R22): fake model, synthetic SEC data (A10)."""

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from test_agent import GOOD, FakeRetriever, fixture_filing
from test_xbrl import FakeSec

from app.agent import ADVICE_TEXT, NOT_LOADED_TEXT, ONE_COMPANY_TEXT, Agent
from app.companies import NO_MATCH, WHICH_COMPANY, Registry
from app.draft import Draft
from app.llm import ChatUsage, ModelOutputError
from app.memory import InMemoryChatMemory
from app.sec import TickerRow
from app.turn import TurnPlan
from app.validate import FileSources
from app.xbrl import FactsCache, Figures

CID = "chat-" + "a" * 32
ROWS = json.loads((Path(__file__).parent / "fixtures" / "company_tickers.json").read_text())
# The registry fixture with the synthetic SEC companies of test_xbrl added (CIK 1: ACME, 2: WIDE).
REGISTRY = Registry(
    [TickerRow.model_validate(r) for r in ROWS.values()]
    + [
        TickerRow(cik_str=1, ticker="ACME", title="Acme Corp"),
        TickerRow(cik_str=2, ticker="WIDE", title="Wide Year Inc"),
        TickerRow(cik_str=3, ticker="IFRS", title="Foreign Co"),
    ]
)


def plan(**kw: Any) -> TurnPlan:
    base: dict[str, Any] = {"standalone_question": kw.pop("q", "Question?"), "kind": "figures"}
    return TurnPlan.model_validate(base | kw)


class FakeChat:
    model = "fake-chat"

    def __init__(self, plans: list[TurnPlan | Exception], drafts: list[Draft] | None = None) -> None:
        self.plans, self.drafts = plans, drafts or []
        self.usage = ChatUsage()
        self.calls: list[str] = []

    def structured(self, system: str, user: str, schema: type[Any], name: str) -> Any:
        self.calls.append(name)
        self.usage.prompt_tokens += 100
        self.usage.completion_tokens += 10
        self.usage.cost += 0.0001
        if name == "turn_plan":
            reply = self.plans.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        assert name == "draft"
        return self.drafts.pop(0)


def make(
    plans: list[TurnPlan | Exception],
    drafts: list[Draft] | None = None,
    stored: frozenset[str] = frozenset({"AMD"}),
) -> tuple[Agent, FakeChat]:
    chat = FakeChat(plans, drafts)
    filing = fixture_filing()
    agent = Agent(
        chat=chat,
        retriever=FakeRetriever(filing),
        sources=FileSources([filing]),
        registry=lambda: REGISTRY,
        figures=Figures(FactsCache(FakeSec(), ttl=3600)),  # type: ignore[arg-type]
        stored=lambda: stored,
    )
    return agent, chat


def turn(agent: Agent, message: str, memory: Any) -> list[dict[str, Any]]:
    return list(agent.chat_events_v3(CID, message, memory))


def types(events: list[dict[str, Any]]) -> list[str]:
    return [e["type"] for e in events]


def test_figure_question_for_a_company_outside_the_five() -> None:
    memory = InMemoryChatMemory()
    a, chat = make([plan(companies=["Acme"], metrics=["revenue"], periods=[{"fiscal_year": 2025}])])
    events = turn(a, "Acme revenue in 2025?", memory)
    assert types(events) == ["status", "status", "status", "claim", "done"]
    claim = events[3]["claim"]
    assert claim["citations"][0]["kind"] == "xbrl" and claim["citations"][0]["page"] is None
    assert "$13,000 million" in claim["text"]
    done = events[-1]
    assert done["status"] == "answered" and done["ticker"] == "ACME" and done["tickers"] == ["ACME"]
    assert done["run"]["prompt_version"] == "v3-1" and done["run"]["prompt_tokens"] == 100
    assert done["disclaimer"]
    assert chat.calls == ["turn_plan"]  # no draft call on the figures path
    assert memory.history(CID).focus == "ACME"


def test_follow_up_uses_the_focus_and_comparison_stores_two_tickers() -> None:
    memory = InMemoryChatMemory()
    a, _ = make(
        [
            plan(
                companies=["Acme", "WIDE"],
                metrics=["revenue"],
                periods=[{"latest": True}],
                operation="compare",
            ),
            plan(companies=[], metrics=["revenue"], periods=[{"fiscal_year": 2024}]),
        ]
    )
    first = turn(a, "Compare Acme and WIDE revenue", memory)
    assert [e["type"] for e in first].count("claim") == 2
    assert first[-1]["tickers"] == ["ACME", "WIDE"]
    assert memory.history(CID).focus == "ACME,WIDE"
    second = turn(a, "and the year before?", memory)
    assert second[-1]["tickers"] == ["ACME", "WIDE"]


def test_missing_period_is_not_found_with_fixed_text() -> None:
    a, _ = make([plan(companies=["Acme"], metrics=["revenue"], periods=[{"fiscal_year": 2030}])])
    events = turn(a, "Acme revenue 2030?", InMemoryChatMemory())
    summary = next(e for e in events if e["type"] == "summary")
    assert summary["text"].startswith("SEC's data has no revenue for Acme Corp for fiscal year 2030 yet")
    assert events[-1]["status"] == "not_found" and events[-1]["tickers"] == ["ACME"]


def test_etf_without_xbrl_and_unknown_company() -> None:
    a, _ = make(
        [plan(companies=["SPY"], metrics=["revenue"]), plan(companies=["Rivian"], metrics=["revenue"])]
    )
    etf = turn(a, "SPY revenue?", InMemoryChatMemory())
    assert etf[-1]["status"] == "not_found"
    assert (
        next(e for e in etf if e["type"] == "summary")["text"]
        == "SEC has no XBRL figures for SPDR S&P 500 ETF TRUST."
    )
    unknown = turn(a, "Rivian revenue?", InMemoryChatMemory())
    assert unknown[-1]["status"] == "not_covered" and unknown[-2]["text"] == NO_MATCH


def test_advice_is_not_found_without_fetching() -> None:
    a, _ = make([plan(kind="advice", companies=["Acme"])])
    events = turn(a, "Should I buy Acme?", InMemoryChatMemory())
    assert events[-2] == {"type": "summary", "text": ADVICE_TEXT}
    assert events[-1]["status"] == "not_found" and events[-1]["tickers"] == []


def test_no_company_asks_which() -> None:
    memory = InMemoryChatMemory()
    a, _ = make([plan(companies=[], metrics=["revenue"])])
    events = turn(a, "What was revenue?", memory)
    assert events[-2] == {"type": "clarify", "text": WHICH_COMPANY}
    assert events[-1]["status"] == "clarify" and memory.history(CID).pending == "Question?"


def test_text_question_for_a_company_without_stored_filings() -> None:
    a, chat = make([plan(kind="text", companies=["Tesla"], queries=["risk factors"])])
    events = turn(a, "What are Tesla's risks?", InMemoryChatMemory())
    assert events[-2]["text"] == NOT_LOADED_TEXT.format(name="Tesla, Inc.")
    assert events[-1]["status"] == "not_covered" and events[-1]["tickers"] == ["TSLA"]
    assert chat.calls == ["turn_plan"]


def test_text_question_for_a_stored_company_uses_the_graph_from_retrieve() -> None:
    a, chat = make(
        [plan(kind="text", companies=["AMD"], queries=["net revenue 2025"], q="How did AMD revenue grow?")],
        drafts=[GOOD],
    )
    events = turn(a, "How did AMD revenue grow?", InMemoryChatMemory())
    assert chat.calls == ["turn_plan", "draft"]  # no separate plan call (R22)
    claim = next(e for e in events if e["type"] == "claim")["claim"]
    assert claim["citations"][0]["kind"] == "page" and claim["citations"][0]["page"] == 5
    assert events[-1]["status"] == "answered" and events[-1]["tickers"] == ["AMD"]
    assert events[-1]["run"]["prompt_version"].startswith("v3-1+")
    assert events[-1]["run"]["prompt_tokens"] == 200  # plan + draft


def test_text_question_about_two_companies_asks_for_one() -> None:
    a, _ = make([plan(kind="text", companies=["AMD", "Tesla"])])
    events = turn(a, "Compare AMD and Tesla strategy", InMemoryChatMemory())
    assert events[-2] == {"type": "clarify", "text": ONE_COMPANY_TEXT}


def test_metric_other_goes_to_the_text_path() -> None:
    a, _ = make([plan(companies=["Tesla"], metrics=["other"])])
    events = turn(a, "Tesla headcount?", InMemoryChatMemory())
    assert events[-1]["status"] == "not_covered"


def test_plan_failure_raises_and_records_nothing() -> None:
    memory = InMemoryChatMemory()
    a, _ = make([ModelOutputError("bad")])
    with pytest.raises(ModelOutputError):
        turn(a, "Acme revenue?", memory)
    assert memory.history(CID).turns == ()


def test_logs_carry_no_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    a, _ = make([plan(companies=["Acme"], metrics=["revenue"], periods=[{"fiscal_year": 2025}])])
    turn(a, "Acme revenue in 2025, secret words?", InMemoryChatMemory())
    assert "secret" not in caplog.text and "Acme Corp" not in caplog.text
    assert "figures tickers=ACME metrics=revenue claims=1 dropped=0" in caplog.text


def test_unknown_metric_fails_plan_validation() -> None:
    with pytest.raises(ValueError, match="unknown metrics"):
        plan(metrics=["ebitda"])


def test_advice_filter_runs_on_figure_claims() -> None:
    """R18: an SEC title is untrusted; a claim with advice wording is dropped, as on the text path."""
    advice = Registry([TickerRow(cik_str=1, ticker="ACME", title="Acme Corp You Should Buy")])
    a, _ = make([plan(companies=["ACME"], metrics=["revenue"], periods=[{"fiscal_year": 2025}])])
    a.registry = lambda: advice
    events = turn(a, "ACME revenue 2025?", InMemoryChatMemory())
    assert "claim" not in types(events)
    assert events[-1]["status"] == "not_found"


def test_a_missing_metric_is_said_when_another_is_answered() -> None:
    """R19: with several metrics, a figure SEC lacks is not dropped silently."""
    a, _ = make(
        [plan(companies=["Acme"], metrics=["revenue", "operating_income"], periods=[{"fiscal_year": 2025}])]
    )
    events = turn(a, "Acme revenue and operating income 2025?", InMemoryChatMemory())
    assert types(events).count("claim") == 1
    summary = next(e for e in events if e["type"] == "summary")
    assert "no operating income figures" in summary["text"]
    assert events[-1]["status"] == "answered"
