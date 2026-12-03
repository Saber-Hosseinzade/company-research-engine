"""Figures from companyfacts (XBRL spec R13-R20): synthetic data shaped like SEC's, no network (A10)."""

from decimal import Decimal
from typing import Any

import pytest

from app.companies import Company
from app.note import PageCitation, XbrlCitation
from app.sec import SecNotFound
from app.xbrl import (
    MAX_CACHED,
    METRICS,
    FactsCache,
    Figures,
    NoFigures,
    PeriodRequest,
    amount,
    find_on_pages,
    reduce,
    select,
    series,
)

ACME = Company(1, "ACME", "Acme Corp", ("ACME",))
WIDE = Company(2, "WIDE", "Wide Year Inc", ("WIDE",))
IFRS = Company(3, "IFRS", "Foreign Co", ("IFRS",))
CLOSE = Company(4, "CLSE", "Close Co", ("CLSE",))


def fact(
    start: str | None, end: str, val: float, accn: str, fy: int, fp: str, form: str, filed: str
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "end": end,
        "val": val,
        "accn": accn,
        "fy": fy,
        "fp": fp,
        "form": form,
        "filed": filed,
    }
    if start:
        row["start"] = start
    return row


K17, K24, K25 = "0000000001-18-000001", "0000000001-25-000001", "0000000001-26-000001"
Q1, Q2, Q3, Q3_24 = (
    "0000000001-25-000010",
    "0000000001-25-000020",
    "0000000001-25-000030",
    "0000000001-24-000030",
)

ACME_FACTS: dict[str, Any] = {
    "cik": 1,
    "entityName": "ACME CORP",
    "facts": {
        "dei": {
            "EntityCommonStockSharesOutstanding": {
                "units": {
                    "shares": [
                        fact(None, "2026-01-20", 1_500_000_000, K25, 2025, "FY", "10-K", "2026-02-01"),
                    ]
                }
            }
        },
        "us-gaap": {
            # Revenue tagged as Revenues until 2017, then under the newer concept (R14).
            "Revenues": {
                "units": {
                    "USD": [
                        fact("2017-01-01", "2017-12-31", 900_000_000, K17, 2017, "FY", "10-K", "2018-02-01"),
                    ]
                }
            },
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        fact(
                            "2024-01-01", "2024-12-31", 10_000_000_000, K24, 2024, "FY", "10-K", "2025-02-01"
                        ),
                        fact(
                            "2024-01-01", "2024-12-31", 10_000_000_000, K25, 2025, "FY", "10-K", "2026-02-01"
                        ),
                        fact(
                            "2025-01-01", "2025-12-31", 13_000_000_000, K25, 2025, "FY", "10-K", "2026-02-01"
                        ),
                        fact(
                            "2024-07-01", "2024-09-30", 2_500_000_000, Q3_24, 2024, "Q3", "10-Q", "2024-11-01"
                        ),
                        fact("2025-01-01", "2025-03-31", 3_000_000_000, Q1, 2025, "Q1", "10-Q", "2025-05-01"),
                        fact("2025-04-01", "2025-06-30", 3_100_000_000, Q2, 2025, "Q2", "10-Q", "2025-08-01"),
                        fact("2025-07-01", "2025-09-30", 3_200_000_000, Q3, 2025, "Q3", "10-Q", "2025-11-01"),
                        # The Q3 10-Q repeats last year's quarter as a comparative: fy/fp describe the filing.
                        fact("2024-07-01", "2024-09-30", 2_500_000_000, Q3, 2025, "Q3", "10-Q", "2025-11-01"),
                        fact("2025-01-01", "2025-09-30", 9_300_000_000, Q3, 2025, "Q3", "10-Q", "2025-11-01"),
                    ]
                },
                "label": "Revenue",
            },
            "GrossProfit": {
                "units": {
                    "USD": [
                        fact(
                            "2025-01-01", "2025-12-31", 6_500_000_000, K25, 2025, "FY", "10-K", "2026-02-01"
                        ),
                    ]
                }
            },
            "NetCashProvidedByUsedInOperatingActivities": {
                "units": {
                    "USD": [
                        fact(
                            "2025-01-01", "2025-12-31", 4_000_000_000, K25, 2025, "FY", "10-K", "2026-02-01"
                        ),
                    ]
                }
            },
            "PaymentsToAcquirePropertyPlantAndEquipment": {
                "units": {
                    "USD": [
                        fact(
                            "2025-01-01", "2025-12-31", 1_250_000_000, K25, 2025, "FY", "10-K", "2026-02-01"
                        ),
                    ]
                }
            },
            "EarningsPerShareDiluted": {
                "units": {
                    "USD/shares": [
                        fact("2025-01-01", "2025-12-31", 1.46, K25, 2025, "FY", "10-K", "2026-02-01"),
                    ]
                }
            },
            # Restated: first reported 100, then 120 (R16).
            "Assets": {
                "units": {
                    "USD": [
                        fact(None, "2024-12-31", 100_000_000_000, K24, 2024, "FY", "10-K", "2025-02-01"),
                        fact(None, "2024-12-31", 120_000_000_000, Q1, 2025, "Q1", "10-Q", "2025-05-01"),
                        fact(None, "2025-09-30", 130_000_000_000, Q3, 2025, "Q3", "10-Q", "2025-11-01"),
                    ]
                }
            },
            "NotInTheMap": {
                "units": {"USD": [fact(None, "2025-01-01", 1, K25, 2025, "FY", "10-K", "2026-02-01")]}
            },
        },
    },
}

