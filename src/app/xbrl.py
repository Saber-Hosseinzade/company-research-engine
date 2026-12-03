"""Figures from SEC's companyfacts data (XBRL spec R13-R20). Code only: no model call.

- A fixed metric map names, per metric, an ordered list of concepts; for each period the first concept with
  a fact is used, so a company's switch between tags over the years is followed (R14).
- Periods come from each fact's start and end. A period's fiscal label is the `fy`/`fp` of the earliest
  filing that reported it: its own 10-Q or 10-K; later filings repeat it as a comparative (R15).
- Several values for one period: the latest filed is used, and an earlier different value is noted (R16).
- Changes, ratios and comparisons are computed here; claims are written from fixed templates (R17, R18).
- A period SEC has no figure for is "not found", naming the latest period held; another period is never
  used instead (R19).
"""

import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.citations import figure_in_text
from app.companies import Company
from app.note import ClaimV3, FigureV3, PageCitation, XbrlCitation
from app.sec import FACTS_URL, Fact, SecClient, SecUnavailable

log = logging.getLogger(__name__)

MAX_CACHED = 200
QUARTER_DAYS = range(84, 99)  # 13 or 14 weeks
YEAR_DAYS = range(350, 379)  # 52 or 53 weeks
COMPARE_GAP_DAYS = 31

Kind = Literal["usd", "per_share", "shares"]
UNITS: dict[Kind, str] = {"usd": "USD", "per_share": "USD/shares", "shares": "shares"}


@dataclass(frozen=True)
class Metric:
    label: str
    kind: Kind
    instant: bool  # a balance-sheet figure at a date, not over a period
    concepts: tuple[str, ...]  # "taxonomy:Name", in order of preference


