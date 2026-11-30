# Plan: V1 chat, C3 streaming and deploy

From: intent.md and spec.md (`intent/2026-11-30-v1-chat/`). Accepted by: Saber-Hosseinzade. Date: 2026-11-30.

## Context

V1 chat, the last milestone. C1 (company resolution) and C2 (memory, deployed) are merged. C3 makes the
chat reachable: `/invocations` accepts schema version 2 and answers as a server-sent event stream (spec
R1–R5, R13), `make chat-smoke` drives a scripted conversation against the deployed agent (R15), the
contract and README document it (R16), and it is deployed. Three items carry over from C2:
- prove the runtime role's own memory access (the `actorId` condition) on a deployed chat turn;
- decide what a failed memory write does;
- add the docs.

No guardrail change: streaming uses the same `InvokeAgentRuntime` call. Schema version 1 stays
byte-identical.

## Design decisions in this plan

- **The memory write happens after `done`** (C2 carry-over). The user doesn't wait about 1 s for it
  (measured in C2). If it fails, the turn has already been answered: the failure is logged (no text), and
  that turn is missing from the next turn's history. A failed graph run writes nothing (as in C2).
- **Events come from the graph's own steps** (`graph.stream(..., stream_mode="updates")`), so `status`
  events reflect real progress. `answer()` (schema version 1) consumes the same generator. Its output and
  prompts are unchanged, guarded by the existing tests.
- **`make chat-smoke` accepts `answered` or `not_found`** on answer turns. It checks the resolved ticker
  and the `clarify` turns exactly, and records the actual status. Answer quality is out of scope for V1
  (intent), so a `not_found` must not fail the wiring test. Spec R15 is amended with this in the same PR.

## Files that change

- **`src/app/agent.py`:**
  - `_run` becomes `_steps(ticker, question, history)`, a generator. It yields the stage names as graph
    nodes finish and returns `(note, question)`. `answer()` drains it, so schema version 1 has the same
    behaviour.
  - New `chat_events(conversation_id, message, memory) -> Iterator[dict]` (R3, R5, R13):
    - `status resolving` → memory read → `resolve`;
    - then either `clarify` + `done(status=clarify)`;
    - or `status planning`, `retrieving`, `drafting`, `checking` (with `drafting` again on a re-draft) as
      nodes finish → `summary` (if any) → one `claim` per validated claim → `done`;
    - then the memory write; its failure is logged.

    Exceptions propagate to the caller, before `done` and before any write.
  - `chat_turn` (C2) is kept as a thin consumer of `chat_events`, so its tests keep working. Status texts
    name the company ("Finding NVIDIA's 10-K pages").
- **`src/app/api.py`** (R1–R4):
  - `/invocations` reads the JSON body. With `schema_version == 2` it validates `ChatRequest`:
    - `conversation_id`: 33–100 characters of `[A-Za-z0-9][A-Za-z0-9_-]*`;
    - `message`: checked by `check_message`;
    - anything invalid gets 422 before the stream starts.

    It then returns `StreamingResponse(text/event-stream)` with headers `Cache-Control: no-cache` and
    `X-Accel-Buffering: no`. Each event is `data: <json>\n\n`.
  - Any other body is validated as `ResearchRequest` (schema version 1), with the same 422 format
    (`RequestValidationError`) and the same JSON response as today.
  - A mid-stream exception becomes one `error` event (502, 503 or 500, with the v1 message text), then the
    stream ends.
  - A new dependency, `chat_memory()`, gives `get_memory()` cached per process; tests override it.
  - `/research` stays schema version 1 only (the local page).
  - Logs: path, status, stage counts and seconds; no text.
- **`src/app/runtime_client.py`:**
  - `chat_stream(client, runtime_arn, conversation_id, message)` calls `InvokeAgentRuntime` with the
    schema version 2 payload and `runtimeSessionId = conversation_id`, parses the SSE lines into events,
    and records the time to the first event and to `done`. A container 4xx/5xx raises `RemoteError`.
  - New `--chat-smoke`, the R15 script:
    - "What was NVIDIA's total revenue in fiscal 2026?" → NVDA;
    - "And the year before?" → NVDA, and needs memory;
    - "What about AMD?" → AMD;
    - "Compare Meta and Amazon" → clarify;
    - "Meta" → META.

    One new conversation. It prints a per-turn line (status, ticker, claims, first-event and total
    seconds, cost) and exits non-zero on any wrong ticker or clarify, or an `error` event. The `make
    invoke` path is unchanged.
- **`Makefile`:** a `chat-smoke` target.
- **`docs/invoke-contract.md`:** a "Schema version 2 (chat)" section (R16):
  - the request and `conversation_id` rules;
  - the event types and their order;
  - errors (422 before the stream, `error` events during it);
  - the memory behaviour (30 days, last 3 turns, write after `done`);
  - measured latency, filled in after the deploy.
- **`README.md`:** a short chat section pointing to the contract and `make chat-smoke`. CLAUDE.md's status
  line is updated when V1 is done (after R17), not in this PR.
