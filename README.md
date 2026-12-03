# company-research-engine

Given a listed company and a question, returns a research note in which every claim and figure cites a
public filing: a filing page for text, and the reported XBRL fact for figures. Citations and arithmetic are
checked in code, never by the model.

> **Status:** a single filings agent answers questions about NVDA, AMD, META, GOOG and AMZN from their
> 10-K and 10-K/A filings since 2024, with citations checked in code. On a 50-question golden set it
> accepted 0.850 and 0.900 of answerable questions locally over two runs, and 0.800 deployed on AgentCore
> Runtime (Haiku 5.5). A chat mode (schema version 2: memory between messages, the company taken from the
> message, progress streamed as server-sent events) is deployed. Schema version 3 (figure questions for any
> SEC filer from SEC's XBRL data) is deployed (release v2): on a 40-question set across 20+ companies (2026-12-03) every turn
> completed and 39 of 40 got the expected outcome, at about $0.0003 and 4 s per new conversation. The local API
> has no authentication
> and binds to localhost only; the deployed agent takes IAM (SigV4) callers only.

## What it is not

Analysis only. It gives no buy, sell or hold recommendations, no credit ratings, no lending decisions and
no investment advice. Outputs are analysis, not advice, and models can be wrong.

## Data

Public filings and public company releases only, starting with SEC EDGAR. Filings are fetched by a
script into `data/` and are not committed.

## Run locally

Open the folder in the dev container (VS Code: *Reopen in Container*), then:

```bash
cp .env.example .env.local   # MODEL_PROVIDER=openrouter, MODEL_ID, OPENROUTER_API_KEY,
                             # EMBEDDING_MODEL_ID, SEC_USER_AGENT
make test                    # offline tests
make db-up                   # Postgres + pgvector
make fetch ingest chunk embed  # download filings, load pages, build and embed chunks
make up                      # build and start the app: http://127.0.0.1:8000
```

`/chat` is a local chat page for trying the agent (schema version 3 by default: figures for any SEC filer,
follow-ups, comparisons; schema version 2 selectable), with progress lines, citations and the raw events. The
page at `/` takes a company and a question and shows the note; each citation opens the stored filing
page with the quoted text highlighted and a link to the original on EDGAR. The API is
`POST /research {"ticker": "NVDA", "question": "..."}`, which returns the note as JSON (`POST /invocations`
is the same call under the name AgentCore Runtime uses). `make serve` runs the same app outside Docker
with reload. Local Postgres is PostgreSQL 18 with pgvector.

The model is configuration: `MODEL_ID` in `.env.local` (only `MODEL_PROVIDER=openrouter` is built so far).

### Chat (schema version 2)

`/invocations` also answers a chat turn as server-sent events when the body is
`{"schema_version": 2, "conversation_id": "<33+ characters>", "message": "..."}`. Locally, memory stays in
the process; deployed, it is kept in AgentCore Memory for 30 days. Request, events and errors are in
[docs/invoke-contract.md](docs/invoke-contract.md). Against the deployed agent, `make chat-smoke` runs a
5-turn scripted conversation (follow-up, company switch, clarify).

### Figures for any SEC filer (schema version 3)

With `"schema_version": 3` the same chat call answers figure questions (revenue, net income, EPS, cash
flow, assets, margins, free cash flow; a value, a change between periods or two companies compared) for any
company in SEC's ticker list, from SEC's XBRL `companyfacts` data fetched at question time. Code picks the
figure, period and filing and computes changes and ratios; the model only reads the question. Text questions
still need the company's 10-K pages to be loaded (today the five above). `make eval-xbrl` runs the 40-item
set in `golden/xbrl.jsonl`; `make chat-smoke-v3` runs a 5-turn conversation against the deployed agent.

## Deploy to AgentCore Runtime

`infra/` holds a CDK stack that runs the same image on Amazon Bedrock AgentCore Runtime, with the
filings in Aurora PostgreSQL Serverless v2 (0–2 ACU) reached through the RDS Data API. Steps and
teardown: [infra/README.md](infra/README.md).

Measured on the deployed agent (2026-11-29, Haiku 5.5 through OpenRouter, one run on the 50 golden
items): citation validity 1.000, not-found 1.000, no advice, recall@10 0.863, acceptance 0.800 (target
0.85, missed; two local runs gave 0.900 and 0.850), $0.09 for the run. One question with Aurora
already running took 13–14 s end to end and cost $0.0014.

## Development

| Command | What it does |
| --- | --- |
| `make test` / `make cov` | Offline tests / with coverage |
| `make lint` / `make fmt` | Ruff check / fix |
| `make typecheck` | mypy |
| `make check` | All pre-commit hooks on all files (what CI runs) |
| `make help` | All targets |

Add dependencies with `uv add <package>`.

## License

MIT