# A 52/53-week year ending in late January, named for the year it ends in (as NVIDIA does).
WIDE_FACTS: dict[str, Any] = {
    "facts": {
        "us-gaap": {
            "RevenueFromContractWithCustomerExcludingAssessedTax": {
                "units": {
                    "USD": [
                        fact(
                            "2024-01-29",
                            "2025-01-26",
                            130_497_000_000,
                            "0000000002-25-000001",
                            2025,
                            "FY",
                            "10-K",
                            "2025-02-26",
                        ),
                        fact(
                            "2025-01-27",
                            "2026-01-25",
                            215_938_000_000,
                            "0000000002-26-000001",
                            2026,
                            "FY",
                            "10-K",
                            "2026-02-25",
                        ),
                    ]
                }
            }
        }
    },
}
IFRS_FACTS: dict[str, Any] = {"facts": {"ifrs-full": {"Revenue": {"units": {"TWD": []}}}}}
CLOSE_FACTS: dict[str, Any] = {
    "facts": {
        "us-gaap": {
            "Revenues": {
                "units": {
                    "USD": [
                        fact(
                            "2025-07-01",
                            "2026-06-30",
                            5_000_000_000,
                            "0000000004-26-000001",
                            2025,
                            "FY",
                            "10-K",
                            "2026-08-01",
                        ),
                    ]
                }
            }
        }
    },
}
FACTS = {1: ACME_FACTS, 2: WIDE_FACTS, 3: IFRS_FACTS, 4: CLOSE_FACTS}


class FakeSec:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_json(self, url: str, kind: str) -> Any:
        self.calls.append(url)
        cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
        if cik not in FACTS:
            raise SecNotFound(kind)
        return FACTS[cik]


def figures(pages: Any = None) -> Figures:
    cache = FactsCache(FakeSec(), ttl=3600)  # type: ignore[arg-type]
    return Figures(cache, pages=pages) if pages else Figures(cache)


def annual(year: int | None = None, latest: bool = False) -> PeriodRequest:
    return PeriodRequest(type="annual", fiscal_year=year, latest=latest)


def quarter(q: int | None, year: int | None = None, latest: bool = False) -> PeriodRequest:
    return PeriodRequest(type="quarter", quarter=q, fiscal_year=year, latest=latest)


def test_reduce_keeps_only_mapped_concepts_in_their_unit() -> None:
    facts = reduce(ACME_FACTS, 1)
    assert "us-gaap:NotInTheMap" not in facts.facts
    assert len(facts.facts["us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"]) == 9
    assert facts.facts["dei:EntityCommonStockSharesOutstanding"][0].val == Decimal(1_500_000_000)
    assert facts.has_us_gaap and not facts.has_ifrs


def test_concept_change_between_years_is_followed() -> None:
    obs = series(reduce(ACME_FACTS, 1), METRICS["revenue"])
    by_year = {o.fy: o for o in obs if o.type == "annual"}
    assert by_year[2017].concept == "us-gaap:Revenues" and by_year[2017].value == Decimal(900_000_000)
    assert by_year[2025].concept == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"