- **`intent/2026-11-30-v1-chat/spec.md`:** R15 amended (answered or `not_found` on answer turns).
- **Tests:**
  - **`tests/test_agent.py`:**
    - the event sequences for answered, `not_found`, clarify (no model call) and a re-draft (only the
      final claims, after `checking`);
    - a mid-graph exception (no `done`, no write);
    - a memory write failure after `done` (events complete, error logged);
    - `answer()` unchanged.
  - **`tests/test_api.py`:**
    - schema version 2 gives `text/event-stream` with `data:` framing, in order;
    - a 422 for a bad `conversation_id`, an empty or too-long message, and an unknown `schema_version`;
    - an error mid-stream gives one `error` event with the right code;
    - schema version 1 tests unchanged (same 422 cases, same JSON).
  - **`tests/test_runtime_client.py`:** the SSE parser (multi-line chunks, a blank keep-alive), smoke
    evaluation of a fake event sequence, and a `RemoteError` on a non-200 status.

## Order of work

1. Branch `feat/v1-chat-c3` from `main`; commit this plan as `plan-c3.md`; amend spec R15.
2. Tests first, all failing (listed above).
3. Code: agent → api → runtime_client → Makefile. Then `make check`, `make typecheck`, `make test`,
   `make test-db`.
4. **Local proof (R13, no AWS):**
   - `make up` (Compose, in-process memory);
   - `curl -N` with a schema version 2 body, and timestamps on each line: status events arrive before the
     claims, not all at once at the end;
   - two turns on one `conversation_id` (the follow-up resolves NVDA), plus one clarify.
5. Docs: the contract section and README.
6. `verifier` subagent; commit; push and open the PR (ask); `pr-loop`.
7. **Deploy (ask):**
   - `cdk diff` (expected: the runtime image only);
   - `make deploy`;
   - `make chat-smoke`, which also proves the runtime role's `CreateEvent`/`ListEvents` with the actor
     condition (turn 2 needs history). If denied, fix the statement, never with `*`;
   - `make invoke` (schema version 1 still answers);
   - with your OK: one `make eval-v0` run (about $0.09; R17 says it must still run, scores recorded but
     not a target).

   Record the results in the contract doc, PROJECT_CONTEXT Results and the PR.
8. Hand off to the portfolio repo: an updated contract and a prompt for its chat UI. R17's staging chat
   (which includes roadmap 3's R14) is done there, then recorded here. Tag `v1` after that, and update
   CLAUDE.md's status line.

## Risks

- **Buffering anywhere** (AgentCore, the boto3 or JS SDK, Vercel) would hide progress (spec concern 4).
  Measured locally (step 4) and deployed (the first-event versus `done` times in chat-smoke). If AgentCore
  buffers, the events still arrive, all at once, and the contract doc says so.
- **The runtime role's memory access is unproven until step 7** (C2 carry-over).
- **The FastAPI body dispatch must keep the schema version 1 behaviour,** including FastAPI's 422 shape.
  Guarded by the unchanged existing API tests.
- **A long cold turn:** a first event only after the container starts. Measured by chat-smoke against
  Vercel's 120 s.
- **Turning `_run` into a generator touches the v1 path.** Guarded by the existing agent tests, `make
  invoke` and `make eval-v0` after the deploy.

## Options not taken

- **Writing memory before `done`:** about 1 s more for every turn, only to protect the next turn's context
  against a rare failure.
- **A separate `/chat` path:** AgentCore invokes one POST path, so the dispatch must happen on the body.
- **WebSocket `/ws`:** SSE is enough for one-way events and simpler for Vercel.
- **Token streaming:** out of scope (spec concern 1, accepted).

## Proof

| Requirement | Shown by |
| --- | --- |
| R1, R2 | API tests: v2 → SSE, v1 → JSON unchanged, 422s before the stream |
| R3, R5 | agent event-sequence tests (order, no claim before validation, re-draft gives final claims only, disclaimer in `done`) |
| R4 | API test: mid-stream exception → one `error` event; agent test: no write |
| R13 | local `curl -N` timestamps; deployed first-event vs `done` times |
| R15 | `make chat-smoke` on the deployed agent (5 turns), including memory via the runtime role |
| R16 | contract doc section, with measured latency |
| R17 | chat-smoke + `make eval-v0` run here; the staging chat in the portfolio repo (recorded later) |
| C2 carry-overs | chat-smoke turn 2 (role access); the write-after-`done` test; docs |
| All | `make check`, `make typecheck`, `make test`, `make test-db`; `verifier` subagent |

## Departures (2026-11-30, during the build, after the verifier)

- **Schema version 1's 422 body keeps FastAPI's shape:** `/invocations` now parses the body itself, so
  validation errors are re-raised with the `"body"` location prefix FastAPI used before. A test pins it.
- **`schema_version` must be exactly the integer 1 or 2** (absent = 1). The string `"1"`, `2.0`, `true` and
  `null` get 422; the contract doc says so.
- **Chat memory is made on first use** (a provider dependency), so schema version 1 requests never touch it.
- **`chat_stream` reads with `chunk_size=1`:** botocore's default 1,024-byte reads would hold the ~100-byte
  events back, making the deployed first-event time look like buffering.
- **The memory write runs in a `finally` around `done`** (PR #28 review): a caller that closes the stream right
  after `done` still has the turn remembered (test added). The spec's Design text now names `chat_events`.
- **The `done` event also carries `question`** (the standalone question answered, or the pending one), an
  additive field useful to the UI.
- **Added tests:** the 422 shape, strict `schema_version` values, lazy memory, write-after-`done` ordering,
  the `X-Accel-Buffering` header, a chat log line with no text, the chunk size, `ClientError` →
  `RemoteError`, and an unexpected clarify on an answer turn.
