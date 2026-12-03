# infra: the filings agent on AgentCore Runtime

One CDK stack (`research_stack.py`, Python) in the `folio-sandbox` profile's account, region `eu-central-1`:

- an AgentCore Runtime (platform V2, public network, HTTP, IAM/SigV4 callers only) running the same
  image as local Compose;
- Aurora PostgreSQL 18.6 Serverless v2 (0–2 ACU, pauses after 5 minutes idle) with the RDS Data API,
  in a VPC with two isolated subnets and no NAT or internet gateway;
- the app secret (`company-research-engine/app`) and the runtime's execution role. The runtime's log
  group is created by AgentCore; `make deploy` keeps it 30 days.

The CDK CLI version is pinned in `package.json` / `package-lock.json` and runs on Node 24. The Python
packages (`aws-cdk-lib`, `constructs`) are in the `infra` dependency group. `tests/test_infra.py`
checks the synthesised template offline.

## Deploy

Each of these changes the AWS account; run them only when you mean to.

1. Log in: `make sso-login`. The dev container mounts the host folder
   `~/.aws-projects/<repo folder name>` as `~/.aws`; create its `config` on the host once, then rebuild
   the container:

   ```ini
   [profile folio-sandbox]
   sso_session = <session name>
   sso_account_id = <the project account's ID>
   sso_role_name = AdministratorAccess
   region = eu-central-1

   [sso-session <session name>]
   sso_start_url = <your AWS access portal URL>
   sso_region = <the IAM Identity Center region>
   sso_registration_scopes = sso:account:access
   ```

   If the file is missing, `make sso-login` fails with "profile not found". `make sso-whoami` shows
   which role and account you got.
2. Once per account: `make bootstrap`.
3. `OWNER=<your name> make deploy`. The outputs (runtime ARN, cluster ARN, secret ARNs) go to
   `infra/cdk-outputs.json`, which is git-ignored. `make bootstrap` needs `OWNER` too (it synthesises
   the app). CDK asks you to confirm IAM and security-group changes; without a terminal it stops, so
   after reviewing them pass `CDK_ARGS="--require-approval never"`. After the stack is up, deploy sets
   30-day retention on the runtime's log group.
4. Set the app secret. Write the JSON to a file outside the repo, then:

   ```sh
   aws secretsmanager put-secret-value --profile folio-sandbox --region eu-central-1 \
     --secret-id company-research-engine/app --secret-string file:///path/to/app-secret.json
   ```

   The JSON has three keys: `{"OPENROUTER_API_KEY": "...", "SUPABASE_DATABASE_URL": "postgresql://...",
   "SEC_USER_AGENT": "company-research-engine <contact email>"}`. `SEC_USER_AGENT` is the name and contact
   SEC requires on every request (schema version 3 reads SEC's XBRL data at question time); without it,
   version 3 figure questions get error 503.
   You can also set it in the console (Secrets Manager → Retrieve secret value → Edit; remove the
   `placeholder` key). Until `OPENROUTER_API_KEY` is in the secret, the app reads it again on every
   request; once it is, each process keeps the value, so a later change (such as a new key) needs a
   redeploy.
5. Copy the data: `make db-copy` (local Postgres must hold the embedded chunks: `make db-up`). Then
   `make golden-check-aurora` should report `problems=0`.
6. Ask one question: `make invoke` (or `TICKER=AMD Q="..." make invoke`).
7. Score it: `make eval-v0 ARGS="--runtime-arn $(python3 -c "import json;print(json.load(open('infra/cdk-outputs.json'))['CompanyResearchEngine']['RuntimeArn'])")"`.

The first request after Aurora has paused waits for it to resume (about 15 s, 30 s or more after a
day paused); the app retries for up to 60 s, then answers 503.

## Portfolio app caller

Optional: lets one Vercel project's server functions invoke the runtime, with no AWS keys stored in
Vercel (`intent/2026-11-30-portfolio-app-caller/`). Give the Vercel team slug and project name at deploy
time, both or neither; they are never written to the repo:

```sh
VERCEL_TEAM=<team slug> VERCEL_PROJECT=<project name> OWNER=<name> make deploy
```

(or `-c vercel_team=… -c vercel_project=…` in `CDK_ARGS`). The stack then adds:

- an IAM OIDC identity provider for `https://oidc.vercel.com/<team>` (team issuer mode, audience
  `https://vercel.com/<team>`);
- a caller role that trusts only `owner:<team>:project:<project>:environment:production` and `…:preview`,
  may only call `bedrock-agentcore:InvokeAgentRuntime` on this runtime, and lasts 1 hour per session;
- the `CallerRoleArn` output, which goes in the Vercel project as `AWS_ROLE_ARN`, next to the `RuntimeArn`
  output and `AWS_REGION` set to `eu-central-1`.

Deploying again without the two names removes the provider and the role. Check the role's reach with
`make caller-check`: `InvokeAgentRuntime` is allowed and every other listed action is denied. The org
guardrails must allow creating the Vercel identity provider before the first deploy with these names.
Callers follow [docs/invoke-contract.md](../docs/invoke-contract.md).

## Teardown

`make destroy` deletes the stack: the runtime, the Aurora cluster **without a final snapshot** (the data
is rebuilt with `make fetch ingest chunk embed db-copy`), the VPC, the execution role and, if deployed,
the Vercel identity provider and caller role. Then `make destroy-logs` deletes the runtime's log group:
AgentCore creates it itself while the runtime is being created, so the stack cannot own it, and
`make deploy` sets its 30-day retention instead. `destroy-logs` finds the group through
`infra/cdk-outputs.json`; without that file (a fresh clone), delete
`/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT` with the command in the last row below. These
stay:

| What | Why | How to remove |
| --- | --- | --- |
| App secret and the cluster's credential secret | Secrets Manager keeps a deleted secret for its recovery window (7–30 days), and it can't be recreated with the same name meanwhile | `aws secretsmanager delete-secret --secret-id <arn> --force-delete-without-recovery --profile folio-sandbox --region eu-central-1` |
| CDK bootstrap stack `CDKToolkit`, its S3 bucket and ECR repository (holds the pushed images) | Shared by every CDK app in the account | Empty the bucket and the repository, then `aws cloudformation delete-stack --stack-name CDKToolkit --profile folio-sandbox --region eu-central-1` |
| Other log groups the service created outside the stack (if any) | Created by AgentCore on first write | `aws logs delete-log-group --log-group-name <name> --profile folio-sandbox --region eu-central-1` |