def test_label_comes_from_the_earliest_filing() -> None:
    obs = series(reduce(ACME_FACTS, 1), METRICS["revenue"])
    q3_2024 = next(o for o in obs if o.end.isoformat() == "2024-09-30")
    assert (q3_2024.fy, q3_2024.fp) == (2024, "Q3")
    fy2024 = next(o for o in obs if o.type == "annual" and o.end.isoformat() == "2024-12-31")
    assert fy2024.fy == 2024 and fy2024.first is None  # repeated with the same value: no note


def test_select_periods() -> None:
    obs = series(reduce(ACME_FACTS, 1), METRICS["revenue"])
    rev = METRICS["revenue"]
    assert select(obs, rev, annual(2024)).value == Decimal(10_000_000_000)  # type: ignore[union-attr]
    assert select(obs, rev, annual(latest=True)).fy == 2025  # type: ignore[union-attr]
    assert select(obs, rev, quarter(3, 2024)).value == Decimal(2_500_000_000)  # type: ignore[union-attr]
    assert select(obs, rev, annual(2019)) is None


def test_q4_is_the_year_minus_nine_months() -> None:
    obs = series(reduce(ACME_FACTS, 1), METRICS["revenue"])
    q4 = select(obs, METRICS["revenue"], quarter(4, 2025))
    assert q4 is not None and q4.value == Decimal(3_700_000_000) and q4.computed and q4.fp == "Q4"
    assert len(q4.sources) == 2
    latest = select(obs, METRICS["revenue"], quarter(None, latest=True))
    assert latest is not None and latest.fp == "Q4"  # the derived Q4 ends after Q3


def test_52_53_week_year_is_annual() -> None:
    obs = series(reduce(WIDE_FACTS, 2), METRICS["revenue"])
    assert [o.type for o in obs] == ["annual", "annual"]
    assert select(obs, METRICS["revenue"], annual(2026)).value == Decimal(215_938_000_000)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "value, kind, text",
    [
        (Decimal(13_377_000_000), "usd", "$13,377 million"),
        (Decimal(-902_000_000), "usd", "-$902.0 million"),
        (Decimal(250_000), "usd", "$250,000"),
        (Decimal("1.46"), "per_share", "$1.46"),
        (Decimal(1_636_000_000), "shares", "1,636.0 million shares"),
    ],
)
def test_amounts(value: Decimal, kind: Any, text: str) -> None:
    assert amount(value, kind) == text


def test_value_claim_with_xbrl_citation() -> None:
    (claim,) = figures().claims([ACME], "revenue", [annual(2025)], "value")
    assert (
        claim.text
        == "Acme Corp's revenue for fiscal year 2025 (2025-01-01 to 2025-12-31) was $13,000 million."
    )
    (citation,) = claim.citations
    assert isinstance(citation, XbrlCitation)
    assert citation.concept == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
    assert citation.value == "13000000000" and citation.unit == "USD" and citation.page is None
    assert (
        citation.url
        == "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/0000000001-26-000001-index.htm"
    )


def test_restated_value_uses_latest_and_notes_the_first() -> None:
    (claim,) = figures().claims([ACME], "total_assets", [annual(2024)], "value")
    assert "$120,000 million" in claim.text
    assert claim.figures[0].note == "first reported $100,000 million in the 10-K filed 2025-02-01"


def test_change_ratio_and_free_cash_flow() -> None:
    f = figures()
    (change,) = f.claims([ACME], "revenue", [annual(2024), annual(2025)], "change")
    assert "a change of +$3,000 million (30.0%)" in change.text
    (margin,) = f.claims([ACME], "gross_margin", [annual(2025)], "value")
    assert "gross margin for fiscal year 2025" in margin.text and "was 50.0%" in margin.text
    (fcf,) = f.claims([ACME], "free_cash_flow", [annual(2025)], "value")
    assert "free cash flow" in fcf.text and "$2,750 million" in fcf.text
    assert len(fcf.citations) == 2


def test_compare_notes_different_year_ends() -> None:
    claims = figures().claims([ACME, CLOSE], "revenue", [annual(latest=True)], "compare")
    assert len(claims) == 2
    assert "different dates (2025-12-31 and 2026-06-30)" in claims[1].text