METRICS: dict[str, Metric] = {
    "revenue": Metric(
        "revenue",
        "usd",
        False,
        (
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "us-gaap:Revenues",
            "us-gaap:SalesRevenueNet",
            "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
            "us-gaap:RevenuesNetOfInterestExpense",
        ),
    ),
    "cost_of_revenue": Metric(
        "cost of revenue",
        "usd",
        False,
        ("us-gaap:CostOfRevenue", "us-gaap:CostOfGoodsAndServicesSold", "us-gaap:CostOfGoodsSold"),
    ),
    "gross_profit": Metric("gross profit", "usd", False, ("us-gaap:GrossProfit",)),
    "research_and_development": Metric(
        "research and development expense",
        "usd",
        False,
        (
            "us-gaap:ResearchAndDevelopmentExpense",
            "us-gaap:ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
        ),
    ),
    "sga": Metric(
        "selling, general and administrative expense",
        "usd",
        False,
        ("us-gaap:SellingGeneralAndAdministrativeExpense",),
    ),
    "operating_income": Metric("operating income", "usd", False, ("us-gaap:OperatingIncomeLoss",)),
    "net_income": Metric("net income", "usd", False, ("us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss")),
    "eps_diluted": Metric(
        "diluted earnings per share", "per_share", False, ("us-gaap:EarningsPerShareDiluted",)
    ),
    "eps_basic": Metric("basic earnings per share", "per_share", False, ("us-gaap:EarningsPerShareBasic",)),
    "operating_cash_flow": Metric(
        "operating cash flow", "usd", False, ("us-gaap:NetCashProvidedByUsedInOperatingActivities",)
    ),
    "capital_expenditures": Metric(
        "capital expenditures",
        "usd",
        False,
        ("us-gaap:PaymentsToAcquirePropertyPlantAndEquipment", "us-gaap:PaymentsToAcquireProductiveAssets"),
    ),
    "cash": Metric(
        "cash and cash equivalents",
        "usd",
        True,
        (
            "us-gaap:CashAndCashEquivalentsAtCarryingValue",
            "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        ),
    ),
    "total_assets": Metric("total assets", "usd", True, ("us-gaap:Assets",)),
    "total_liabilities": Metric("total liabilities", "usd", True, ("us-gaap:Liabilities",)),
    "stockholders_equity": Metric(
        "stockholders' equity",
        "usd",
        True,
        (
            "us-gaap:StockholdersEquity",
            "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        ),
    ),
    "long_term_debt": Metric(
        "long-term debt", "usd", True, ("us-gaap:LongTermDebtNoncurrent", "us-gaap:LongTermDebt")
    ),
    "shares_outstanding": Metric(
        "shares outstanding",
        "shares",
        True,
        ("dei:EntityCommonStockSharesOutstanding", "us-gaap:CommonStockSharesOutstanding"),
    ),
}

# Derived figures (R17): a ratio of two metrics in percent, or free cash flow (a difference).
RATIOS: dict[str, tuple[str, str, str]] = {
    "gross_margin": ("gross margin", "gross_profit", "revenue"),
    "operating_margin": ("operating margin", "operating_income", "revenue"),
    "net_margin": ("net margin", "net_income", "revenue"),
    "rd_to_revenue": (
        "research and development as a share of revenue",
        "research_and_development",
        "revenue",
    ),
}
FREE_CASH_FLOW = "free_cash_flow"

# Words a filing prints on a metric's line, for page citations (R20): the value alone is not enough.
WORDS: dict[str, tuple[str, ...]] = {
    "revenue": ("revenue", "sales"),
    "cost_of_revenue": ("cost of",),
    "gross_profit": ("gross",),
    "research_and_development": ("research",),
    "sga": ("selling", "general and administrative"),
    "operating_income": ("operating income", "income from operations", "operating loss", "operating (loss)"),
    "net_income": ("net income", "net earnings", "net loss", "net (loss)"),
    "eps_diluted": ("diluted",),
    "eps_basic": ("basic",),
    "operating_cash_flow": ("operating activities",),
    "capital_expenditures": ("property", "equipment", "capital expenditure"),
    "cash": ("cash",),
    "total_assets": ("total assets",),
    "total_liabilities": ("total liabilities",),
    "stockholders_equity": ("equity",),
    "long_term_debt": ("debt",),
}
FIGURES = (*METRICS, *RATIOS, FREE_CASH_FLOW)  # every metric name a TurnPlan may use

_WANTED = {c for m in METRICS.values() for c in m.concepts}


class NoFigures(LookupError):
    """The figure asked for is not in SEC's data (R19). `text` is fixed text for the user."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


# --- company facts and their cache (R13) ---


@dataclass(frozen=True)
class CompanyFacts:
    cik: int
    has_us_gaap: bool
    has_ifrs: bool
    facts: dict[str, list[Fact]]  # concept -> facts in its metric's unit
    units: dict[str, str] = field(default_factory=dict)  # concept -> unit used ("USD", "EUR", "EUR/shares")


def reduce(raw: Any, cik: int) -> CompanyFacts:
    """Keep only the concepts in the metric map, in the expected unit, validated (S10, S11)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("facts"), dict):
        raise SecUnavailable("companyfacts has an unexpected shape")
    taxonomies: dict[str, Any] = raw["facts"]
    kinds = {c: m.kind for m in METRICS.values() for c in m.concepts}
    facts: dict[str, list[Fact]] = {}
    chosen_units: dict[str, str] = {}
    for taxonomy, concepts in taxonomies.items():
        if not isinstance(concepts, dict):
            continue
        for name, body in concepts.items():
            concept = f"{taxonomy}:{name}"
            if concept not in _WANTED or not isinstance(body, dict):
                continue
            by_unit = body.get("units") or {}
            unit = _unit_for(kinds[concept], by_unit)
            if unit is None:
                continue
            try:
                facts[concept] = [Fact.model_validate(r) for r in by_unit[unit]]
                chosen_units[concept] = unit
            except ValidationError:
                log.warning("companyfacts concept skipped cik=%d concept=%s", cik, concept)
    return CompanyFacts(cik, "us-gaap" in taxonomies, "ifrs-full" in taxonomies, facts, chosen_units)


_CURRENCY_RE = re.compile(r"[A-Z]{3}")
_PER_SHARE_RE = re.compile(r"[A-Z]{3}/shares")


def _unit_for(kind: Kind, by_unit: dict[str, Any]) -> str | None:
    """USD (or USD/shares) when reported; otherwise the one currency the company reports in most, so a
    foreign filer using US GAAP in euros is answered in euros (found in the build: ASML)."""
    if UNITS[kind] in by_unit:
        return UNITS[kind]
    if kind == "shares":
        return None
    pattern = _CURRENCY_RE if kind == "usd" else _PER_SHARE_RE
    options = [u for u, rows in by_unit.items() if pattern.fullmatch(u) and isinstance(rows, list)]
    return max(options, key=lambda u: len(by_unit[u]), default=None)


class FactsCache:
    """companyfacts per CIK for `ttl` seconds, at most MAX_CACHED companies (least recently used dropped)."""

    def __init__(self, client: SecClient, ttl: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._client, self._ttl, self._clock = client, ttl, clock
        self._lock = threading.Lock()
        self._items: OrderedDict[int, tuple[float, CompanyFacts]] = OrderedDict()

    def get(self, cik: int) -> CompanyFacts:
        with self._lock:
            held = self._items.get(cik)
            if held and self._clock() - held[0] <= self._ttl:
                self._items.move_to_end(cik)
                log.info("facts cache=hit cik=%d", cik)
                return held[1]
        facts = reduce(self._client.get_json(FACTS_URL.format(cik=cik), "facts"), cik)  # SecNotFound: 404
        with self._lock:
            self._items[cik] = (self._clock(), facts)
            self._items.move_to_end(cik)
            while len(self._items) > MAX_CACHED:
                self._items.popitem(last=False)
        log.info("facts cache=miss cik=%d concepts=%d", cik, len(facts.facts))
        return facts


# --- periods and values (R15, R16) ---


class PeriodRequest(BaseModel):
    """One period as the turn plan names it (R9)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["annual", "quarter"] = "annual"
    fiscal_year: int | None = Field(default=None, ge=1990, le=2100)
    quarter: int | None = Field(default=None, ge=1, le=4)
    latest: bool = False


@dataclass(frozen=True)
class Observation:
    """One metric's value for one period, chosen in code."""

    concept: str
    start: date | None
    end: date
    value: Decimal
    fy: int | None  # from the earliest filing that reported the period
    fp: str | None
    sources: tuple[Fact, ...]  # the facts used (two for a computed Q4)
    first: Decimal | None = None  # an earlier, different value for the period (R16)
    first_fact: Fact | None = None
    computed: str | None = None
    unit: str = "USD"

    @property
    def type(self) -> str:
        if self.start is None:
            return "instant"
        days = (self.end - self.start).days
        if days in QUARTER_DAYS:
            return "quarter"
        if days in YEAR_DAYS:
            return "annual"
        return "ytd"


def _d(text: str | None) -> date | None:
    return date.fromisoformat(text) if text else None


def series(company: CompanyFacts, metric: Metric) -> list[Observation]:
    """Every period the metric has a value for; per period the first concept in the map wins."""
    chosen: dict[tuple[date | None, date], Observation] = {}
    for concept in metric.concepts:
        groups: dict[tuple[date | None, date], list[Fact]] = {}
        for f in company.facts.get(concept, []):
            groups.setdefault((_d(f.start), date.fromisoformat(f.end)), []).append(f)
        for key, facts in groups.items():
            if key in chosen:
                continue
            by_filed = sorted(facts, key=lambda f: (f.filed, f.accn))
            first, latest = by_filed[0], by_filed[-1]
            earlier = next((f for f in by_filed if f.val != latest.val), None)
            chosen[key] = Observation(
                concept,
                key[0],
                key[1],
                latest.val,
                first.fy,
                first.fp,
                (latest,),
                earlier.val if earlier else None,
                earlier,
                unit=company.units.get(concept, UNITS[metric.kind]),
            )
    return _fill_labels(sorted(chosen.values(), key=lambda o: (o.end, o.start or o.end)))


def fiscal_year_of(end: date) -> int:
    """A year named for the calendar year it ends in; a 52/53-week year ending in the first days of January
    belongs to the year before."""
    return end.year - 1 if end.month == 1 and end.day <= 7 else end.year


def _fill_labels(observations: list[Observation]) -> list[Observation]:
    """Fiscal labels from the dates when SEC's data has no fy/fp (found in the build: Mastercard)."""
    years = [o for o in observations if o.type == "annual" and o.start is not None]
    out = []
    for o in observations:
        if o.fy is not None and o.fp is not None:
            out.append(o)
            continue
        year = next((a for a in years if a.start is not None and a.start <= o.end <= a.end), None)
        if o.type == "annual" or (year is not None and o.end == year.end):
            fy, fp = (year.fy if year and year.fy else fiscal_year_of(o.end)), "FY"
        elif year is not None and year.start is not None:
            quarter = min(3, max(1, round((o.end - year.start).days / 91.3)))
            fy, fp = year.fy or fiscal_year_of(year.end), f"Q{quarter}"
        else:
            fy, fp = fiscal_year_of(o.end), None
        out.append(replace(o, fy=o.fy if o.fy is not None else fy, fp=o.fp or fp))
    return out


def _q4(annual: Observation, observations: Sequence[Observation]) -> Observation | None:
    """Q4 = the year minus the nine-month year-to-date that starts with it (R15), marked computed."""
    nine = next(
        (o for o in observations if o.type == "ytd" and o.start == annual.start and o.fp == "Q3"),
        None,
    )
    if nine is None or annual.start is None:
        return None
    start = nine.end.fromordinal(nine.end.toordinal() + 1)
    return Observation(
        annual.concept,
        start,
        annual.end,
        annual.value - nine.value,
        annual.fy,
        "Q4",
        (annual.sources[0], nine.sources[0]),
        computed="the fiscal year minus the first nine months",
        unit=annual.unit,
    )


def select(observations: Sequence[Observation], metric: Metric, request: PeriodRequest) -> Observation | None:
    """The observation for a requested period, or None (R15)."""
    if metric.instant:
        wanted_fp = "FY" if request.type == "annual" or request.quarter == 4 else f"Q{request.quarter or ''}"
        pool = [o for o in observations if o.type == "instant"]
        if request.type == "quarter" and request.quarter is None:
            pool = [o for o in pool if o.fp in ("Q1", "Q2", "Q3", "FY")]
        elif not request.latest or request.type == "annual":
            pool = [o for o in pool if o.fp == wanted_fp]
    elif request.type == "annual":
        pool = [o for o in observations if o.type == "annual"]
    else:
        quarters = [o for o in observations if o.type == "quarter" and o.fp in ("Q1", "Q2", "Q3")]
        # A 3-month period reported in a 10-K carries the filing's fp (FY): it is the reported Q4.
        quarters += [replace(o, fp="Q4") for o in observations if o.type == "quarter" and o.fp == "FY"]
        if metric.kind != "per_share":  # per-share values can't be subtracted: share counts differ by period
            derived = [q for a in observations if a.type == "annual" and (q := _q4(a, observations))]
            quarters += [q for q in derived if q.end not in {o.end for o in quarters}]
        pool = [o for o in quarters if request.quarter is None or o.fp == f"Q{request.quarter}"]
    if request.fiscal_year is not None and not request.latest:
        pool = [o for o in pool if o.fy == request.fiscal_year]
    return max(pool, key=lambda o: o.end, default=None)


# --- text and claims (R17, R18) ---


def period_label(o: Observation) -> str:
    year = f"fiscal year {o.fy}" if o.fy else "the fiscal year"
    if o.type == "instant":
        return f"{o.end.isoformat()} (end of {o.fp + ' of ' if o.fp and o.fp != 'FY' else ''}{year})"
    if o.fp in ("Q1", "Q2", "Q3", "Q4") and o.type == "quarter":
        return f"{o.fp} of {year} ({_dates(o)})"
    return f"{year} ({_dates(o)})"


def _dates(o: Observation) -> str:
    return f"{o.start.isoformat() if o.start else '?'} to {o.end.isoformat()}"


def amount(value: Decimal, kind: Kind, unit: str = "USD") -> str:
    """A value as written in claim text (R17): "$13,377 million", "$1.46", "1,636.0 million shares";
    another currency by its code ("EUR 7,571 million")."""
    sign = "-" if value < 0 else ""
    v = abs(value)
    currency = unit.split("/")[0]
    money = "$" if currency == "USD" else f"{currency} "
    if kind == "per_share":
        return f"{sign}{money}{v:,.2f}"
    if kind == "shares":
        return f"{sign}{v / Decimal(1_000_000):,.1f} million shares"
    if v >= 1_000_000_000:
        return f"{sign}{money}{v / Decimal(1_000_000):,.0f} million"
    if v >= 1_000_000:
        return f"{sign}{money}{v / Decimal(1_000_000):,.1f} million"
    return f"{sign}{money}{v:,.0f}"


def _figure(value: Decimal, kind: Kind, o: Observation) -> FigureV3:
    note = None
    if o.first is not None and o.first_fact is not None:
        first = amount(o.first, kind, o.unit)
        note = f"first reported {first} in the {o.first_fact.form} filed {o.first_fact.filed}"
    return FigureV3(
        value=amount(value, kind, o.unit), unit=o.unit, period=period_label(o), computed=o.computed, note=note
    )


def filing_index_url(cik: int, accession: str) -> str:
    return f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{accession}-index.htm"


def _citations(cik: int, o: Observation) -> list[XbrlCitation]:
    return [
        XbrlCitation(
            accession=f.accn,
            form=f.form,
            filing_date=f.filed,
            url=filing_index_url(cik, f.accn),
            concept=o.concept,
            period_start=f.start,
            period_end=f.end,
            value=format(f.val, "f"),
            unit=o.unit,
        )
        for f in o.sources
    ]


def _pct(a: Decimal, b: Decimal) -> str:
    return f"{a / b * 100:,.1f}%"


@dataclass
class Figures:
    """Answers figure questions for one or two companies from SEC's data."""

    cache: FactsCache
    # A stored filing's pages by (company CIK, accession), or None (R20).
    pages: Callable[[int, str], list[tuple[int, str]] | None] = lambda cik, accession: None
    _facts: dict[int, CompanyFacts] = field(default_factory=dict)

    def facts(self, company: Company) -> CompanyFacts:
        if company.cik not in self._facts:
            facts = self.cache.get(company.cik)
            if not facts.has_us_gaap and facts.has_ifrs:
                raise NoFigures(f"{company.name} reports under IFRS, which is not supported yet.")
            self._facts[company.cik] = facts
        return self._facts[company.cik]

    def observe(self, company: Company, name: str, request: PeriodRequest) -> Observation:
        metric = METRICS[name]
        observations = series(self.facts(company), metric)
        found = select(observations, metric, request)
        if found is None:
            raise NoFigures(_missing(company, metric, request, observations))
        return found

    def claims(
        self,
        companies: Sequence[Company],
        name: str,
        periods: Sequence[PeriodRequest],
        operation: str,
    ) -> list[ClaimV3]:
        """Claims for one figure question (R17, R18). Raises NoFigures with fixed text."""
        periods = list(periods) or [PeriodRequest(latest=True)]
        if operation == "change" and len(periods) >= 2:
            if name in METRICS:
                return [self._change(c, name, periods[0], periods[1]) for c in companies]
            # A ratio's change: both periods' values (code computes no change of a ratio).
            return [self._value(c, name, p) for c in companies for p in periods[:2]]
        if len(companies) == 2:
            return self._compare(companies, name, periods[0])
        return [self._value(companies[0], name, p) for p in periods[:5]]

    # one company, one period
    def _value(self, company: Company, name: str, request: PeriodRequest) -> ClaimV3:
        if name in RATIOS:
            label, top, bottom = RATIOS[name]
            a, b = self.observe(company, top, request), self.observe(company, bottom, request)
            if a.end != b.end or a.start != b.start or b.value == 0:
                raise NoFigures(
                    f"SEC's data has no matching {label} figures for {company.name} for that period."
                )
            text = (
                f"{company.name}'s {label} for {period_label(a)} was {_pct(a.value, b.value)}: "
                f"{METRICS[top].label} of {amount(a.value, 'usd', a.unit)} on {METRICS[bottom].label} of "
                f"{amount(b.value, 'usd', b.unit)}."
            )
            ratio = FigureV3(
                value=_pct(a.value, b.value), unit=None, period=period_label(a), computed=f"{top} / {bottom}"
            )
            return ClaimV3(
                text=text,
                citations=[*_citations(company.cik, a), *_citations(company.cik, b)],
                figures=[ratio, _figure(a.value, "usd", a), _figure(b.value, "usd", b)],
            )
        if name == FREE_CASH_FLOW:
            ocf = self.observe(company, "operating_cash_flow", request)
            capex = self.observe(company, "capital_expenditures", request)
            if ocf.end != capex.end or ocf.start != capex.start:
                raise NoFigures(
                    f"SEC's data has no matching cash flow figures for {company.name} for that period."
                )
            fcf = ocf.value - capex.value
            text = (
                f"{company.name}'s free cash flow for {period_label(ocf)} was "
                f"{amount(fcf, 'usd', ocf.unit)}: "
                f"operating cash flow of {amount(ocf.value, 'usd', ocf.unit)} minus capital expenditures of "
                f"{amount(capex.value, 'usd', capex.unit)}."
            )
            return ClaimV3(
                text=text,
                citations=[*_citations(company.cik, ocf), *_citations(company.cik, capex)],
                figures=[
                    FigureV3(
                        value=amount(fcf, "usd", ocf.unit),
                        unit=ocf.unit,
                        period=period_label(ocf),
                        computed="operating_cash_flow - capital_expenditures",
                    ),
                    _figure(ocf.value, "usd", ocf),
                    _figure(capex.value, "usd", capex),
                ],
            )
        metric = METRICS[name]
        o = self.observe(company, name, request)
        verb = "were" if metric.kind == "shares" else "was"
        when = f"at {period_label(o)}" if o.type == "instant" else f"for {period_label(o)}"
        text = f"{company.name}'s {metric.label} {when} {verb} {amount(o.value, metric.kind, o.unit)}."
        if o.computed:
            text += f" Computed as {o.computed}."
        return self._with_page(
            company.cik,
            ClaimV3(
                text=text, citations=_citations(company.cik, o), figures=[_figure(o.value, metric.kind, o)]
            ),
            o,
            metric.kind,
            WORDS.get(name, ()),
        )

    def _change(self, company: Company, name: str, p1: PeriodRequest, p2: PeriodRequest) -> ClaimV3:
        if name not in METRICS:
            return self._value(company, name, p2)
        metric = METRICS[name]
        a, b = self.observe(company, name, p1), self.observe(company, name, p2)
        if a.end > b.end:
            a, b = b, a
        diff = b.value - a.value
        pct = f" ({_pct(diff, abs(a.value))})" if a.value != 0 else ""
        text = (
            f"{company.name}'s {metric.label} was {amount(a.value, metric.kind, a.unit)} for "
            f"{period_label(a)} and "
            f"{amount(b.value, metric.kind, b.unit)} for {period_label(b)}, a change of "
            f"{'+' if diff >= 0 else ''}{amount(diff, metric.kind, a.unit)}{pct}."
        )
        figures = [_figure(a.value, metric.kind, a), _figure(b.value, metric.kind, b)]
        figures.append(FigureV3(value=amount(diff, metric.kind, a.unit), unit=a.unit, computed="difference"))
        if pct:
            figures.append(FigureV3(value=_pct(diff, abs(a.value)), unit=None, computed="percent_change"))
        return ClaimV3(
            text=text, citations=[*_citations(company.cik, a), *_citations(company.cik, b)], figures=figures
        )

    def _compare(self, companies: Sequence[Company], name: str, request: PeriodRequest) -> list[ClaimV3]:
        first, second = (self._value(c, name, request) for c in companies)
        if name in METRICS:
            ends = [self.observe(c, name, request).end for c in companies]
            if abs((ends[0] - ends[1]).days) > COMPARE_GAP_DAYS:
                second = second.model_copy(
                    update={
                        "text": second.text
                        + f" The two fiscal periods end on different dates ({ends[0]} and {ends[1]})."
                    }
                )
        return [first, second]

    def _with_page(
        self, cik: int, claim: ClaimV3, o: Observation, kind: Kind, words: tuple[str, ...]
    ) -> ClaimV3:
        """Add a page citation when the fact's filing is stored and code finds the value printed (R20)."""
        if o.computed or kind == "shares":
            return claim
        fact = o.sources[0]
        pages = self.pages(cik, fact.accn)
        if not pages:
            return claim
        found = find_on_pages(o.value, kind, pages, words)
        if found is None:
            return claim
        page, line = found
        citation = PageCitation(
            accession=fact.accn,
            page=page,
            excerpt=line,
            form=fact.form,
            filing_date=fact.filed,
            url=filing_index_url(cik, fact.accn),
        )
        return claim.model_copy(update={"citations": [*claim.citations, citation]})


def printed_forms(value: Decimal, kind: Kind) -> list[str]:
    """How a filing may print the value: in millions or thousands (dollars), or as is (per share)."""
    v = abs(value)
    if kind == "per_share":
        return [f"{v:,.2f}"]
    forms = []
    if v % 1_000_000 == 0:
        forms.append(f"{v / 1_000_000:,.0f}")
    if v % 1_000 == 0:
        forms.append(f"{v / 1_000:,.0f}")
    return forms


def find_on_pages(
    value: Decimal, kind: Kind, pages: Sequence[tuple[int, str]], words: Sequence[str] | None = None
) -> tuple[int, str] | None:
    """The first page and line printing the value (whole number match) next to one of the metric's words, or
    None (R20). The figures path always passes the metric's words; a metric missing from WORDS passes `()`,
    which matches nothing, so it gets no page citation. `None` matches by value only. A label word on the line
    keeps another line item's same number out, but not another period's column (PR #31 review)."""
    for form in printed_forms(value, kind):
        for page, text in pages:
            for line in text.splitlines():
                line = line.strip()
                labelled = words is None or any(w in line.casefold() for w in words)
                if 15 <= len(line) <= 1000 and labelled and figure_in_text(form, line):
                    return page, line
    return None


def _missing(
    company: Company, metric: Metric, request: PeriodRequest, observations: Sequence[Observation]
) -> str:
    """Fixed text for a period SEC has no figure for (R19)."""
    pool = [o for o in observations if o.type in (("instant",) if metric.instant else (request.type,))]
    latest = max(pool, key=lambda o: o.end, default=None)
    if latest is None:
        return f"SEC's data has no {metric.label} figures for {company.name}."
    asked = f"fiscal year {request.fiscal_year}" if request.fiscal_year else "that period"
    if request.quarter:
        asked = f"Q{request.quarter} of {asked}"
    source = latest.sources[0]
    return (
        f"SEC's data has no {metric.label} for {company.name} for {asked} yet; the latest is "
        f"{period_label(latest)}, {source.form} filed {source.filed}."
    )
