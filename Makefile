# Shortcuts for common commands. Run `make help` to list them.

PROFILE ?= folio-sandbox

.PHONY: help sso-login sso-whoami install hooks test cov lint fmt typecheck check evals tests-unlock db-up db-down fetch m0-report pages golden-check ingest test-db chunk embed eval-retrieval eval-v0 eval-xbrl chat-smoke-v3 serve up \
	synth bootstrap deploy log-retention destroy destroy-logs invoke chat-smoke caller-check memory-check db-copy outputs golden-check-aurora

help:  ## List the targets
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-12s %s\n", $$1, $$2}'

sso-login:  ## Log in to AWS SSO (folio-sandbox profile, device code)
	aws sso login --profile $(PROFILE) --use-device-code

sso-whoami:  ## Show the identity the folio-sandbox profile resolves to
	aws sts get-caller-identity --profile $(PROFILE)

install:  ## Install exactly what uv.lock pins
	uv sync --frozen

hooks:  ## Install the git pre-commit hooks
	uv run pre-commit install

test:  ## Run the offline tests
	uv run pytest -q

cov:  ## Run the tests with a coverage report
	uv run pytest -q --cov --cov-report=term-missing

lint:  ## Check style and common bugs
	uv run ruff check . && uv run ruff format --check .

fmt:  ## Fix formatting and safe lint findings
	uv run ruff format . && uv run ruff check --fix .

typecheck:  ## Check types with mypy
	uv run mypy

check:  ## Run every pre-commit hook on all files (what CI runs)
	uv run pre-commit run --all-files

evals:  ## Run the agent eval suite (uses Claude; costs tokens)
	evals/run.sh

tests-unlock:  ## End a bug fix: allow Claude to edit tests/ again
	rm -f .claude/tests-locked

db-up:  ## Start Postgres + pgvector in Docker
	docker compose up -d db

db-down:  ## Stop Postgres (data kept in the volume)
	docker compose down

fetch:  ## Download the 10-K and 10-K/A filings in scope from EDGAR into data/
	uv run python -m app.edgar

m0-report:  ## M0 spike: page and section stats for the fetched filings
	uv run python -m app.m0_report

pages:  ## Write every fetched page as text under data/pages/ (for reading and search)
	uv run python -m app.pages

golden-check:  ## Check that every golden quote and figure is on its expected page
	uv run python -m app.golden

ingest:  ## Load fetched filings and pages into Postgres (needs make db-up)
	uv run python -m app.ingest

test-db:  ## Database tests against the local Postgres (needs make db-up; not in CI)
	uv run pytest -q tests_db

chunk:  ## Build retrieval chunks (window and page) from the pages table
	uv run python -m app.chunks chunk

embed:  ## Embed chunks without an embedding (OpenRouter; resumes after a stop)
	uv run python -m app.chunks embed

eval-retrieval:  ## Recall@10 on the golden set per chunking strategy and search mode
	uv run python -m app.eval_retrieval

eval-v0:  ## Score the agent on the golden set (costs money; ARGS="--ids a,b" or "--runtime-arn <arn>")
	uv run python -m app.eval_v0 $(ARGS)

serve:  ## Run the API and question page locally with reload (http://127.0.0.1:8000)
	uv run uvicorn app.api:app --reload --host 127.0.0.1 --port 8000 --no-access-log

up:  ## Build and start the app and Postgres in Docker (http://127.0.0.1:8000)
	docker compose up -d --build

# --- AgentCore deployment (infra/, AgentCore spec R16). folio-sandbox profile and eu-central-1 only. -------
AWS_ENV = AWS_PROFILE=folio-sandbox AWS_REGION=eu-central-1 AWS_DEFAULT_REGION=eu-central-1
CDK = cd infra && npm ci --no-audit --no-fund --silent && $(AWS_ENV) npx cdk
OUTPUTS = infra/cdk-outputs.json
output = $(or $(shell python3 -c "import json;print(json.load(open('$(OUTPUTS)'))['CompanyResearchEngine']['$(1)'])" 2>/dev/null),$(error No $(1) in $(OUTPUTS): run `make deploy` first))
TICKER ?= NVDA
Q ?= What was total revenue in the latest fiscal year?

