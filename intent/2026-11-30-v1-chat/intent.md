# Intent: V1 chat with the filings agent

Author: Saber-Hosseinzade. Status: done 2026-12-01 (PRs #26–#28; R17 met on portfolio staging). Date: 2026-11-30.

## Problem

The deployed agent answers one question at a time. Each call needs a ticker and a question, and the agent
remembers nothing between calls. The answer arrives only when the whole note is finished: about 11 s warm
and 36 s cold (measured 2026-11-30). Admin users of the portfolio app want to talk with it like a chat:
- ask without picking a company first;
- ask follow-ups ("and the year before?") that build on earlier turns;
- see progress and parts of the answer as soon as they are ready.

## Proposed outcome

V1 is "the portfolio app talks with the agent". Its first part is merged: the caller role, citation links
and schema version 1 (PR #22). This intent completes it with the chat:

- **Conversation memory:** each conversation has an ID, and the agent keeps its earlier turns in
  AgentCore Memory (short-term memory only). Turns expire after 30 days.
- **Company from the text:** the agent finds the company in the message. With none named, it follows the
  company the conversation is about. When it can't tell, or a message names more than one, it asks back
  instead of answering. One company per turn.
- **Streaming:** the agent sends progress as it works ("finding NVIDIA's 10-K pages", "drafting"), then
  each claim as soon as code has checked it. Nothing unchecked is ever shown, and there is no word-by-word
  typing.
- **Contract schema version 2** for the chat, next to schema version 1, which keeps working
  (`make eval-v0` and single-question callers).

The portfolio repo builds the chat UI under its own intent. Milestones: C1 company resolution, C2 memory,
C3 streaming.

Success:
- From the portfolio app's staging deployment, an admin has one multi-turn chat with a follow-up that
  relies on the earlier turn. That chat also meets an ask-back, and every claim shown arrives already
  checked. This includes R14 of `2026-11-30-portfolio-app-caller` (the first staging call).
- A short scripted multi-turn check against the deployed agent passes.
- `make eval-v0` still runs. Its scores are not a target in this phase.

## Affected users and systems

- Admin users of the portfolio app.
- The agent: request handling, the graph's entry, streaming output, the contract.
- folio-sandy:
  - AgentCore Memory, a new resource in the CDK stack;
  - the runtime role, which gains memory access;
  - the org guardrails (SCP 1 allow-list, SCP 2 limits).
- The portfolio repo: the chat UI and a streaming server route.
- OpenRouter spend: possibly an extra step per turn, decided in the spec.

## Constraints

- Every claim and figure is still checked in code before it is shown (CLAUDE.md core rule).
- Analysis only: every answer keeps the disclaimer and the advice filter.
- Short-term memory only. Long-term memory strategies call Bedrock models, which SCP 2 denies and which
  need asking first.
- No personal data in memory: only the conversation ID, the turns' text and the company. No user identity
  is sent to the agent, and the conversation ID carries none.
- Logs keep IDs, counts and timings only, never question or answer text.
- eu-central-1 and folio-sandy only; resources in the CDK stack with documented teardown.
- Guardrail changes as narrow as the calls need, re-checked by the policy builder.
- The caller role stays invoke-only. Schema version 1 does not change.

## Out of scope

- Answer quality and the eval targets (next phase).
- Several companies in one turn, and comparisons across companies.
- Long-term memory (summaries, extracted facts), and memory across conversations or users.
- Word-by-word token streaming.
- New companies, filing types or data.
- The portfolio app's UI design and release (its repo).

## Open questions

- Does AgentCore Runtime pass a streamed response through `InvokeAgentRuntime`, and how does the
  JavaScript SDK expose it? Check the docs, then measure.
- AgentCore Memory: the API calls, IAM actions, pricing per event, and how expiry is set.
- How company names map to the five tickers (names, former names, share classes), and the ask-back
  wording.
- How much of the earlier turns the agent uses (last N turns, the company in focus).
- Who creates the conversation ID: the app or the agent. Its format.
- Stream events: names, order and the final "done" event. How an error mid-stream looks.
- Does the Vercel route keep the stream within its 120 s limit on a cold start?
