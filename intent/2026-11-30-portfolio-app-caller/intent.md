# Intent: portfolio app calls the deployed agent

Author: Saber-Hosseinzade. Status: done 2026-12-01 (PR #22; R14 met on portfolio staging). Date: 2026-11-30.

## Problem

The agent runs on AgentCore Runtime (eu-central-1) but only a developer with AWS credentials can call it
(`make invoke`, `make eval-v0`). The portfolio management app (Next.js on Vercel, Supabase Auth) has
admin users who want to ask questions about a company's 10-Ks from inside the app, and it has no way to
reach the agent. Roadmap step 3 ("stock tool calls `/research`") assumed a contract agreed in that repo;
none exists yet.

What the agent returns today does not fully fit an outside caller:

- citations carry accession, page and excerpt but no link; the EDGAR link exists only on the local
  question page;
- the app lists GOOG and GOOGL as two instruments for one filer; the agent knows only GOOG;
- the request and response shapes and error codes are not written down for a caller.

## Proposed outcome

An admin signed in to the portfolio app picks a covered company, asks a question and reads the note
with its citations, each linking to the filing on EDGAR. The app's server calls the agent; the browser
never does.

This repo provides:

- a way for the portfolio app's Vercel project (Production and Preview environments) to invoke this
  runtime, and nothing else in the account, with no long-lived AWS keys stored in Vercel;
- the guardrail changes this needs, checked by the policy builder;
- a written invoke contract for callers: request, response (including a link per citation), errors
  (out of scope, not found, unavailable), expected latency;
- GOOGL accepted as GOOG.

The UI, server route, admin check and labels are built in the portfolio repo under its own intent and
process.

Success:

- one question asked from the portfolio app's staging deployment returns an answered note with valid,
  linked citations; an out-of-scope ticker returns the documented error with no model call;
- the Vercel identity can invoke this runtime and is denied every other action tried (measured);
- offline tests and `make eval-v0` keep their current results (contract changes add fields only).

## Affected users and systems

- Admin users of the portfolio app (sign-up closed; admins listed in its `public.admins` table).
- The portfolio app's Vercel project (Hobby plan, 300 s function ceiling; staging is a Preview).
- folio-sandy: IAM (an identity provider and a role), the AgentCore runtime, the CDK stack.
- The org guardrails in `data/org-policies/` (SCP 2 denies creating an identity provider today; the RCP
  limits STS).
- OpenRouter spend on the runtime's key.

## Constraints

- No long-lived AWS keys outside AWS; the runtime stays IAM/SigV4 only, so `make invoke` and `make eval-v0`
  keep working.
- Trust both Vercel environments of the one project (user decision 2026-11-30); any preview branch can then
  call the agent, so the app's server-side admin check is the user gate.
- Spend control: an OpenRouter credit limit on the runtime's key (set by the user) and the existing AWS
  budgets and anomaly alerts; no per-user cap in v1 (user decision). The app guards against duplicate calls.
- The app sends only ticker and question; no holdings, amounts or user identity reach the agent or its logs.
- Analysis only: notes keep their disclaimer; the app labels them as model output, not advice.
- eu-central-1 and folio-sandy only; no VPC, NAT or new hosted UI in AWS.
- Guardrail changes are as narrow as the allowed calls and are re-checked (problems=0) before attaching.

## Out of scope

- Storing notes, history or usage in the portfolio app (no migration in v1, user decision).
- Per-user rate limits or caps.
- Answer quality (next step after this one), new companies or filing types.
- Inbound JWT/OAuth auth on the runtime; a public or unauthenticated UI.
- The portfolio app's UI design, route code and its release to production (its repo).

## Open questions

- Which Vercel OIDC token claims to trust (team, project, environment) and the issuer mode; confirm from
  Vercel's docs, not memory.
- Whether the RCP lets a web-identity role assumption through as it stands.
- Contract versioning: how a caller learns of a breaking change.
- Link target: EDGAR document URL only, or also the page number for the user to find (EDGAR HTML has no
  stable page anchors).
- Cold-start latency when Aurora resumes from pause, against the app's function timeout.
- How the portfolio app's Vercel project name and team are kept out of tracked files (CDK context or
  `.env.local`).
