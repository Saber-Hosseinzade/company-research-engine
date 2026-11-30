# Plan: portfolio app calls the deployed agent

From: intent.md and spec.md (`intent/2026-11-30-portfolio-app-caller/`). Accepted by: Saber-Hosseinzade. Date: 2026-11-30.

## Context

The portfolio app (Next.js on Vercel, Supabase Auth) is to call the deployed AgentCore agent from a
server route, for admin users only (roadmap 3). This repo supplies access, guardrails and a written
contract. The spec (R1–R14) is accepted. No model, prompt or retrieval change.

## Files that change

- `infra/research_stack.py`: optional `vercel_team` and `vercel_project`. When both are set:
  `iam.OidcProviderNative` (`https://oidc.vercel.com/<team>`, client ID `https://vercel.com/<team>`), the
  caller role (trust: `aud` plus exact `sub` for production and preview; policy: `InvokeAgentRuntime` on the
  runtime ARN and `<arn>/runtime-endpoint/*`; max session 1 h), and a `CallerRoleArn` output (R1–R4).
- `infra/main.py`: read `VERCEL_TEAM` and `VERCEL_PROJECT` from context or the environment, like `OWNER`.
  One set without the other is an error (R4).
- `src/app/edgar.py`: `ALIASES = {"GOOGL": "GOOG"}` and `filing_url(cik, accession, document)`, the one
  EDGAR URL builder (R8, R9).
- `src/app/agent.py` `check_scope`: map aliases after strip and upper-case (R8).
- `src/app/validate.py`: `FilingInfo` gains `cik` and `primary_document`. `validate_claim` sets
  `Citation.url = filing_url(...)`; the in-memory sources fill the two fields from `filing_row` (R9).
- `src/app/store.py`: `DbSources.filing` selects `cik` and `primary_document`; `page_view` uses
  `filing_url` (R9).
- `src/app/note.py`: `Citation.url: str | None = None`; `Note.schema_version: Literal["1"] = "1"` (R9, R10).
  `DraftClaim` citations stay without `url`, so the model cannot supply one.
- `docs/invoke-contract.md` (new): the caller contract (R11). No account ID, team or project name.
- `infra/README.md`: caller role section (inputs, outputs, teardown) and a link to the contract.
- `Makefile`: `caller-check` runs `aws iam simulate-principal-policy` on `CallerRoleArn` for the R12 actions.
- Tests:
  - `tests/test_infra.py`: second fixture with team and project set.
  - `tests/test_agent.py` and `tests/test_api.py`: alias and 422 cases.
  - `tests/test_validate.py`: url filled, model url ignored.
  - Fakes that build `FilingInfo` or filings rows are updated.
- `data/org-policies/build_policies.py` (git-ignored, not in the PR): R6, R7.

## Order of work

1. **Contract code, test-first** (R8–R10).
   - Write the tests: alias and normalise in `check_scope`; `TSLA` → 422 with no factory call;
     `Citation.url` built from filing CIK and document; `schema_version == "1"`; a `url` key in a draft is
     rejected by the draft schema (extra=forbid).
   - Then the code changes above.
   - `make check`, `make typecheck`, `make test`, plus `make test-db` (DbSources query change).
2. **Stack** (R1–R5).
   - Synth tests:
     - with names set: exactly one `AWS::IAM::OIDCProvider` with that URL and client ID; the role trust
       uses `sts:AssumeRoleWithWebIdentity` with `StringEquals` on `aud` and exactly the two `sub` values,
       no `*`; the role policy is one action, two resources, both derived from the runtime;
       `MaxSessionDuration` 3600; a `CallerRoleArn` output;
     - without names: no provider, no caller role, and the existing tests pass unchanged.
   - Then the stack and `main.py`. `make synth` with dummy names to eyeball the template.
3. **Contract doc and README** (R11): `docs/invoke-contract.md`, `infra/README.md`, `caller-check` target.
4. **Guardrails** (R6, R7, local only).
   - Edit `build_policies.py`:
     - add the OIDC provider actions to SCP 1 `ALLOW["iam"]`;
     - add an SCP 2 deny on those actions with `NotResource` `arn:aws:iam::*:oidc-provider/oidc.vercel.com/*`;
     - add checker cases: the Vercel provider allowed; a GitHub provider and SAML still denied; caller role
       create, put-policy and pass allowed; an org-principal `InvokeAgentRuntime` allowed; a non-org
       `AssumeRoleWithWebIdentity` not denied by the RCP.
   - Run it: problems=0, sizes under limits.
   - The user pastes the updated SCP 1 and SCP 2 JSON into the management account (ask first; Claude has no
     access there).