def test_missing_period_names_the_latest() -> None:
    with pytest.raises(NoFigures) as exc:
        figures().claims([ACME], "revenue", [annual(2026)], "value")
    assert exc.value.text == (
        "SEC's data has no revenue for Acme Corp for fiscal year 2026 yet; the latest is fiscal year 2025 "
        "(2025-01-01 to 2025-12-31), 10-K filed 2026-02-01."
    )


def test_missing_metric_and_ifrs() -> None:
    with pytest.raises(NoFigures, match="no operating income figures"):
        figures().claims([ACME], "operating_income", [annual(2025)], "value")
    with pytest.raises(NoFigures, match="IFRS"):
        figures().claims([IFRS], "revenue", [annual(2025)], "value")


def test_unknown_company_is_sec_not_found() -> None:
    with pytest.raises(SecNotFound):
        figures().claims([Company(9, "SPY", "SPDR", ("SPY",))], "revenue", [annual(2025)], "value")


def test_cache_ttl_and_size() -> None:
    now = [0.0]
    fake = FakeSec()
    cache = FactsCache(fake, ttl=3600, clock=lambda: now[0])  # type: ignore[arg-type]
    cache.get(1)
    cache.get(1)
    assert len(fake.calls) == 1
    now[0] = 3601.0
    cache.get(1)
    assert len(fake.calls) == 2


def test_cache_drops_least_recently_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.xbrl.MAX_CACHED", 1)
    fake = FakeSec()
    cache = FactsCache(fake, ttl=3600)  # type: ignore[arg-type]
    cache.get(1)
    cache.get(2)
    cache.get(1)
    assert len(fake.calls) == 3
    assert MAX_CACHED == 200


def test_page_citation_when_the_filing_is_stored() -> None:
    pages = {K25: [(40, "Net revenue\t13,000\t10,000"), (51, "Total revenue 13,000 10,000 (in millions)")]}
    (claim,) = figures(pages=lambda cik, accession: pages.get(accession)).claims(
        [ACME], "revenue", [annual(2025)], "value"
    )
    page = claim.citations[-1]
    assert (
        isinstance(page, PageCitation) and page.page == 40 and page.excerpt == "Net revenue\t13,000\t10,000"
    )


def test_find_on_pages_matches_whole_numbers_only() -> None:
    assert find_on_pages(Decimal(3_000_000_000), "usd", [(1, "Revenue 13,000 and 23,000 more")]) is None
    assert find_on_pages(Decimal(3_000_000_000), "usd", [(2, "Revenue was 3,000,000 thousand")]) == (
        2,
        "Revenue was 3,000,000 thousand",
    )


EURO = Company(5, "EURO", "Euro Holding NV", ("EURO",))
K_EUR = "0000000005-26-000001"
NOFY = Company(6, "NOFY", "No Labels Inc", ("NOFY",))
FACTS[5] = {
    "facts": {"us-gaap": {"NetIncomeLoss": {"units": {"EUR": [
        fact("2025-01-01", "2025-12-31", 7_571_000_000, K_EUR, 2025, "FY", "20-F", "2026-02-10"),
    ]}}}},
}  # fmt: skip


def _no_labels(start: str | None, end: str, val: float, accn: str, filed: str) -> dict[str, Any]:
    return {"start": start, "end": end, "val": val, "accn": accn, "form": "10-K", "filed": filed}


FACTS[6] = {
    "facts": {"us-gaap": {"NetIncomeLoss": {"units": {"USD": [
        _no_labels("2024-01-01", "2024-12-31", 100_000_000, "0000000006-25-000001", "2025-02-01"),
        _no_labels("2025-01-01", "2025-12-31", 150_000_000, "0000000006-26-000001", "2026-02-01"),
        _no_labels("2025-04-01", "2025-06-30", 40_000_000, "0000000006-25-000020", "2025-08-01"),
    ]}}}},
}  # fmt: skip


def test_a_foreign_filer_in_euros_is_answered_in_euros() -> None:
    (claim,) = figures().claims([EURO], "net_income", [annual(2025)], "value")
    assert "EUR 7,571 million" in claim.text
    citation = claim.citations[0]
    assert isinstance(citation, XbrlCitation) and citation.unit == "EUR" and claim.figures[0].unit == "EUR"


