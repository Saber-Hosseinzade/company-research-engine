# Plan: V1.1 chat fixes (from the portfolio staging report)

From: `intent/2026-11-30-v1-chat/` (spec amended, R18 added). Accepted by: Saber-Hosseinzade. Date: 2026-12-01.

## Context

V1 is tagged (`v1`, 1e5cd2b) and the portfolio app chats with the agent on staging. Its report (2026-12-01)
found five issues. One is a contract gap: an uncovered company after a covered one ("Tesla revenue?" after
NVIDIA) is searched in the covered company's filings (measured locally: `not_found` with ticker NVDA).
The other four are answer-shape bugs and wording. Plus one open question: does a client disconnect stop the
agent on AgentCore? It is measured here. Small fixes, no new AWS resources. Ships as v1.1 after a redeploy.

## Fixes

1. **A two-company question after a clarify** ("Compare Meta and Amazon" → clarify → "Meta" still compares
   both, so Meta's filings can't answer it). `CHAT_PLAN_SYSTEM` gains a rule: when the question names other
   companies besides the resolved one, rewrite it for the resolved company only. This is a prompt change
   (judgement, A4), measured by a local turn and `make chat-smoke` turn 5. Schema version 1 prompts are
   untouched.
2. **Percent and ratio figures show their unit twice** ("65.5% %"). In `validate._compute`, `percent_change`
   and `ratio` return the unit `None`, because the value already carries "%" or "x". Code, test-first.
3. **"$" missing in claim text** ("215,938 million"). When rendering placeholders into the text, a figure
   whose unit starts with "$" and whose value has no "$" is written as "$215,938". This covers a negative
   in brackets ("($1,200)") and leaves the value in `figures` exactly as printed (citations unchanged).
   Code, test-first.
