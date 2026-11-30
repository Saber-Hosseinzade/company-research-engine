# Spec: portfolio app calls the deployed agent

From: intent.md (Saber-Hosseinzade). Status: ready for review. Date: 2026-11-30.
Skills applied: security-policy, ai-design-standards.

## Requirements

Access (AWS side, CDK stack `CompanyResearchEngine`):

- R1. The stack creates an IAM OIDC identity provider for Vercel in team issuer mode: URL
  `https://oidc.vercel.com/<team>`, audience `https://vercel.com/<team>`. It uses the native CloudFormation
  resource (no custom-resource Lambda).
- R2. The stack creates a caller role whose trust policy allows only `sts:AssumeRoleWithWebIdentity` from
  that provider, with `aud` equal to `https://vercel.com/<team>` and `sub` equal to exactly one of
  `owner:<team>:project:<project>:environment:production` or `...:environment:preview` (StringEquals, no
  wildcards). Development tokens are not trusted.
- R3. The caller role's only permission is `bedrock-agentcore:InvokeAgentRuntime` on this runtime's ARN and its
  endpoints (`<runtime arn>/runtime-endpoint/*`). Maximum session length is 1 hour.
- R4. The team slug and project name come from CDK context or the environment (`VERCEL_TEAM`,
  `VERCEL_PROJECT`), like `OWNER`, and never from tracked files. When neither is set, the stack deploys
  without the provider and role, so existing deploys still work. A stack output gives the role ARN.
- R5. The runtime keeps IAM/SigV4 authorization; `make invoke` and `make eval-v0` work as before.

Guardrails (`data/org-policies/build_policies.py`, git-ignored, attached by the user in the management
account):

- R6. SCP 1 allows `iam:CreateOpenIDConnectProvider`, `DeleteOpenIDConnectProvider`,
  `TagOpenIDConnectProvider`, `UntagOpenIDConnectProvider`, `UpdateOpenIDConnectProviderThumbprint`,
  `AddClientIDToOpenIDConnectProvider` and `RemoveClientIDFromOpenIDConnectProvider`. SCP 2 denies them on
  any resource except the one Vercel team's provider, `arn:aws:iam::*:oidc-provider/oidc.vercel.com/<team>`.
  Amended 2026-11-30 (was `oidc.vercel.com/*`): with a wildcard, an intruder with admin could trust their own
  Vercel team, and the RCP does not cover `AssumeRoleWithWebIdentity` (plan.md, Departures).
- R7. The builder's checks gain cases. Must allow:
  - creating the Vercel provider;
  - creating, putting a policy on, and passing the `CompanyResearchEngine-*` caller role;
  - `InvokeAgentRuntime` by that role's session.

  Must deny:
  - any other OIDC provider (for example `token.actions.githubusercontent.com`);
  - SAML providers, as today.

  The RCP is not changed. A case confirms that `sts:AssumeRoleWithWebIdentity` is not in its scope and that an
  org-principal `InvokeAgentRuntime` passes. The run reports problems=0, and every policy stays under its
  size limit.

Contract (`/invocations`, additions only):

- R8. A ticker is upper-cased and trimmed, and `GOOGL` is accepted as `GOOG`, in `check_scope`, before any
  model call. Any other ticker outside the five still gives 422.
- R9. Each citation gains `url`: the EDGAR document URL
  `https://www.sec.gov/Archives/edgar/data/<cik>/<accession without dashes>/<primary document>`. The
  validator fills it from the filings table, as it fills `form` and `filing_date`; the model never writes
  it. The local question page uses the same function.
- R10. A `Note` gains `schema_version: "1"`. Additive changes keep the version; removing or renaming a field
  or changing its meaning bumps it.
- R11. `docs/invoke-contract.md` documents the contract for callers:
  - the SDK call (`InvokeAgentRuntime`, region eu-central-1, a fresh session ID of at least 33 random
    characters per request, carrying no user identity);
  - the request body and its limits (five tickers plus the GOOGL alias, question 1–1,000 characters);
  - the response fields;
  - errors (422 out of scope or bad question, 502 unreadable model output, 503 model or database unavailable,
    500 other);
  - `status: "not_found"` as a normal answer;
  - measured latency, warm and cold;
  - the disclaimer, which must be shown;
  - "send only ticker and question".

  It contains no account ID, team or project name.

