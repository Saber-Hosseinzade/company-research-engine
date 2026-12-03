# Spec: XBRL figures layer

From: intent.md (Saber-Hosseinzade). Status: accepted 2026-12-03. Date: 2026-12-03.
Skills applied: security-policy, ai-design-standards.

User decisions in the intent and since: any SEC XBRL filer; `companyfacts` only (segments later); live
fetch with a short cache; citation = filing + XBRL fact (page when stored); single figure, change,
ratios and two-company comparisons in scope; answer quality is not a gate in this phase.

Measured while writing (2026-12-03, from the dev container): SEC's `company_tickers.json` is 0.8 MB with
10,348 tickers for 7,956 companies (1,423 companies have more than one ticker), fetched in 0.4 s.
`companyfacts`: AAPL 3.9 MB, MSFT 4.9 MB, JPM 8.2 MB, BRK-B 2.8 MB, TSLA 3.7 MB, PLTR 1.3 MB, AMD 3.7 MB,
each in 0.3–1.0 s; TSM 0.9 MB with `ifrs-full` facts only; ASML (20-F) uses `us-gaap`; SPY (an ETF)
returns 404. edgartools' dependencies in the venv: pyarrow 151 MB, pandas 58 MB, numpy 30 MB, edgar
19 MB, against a 682 MB runtime image.

## Requirements

Contract (schema version 3, next to 1 and 2):

- R1. `/invocations` accepts `{"schema_version": 3, "conversation_id", "message"}` with the same input
  rules and the same server-sent event stream as schema version 2 (`status`, `clarify`, `summary`,
  `claim`, `done`, `error`). Schema versions 1 and 2 keep their current behaviour (the stored companies'
  10-K text only), so `make eval-v0`, `make chat-smoke` and the portfolio app keep working unchanged.
