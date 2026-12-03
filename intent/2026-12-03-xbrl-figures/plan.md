# Plan: XBRL figures layer

From: intent.md and spec.md (`intent/2026-12-03-xbrl-figures/`). Accepted by: Saber-Hosseinzade. Date: 2026-12-03.

## Context

V2 makes figure questions work for any SEC XBRL filer (spec R1–R25), as the first step toward "end to
end for all SEC stocks" (answer quality not a gate). One `feat/xbrl-figures` branch, one PR at the end.
Intent (64f2898) and spec (4a6aa69) are committed. This plan becomes `plan.md` in that folder.

## Design decisions in this plan

- **Schema version 3 has its own output models** (`PageCitation | XbrlCitation`, discriminated by `kind`;
  `ClaimV3`, `FigureV3` with `note`). The v1 `Note`/`Claim`/`Citation` are not touched, so versions 1 and 2
  stay byte-identical. Text-path claims are converted to v3 by adding `kind: "page"`.
- **Spec amendment R22:** schema version 1 keeps its fixed ticker check (`check_scope` on `TICKERS`).
  Reading the stored set from the database first would wake Aurora for an invalid ticker and break v1's
  "422 before any model call or connection". Version 3 reads the stored set (`SELECT DISTINCT ticker FROM
  filings`, cached per process) only when a turn routes to the text path. Amended in `spec.md` in the
  same commit as the code.
- **Process-wide singletons** for the SEC client (rate limiter), the ticker registry (24 h) and the facts
  cache (1 h, 200 companies), shared by all requests in the container; injected into `Agent` so tests use
  fakes (A10).
- **The facts cache stores a reduced form**: per CIK only the concepts in the metric map, plus flags
  `has_us_gaap` / `has_ifrs`. A JPM file (8.2 MB) then costs a few hundred KB in memory (estimate).
- **No graph change for the text path:** v3 calls the existing graph from `retrieve` with the TurnPlan's
  question and queries (a `start_at="retrieve"` entry: state already carries `queries`).
- **HTTP via `httpx`** (`uv add httpx`; already in the image through `openai`). Rate limit: minimum 0.2 s
  between requests under a lock.

## Departures found while building

- **`TurnPlan` lives in `app.turn`, not `app.prompts`:** `app.prompts` → `app.xbrl` → `app.companies` →
  `app.company` → `app.prompts` was an import cycle. `app.turn` imports `_neutral` from `app.prompts`.
- **Ratios are named metrics** (`gross_margin`, `operating_margin`, `net_margin`, `rd_to_revenue`,
  `free_cash_flow`) next to the 17 base metrics; `operation: "ratio"` is accepted and answered as a value.
- **Page citations (R20) read the database only for the ingested companies' CIKs** (or once the process has
  read the stored filings for a text turn), so a figure question about any other company never wakes a
  paused Aurora. The check uses the company's CIK, not the accession prefix (filing agents file some
  10-Ks, e.g. Meta's 2026 10-K is `0001628280-…`).
- **Name prefixes need 3+ characters** ("on" is not ON Semiconductor).
- **Local eval fixes (2026-12-03):** apostrophes and spacing in names ("McDonald's", "Exxon Mobil"),
  whole-word matches inside a title ("Disney" → "Walt Disney Co"; several → clarify); any single reporting
  currency when USD is absent (ASML reports in EUR: "EUR 7,571 million"); fiscal labels from the dates when
  SEC's facts carry no `fy`/`fp` (Mastercard).
- **`app.memory` changed after the deploy (test-first fix, 655bbd3 + f2d9003):** AgentCore Memory accepts
  metadata values matching `[a-zA-Z0-9\s._:/=+@-]*`, at most 256 characters, so "AAPL,MSFT" (R21) and any pending
  question with ? ' , failed (ValidationException; the v2 pending question too). Such values are stored base64 with a
  `b64:` prefix, cut on a character to fit, so a long pending question comes back shortened (~189 bytes); plain
  values are unchanged. The bedrock-agentcore client now fails fast (5 s connect, 10 s read, 3 attempts in total)
  after one deployed read hung 300 s. The bug-fix test's retry assertion read botocore's key wrongly
  (`max_attempts`; botocore keeps `total_max_attempts`) and was corrected after unlocking.
- **Files outside the plan:** `Dockerfile` (`chmod -R a+rX` on the source: two files with mode 600 made the first
  deploy fail and roll back), `infra/README.md` (secret keys) and `infra/research_stack.py` (comment), and the
  process rule commit 3d8a075 (CLAUDE.md, `intent/README.md`, intent and spec skills).
