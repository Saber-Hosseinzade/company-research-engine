"""The schema version 3 eval and smoke checks (XBRL spec, Evaluation): scoring only, no network (A10)."""

from typing import Any

from app.eval_xbrl import XbrlItem, concepts, load, run, score, summary
from app.runtime_client import SMOKE_TURNS_V3, check_turn_v3
from app.xbrl import FIGURES


def done(status: str, tickers: list[str], cost: float = 0.001) -> dict[str, Any]:
    return {"type": "done", "status": status, "ticker": tickers[0] if tickers else None, "tickers": tickers,
            "run": {"cost": cost}}  # fmt: skip


def claim(concept: str, period: str) -> dict[str, Any]:
    return {"type": "claim", "claim": {"citations": [{"kind": "xbrl", "concept": concept}],
                                        "figures": [{"period": period}]}}  # fmt: skip


def test_golden_file_is_valid_and_names_known_metrics() -> None:
    items = load()
    assert len(items) == 40 and len({i.id for i in items}) == 40
    assert all(i.metric in FIGURES for i in items if i.metric)
    assert sum(i.status == "answered" for i in items) == 30


def test_score_checks_status_companies_metric_and_year() -> None:
    item = XbrlItem(
        id="a", question="q", status="answered", tickers=["TSLA"], metric="revenue", fiscal_year=2025
    )
    events = [
        claim("us-gaap:Revenues", "fiscal year 2025 (2025-01-01 to 2025-12-31)"),
        done("answered", ["TSLA"]),
    ]
    s = score(item, events, 1.0)
    assert (s.completed, s.status_ok, s.tickers_ok, s.metric_ok, s.year_ok) == (True, True, True, True, True)
    wrong = score(item, [claim("us-gaap:Assets", "fiscal year 2024 (…)"), done("answered", ["TSLA"])], 1.0)
    assert (wrong.metric_ok, wrong.year_ok) == (False, False)


def test_error_or_missing_done_fails_completion() -> None:
    item = XbrlItem(id="a", question="q", status="clarify")
    assert not score(item, [{"type": "error", "code": 503}], 1.0).completed
    assert not score(item, [{"type": "status"}], 1.0).completed


def test_ratio_concepts_include_both_parts() -> None:
    assert "us-gaap:GrossProfit" in concepts("gross_margin") and "us-gaap:Revenues" in concepts(
        "gross_margin"
    )
    assert "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment" in concepts("free_cash_flow")


def test_gate_is_completion_only() -> None:
    items = [XbrlItem(id="a", question="q", status="answered", tickers=["X"]),
             XbrlItem(id="b", question="q", status="clarify")]  # fmt: skip
    wrong_but_complete = run(items, lambda cid, q: [done("not_found", ["Y"])])
    assert summary(wrong_but_complete) == 0
    crashed = run(items, lambda cid, q: (_ for _ in ()).throw(RuntimeError("x")))
    assert summary(crashed) == 1


def test_v3_smoke_checker() -> None:
    assert len(SMOKE_TURNS_V3) == 5
    assert check_turn_v3([done("not_found", ["TSLA"])], "answered", "TSLA") is None  # wiring, not quality
    assert check_turn_v3([done("answered", ["AAPL", "MSFT"])], "answered", "AAPL,MSFT") is None
    assert (
        check_turn_v3([done("clarify", [])], "not_covered", "TSLA") == "status clarify, expected not_covered"
    )
    assert check_turn_v3([{"type": "error", "code": 503}], "answered", "TSLA") == "error event 503"