- R2. In schema version 3, every citation has `kind`: `"page"` (as today: accession, page, excerpt) or
  `"xbrl"`: accession, form, filing_date, `url` (the filing's index page on sec.gov, built in code),
  `concept` (e.g. `us-gaap:NetIncomeLoss`), `period_start` (null for a balance-sheet date),
  `period_end`, `value` (the reported number, unscaled), `unit`; `page` and `excerpt` are null.
- R3. `done` in schema version 3 adds `tickers` (0–2 tickers) next to `ticker` (the first, or null).
  `status` is `answered`, `not_found`, `clarify` or `not_covered`, as in version 2.
- R4. A figure gains an optional `note`, set only by code, when SEC's data holds an earlier different
  value for the same period (R16).

Company registry (code):

- R5. `app.companies` loads SEC's `company_tickers.json` through the SEC client (R12), keeps it for 24
  hours in the process, and groups tickers by CIK (one company, several tickers: GOOG/GOOGL, BRK-A/BRK-B).
  If it cannot be loaded and none is held, the turn ends with error 503.
- R6. A company mention (from R9) resolves only if it appears in the message or in the earlier turns
  given to the model (case-insensitive), so the model cannot introduce a company (S10). Then, in order:
  1. exact ticker, when the mention is written in upper case ("ON", "ALL" and "A" are tickers);
  2. a fixed alias table in code (Google → GOOGL, Facebook → META, AWS → AMZN, and the current five
     companies' names);
  3. exact match on the normalised SEC title (case, punctuation and suffixes such as Inc, Corp,
     Corporation, Co, Company, Ltd, plc, Holdings, Group, N.V., S.A. and a leading "The" ignored);
  4. a normalised-title prefix that matches exactly one company.
  No match: `not_covered` with fixed text ("No SEC filer matches that name."). Several companies:
  `clarify` listing up to 5 as "Title (TICKER)" (SEC data, shown as text, cut to 60 characters each).
- R7. A message with no company uses the companies of the conversation's latest answered turn (R21);
  with none, a fixed `clarify` ("Which company? Give its name or ticker."). More than 2 companies:
  `clarify` ("I can compare at most two companies at a time. Which ones?").
- R8. After a clarify, a reply that is only companies and filler words (the v2 rule, applied after
  removing the resolved mentions) answers the pending question.

Understanding the turn (one model call):

- R9. Each schema version 3 turn makes one structured model call (`TurnPlan`, validated by Pydantic,
  S11) given the message and the last 3 turns (as `<turn>` data blocks, as today). It returns:
  `standalone_question`; `companies` (0–3 mentions as written); `kind` (`figures`, `text` or `advice`);
  for figures `metrics` (1–3 from the fixed list in R14, or `other`), `periods` (1–5 of: `annual` or
  `quarter`, `fiscal_year` or null, `quarter` 1–4 or null, `latest` true/false) and `operation`
  (`value`, `change`, `ratio`, `compare`); for text `queries` (1–4). Any value outside these fields fails
  validation (one retry, then error 502 as today).
- R10. `kind = advice`: `not_found` with fixed text; nothing is fetched (A12).

Routing (code):

- R11. Routing by rule:
  - `figures` with every metric in the list: the figures path (R12–R20), for any registry company,
    including the stored ones; one or two companies.
  - `text`, or a metric `other`: the text path (R22) when the company's filings are stored; otherwise
    `not_covered` with fixed text ("I can answer figure questions about {name} (revenue, profit, cash
    flow and the like), but its filing text isn't loaded yet."). Two companies on the text path: the
    v2 one-company `clarify`.

Figures path (code only, no model call after R9):

- R12. `app.sec` is the only module that calls SEC: User-Agent from `SEC_USER_AGENT` (required; unset:
  error 503 on the figures path), at most 5 requests per second per process, 10 s timeout, 2 retries with
  backoff on 429, 5xx and timeouts, responses capped at 20 MB and parsed into Pydantic models (S10, S11).
  SEC unreachable after retries: error 503.
- R13. `companyfacts` per CIK is cached in the process for `XBRL_CACHE_SECONDS` (default 3600), keeping
  only the concepts in the metric map, at most 200 companies (least recently used dropped). A 404 gives
  `not_found` with fixed text ("SEC has no XBRL figures for {name}."), as for ETFs and funds.
- R14. A fixed metric map in code lists, per metric, an ordered list of concepts and the expected unit.
  First list: revenue, cost of revenue, gross profit, research and development, selling general and
  administrative, operating income, net income, diluted EPS, basic EPS, operating cash flow, capital
  expenditures, cash and cash equivalents, total assets, total liabilities, stockholders' equity,
  long-term debt, shares outstanding. For each requested period, the first concept in the list with a
  fact for that period is used (so AMD's switch from `Revenues` to
  `RevenueFromContractWithCustomerExcludingAssessedTax` in 2018 is followed).
- R15. Periods, from each fact's `start` and `end`, never from `fy`/`fp` alone:
  - a quarter is a duration of 84–98 days, a year 350–378 days, anything else is year-to-date; a
    balance-sheet figure is an instant at the period end;
  - a period's fiscal-year and quarter label is the `fy`/`fp` of the earliest filing that reported that
    period (its own 10-Q or 10-K; later filings repeat it as a comparative);
  - Q4, when asked and not reported, is computed as the year minus the nine-month year-to-date of the
    same fiscal year, and marked computed;
  - `latest` is the latest period end held for that metric and period type.
- R16. When a period has several values, the latest filed is used; if an earlier filing reported a
  different value, the figure's `note` says "first reported {value} in {form} filed {date}".
- R17. Computed in code: `change` (difference and percent change between two periods), the fixed ratios
  (gross, operating and net margin; R&D to revenue; free cash flow = operating cash flow − capital
  expenditures) and `compare` (one metric, the same fiscal-year label, two companies; if their period
  ends are more than 31 days apart, the claim says so in fixed text). Formatting follows v1.1: dollars
  as "$13,377 million", per-share to 2 decimals, shares in millions, percentages to 1 decimal.
- R18. Claims are written from fixed templates in code naming the company (SEC title), the metric, the
  period label and its dates. No draft model call; no summary. Each figure carries its XBRL citation;
  the advice filter still runs on the text.
- R19. A requested period not in SEC's data gives `not_found` with fixed text naming the latest period
  held ("SEC's data has no {metric} for {period} yet; the latest is {period}, {form} filed {date}.").
  Another period is never used instead. A company with `ifrs-full` facts and no `us-gaap` facts gives
  `not_found` ("{name} reports under IFRS, which is not supported yet.").
- R20. When a fact's filing is stored (filings table), code searches its pages for the value as printed
  in millions or thousands; on a match the claim also gets a page citation with that line as the
  excerpt, checked by the existing excerpt check. No match: the XBRL citation only.

Memory and text path:

- R21. A schema version 3 turn stores 0–2 tickers in the turn metadata (comma-separated in the existing
  `ticker` key); the focus is those of the latest answered turn, kept only if they are in the registry.
  Single-ticker turns from version 2 read back as before.
- R22. The text path is today's graph (retrieve → draft → validate), started from R9's standalone
  question and queries (no separate plan call). The stored companies are the tickers in the filings
  table, read once per process. Amended in the build (plan.md): schema version 1 keeps its fixed ticker
  check, because reading the database first would wake Aurora before rejecting an invalid ticker.

Deploy, logs, docs:

- R23. `SEC_USER_AGENT` joins `SECRET_KEYS` (the app secret; the user sets it, S1) and
  `XBRL_CACHE_SECONDS` is a new setting (S2). No new AWS resource. `httpx` (already in the image
  through `openai`) becomes a direct dependency; no other package is added.
- R24. Logs carry CIK, metric names, counts, cache hits, SEC status codes and timings; no message,
  question or answer text (S9).
- R25. `docs/invoke-contract.md` gains a schema version 3 section; README and CLAUDE.md "What this is"
  say figures cite a filing and its XBRL fact, and text claims a filing page.

## Design

```
message ─► check (v2 rules) ─► memory.history ─► TurnPlan (MODEL, R9)
   ─► resolve mentions (CODE, app.companies, R5–R8) ─► clarify / not_covered ─► done
   ─► route (CODE, R11)
        ├─ figures: app.sec ─► companyfacts cache ─► metric map ─► periods ─► values ─► compute
        │           ─► template claims (+ page citation if stored) ─► claim events ─► done
        └─ text:    existing retrieve ─► draft (MODEL) ─► validate graph ─► claim events ─► done
   ─► memory.record (tickers, status, pending)
```

New modules: `app.sec` (HTTP, rate limit, retries, parsing), `app.companies` (registry and mention
resolution), `app.xbrl` (cache, metric map, period and value selection, computation, templates). The
agent gets a `chat_events_v3` next to `chat_events` (v2), sharing the text path. `app.company` stays for
version 2.

Model use (A4, A5): one call per turn reads the user's wording (which company, figure or text, which
metric and period); that is the only judgement. Everything after it is code. Failure paths: invalid
plan → 502; unknown company → `not_covered`; ambiguous → `clarify`; missing data → `not_found` with the
reason; SEC down → 503.

Own client, not edgartools in the image: `companyfacts` is plain JSON; what needs maintaining is the
metric map (R14), which is ours either way. edgartools would add ~260 MB of packages (measured above)
to the runtime image for a JSON read. It stays in the `fetch` group for ingestion. (Concern 3.)

AWS: none added. The runtime (PUBLIC network mode) calls data.sec.gov and www.sec.gov over HTTPS.

## How each constraint in the intent is met

| Constraint | Met by |
| --- | --- |
| Every number checked in code; arithmetic in code | Figures are SEC facts copied by code, computations in code (R15–R18); no model writes a figure on the figures path; text path unchanged |
| Analysis only, public data | R10, R18 advice filter; data from SEC only |
| Prefer a maintained library; one module of ours | Concern 3: own JSON client in `app.sec`, the only SEC caller (R12) |
| Say when no newer figures | R15 `latest` names the period, R19 fixed text; never another period |
| No keys; contact in `.env.local` / runtime settings | R23: `SEC_USER_AGENT` in the app secret (S1); rate limit R12 |
| eu-central-1, no new paid service, SEC data untrusted | No AWS resource (R23); Pydantic parsing, size cap, names shown as text (R6, R12) |
| Callers keep working | R1: versions 1 and 2 unchanged; version 3 is opt-in |
| One branch, one PR | `feat/xbrl-figures` |

## Evaluation

- Offline tests (A10): small hand-written `companyfacts`-shaped fixtures (synthetic, S7/S8), covering a
  concept change between years, a restatement, Q4 derivation, a 52/53-week year, an instant figure, an
  IFRS-only filer, a 404, two-company comparison with different year-ends, mention resolution (ticker
  case, alias, suffixes, prefix, ambiguous, absent from message), routing, and the v1/v2 paths unchanged.
- `make eval-xbrl` (A11, costs model tokens, live SEC): about 40 questions committed as a small golden
  file: 30 answerable across at least 15 companies outside the five (a bank, June and September
  fiscal years, a 52/53-week filer, a 20-F filer using US GAAP), 10 edge cases (ETF, IFRS filer, future
  period, unknown company, advice, segment question, three companies). Each item states the expected
  outcome (status, tickers, metric, period label). Metrics: end-to-end completion (no error event) with
  target 1.0 (the gate); status, company, metric and period accuracy reported, not gated (user).
- Deployed: `make chat-smoke` gains a version 3 script (a figure question for a company outside the
  five, a follow-up, a comparison, an uncovered text question); measures SEC reachability and latency
  from AgentCore. `make eval-v0` is run and reported (expected unchanged: version 1 path).
- Cost per figures turn (estimate): one plan call of ~2k input and ~200 output tokens, about $0.0005
  at Haiku 5.5 prices (estimate, not checked); no embedding. Text turns cost as today, less one plan call.
  Latency (estimate): plan 1–2 s plus SEC 0.3–1 s on a cache miss.

## Open questions from the intent

- Segments: out (user, 2026-12-03); a later feature reads per-filing XBRL instances.
- edgartools in the image or own client: own client (Design; concern 3).
- Concept mapping: fixed ordered map in code (R14); the model only names a metric from the list (R9).
- Several values for a period: latest filed, earlier value in `note` (R16).
- Periods, Q4, `fy`/`fp`: R15.
- Citation shape without a page: R2 (schema version 3); page added when stored (R20).
- Company resolution at ~10k names: R5–R8; quality unmeasured (concern 6).
- Cache: in-process, 1 hour, 200 companies (R13); SEC down → 503 (R12).
- Figures and text both apply to a stored company: figures path (R11).
- Deployed reach of data.sec.gov and first-call latency: measured at deploy (concern 9).

## Areas of concern

1. **Contract version 3.** A citation without a page changes what callers render, so version 3 is new and
   opt-in; the portfolio app must adopt it to use any of this. Version 2 stays as a second chat path to
   maintain. Owner: user (and the portfolio repo).
2. **The project's core sentence changes.** "Every claim and figure cites a filing page" becomes "cites
   a filing: a page for text, an XBRL fact for figures" (A7 allows a document citation; the fact is
   checked by construction). Owner: user.