4. **`not_covered`** (new spec R18):
   - `ChatPlan` gains `other_company: str | None`. The prompt asks for it when the latest message is about
     a company other than the resolved one, instead of it.
   - In the graph, a conditional edge after `plan_queries` ends the run when it is set (no retrieval or
     draft).
   - `chat_events` then sends `summary` with fixed text ("I can only answer from the 10-K filings of NVIDIA,
     Advanced Micro Devices (AMD), Meta Platforms, Alphabet and Amazon; <name> is not covered."), then
     `done` with `status: "not_covered"`, `ticker: null` and `question` = the message.
   - Memory records the turn with status `not_covered` and no ticker, so the focus stays on the previous
     company.

   Only the chat path (with history) can produce it; schema version 1 never does. The company name comes
   from the model, so it is cut to 60 characters and shown only as text.
5. **Contract wording:**
   - `conversation_id`: "32 hex characters from 16 random bytes (for example `chat-` + `secrets.token_hex(16)`)"
     instead of "a UUID".
   - The new `not_covered` status and its `summary` text.
   - A note that the HTTP status is parsed from AWS's error message text.
   - The disconnect measurement (below).

## Measurement: client disconnect

A one-off script in the scratchpad, not repo code. It uses `app.runtime_client`:
1. start a deployed chat turn;
2. read the first `status` event, then close the response stream;
3. wait 60 s;
4. read the conversation's memory (dev role, `AgentCoreMemory.history`) and the runtime log lines for that
   conversation.

Result: whether the agent finished the turn (an `answered` log line, the turn remembered) or stopped. It is
recorded in the contract and in Results. Cost: one turn, about $0.002.

## Files that change

- `src/app/prompts.py`: `CHAT_PLAN_SYSTEM` (fixes 1 and 4), `ChatPlan.other_company`, `NOT_COVERED_TEXT`.
- `src/app/agent.py`: the conditional edge after `plan_queries`, `not_covered` handling in `chat_events`
  and `chat_turn`.
- `src/app/validate.py`: `_compute` units (fix 2), placeholder rendering with "$" (fix 3).
- `src/app/runtime_client.py`: `check_turn` treats `not_covered` like `not_found` on answer turns. The
  smoke script is unchanged, with no Tesla turn: quality isn't a target, and the reply depends on the model.
- `docs/invoke-contract.md` (fix 5, R18).
- `intent/2026-11-30-v1-chat/spec.md`: R3 (`done.status` gains `not_covered`), new R18, and a note on fixes
  1–3.
- Tests:
  - `tests/test_validate.py`: the percent and ratio unit is `None`; "$" added to the text but not the
    figure value; brackets.
  - `tests/test_agent.py`: `other_company` set → events `status` resolving/planning → `summary` →
    `done(not_covered)`, with no retrieval call and memory keeping the earlier focus; not set → as before.
  - `tests/test_prompts_chat.py`: the system prompt carries the two rules.

## Order of work

1. Branch, then commit this plan as `plan-v1.1.md` with the spec amendment.
2. Tests first (all failing), then the code. `make check`, `make typecheck`, `make test`, `make test-db`.
3. Local proof (`make up`, about $0.006):
   - NVIDIA revenue → "Tesla revenue in 2025?" → `not_covered`;
   - "Compare Meta and Amazon" → "Meta" → a Meta-only question;
   - one figure with a dollar unit shows "$";
   - one percent change, if the model gives one.
4. `verifier`; commit; push and open the PR (ask); `pr-loop`.
5. Deploy (ask), then `make chat-smoke`, then the disconnect measurement. Record the results. After the
   merge: tag `v1.1` (ask), and tell the portfolio repo the contract changed (`not_covered`).

## Risks

- **Fixes 1 and 4 are prompt-driven.** The model may miss an uncovered company, giving today's
  `not_found` (safe), or wrongly flag a covered one (`not_covered` on a real question). The prompt states
  the resolved company explicitly. Measured locally and by chat-smoke, which has no uncovered turn, so a
  false flag would fail it.
- **The "$" rendering** must not double a "$" or mangle "(1,200)". Tests cover both.
- **Contract change:** `not_covered` is a new `done.status`. The portfolio app already shows unknown statuses
  as a finished turn, so the change is additive and `schema_version` stays 2.

## Proof

| Item | Shown by |
| --- | --- |
| Fix 1 | local turn ("Meta" after the clarify gives a Meta-only question); chat-smoke turn 5 |
| Fix 2, Fix 3 | `test_validate` cases |
| Fix 4 / R18 | agent event test, no-retrieval test, memory focus test; local Tesla turn |
| Fix 5 | doc diff |
| Disconnect | the measurement script's output, recorded |
| All | `make check`, `make typecheck`, `make test`, `make test-db`; `verifier`; deployed chat-smoke |

## Departures (2026-12-01, during the build)

- **A covered company is never `not_covered`.** The local proof showed the model flagging "Amazon" on "Meta"
  after "Compare Meta and Amazon". The flag is now ignored in code when the name matches one of the five
  (`app.company.companies_in`), and the prompt names the five and says never to flag them (tests added).
- **`check_turn` is unchanged:** chat-smoke asks only about covered companies, so a `not_covered` there is a
  false flag and must fail, which it does through the ticker check.
- **`_steps` returns `(note, question, not_covered)`;** `not_covered` turns carry the disclaimer and the plan
  call's `run` in `done`.
- **Verifier findings fixed (tests first):** no doubled "$" when the draft writes "$" or "US$" before a
  placeholder; "( 1,200)" → "($1,200)"; "US$"/"USD" units get "$"; U+2212 minus tested; a model
  `other_company` of "null"/"None" is ignored; "AWS" and "Amazon Web Services" now resolve to AMZN (also in
  chat resolution); the not_covered turn logs `status=not_covered`. The contract's v1 section states the
  figure changes (they apply to schema version 1 too), and spec R18 says so.
- **PR #30 review:** the model-supplied company name in the `not_covered` text is shown only when it looks like
  a plain name (letters, digits, spaces and `. , & ' ( ) -`, up to 60 characters and 6 words, no action words
  such as buy, sell or now, and no advice wording); otherwise "that company". Tests for both cases.
