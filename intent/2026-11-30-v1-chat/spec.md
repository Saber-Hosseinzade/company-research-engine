# Spec: V1 chat with the filings agent

From: intent.md (Saber-Hosseinzade). Status: ready for review. Date: 2026-11-30.
Skills applied: security-policy, ai-design-standards.

## Requirements

Contract (schema version 2, next to schema version 1):

- R1. `/invocations` takes either body:
  - **Schema version 1** (`{ticker, question}`): answered exactly as today, as JSON. Prompts, graph and
    output are unchanged, so `make eval-v0` measures the same agent.
  - **Schema version 2** (`{"schema_version": 2, "conversation_id", "message"}`): answered as a server-sent
    event stream (`text/event-stream`).
  - Anything else gets 422 before any model call.
- R2. `conversation_id`: 33–100 characters of `[a-zA-Z0-9-_]`, starting with a letter or digit. It is
  created by the caller (128 random bits or more) and carries no identity. The caller also uses it as
  `runtimeSessionId`. `message`: 1–1,000 characters after trimming.
- R3. Each SSE line is `data: <JSON>` with a `type` field, in this order:
  - zero or more `status` events (`stage`: `resolving`, `planning`, `retrieving`, `drafting`, `checking`;
    plus `text`);
  - then either one `clarify` event (`text`), or an optional `summary`, zero or more `claim` events (a v1
    `Claim`) and one `done`;
  - `clarify` is also followed by `done`.

  `done` carries `status` (`answered`, `not_found`, `clarify` or, since v1.1, `not_covered`), `ticker` (or null), `disclaimer`,
  `dropped` and `run` (as in v1, no text). It is the last event.
- R4. A failure after the stream has started becomes one `error` event (`code` 502, 503 or 500, and the v1
  message text) followed by the end of the stream. It is never an HTTP status mid-stream. Invalid input is
  still an HTTP 422 before the stream starts.
- R5. Nothing unchecked is sent. A `claim` or `summary` event is sent only after `app.validate` has kept it,
  and after any re-draft has finished, so no sent claim is later withdrawn. Every answered turn's `done`
  carries the disclaimer, and the advice filter applies as in v1.

C1, company resolution (code, no model):

- R6. A fixed table maps names to the five tickers. Matching is case-insensitive and on word boundaries,
  except "Meta", which must be capitalised. The table:
  - NVDA: NVIDIA, Nvidia Corporation.
  - AMD: AMD, Advanced Micro Devices.
  - META: Meta, Meta Platforms, Facebook.
  - GOOG: Alphabet, Google, GOOG, GOOGL.
  - AMZN: Amazon, Amazon.com, AMZN.

  Ticker symbols match in upper case only.
- R7. Exactly one company named: that company. None named: the conversation's focus company (the ticker of
  its latest answered turn). More than one named, or none named and no focus: a `clarify` event with fixed
  text listing what is covered, and no model call. A named company outside the five ("Tesla") is not
  recognised. If no covered company is found, the turn clarifies with the covered list.
- R8. A reply that is only a company straight after a `clarify` turn answers the question that was
  clarified, for that company. Example: "Compare revenue" → clarify → "NVIDIA" answers "Compare revenue"
  for NVDA. "Only a company" means the company names plus filler words ("for AMD please", "I mean NVIDIA",
  "AMD's"). A reply with any other word ("AMD gross margin?") is a new question and replaces the pending
  one. A reply naming no covered company, with no focus, clarifies again and keeps the pending question.
  Amended 2026-11-30 during C1 (was: any reply naming one company answers the pending question; plan-c1.md,
  Departures).

C2, memory (AgentCore Memory, short-term only):

- R9. The stack creates one AgentCore Memory with event expiry 30 days, no memory strategies (so no model
  calls) and no execution role. Its ID is passed to the runtime as `MEMORY_ID`.
- R10. Per turn the agent:
  - reads the conversation's last 6 events (`ListEvents`, session = `conversation_id`, actor = the constant
    `chat`);
  - after the turn, writes 2 events: the user message, then the assistant's turn text (summary and claim
    texts, or the clarify text). Event metadata holds `ticker`, `status` and, for a clarify turn, the
    pending question.

  Failed turns (an `error` event) write nothing. No user identity is stored.