3. **Own client against the intent's "prefer a maintained library".** The parsing is trivial JSON; the
   metric map is ours to maintain in both cases; edgartools adds ~260 MB to the image. Risk: unusual
   filers' tags missing from the map give `not_found`. Owner: user decides; Claude measures coverage in
   `make eval-xbrl`.
4. **Metric coverage unmeasured.** Banks, insurers and REITs tag revenue differently (JPM has 50,633
   us-gaap facts); some metrics will be `not_found` for them. Owner: Claude, measured in the eval.
5. **Fiscal-year labels.** The "earliest filing's `fy`/`fp`" rule (R15) is checked only on AMD so far;
   52/53-week years and odd year-ends may label a year off by one. Owner: Claude, tests and eval.
6. **Company resolution quality** at 7,956 companies (short tickers, similar names, the model
   misreading a mention) is unmeasured and not a gate. Owner: user accepted quality as non-gating.
7. **Every turn now pays a model call**, including clarify turns that cost nothing in version 2 (about
   $0.0005, estimate). Owner: user.
8. **SEC at question time.** Availability and rate limits become the agent's: the 5/s limit is per
   process, and AgentCore runs sessions in separate microVMs, so heavy parallel use could exceed SEC's
   10/s and get blocked; fine at today's traffic, not at scale. Owner: user; a shared cache or the V4
   watcher can fix it later.
9. **Runtime egress to sec.gov** is assumed (PUBLIC network mode reaches OpenRouter today) but not
   measured; first-call latency from eu-central-1 to SEC unknown. Owner: Claude at deploy.
10. **Cache staleness.** A filing published after a cache fill appears up to 1 hour later, and the agent
    answers from the older data without knowing. Owner: user (accept, or lower the TTL).
11. **Restated or reclassified values.** The latest filed value may differ from what the original 10-Q
    printed (AMD has 544 such periods), so a page citation (R20) may not find it in the original filing.
    Owner: Claude; the claim keeps the XBRL citation.
12. **Synthetic fixtures only** (S7, S8: downloaded data is not committed), so real-data surprises show
    up only in the eval and smoke runs. Owner: Claude.
13. **IFRS filers** (TSM and other 20-F filers using `ifrs-full`) are answered `not_found`. Owner: user,
    a later step.
14. **The contact address reaches SEC** in every request's User-Agent, as SEC requires; it is stored
    only in the app secret and `.env.local`. Owner: user (sets the secret).