5. **Verify and commit.**
   - Run the `verifier` subagent.
   - Commit plan and code on `intent/portfolio-app-caller`.
6. **Deploy**, asking before each AWS step.
   - Prerequisites: the user sets the OpenRouter credit limit (concern 5) and gives the team slug and
     project name (shell only, never a file in Git).
   - `VERCEL_TEAM=… VERCEL_PROJECT=… OWNER=… make deploy`. The runtime image changes (new fields), so this is
     a runtime update.
   - `make caller-check` (R12).
   - `make invoke`: cold, after 5+ minutes of Aurora pause with a new session, then warm. Check `url` and
     `schema_version` in the answer (R13).
   - `make invoke TICKER=TSLA` → 422.
   - Record the results in `PROJECT_CONTEXT.md` and `docs/invoke-contract.md` (measured latency).
7. **PR.** Push (ask), open the PR (intent, spec, plan, code, measurements), run `pr-loop`.
   - Hand `docs/invoke-contract.md` and the role and runtime ARNs (privately) to the portfolio repo.
   - R14 (staging end-to-end) needs the portfolio side built. It is recorded after that, in
     `PROJECT_CONTEXT.md` and a small follow-up commit, as with the AgentCore deploy.

## Risks

- **Riskiest: the deploy changes a running stack.** Adding IAM resources is low risk, but the runtime
  image update restarts sessions. Roll back by redeploying the previous commit.
- **The `InvokeAgentRuntime` resource form** (spec concern 3). `caller-check` simulates it, but only a real
  call proves it. If staging gets AccessDenied, narrow or adjust the resources to the ARN AgentCore checks,
  never `*`.
- **`OidcProviderNative` and the SCP:** CloudFormation calls `iam:CreateOpenIDConnectProvider` (plus
  `TagOpenIDConnectProvider` for stack tags). Step 4 must be attached before deploying, or the stack rolls
  back.
- **`FilingInfo` gains fields:** every place that builds it must change. mypy and the tests catch misses.
  Data API returns `cik` as int (bigint), as psycopg does; `make test-db` covers the psycopg path.
- **Cold latency** (concern 2): measured in step 6; if over about 100 s, tell the user before the
  portfolio side sets `maxDuration`.

## Options not taken

- **Inbound JWT on the runtime:** one auth mode per runtime would break `make invoke` and `make eval-v0`.
- **Custom audience `sts.amazonaws.com`:** adds a token exchange for no gain.
- **CDK `OpenIdConnectProvider` (custom-resource Lambda):** needs Lambda, which SCP 1 does not allow.
- **A separate stack for the caller:** two stacks to deploy and tear down; the role needs the runtime ARN
  anyway.
- **Vercel names in `.env.local` via Settings:** they are deploy inputs, not app settings (spec, S2 row).
- **`schema_version` as a header:** the body is what `InvokeAgentRuntime` returns intact.

## Proof

| Requirement | Shown by |
| --- | --- |
| R1–R4 | `tests/test_infra.py` caller fixture: provider URL and client ID, trust conditions, one action, two runtime-derived resources, 1 h, output; no-names fixture has none |
| R5 | Existing infra tests unchanged; runtime authorizer still IAM; `make invoke` works after deploy |
| R6, R7 | `build_policies.py` run: new cases pass, problems=0, sizes printed |
| R8 | `check_scope` unit tests (GOOGL, `googl `, TSLA); API test: 422 with no agent built |
| R9 | Validator test: url from CIK, accession and document; draft with `url` fails the schema; `page_view` uses the same helper (test_api page test) |
| R10 | Note test: `schema_version == "1"` in the JSON |
| R11 | Doc review in the PR; it greps clean of 12-digit account IDs and the team and project names |
| R12 | `make caller-check` output: InvokeAgentRuntime allowed, the 6 others implicitDeny. The simulation passes `aws:RequestedRegion` (eu-central-1): without it, SCP 2's region lock shows as explicitDeny (found at deploy, 2026-11-30) |
| R13 | Two `make invoke` timings (cold and warm) recorded |
| R14 | Portfolio staging call (after its build), recorded later |
| All | `make check`, `make typecheck`, `make test`, `make test-db`; `verifier` subagent |

## Departures (2026-11-30, during the build)

- SCP 2 `OnlyVercelOidcProvider` is pinned to the one Vercel team provider, not `oidc.vercel.com/*` (user question:
  an intruder with admin could otherwise trust their own Vercel team). Checker: 80 must-deny, problems=0.
- `caller-check` passes the region context (see R12 above).
- Contract errors: a non-200 status reaches the caller as a `RuntimeClientError` naming the status, without the body
  (measured for 422); `docs/invoke-contract.md` says so.