synth:  ## Synthesise the AgentCore stack locally (no AWS changes; OWNER=<name>)
	$(CDK) synth --quiet

bootstrap:  ## One-time CDK bootstrap of the folio-sandbox account in eu-central-1 (creates AWS resources)
	$(CDK) bootstrap

deploy:  ## Deploy the AgentCore stack (creates AWS resources that cost money; OWNER=<name>, CDK_ARGS=...)
	$(CDK) deploy --outputs-file cdk-outputs.json $(CDK_ARGS)
	$(MAKE) --no-print-directory log-retention

# AgentCore creates the runtime's log group itself, so the stack cannot own it (infra/README.md).
LOG_GROUP = /aws/bedrock-agentcore/runtimes/$(lastword $(subst /, ,$(call output,RuntimeArn)))-DEFAULT

log-retention:  ## Keep the deployed runtime's logs 30 days (run by deploy)
	-@$(AWS_ENV) aws logs create-log-group --log-group-name "$(LOG_GROUP)" 2>/dev/null
	$(AWS_ENV) aws logs put-retention-policy --log-group-name "$(LOG_GROUP)" --retention-in-days 30

destroy:  ## Delete the AgentCore stack and its database (asks to confirm; see infra/README.md)
	$(CDK) destroy

destroy-logs:  ## After destroy: delete the runtime's log group (AgentCore created it outside the stack)
	$(AWS_ENV) aws logs delete-log-group --log-group-name "$(LOG_GROUP)"

outputs:  ## Show the deployed stack's outputs (runtime and cluster ARNs)
	@cat $(OUTPUTS)

invoke:  ## Ask the deployed agent one question (TICKER=NVDA Q="...")
	$(AWS_ENV) uv run python -m app.runtime_client --runtime-arn "$(call output,RuntimeArn)" "$(TICKER)" "$(Q)"

chat-smoke:  ## Run the scripted 5-turn chat against the deployed agent (V1 chat; about $0.01)
	$(AWS_ENV) uv run python -m app.runtime_client --runtime-arn "$(call output,RuntimeArn)" --chat-smoke

chat-smoke-v3:  ## Run the scripted 5-turn schema version 3 chat against the deployed agent (XBRL; about $0.01)
	$(AWS_ENV) uv run python -m app.runtime_client --runtime-arn "$(call output,RuntimeArn)" --chat-smoke-v3

eval-xbrl:  ## Score schema version 3 turns on golden/xbrl.jsonl (live SEC + model; ARGS="--ids x01" or "--runtime-arn <arn>")
	uv run python -m app.eval_xbrl $(ARGS)

CALLER_DENIED = bedrock-agentcore:StopRuntimeSession bedrock-agentcore:UpdateAgentRuntime rds-data:ExecuteStatement \
	secretsmanager:GetSecretValue s3:ListAllMyBuckets iam:CreateRole

caller-check:  ## Simulate the portfolio caller role: InvokeAgentRuntime allowed, everything else denied
	$(AWS_ENV) aws iam simulate-principal-policy --policy-source-arn "$(call output,CallerRoleArn)" \
		--action-names bedrock-agentcore:InvokeAgentRuntime $(CALLER_DENIED) \
		--resource-arns "$(call output,RuntimeArn)" \
		--context-entries "ContextKeyName=aws:RequestedRegion,ContextKeyValues=eu-central-1,ContextKeyType=string" \
		--query 'EvaluationResults[].[EvalActionName,EvalDecision]' --output table

memory-check:  ## Write one synthetic chat turn to the deployed AgentCore Memory and read it back
	$(AWS_ENV) MEMORY_ID="$(call output,MemoryId)" uv run python -m app.memory --check

db-copy:  ## Copy filings, pages and window chunks from local Postgres to Aurora (ARGS=--replace)
	$(AWS_ENV) DB_CLUSTER_ARN="$(call output,ClusterArn)" DB_SECRET_ARN="$(call output,ClusterSecretArn)" \
		uv run python -m app.db_copy $(ARGS)

golden-check-aurora:  ## Check every golden quote and figure against the pages in Aurora (after db-copy)
	$(AWS_ENV) DB_CLUSTER_ARN="$(call output,ClusterArn)" DB_SECRET_ARN="$(call output,ClusterSecretArn)" \
		uv run python -m app.golden --db