- **Verifier fixes:** the advice filter runs on figure claims (R18); page citations on figure claims carry the
  filing's index `url`; a test covers the R23 settings.
- **PR #31 review, round 1 (fixed test-first, 6e58cc3):** a reported 3-month Q4 is used, and Q4 is never
  derived by subtraction for per-share figures (EPS); a page citation needs one of the metric's words on the
  line (`WORDS`); malformed SEC facts (dates, accession) skip their concept; a two-company change answers a
  change for each, a ratio's change gives both periods; a failed daily registry refresh keeps the registry held
  (retry in 10 min); a requested metric SEC lacks is said in a summary next to the answered ones; the ingested
  CIKs live in `app.edgar.CIKS` next to `TICKERS`.
- **Known limits, accepted for this phase (answer quality is not a gate):** a page citation matches a label
  word and the value on one line, not the period column, and the words are substrings ("cash" also matches "cash
  dividends"), so another line item printing the same number can still be cited; ratios and free cash flow get no
  period-gap note in a comparison; when one of two compared companies has no XBRL figures, the text names both; `SEC_USER_AGENT` is read once per process
  (a secret change needs a redeploy, as for the OpenRouter key); a text question checks the stored companies in
  the database and can wait for a paused Aurora (one 503 after 63.5 s on the first deployed smoke).

## Files that change

New:
- `src/app/sec.py` — `SecClient`: `get_json(url, max_bytes)`, User-Agent from settings, rate limit,
  timeout 10 s, 2 retries (429/5xx/timeout, backoff), `SecUnavailable` (→ 503), `SecNotFound` (404).
  Pydantic models for `company_tickers.json` rows and the `companyfacts` shape (S10, S11).
- `src/app/companies.py` — `Registry` (ticker → CIK, title, all tickers per CIK; 24 h), `normalise_name`,
  alias table (the five's names from `app.company._NAMES` + Google, Facebook, AWS), `resolve_mentions(
  mentions, texts, focus, pending) -> Resolved3 | Clarify | NotCovered` (R5–R8). Reuses `REPLY_FILLER` and
  the clean/normalise helpers from `app.company`.
- `src/app/xbrl.py` — `METRICS` (17 metrics: label, unit kind, ordered concepts), `RATIOS`, `FactsCache`,
  `CompanyFacts.reduce()`, period classing and fiscal labels (R15), Q4 derivation, value choice with
  first-reported note (R16), compute + format (R17, reusing `validate.dollar_text` style), template claims
  (R18), fixed not_found texts (R19), `find_on_pages()` for stored filings (R20, using
  `citations.figure_in_text` / `excerpt_on_page`).
- `golden/xbrl.jsonl` — ~40 committed eval items (question, expected status, tickers, metric, period label).
- `src/app/eval_xbrl.py` — runs items locally or against `--runtime-arn` via schema version 3; reports
  completion (gate 1.0) and status/company/metric/period accuracy (reported only).
- Tests: `tests/test_sec.py`, `tests/test_companies.py`, `tests/test_xbrl.py`, `tests/test_agent_v3.py`,
  `tests/test_eval_xbrl.py`; synthetic fixtures `tests/fixtures/companyfacts_*.json` and a small
  `company_tickers` fixture (hand-written, S7/S8).

Changed:
- `src/app/prompts.py` — `TurnPlan` model + `TURN_PLAN_SYSTEM` + `turn_plan_user` (R9); `PROMPT_VERSION`
  for v3 only (v1/v2 prompts unchanged).
- `src/app/note.py` — v3 models (R2–R4).
- `src/app/agent.py` — `Agent` gains optional `registry`, `figures`, `stored` providers; new
  `chat_events_v3` (R9–R11, R18–R22) next to `chat_events`; text path entry from `retrieve`.
- `src/app/memory.py` — record/read 0–2 tickers in the `ticker` key (R21); v2 reads unchanged.
- `src/app/api.py` — `/invocations` accepts integer 3 (`ChatRequestV3`, same rules as v2) → `chat_v3`;
  `db_agent` wires singletons; SEC errors map to 503 in `CHAT_ERRORS`.
- `src/app/store.py` — `stored_tickers(conn)` and page lookup by accession for R20.
- `src/app/config.py`, `.env.example` — `SEC_USER_AGENT` in `SECRET_KEYS`, `XBRL_CACHE_SECONDS` (R23, S2).
- `src/app/runtime_client.py` — `--chat-smoke-v3` script (figure question outside the five, follow-up,
  comparison, uncovered text question, ETF); `Makefile` targets `eval-xbrl`, `chat-smoke-v3`.
- `pyproject.toml`, `uv.lock` — `httpx` direct dependency.
- Docs: `docs/invoke-contract.md` (schema version 3 section), `README.md`, `CLAUDE.md` "What this is"
  (R25); `spec.md` R22 amendment; `PROJECT_CONTEXT.md` results.

## Order of work (commits on the branch)

1. **SEC client + registry** (R5–R8, R12, R23 settings, httpx). Tests: retries, 404, size cap,
   User-Agent missing, rate limit timing (fake clock), mention-in-text check, ticker case, aliases,
   suffix normalisation, unique prefix, ambiguous → clarify list, not_covered, focus, >2 companies,
   company-only reply after clarify.
2. **XBRL core** (R13–R20). Fixtures: concept change across years, restatement, Q4 derivation,
   52/53-week year, instant figure, YTD next to quarter, IFRS-only, 404. Tests per rule, plus
   formatting and template text, page search against a fake page store.
3. **Turn plan + agent v3 + memory + API** (R1–R4, R9–R11, R21, R22). Fake chat returning fixed
   `TurnPlan`s; tests for every route (figures 1/2 companies, text stored, text not stored, advice,
   metric `other`), event order, `done.tickers`, memory metadata, v1/v2 regression (existing tests pass
   untouched), 422 rules for version 3, SEC failure → `error` 503.
4. **Eval + smoke + docs** (R24, R25, Evaluation). `make eval-xbrl`, `make chat-smoke-v3`, contract v3,
   README, CLAUDE.md, spec R22 amendment.
5. **Local proof** (`make up`, real SEC + model, ask first: costs ~cents): a few v3 turns incl. a
   company outside the five, a comparison, ETF, IFRS filer; `make eval-xbrl` locally. Record results.
6. **Deploy** (ask first; user sets `SEC_USER_AGENT` in the app secret): `make deploy`,
   `make chat-smoke-v3`, `make chat-smoke` (v2), `make invoke` (v1), `make eval-xbrl --runtime-arn`,
   `make eval-v0` (reported). Record in `PROJECT_CONTEXT.md`.
7. **Verifier subagent**, `make check`/`typecheck`/`test`, push (ask), PR, `pr-loop`.

## Risks

- Riskiest: fiscal-year labelling and period choice (R15) on real filers (concern 5); caught by the eval
  and local proof, fixed in code, not in the gate.
- Metric map misses (banks, insurers: concern 4) → `not_found`; reported, not gated.
- The model returning mentions not in the text, or wrong kind → R6 code check, routing by rule.
- Mixing v2 and v3 on one conversation: not supported; v2 ignores a comma ticker focus (falls back to
  clarify). Documented in the contract.
- Runtime egress to sec.gov unmeasured until deploy (concern 9).

## Options not taken

- edgartools in the image (spec concern 3; ~260 MB).
- A model draft step for figure claims: templates are deterministic and need no validator pass (A4).
- Reusing v1 `Citation` with nullable page: would change v1/v2 output types.
- Reading stored tickers for v1's scope check: wakes Aurora before validation (R22 amendment).

## Proof

| Requirement | Shown by |
| --- | --- |
| R1, R3 | `test_api` v3 dispatch/422; `test_agent_v3` event order, `done.tickers`; existing v1/v2 tests unchanged |
| R2, R4 | `test_agent_v3` citation shapes; `test_xbrl` restatement note |
| R5–R8 | `test_companies` |
| R9–R11 | `test_agent_v3` routes with fake TurnPlans; `test_prompts` schema |
| R12, R13 | `test_sec`, `test_xbrl` cache TTL/LRU/404 |
| R14–R19 | `test_xbrl` fixtures per rule |
| R20 | `test_xbrl` page search with fake pages |
| R21 | `test_memory` comma tickers, v2 read-back |
| R22 | `test_agent_v3` text path from retrieve; `test_api` v1 422 without DB |
| R23, R24 | `test_config` secret keys; log assertions (no text) |
| R25 | docs diff; verifier |
| Evaluation | `make eval-xbrl` completion 1.0 locally and deployed; `make chat-smoke-v3` 5/5; `make chat-smoke`, `make invoke`, `make eval-v0` reported |

Checks before done: `make check`, `make typecheck`, `make test` (pasted), verifier subagent.
