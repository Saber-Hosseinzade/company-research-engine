# Intent: XBRL figures layer

Author: Saber-Hosseinzade. Status: done 2026-12-03 (PR #31; deployed, eval-xbrl completion 1.000). Date: 2026-12-03.

## Problem

The agent answers only about 5 companies (NVDA, AMD, META, GOOG, AMZN), from 16 ingested 10-Ks. Any
other listed company gets `not_covered`. The goal for the coming features is that the agent works end
to end for every stock that files with the SEC; answer quality is not a goal in this phase (user,
2026-12-03).

Pre-indexing the full text of every filing for ~1,000 companies is estimated at ~$60–80 to embed and
~50–60 GB in Aurora, plus a large ingestion pipeline, for data that would mostly never be read
(estimate, 2026-12-03; not measured).

SEC publishes every figure a company tags in its 10-K and 10-Q filings as structured XBRL data. The
free `companyfacts` API (data.sec.gov) gives one file per company with every standard-tagged figure
since about 2009, each with period, unit, form, filing date and accession number. Checked for AMD on
2026-12-03: 3.7 MB, 24,249 facts, fiscal years 2010–2026. The agent does not use it today.

## Proposed outcome

- Figure questions work for **any SEC XBRL filer** (SEC's company ticker list), not only the 5
  ingested companies: a single figure, change over time (growth, multi-year trends), ratios (such as
  margins), and two-company comparisons ("Compare Meta and Amazon revenue"; today the chat asks to pick
  one). Text questions (risks, strategy) stay limited to companies whose filings are stored.
- Figures come from SEC's `companyfacts` data (one file per company), fetched live at question time and
  cached briefly; SEC's ticker list maps names to companies. The filing itself is not read for figures.
  Growth, ratios and comparisons are computed in code, never by the model.
- Each figure claim cites the filing (form, period, EDGAR link to the filing) and the XBRL fact it came
  from, and the page as well when that filing's pages are stored in Aurora (found there, no SEC call).
- Shared foundations that the next features (on-demand filing text, filing watcher) reuse:
  - a company registry keyed by CIK, built from SEC's ticker list, replacing the 5-ticker list;
  - one SEC client (User-Agent, rate limit, retries, cache) for all calls to SEC;
  - two kinds of checked source: a page with its excerpt, or an XBRL fact;
  - coverage read from data: text questions are covered when the company's filings are stored, so
    stored filings widen coverage with no code change;
  - routing of a question to the figures path, the text path, or both.
- Success, measured: questions about a sample of companies outside the current 5 run end to end
  (answer, clarify, not_found or not_covered; no errors), locally and deployed; the sample is chosen in
  the spec. Accuracy targets are not a gate in this phase; `make eval-v0` is run and reported only.

## Affected users and systems

- Users of the portfolio app's research chat (admin users), and the eval harness.
- The agent: company resolution, question routing, citations, the claim checks, and the chat contract
  (schema version 2) that the portfolio app copies.
- AgentCore Runtime: new outbound calls to data.sec.gov (no AWS resource added expected).
- SEC EDGAR: public API, 10 requests/s limit, requires a User-Agent with a contact address.

## Constraints

- Every number in a note is still checked in code against its source; arithmetic in code only.
- Analysis only: no buy/sell/hold, ratings or advice. Public data only.
- Prefer a maintained library to an own SEC parser; any library is reached through one module of ours,
  so it can be replaced without touching the rest.
- When a period has newer figures in SEC's data than the cache, or none yet (an earnings release comes
  before the 10-Q's XBRL), say so; never present an older period as the latest.
- No API keys needed; the EDGAR contact address stays in `.env.local` and the runtime's settings, never
  in the repo. Respect SEC's rate limit and fair-access rules.
- eu-central-1, profile `folio-sandbox`; no new paid service. Data from SEC is untrusted input.
- Existing callers keep working: schema version 1 (`make invoke`, `make eval-v0`) and version 2 chat.
- Whole feature on one branch, one PR when done and reviewed.

## Out of scope

- Filing text for companies not stored (next feature: on-demand filing text).
- Automatic checks for new filings (feature after that: EventBridge Scheduler, Lambda, SEC daily index).
- Earnings releases, non-GAAP figures and guidance (8-K EX-99.1 text; not in XBRL).
- Other filing types as text (8-K, proxy, 10-Q text); insider trades (Forms 3/4/5) and 13F.
- Answer quality work, such as the retrieval misses in `make eval-v0`.
- Storing XBRL data in Aurora; pre-warming companies.

## Open questions

- Segment and geography breakdowns ("AMD Data Center revenue") are not in `companyfacts`; they need
  each filing's own XBRL instance. In this feature or a later one?
- edgartools in the runtime image (adds ~28 packages incl. pandas, pyarrow) versus an own thin JSON
  client with a small concept map: decide on measured image size, cold start and mapping coverage.
- How a question maps to XBRL concepts (tags differ between companies and years; AMD revenue moved
  from `Revenues` to `RevenueFromContractWithCustomerExcludingAssessedTax` in 2018), and which part is
  code and which needs the model.
- Which value to use when a period has several (AMD: 544 periods restated or reclassified); suggested
  default: latest filed, and say when it differs from the first reported value.
- Periods: fiscal versus calendar years; quarter versus year-to-date facts in the same filing; Q4,
  which is usually not tagged directly; `fy`/`fp` describe the filing, not the fact.
- Citation shape for a figure with no page: what the contract carries and how the portfolio app shows
  it.
- Company resolution at ~10k names: ambiguous names, the clarify flow, and `not_covered` wording.
- Cache: where (in-process or shared), how long, and what happens when SEC is slow or down.
- Whether the deployed runtime reaches data.sec.gov without changes, and first-call latency.
