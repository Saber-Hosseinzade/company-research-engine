# Plan: V1 chat, C1 company resolution

From: intent.md and spec.md (`intent/2026-11-30-v1-chat/`). Accepted by: Saber-Hosseinzade. Date: 2026-11-30.

## Context

V1 chat lets the portfolio app talk with the agent without picking a company. The spec (R1–R17) is
accepted. It is built in three PRs (user decision): C1 company resolution, C2 memory, C3 streaming and
deploy. C1 delivers R6–R8 as pure code. It has no model call, no AWS, no API or contract change, and
nothing user-visible yet: C2 and C3 wire it into the chat turn. Schema version 1 is untouched.

## Files that change

- `src/app/company.py` (new):
  - `NAME_PATTERNS`: a ticker → compiled regex table, per R6.
    - Case-insensitive, word-bounded: NVIDIA, Nvidia Corporation, AMD, Advanced Micro Devices,
      Meta Platforms, Facebook, Alphabet, Google, Amazon, Amazon.com.
    - Case-sensitive: `Meta` (so "metadata" and "meta" don't match), and the ticker symbols NVDA, AMD,
      META, GOOG, GOOGL, AMZN (upper case only, word-bounded).
    - The message is NFKC-normalised with whitespace folded first. Not `citations.normalise`, which
      case-folds.
  - `companies_in(message) -> set[str]`: the tickers named. GOOGL is folded to GOOG via `edgar.ALIASES`.
  - Result types, frozen dataclasses: `Resolved(ticker, question)` and `Clarify(text, pending)`.
  - `resolve(message, focus: str | None, pending: str | None) -> Resolved | Clarify` (R7, R8):
    1. If `pending` is set and the message names exactly one company: `Resolved(that, pending)`.
    2. Exactly one named: `Resolved(that, message)`.
    3. Several named: `Clarify(one-company text, pending=message)`.
    4. None named, with a focus: `Resolved(focus, message)`.
    5. None named and no focus: `Clarify(covered-companies text, pending=message)`.

    The clarify texts are fixed strings built from `prompts.COMPANY_NAMES` (no model). `focus` is
    validated against `edgar.TICKERS`.
- `tests/test_company.py` (new): table-driven cases (below).
- `intent/2026-11-30-v1-chat/plan-c1.md`: this plan.

No change to `agent.py`, `api.py`, the infra or the contract doc in C1.

## Order of work

1. Commit this plan as `plan-c1.md`.
2. **Tests first** (`tests/test_company.py`), all failing (module missing):
   - Each name and symbol in R6 maps to its ticker. Lower-case "amd", "nvidia" and "google" match;
     "nvda" does not (symbols are upper case only).
   - "META" and "Meta" match; "meta", "metadata" and "Metaverse" do not.
   - "Amazon.com" and "Amazon's revenue" → AMZN; "GOOGL" → GOOG; "Alphabet (Google)" → one company, GOOG.
   - "Tesla revenue?" with no focus → `Clarify` naming the five covered companies, pending set.
   - "and the year before?" with focus NVDA → `Resolved("NVDA", message)`.
   - "Compare Meta and Amazon" → `Clarify`, pending = the message.
   - "NVIDIA" with pending "Compare revenue" → `Resolved("NVDA", "Compare revenue")` (R8).
   - Pending set and a message naming two companies → `Clarify` again, pending kept.
   - Pending set and a message naming none, with a focus → `Resolved(focus, message)`. The new message
     wins, the pending question is dropped: the user moved on.
   - Unicode: a non-breaking space or full-width letters still match.
   - An invalid focus (`"TSLA"`) is ignored → clarify.
3. **Code** `app/company.py` until the tests pass.
4. `make check`, `make typecheck`, `make test`; `verifier` subagent; commit.
5. **PR** (ask before pushing): intent, spec, plan-c1 and C1 code. Then `pr-loop`.

## Risks

- **Regex edge cases** (spec concern 6):
  - possessives ("NVIDIA's"), punctuation, and "Amazon.com" (dot inside a word boundary);
  - "AMD" as a lower-case word ("amd" is not an English word, so allowed).

  Covered by tests; misses become clarify, which is safe.
- **The rule order when both `pending` and a focus exist** is a design choice (step 2 cases). If C2 needs
  it different, C2's plan changes it with a test.
- **Low risk overall:** a new module with no callers yet.

## Options not taken

- **Model-based company detection:** rule A4. Names are a fixed list, so code does it deterministically
  and cheaply.
- **Reusing `citations.normalise`:** it case-folds, which breaks the case-sensitive "Meta" and symbol
  rules.
- **Fuzzy matching or a misspelling tolerance:** out of V1 scope (concern 6). Clarify covers misses.

## Proof

| Requirement | Shown by |
| --- | --- |
| R6 | `tests/test_company.py` name and symbol table cases, case rules, Unicode |
| R7 | resolve cases: one, several, none with focus, none without focus, outside company, invalid focus |
| R8 | pending + one company → pending question answered; pending + two → clarify again |
| All | `make check`, `make typecheck`, `make test`; `verifier` subagent |

## Departures (2026-11-30, during the build, after the verifier)

- **A pending question is answered only by a company-only reply.** A reply counts when, after removing the
  company names, only filler words remain (`REPLY_FILLER`: "for", "please", "I mean", "and", a possessive
  "s"…). Any other word makes it a new question that replaces the pending one. The first draft allowed any
  3 extra words, so "AMD gross margin?" still answered the old question (PR #26 review); spec R8 is amended
  to match. The plan's rule 1 would have answered the old question instead ("What was AMD's
  revenue in fiscal 2025?" after a clarify answered "Compare revenue" for AMD).
- **A reply with no covered company and no focus keeps the pending question** and clarifies again, as the
  several-companies case already did. The plan's rule 5 would have replaced it with the reply.
- **GOOGL comes from `edgar.ALIASES`** (symbol patterns are built from the ticker and its aliases), as the
  plan says; the first draft hard-coded it.
- **Added tests:** standalone GOOGL; lower-case `goog`, `googl`, `amzn` and "MeTa" rejected;
  company-only replies; a full new question replacing the pending one; no covered company keeping it.
- **For C2 to settle (PR #26 second review):** a reply with no company after a clarify ("yes", "ok"), in a
  conversation that has a focus, follows R7 and answers that reply for the focus company, dropping the
  pending question. C2's plan decides whether such filler-only replies should re-clarify instead, with a test.