def test_labels_come_from_dates_when_sec_has_none() -> None:
    f = figures()
    (claim,) = f.claims([NOFY], "net_income", [annual(2025)], "value")
    assert "fiscal year 2025" in claim.text and "$150.0 million" in claim.text
    (q2,) = f.claims([NOFY], "net_income", [quarter(2, 2025)], "value")
    assert "Q2 of fiscal year 2025" in q2.text


@pytest.mark.parametrize("end, year", [("2026-01-25", 2026), ("2026-01-03", 2025), ("2025-09-27", 2025)])
def test_fiscal_year_of(end: str, year: int) -> None:
    from datetime import date

    from app.xbrl import fiscal_year_of

    assert fiscal_year_of(date.fromisoformat(end)) == year


# --- PR #31 review, round 1 ---

K7A, K7Q = "0000000007-26-000001", "0000000007-25-000030"

FACTS[7] = {
    "facts": {"us-gaap": {
        "EarningsPerShareDiluted": {"units": {"USD/shares": [
            fact("2025-01-01", "2025-12-31", 4.00, K7A, 2025, "FY", "10-K", "2026-02-01"),
            fact("2025-01-01", "2025-09-30", 2.90, K7Q, 2025, "Q3", "10-Q", "2025-11-01"),
        ]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            fact("2025-01-01", "2025-12-31", 400_000_000, K7A, 2025, "FY", "10-K", "2026-02-01"),
            fact("2025-01-01", "2025-09-30", 290_000_000, K7Q, 2025, "Q3", "10-Q", "2025-11-01"),
            # A reported 3-month Q4 in the 10-K (its fp is the filing's: FY).
            fact("2025-10-01", "2025-12-31", 111_000_000, K7A, 2025, "FY", "10-K", "2026-02-01"),
        ]}},
    }},
}  # fmt: skip
PERSHARE = Company(7, "PSHR", "Per Share Co", ("PSHR",))


def test_q4_eps_is_never_derived_by_subtraction() -> None:
    """Per-share values can't be subtracted (share counts differ per period)."""
    with pytest.raises(NoFigures):
        figures().claims([PERSHARE], "eps_diluted", [quarter(4, 2025)], "value")


def test_a_reported_q4_is_used_instead_of_the_derived_one() -> None:
    (claim,) = figures().claims([PERSHARE], "revenue", [quarter(4, 2025)], "value")
    assert "$111.0 million" in claim.text and "Computed" not in claim.text


def test_page_match_needs_the_metric_label_on_the_line() -> None:
    lines = [(7, "Total liabilities 13,000 9,000"), (9, "Net revenue 13,000 10,000")]
    assert find_on_pages(Decimal(13_000_000_000), "usd", lines, ("revenue", "sales")) == (9, lines[1][1])
    assert find_on_pages(Decimal(13_000_000_000), "usd", lines[:1], ("revenue", "sales")) is None


def test_malformed_facts_skip_the_concept() -> None:
    bad = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"end": "2025-13-45", "val": 1, "accn": "x", "form": "10-K", "filed": "2026-02-01"},
    ]}}}}}  # fmt: skip
    assert "us-gaap:Assets" not in reduce(bad, 9).facts
    bad_accn = {"facts": {"us-gaap": {"Assets": {"units": {"USD": [
        {"end": "2025-12-31", "val": 1, "accn": "../../x", "form": "10-K", "filed": "2026-02-01"},
    ]}}}}}  # fmt: skip
    assert "us-gaap:Assets" not in reduce(bad_accn, 9).facts


TWIN = Company(8, "TWIN", "Twin Co", ("TWIN",))
FACTS[8] = ACME_FACTS


def test_two_company_change_answers_a_change_for_each() -> None:
    claims = figures().claims([ACME, TWIN], "revenue", [annual(2024), annual(2025)], "change")
    assert [c.text.startswith(name) for c, name in zip(claims, ["Acme Corp", "Twin Co"], strict=True)] == [
        True
    ] * 2
    assert all("a change of +$3,000 million (30.0%)" in c.text for c in claims)


def test_ratio_change_answers_both_periods() -> None:
    claims = figures().claims([ACME], "gross_margin", [annual(2025), annual(2025)], "change")
    assert len(claims) == 2
