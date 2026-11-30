# Plan: V1 chat, C2 memory

From: intent.md and spec.md (`intent/2026-11-30-v1-chat/`). Accepted by: Saber-Hosseinzade. Date: 2026-11-30.

## Context

V1 chat, milestone 2 of 3. C1 (company resolution, PR #26) is merged. C2 gives the agent conversation
memory (spec R9–R12):
- an AgentCore Memory resource;
- a chat turn that reads earlier turns, resolves the company, rewrites follow-ups, answers or clarifies,
  and records the turn;
- the runtime role and guardrail changes, and a deploy.

C2 doesn't change the API or contract: `/invocations` still speaks schema version 1 only. C3 adds the
schema version 2 SSE stream on top of `Agent.chat_turn`. C2 also settles the open C1 question: a
filler-only reply ("yes", "ok") after a clarify re-clarifies.

## Files that change

- **`infra/research_stack.py`** (R9, R12):
  - Add `agentcore.CfnMemory`: name `company_research_chat`, `event_expiry_duration=30`, no strategies,
    no execution role. The L1 resource is used because the L2 `Memory` always adds a service role
    (measured by synth).
  - Pass `MEMORY_ID` to the runtime environment, and add a `MemoryId` output.
  - Give the runtime role one statement: `bedrock-agentcore:CreateEvent` and `bedrock-agentcore:ListEvents`
    on the memory ARN, with condition `StringEquals bedrock-agentcore:actorId = chat`.
- **`src/app/config.py`, `.env.example`:** add `memory_id: str | None` / `MEMORY_ID=` (S2).
- **`src/app/memory.py`** (new, R10):
  - `ChatHistory` (frozen): `turns` (up to the last 3 `(user, assistant)` text pairs), `focus` and
    `pending`. `focus` is the ticker of the latest turn that resolved a company, answered or `not_found`.
    `pending` is the open question of the latest turn, set only if that turn was a clarify.
  - `ChatMemory` protocol: `history(conversation_id) -> ChatHistory` and `record(conversation_id, user,
    assistant, *, ticker, status, pending)`.
  - `AgentCoreMemory(client, memory_id)`, using the boto3 `bedrock-agentcore` data plane, actor `chat`:
    - `history`: `ListEvents` with `includePayloads`, `maxResults=100`, following `nextToken` for at
      most 5 pages. It sorts by `eventTimestamp`, keeps the last 6 events, and pairs USER and ASSISTANT
      events.
    - `record`: 2 `CreateEvent` calls. The USER event comes first, then the ASSISTANT event, with
      metadata `ticker`, `status` and `pending` as `stringValue`, and `clientToken` for retry safety.
  - `InMemoryChatMemory`: the fake for tests and local runs, used when `MEMORY_ID` is unset.
  - `python -m app.memory --check`: writes one synthetic turn to a new `check-<uuid>` session, reads it
    back, and checks the content, order, focus and timing. Logs carry no text.
- **`src/app/company.py`:** in `resolve`, a filler-only reply (no company, every word in
  `REPLY_FILLER`) while a question is pending gives `Clarify(WHICH_COMPANY, pending)`, even with a focus.
- **`src/app/prompts.py`:** `ChatPlan(standalone_question, queries)`, `CHAT_PLAN_SYSTEM` and
  `chat_plan_user(ticker, question, turns)`. Earlier turns go in `<turn>` blocks, marked as data, not
  instructions (S10). `PLAN_SYSTEM`, `plan_user` and `QueryPlan` are unchanged, so schema version 1 sends
  the model exactly what it sends today.
- **`src/app/agent.py`:**
  - State gains optional `history`. `_plan` uses `ChatPlan` and swaps in the standalone question when
    history is present; otherwise the v1 path runs unchanged.
  - New `Agent.chat_turn(conversation_id, message, memory) -> ChatTurn`. The steps: `history` →
    `resolve`, then either:
    - clarify: no model call; record the turn with status `clarify` and the pending question;
    - or run the graph with the ticker, question and history; record the turn with the note's summary and
      claim texts.

    A failure propagates without recording anything (R10). `ChatTurn` is `kind` (`answered`,
    `not_found` or `clarify`), `ticker`, `note`, `clarify_text` and `question` (the standalone question).
    C3 streams it.
  - `answer()` (v1) is unchanged.
- **`Makefile`:** `memory-check` target (`DB`-style: needs the `MemoryId` output and AWS env).
- **Tests:**
  - new `tests/test_memory.py`;
  - `tests/test_agent.py` (chat turns; `FakeChat` answers a `chat_plan`);
  - `tests/test_company.py` (the filler rule);
  - `tests/test_infra.py` (memory, role, environment).
- **`data/org-policies/build_policies.py`** (git-ignored; spec R14, the memory part):
  - SCP 1 `ALLOW["bedrock-agentcore"]` gains `CreateMemory`, `UpdateMemory`, `DeleteMemory` and
    `CreateEvent`. `ListEvents` and `GetMemory` are already allowed through `List*`/`Get*`.
  - New checks. Must-allow: those four, plus `ListEvents`. Must-deny: `StartMemoryExtractionJob`,
    `BatchCreateMemoryRecords`, `RetrieveMemoryRecords` and `DeleteEvent`, which stay outside the
    allow-list. `bedrock:InvokeModel` stays denied.
  - Run it: problems=0.

## Order of work

1. Branch `feat/v1-chat-c2` from `main`; commit this plan as `plan-c2.md`.
2. **Tests first, all failing:**
   - **company:** "yes" and "ok" after a clarify, with a focus → `Clarify` keeping the pending question.
   - **memory:** `AgentCoreMemory` against a fake boto3 client:
     - `record` sends 2 events with actor `chat`, session = the conversation ID, roles USER then
       ASSISTANT, the metadata as above, and a `clientToken`;
     - `history` handles events returned out of order and over 2 pages, and keeps the last 3 turns;
     - `focus` is the latest ticker, and `pending` only follows a clarify;
     - no text is in the log records.
   - **`InMemoryChatMemory`:** behaves the same.
   - **agent:**
     - first turn "What was AMD's revenue?" → answered AMD, 2 memory writes, the v1 plan prompt;
     - "and the year before?" → the `chat_plan` call contains the earlier turn, the draft uses the
       standalone question, and the answer is for AMD;
     - "Compare Meta and Amazon" → clarify with no model call;
     - "AMD" after it → answers the pending question;
     - a draft error → the exception propagates and nothing is recorded;
     - `answer()` gives the same calls and prompts as before (existing tests).
   - **infra:**
     - one `AWS::BedrockAgentCore::Memory` with `EventExpiryDuration` 30, no `MemoryStrategies` and no
       `MemoryExecutionRoleArn`;
     - the runtime environment has `MEMORY_ID`;
     - the role statement is exactly 2 actions on the memory ARN with the actor condition;
     - a `MemoryId` output;
     - the existing infra tests still pass (the role's service list gains only these two actions).
3. **Code** until the tests pass. Then `make check`, `make typecheck`, `make test`, and `make test-db`
   (unchanged paths, a sanity check).
4. **Guardrails:** builder change, problems=0. Show the user the SCP 1 lines to paste, as last time.
5. `verifier` subagent; commit; push and open the PR (ask); `pr-loop`.
6. **Deploy**, after the user has attached SCP 1 and approves:
   - run `cdk diff` first, then `make deploy` with the Vercel names (`CLAUDE.local.md`);
   - `make memory-check`: the write and read work, and the order AWS returns events in is recorded;
   - `make invoke` still answers (v1 unchanged);
   - record the results; push the measurements to the same PR.

## Risks

- **Riskiest: the deploy.** CloudFormation's Memory handler needs `CreateMemory` and tagging. If SCP 1
  isn't updated first, the stack rolls back (the user attaches it first, as before). The runtime image
  also changes (new code, unused until C3).
- **The `ListEvents` order is undocumented.** The code sorts by timestamp anyway; `memory-check` records
  the real order.
- **The `actorId` condition on `ListEvents` and `CreateEvent`** comes from the service reference, not a
  live test. `memory-check` runs as the dev role, not the runtime role, so it doesn't prove the runtime
  role's permission. That is proven in C3's first deployed chat turn. If it is denied, C3 fixes the
  statement (never `*`).
- **Prompt injection through stored turns:** earlier answers came from the model, and the user's messages
  are free text. They enter the chat plan prompt as delimited data; output is still schema-validated, and
  every claim is still checked against filings (S10, S11).
- **v1 regression:** guarded by leaving `PLAN_SYSTEM`, `plan_user` and `QueryPlan` untouched, and by the
  existing agent and API tests.

## Options not taken

- **The L2 `Memory` construct:** it creates a service role that no strategy needs. That is an extra IAM role
  and against R9.
- **A separate chat graph:** it would duplicate retrieve, draft and validate. Optional history in the
  existing state keeps one graph.
- **Reading only the last page of events:** the order is unknown; sorting a bounded read is safe.
- **Wiring `chat_turn` into `/invocations` now:** that would create a temporary contract between schema
  versions 1 and 2. C3 does it once, with SSE.

## Proof

| Requirement | Shown by |
| --- | --- |
| R9 | infra synth: Memory, expiry 30, no strategies or role; `MEMORY_ID`; `MemoryId` output |
| R10 | memory tests (2 writes, order, last 3 turns, focus, pending, nothing on error); agent chat-turn tests |
| R11 | agent test: `chat_plan` gets the turns, the draft uses the standalone question; v1 prompt unchanged without history |
| R12 | infra synth role statement; deployed proof in C3 (concern above) |
| R14 (memory part) | builder run: new must-allow and must-deny cases, problems=0 |
| C1 follow-up | company test: filler-only reply after a clarify re-clarifies |
| Deployed | `make memory-check`; `make invoke` still answers |
| All | `make check`, `make typecheck`, `make test`, `make test-db`; `verifier` subagent |

## Departures (2026-11-30, during the build)

- **`history` pairs every event read, then keeps the last 3 turns** (the plan said: keep 6 events, then
  pair). Same result; an orphan USER event (a failed ASSISTANT write) can't shift the pairs.
- **Events are sorted by time, then question before answer** when timestamps tie (verifier: a service keeping
  coarser timestamps would otherwise drop a turn when listing newest first). Timestamps are also strictly
  increasing per process (`_Clock`).
- **Guardrail builder:** the original must-deny case `bedrock-agentcore:CreateMemory` (in the "unused AgentCore
  features" group) moved to must-allow, since R14 now uses Memory; Gateway, Browser and Code Interpreter stay
  denied. 117 must-allow, 84 must-deny, problems=0.
- **The existing infra test's runtime environment set** gains `MEMORY_ID` (required by R9).
- **Added tests (verifier):** tied timestamps, the 5-page cap, and `tests/test_prompts_chat.py` for the chat
  plan prompt (turn blocks, neutralised `<turn>` tags, the length cut).
- **Measured order (deploy, 2026-11-30):** `ListEvents` returns events newest first, so the 5-page cap keeps the
  latest turns; a capped read now logs a warning (PR #27 review).
- **For C3 to decide (PR #27 review):** `record` makes two `CreateEvent` calls; if the second fails, the turn
  raises after the answer was computed and an orphan USER event stays (`_history` ignores it). C3 decides
  whether a failed memory write fails a streamed turn or is logged after `done`.