Measurement:

- R12. After deploy, `iam simulate-principal-policy` on the caller role allows `InvokeAgentRuntime` on the
  runtime and denies these actions:
  - `StopRuntimeSession` and `UpdateAgentRuntime`;
  - `rds-data:ExecuteStatement` and `secretsmanager:GetSecretValue`;
  - `s3:ListAllMyBuckets` and `iam:CreateRole`.
- R13. Cold and warm latency through `make invoke` are measured and recorded. Cold means Aurora has been
  paused for at least 5 minutes and the session is new.
- R14. Done means:
  - the portfolio app's staging deployment gets one answered note with linked citations;
  - an out-of-scope ticker returns 422 with no model call (runtime log `status=422`, cost 0).

  The portfolio-side build happens in that repo; this repo records the result.

## Design

**Flow.** Admin browser → portfolio app server route (Supabase session plus `requireAdmin`) →
`@vercel/oidc-aws-credentials-provider` exchanges the function's OIDC token for 1-hour role credentials via
`AssumeRoleWithWebIdentity` → `InvokeAgentRuntime` (SigV4, eu-central-1) → the existing container's
`/invocations` → `Note` JSON → route → UI. Nothing new runs in AWS except IAM. No agent, model, prompt or
retrieval change (A4 and A5 unchanged: one agent, same failure paths: `not_found`, 422, 5xx).

**Why default audience.** A custom audience works only with the team issuer anyway. The default
(`https://vercel.com/<team>`) needs no extra token exchange and no extra audience on the provider.

**Why exact `sub`.** The claim has no branch. Exact environment values are the narrowest Vercel offers.
Preview trust, which admits every preview branch, is the user's decision; the app's server-side admin check
is the user gate.

**Infra.** `ResearchStack` takes optional `vercel_team` and `vercel_project`. When both are set it adds
`iam.OidcProviderNative`, the role (name prefix `CompanyResearchEngine-`, already allowed by SCP 2's role
rule) and a `CallerRoleArn` output. `infra/main.py` reads them like `OWNER`. Teardown stays `make destroy`
(S6): both resources are in the stack.

**Code.**
- `check_scope` normalises the ticker, with an alias map holding GOOGL→GOOG.
- One function builds the EDGAR URL. It moves from `store.page_view` to a shared helper; `page_view` and the
  validator both use it.
- `Citation.url: str | None`, set by the validator. `Note.schema_version`.

**Portfolio repo (for its own intent, not built here).**
- A route handler with `runtime='nodejs'`, `maxDuration` 120 s, and `requireUser` then `requireAdmin` on the
  server.
- Ticker from an instrument lookup, never from the browser alone.
- Env `AWS_ROLE_ARN`, `AWS_REGION=eu-central-1` and `AGENT_RUNTIME_ARN` per environment.
- Packages `@aws-sdk/client-bedrock-agentcore` and `@vercel/oidc-aws-credentials-provider` (the human
  installs them).
- An idempotency guard against double submits.
- Show the disclaimer and a "model output, not advice" label. Only http(s) links.
- Log ids, status and timing only.

## How each constraint in the intent is met

| Constraint | Met by |
| --- | --- |
| No long-lived AWS keys outside AWS | R1–R3: OIDC role, 1-hour credentials; no IAM user or access key (SCP 2 still denies them) |
| Runtime stays IAM/SigV4; `make invoke`, `make eval-v0` work | R5; no authorizer change |
| Trust both Vercel environments of the one project | R2 (exact `sub` values; development excluded) |
| Spend: OpenRouter credit limit + AWS budgets, no per-user cap | Unchanged budgets and anomaly alerts. The credit limit is a user step before R14. R3: the role can only invoke |
| Only ticker and question reach the agent | R11 contract. The runtime logs only path, status and seconds (S9, existing) |
| Analysis only, disclaimer shown | Existing `DISCLAIMER` and advice filter (A12); R11 requires the caller to show it |
| eu-central-1, folio-sandy, no VPC/NAT/hosted UI | Only IAM resources are added (S3, S5) |
| Narrow guardrail change, re-checked | R6, R7 (problems=0) |
| Team and project names out of tracked files | R4, R11 |
| Least privilege (S4) | R3: one action on one runtime |
| Owner tag, deletable (S6) | Stack tags apply to the role and provider; `make destroy` |
| New settings in `.env.example` and config (S2) | `VERCEL_TEAM` and `VERCEL_PROJECT` are deploy-time CDK inputs like `OWNER`, not app settings. They go in `infra/README.md`; the app's `.env.example` is unchanged |