- R11. The planning step gets the earlier turns and rewrites the message into a standalone question for the
  resolved company ("and the year before?" → "What was NVIDIA's revenue in fiscal 2025?"). Retrieval,
  draft and validation run on that question as in v1. Without earlier turns, the plan prompt is the v1
  prompt.
- R12. The runtime role may call only `bedrock-agentcore:CreateEvent` and `bedrock-agentcore:ListEvents`, on
  that memory's ARN, with condition `bedrock-agentcore:actorId` = `chat`. The caller role is unchanged
  (invoke-only).

C3, streaming and deploy:

- R13. Events are sent as the graph's steps finish (LangGraph streaming of node updates), and flushed
  immediately (no buffering in the app).
- R14. Guardrails (`data/org-policies/`, git-ignored, attached by the user):
  - SCP 1 allows `bedrock-agentcore:CreateMemory`, `UpdateMemory`, `DeleteMemory`, `CreateEvent` and
    `ListEvents` (`Get*`/`List*` already allowed).
  - SCP 2 keeps `bedrock:*` denied, so memory strategies could not call models even if added by mistake.
  - Checker cases for these, problems=0.
- R15. `make chat-smoke` runs a scripted conversation against the deployed runtime. It fails on a wrong
  `done.ticker`, a missing or unexpected `clarify`, or an `error` event:
  - "What was NVIDIA's total revenue in fiscal 2026?" → NVDA;
  - "And the year before?" → NVDA;
  - "What about AMD?" → AMD;
  - "Compare Meta and Amazon" → clarify;
  - "Meta" → META.

  On the answer turns, `answered` and `not_found` both pass and the actual status is recorded: answer
  quality is out of scope for V1. It records time to the first event and to `done` for each turn, and the
  cost. Amended 2026-11-30 in C3's plan (was: `answered` required).
- R16. `docs/invoke-contract.md` gains a "Schema version 2 (chat)" section: request, events, errors,
  `conversation_id` rules, measured latency. Schema version 1 stays as documented.