## Evaluation

- **Offline tests (A10):**
  - **CDK synth** (`tests/test_infra.py`): with team and project set, there is one OIDC provider with the
    exact URL and audience, and the trust policy has exactly two `sub` values, no wildcard and the `aud`
    condition. The role policy has exactly one action on the runtime ARN and its endpoints. Without them,
    no provider or role is created.
  - **API:** `GOOGL` → `GOOG`; `googl ` → `GOOG`; `TSLA` → 422 with no agent call.
  - **Validator:** every kept citation has the EDGAR URL built from the filing row, and a model-supplied
    `url` is ignored.
  - **Note:** `schema_version` is `"1"`.
- **Guardrail checker:** R7, problems=0.
- **Deployed:** R12 (simulation), R13 (latency), R14 (end-to-end from staging).
- **A11:** no model behaviour changes, so the eval set is not rerun. One `make invoke` after deploy confirms
  an answer with `url`s.
- **Cost (A3):**
  - Per question, measured 2026-11-29: about $0.0014 OpenRouter, plus AgentCore and Aurora time.
  - Build, estimated: under $0.05 (a few invokes; Aurora resumes from pause once or twice).
  - IAM and OIDC are free.

## Open questions from the intent

- **Claims to trust and issuer mode:** answered by R1 and R2. Team issuer, default audience, exact `sub` for
  production and preview. From Vercel's OIDC docs (aws and reference pages, read 2026-11-30): `sub` is
  `owner:<team>:project:<project>:environment:<env>` and there is no branch claim.
- **RCP and web identity:** the RCP lists `sts:AssumeRole` only, so `AssumeRoleWithWebIdentity` is out of its
  scope. The role session is an org principal for `InvokeAgentRuntime`. The builder confirms both offline
  (R7) and the staging call confirms them live (R14).
- **Contract versioning:** answered by R10 (`schema_version`, additive changes only).
- **Link target:** answered by R9. EDGAR document URL plus the page number and excerpt already in the
  citation; the UI shows "p. N" and the excerpt to find on the page.
- **Cold-start latency:** carried to concern 2 and measured by R13.
- **Names out of tracked files:** answered by R4.

## Areas of concern

1. **Preview trust admits every preview branch** of the portfolio app. Any branch deployed to Preview can
   invoke the agent and spend on it. The app's admin check is the gate, but a branch could remove it.
   Accepted by the user 2026-11-30. Revisit if the portfolio app gets other contributors or a paid plan
   with custom environments. Owner: user.
2. **Cold latency is unmeasured.** It covers an Aurora resume from 0 ACU plus a new AgentCore session; warm
   is about 13–14 s wall. If cold goes past the app's 120 s `maxDuration`, the app needs a longer limit (up
   to 300 s on Hobby) or a retry message. Measured by R13. Owner: Claude (measure), user (decide limits).
3. **The `InvokeAgentRuntime` resource form is unverified against a live role.** It is unclear whether
   AgentCore authorises on the runtime ARN, the endpoint ARN or both. R3 lists both; R12 simulates, and
   R14 is the real proof. If it fails, the build widens it to the exact ARN AgentCore checks, never `*`.
   Owner: Claude.
4. **The guardrail files are outside Git** (`data/org-policies/`, git-ignored). The SCP change is reviewed
   only through this spec and the checker's output, and the user applies it in the management account.
   This was already an open item about where the builder lives. Owner: user.
5. **The OpenRouter credit limit is a manual step outside AWS** and is not verified by anything here. It
   should be set before R14 exposes the agent to the app. Owner: user.
6. **Spend from a compromised admin session** is capped only by the credit limit and budgets (no per-user
   cap, user decision). At about $0.0014 per question this is low, but unmeasured under abuse. Owner: user.
7. **The portfolio side has its own gaps** (from its repo findings):
   - production lacks `is_admin()` until its release;
   - 31 Next.js advisories, including middleware bypasses (so the admin check must be in the route, not the
     middleware);
   - the human-only lockfile and env changes.

   R14 runs on staging only. Owner: user, in the portfolio repo.