- R17. Done means:
  - R15 passes on the deployed agent;
  - `make eval-v0` still runs to completion (scores recorded, not targeted);
  - the portfolio app's staging chat shows one follow-up that relies on the earlier turn, plus one
    clarify, with checked claims (this includes roadmap 3's R14).


V1.1 (amended 2026-12-01 from the portfolio staging report; plan-v1.1.md):

- R18. A chat message about a company outside the five, in a conversation already about a covered company
  ("Tesla revenue in 2025?" after NVIDIA), is not searched in the covered company's filings. The planning
  step names the other company; the turn sends a `summary` with fixed text listing the covered companies,
  then `done` with `status: "not_covered"` and `ticker: null`, with no retrieval or draft. Memory keeps the
  previous focus. Schema version 1 never returns it. After a two-company clarify, the reply's company gets a
  question about that company only. Figure units are not doubled ("65.5%", not "65.5% %"), and dollar
  figures show "$" in claim text; these two apply to schema version 1 notes as well (contract doc, v1
  Response section).

## Design

**Flow (schema version 2):**
1. Caller (Vercel route) → `InvokeAgentRuntime` with `runtimeSessionId = conversation_id`.
2. `/invocations` sees `schema_version: 2` and returns a `StreamingResponse` (`text/event-stream`).
3. `Agent.chat_events(conversation_id, message, memory)` yields events (amended in C3; `chat_turn` collects
   them): memory read → resolve company (code) →
   clarify or run the graph → per-node `status` events → validated `summary` and `claim`s → `done` → memory
   write.
4. AgentCore passes the SSE stream through (HTTP contract: "JSON/SSE output"). A container error before
   the stream reaches the caller as `RuntimeClientError` (HTTP 424, measured for 422).

**One agent, same jobs (A4, A5).** No new agent. Company resolution, the clarify decision and the pending
question are code. The only judgement added is rewriting a follow-up into a standalone question, inside the
existing planning call, so there is no extra model call per turn. Failure paths: clarify (code), `not_found`
(as v1), `error` event (as v1's 5xx).

**Memory layout.** Actor `chat` (constant: no identity), session = `conversation_id`. Events use the
conversational payload (role USER/ASSISTANT, text), with metadata `ticker`, `status` and `pending`. Only the
last 6 events are read; older turns stay stored until expiry, unused.

**Code.**
- New `app.company` (name table, `resolve`).
- New `app.memory`: a `ChatMemory` protocol, a boto3 `bedrock-agentcore` client implementation, and an
  in-memory fake for tests and local runs.
- `app.agent`: `chat_events` (and `chat_turn`, which collects them), plus the plan prompt with history (only
  when there is history).
- `app.api`: body dispatch and the SSE response.
- `app.runtime_client`: a streaming reader and `make chat-smoke`.

Local Compose runs use the in-memory fake when `MEMORY_ID` is unset.

**Infra.** `agentcore.Memory` (L2, `expiration_duration` 30 days, no strategies) in `ResearchStack`;
`MEMORY_ID` added to the runtime environment; one role policy statement (R12). Teardown: `make destroy`
deletes it with the stack (S6).

**Portfolio repo (its own intent).**
- A chat panel, and a route that streams `InvokeAgentRuntime`'s SSE body to the browser.
- `conversation_id` created per chat with a random UUID: 32 hex plus a prefix, at least 33 characters.
- Render `claim` events with citations, `clarify` as a question, and the disclaimer on `done`.
- One in-flight turn per conversation.

## How each constraint in the intent is met

| Constraint | Met by |
| --- | --- |
| Every claim checked in code before shown | R5: claims sent only after validation and any re-draft |
| Disclaimer and advice filter | R3 `done.disclaimer`, R5; `app.policy` unchanged (A12) |
| Short-term memory only; no model calls from memory | R9 no strategies; R14 SCP 2 keeps `bedrock:*` denied |
| No personal data in memory; no identity sent | R2 random `conversation_id`, R10 constant actor `chat`, no user field (S7) |
| Logs: IDs, counts, timings only | Existing logging rule; new logs carry `conversation_id` prefix, stage, counts, seconds (S9) |
| eu-central-1, folio-sandy, CDK teardown | R9 in `ResearchStack`; `make destroy` (S3, S6) |
| Narrow guardrail changes, re-checked | R12 (role: 2 actions, 1 resource, actor condition), R14 (S4) |
| Caller role invoke-only; schema version 1 unchanged | R1, R12 |
| Model output untrusted, schema-validated | Plan output stays a Pydantic model (`QueryPlan` gains `standalone_question`); memory text is data, never instructions (S10, S11) |
| Tests offline | Fake memory, fake chat model, `TestClient` streaming (A10) |

## Evaluation

- **Offline tests (A10):**
  - **name table:** each name maps to the right ticker, "metadata" does not match Meta, "Amazon" in a
    sentence matches, two names clarify;
  - **clarify then answer** (R8);
  - **memory:** a fake receives exactly 2 writes per answered turn and none after an error; the focus
    company carries over;
  - **SSE:** event order and types for answered, `not_found`, clarify and error-mid-stream; no `claim`
    before validation; a re-draft sends only final claims;
  - **v1 body:** same response as today (existing tests unchanged);
  - **infra synth:** one Memory with expiry 30 and no strategies; the role statement exactly as R12;
    `MEMORY_ID` set.
- **Guardrail checker:** R14, problems=0.
- **Deployed:** R15 `make chat-smoke`; `make eval-v0` runs (R17); a portfolio staging chat (R17).
- **A11:** the follow-up rewrite depends on the model, but answer quality is out of scope (intent), so it is
  checked only by R15's five scripted turns, not an eval set (concern 3).
- **Cost (A3, estimates):**
  - model spend per turn as v1: about $0.0015 measured. The plan prompt grows by up to 3 turns of text,
    estimated under $0.0005 more;
  - memory per turn: 2 events written and up to 6 read, each billed at the 12 KB minimum. That is
    24 KB × $1.00/GB plus 72 KB × $0.20/GB, under $0.0001;
  - storage: about $0.10 per GB-month, so negligible at chat volume;
  - build: under $0.10 (smoke runs, one `make eval-v0` at about $0.09).

## Open questions from the intent

- **Does AgentCore pass a stream through?** Yes: the HTTP protocol contract lists `/invocations` output as
  "JSON/SSE" with `Content-Type: text/event-stream`. How boto3 and the JS SDK expose it is measured in C3
  (concern 4).
- **AgentCore Memory API, IAM, pricing and expiry:**
  - API: `CreateEvent` and `ListEvents` (default 20, max 100 per call).
  - IAM: resource `memory/<id>`, condition keys `actorId` and `sessionId`.
  - Pricing: short-term $1.00/GB ingested, $0.20/GB retrieved, 12–64 KB per event billed, $0.10/GB-month
    storage. No free tier is listed.
  - Expiry: `EventExpiryDuration` in days, 3–3,650.
  - Sources, read 2026-11-30: API reference, CloudFormation reference, pricing page.
- **Name-to-ticker mapping and ask-back wording:** R6, R7.
- **How much history:** the last 3 turns (6 events), R10.
- **Who creates `conversation_id`:** the caller, R2.
- **Stream events and mid-stream errors:** R3, R4.
- **Cold start within Vercel's 120 s:** measured in R15. Cold was 36 s for v1. The first `status` event
  arrives once the container has started (concern 5).

## Areas of concern

1. **The first claim arrives only after the draft is complete.** The draft is one structured model call;
   claims are checked when it returns, and only after any re-draft (R5). So the user sees `status` events
   for about 8–30 s, then all claims within a fraction of a second. The intent's "each claim as soon as code
   has checked it" holds, but checking can't start earlier. Streaming claims while the model writes would
   need partial JSON parsing and a change to the re-draft rule. Accepted for V1 by the user (2026-11-30);
   revisit with answer quality. Owner: user.
2. **Memory stores message and answer text for 30 days.** Admins can type anything into a message. No
   identity is stored, and logs carry no text, but the stored text is not filtered. Owner: user (accepted
   in the intent's retention choice).
3. **The follow-up rewrite has no eval set (A11 not fully met).** It is a model judgement checked only by
   R15's scripted turns. A bad rewrite gives a wrong-but-checked answer: citations stay valid, but the
   question may be the wrong one. Owner: user (quality deferred by the intent).
4. **SSE through AgentCore, boto3, the JS SDK and Vercel is unmeasured.** Any layer could buffer the stream
   until the end, which would hide the progress events. Measured in C3: time to the first event versus
   `done` in R15, and again from staging. If buffered, the fallback is the same events in one JSON
   response. Owner: Claude (measure).
5. **One microVM per conversation.** Using `conversation_id` as `runtimeSessionId` keeps a conversation on a
   warm container. Each new conversation may start its own container, idle-stopped after 5 minutes. Cost is
   per vCPU and GB-second while active (v2 pricing). At admin volume this is estimated as negligible, but
   unmeasured. Owner: Claude (Cost Explorer after a week).
6. **Name matching is crude.** It misses misspellings, products used as names ("ChatGPT", "Instagram"),
   pronoun-only references in a new conversation, and "Amazon" used in another sense. Misses become a
   clarify, which is safe. Owner: Claude (tests); user (accept for V1).
7. **Anyone holding the caller role who knows a `conversation_id` can continue or read that conversation**
   through the agent. The ID is the only secret (128+ random bits); no per-user separation (intent: no
   identity). Owner: user.
8. **Guardrail change in the management account again** (R14), applied by the user. As before, outside Git.
   Owner: user.
9. **Two turns in one conversation at once** (double submit) can interleave memory writes; AgentCore may
   answer `RetryableConflictException` on the shared session. The portfolio app allows one in-flight turn
   per conversation. Owner: portfolio repo.
