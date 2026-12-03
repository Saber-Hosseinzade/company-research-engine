# Invoke contract: calling the deployed filings agent

For server-side callers of the deployed agent, such as the portfolio app's Vercel route. Schema version
`"1"`. Requirement IDs refer to `intent/2026-11-30-portfolio-app-caller/spec.md`.

## Access

- AWS Bedrock AgentCore Runtime in `eu-central-1`. Authorization is IAM (SigV4) only, so call it from a
  server, never from a browser.
- A Vercel function gets credentials by assuming the caller role (`CallerRoleArn` stack output) with its
  OIDC token: `@vercel/oidc-aws-credentials-provider` → `awsCredentialsProvider({ roleArn })`. Use the
  default audience, not a custom one.
  - The role trusts only the production and preview environments of one Vercel project.
  - Its only permission is `bedrock-agentcore:InvokeAgentRuntime` on this runtime.
  - Credentials last up to 1 hour.
- Set the region explicitly (`AWS_REGION=eu-central-1`). Vercel otherwise sets it to the function's region.
- The caller needs the runtime ARN (`RuntimeArn` output) and the role ARN as environment settings. They are
  not secrets, but keep them out of public repos.

## Request

`InvokeAgentRuntime` (`@aws-sdk/client-bedrock-agentcore`, `InvokeAgentRuntimeCommand`):

| Parameter | Value |
| --- | --- |
| `agentRuntimeArn` | the runtime ARN |
| `runtimeSessionId` | a new random ID of at least 33 characters for each request (for example `"web-" + 32 hex characters`). Never put a user ID, email or anything identifying in it |
| `contentType`, `accept` | `application/json` |
| `payload` | UTF-8 JSON body, below |

```json
{ "ticker": "NVDA", "question": "What was total revenue in the latest fiscal year?" }
```

- `ticker`: one of `NVDA`, `AMD`, `META`, `GOOG`, `AMZN`. Case and surrounding spaces don't matter.
  `GOOGL` is accepted as `GOOG` (one filer). Anything else gets 422 before any model call.
- `question`: 1–1,000 characters after trimming.
- Send only these two fields. No holdings, amounts, user identity or portfolio context.

Coverage: each company's 10-K and 10-K/A filings filed on or after 2024-01-01.

## Response

The response body (`response`, a stream) is the note as JSON:

```json
{
  "schema_version": "1",
  "status": "answered",
  "summary": "…",
  "claims": [
    {
      "text": "Revenue was $215,938 million in fiscal 2026.",
      "citations": [
        {
          "accession": "<accession>",
          "page": 51,
          "excerpt": "…exact text printed on that page…",
          "form": "10-K",
          "filing_date": "2026-02-25",
          "url": "https://www.sec.gov/Archives/edgar/data/<cik>/<accession without dashes>/<primary document>"
        }
      ],
      "figures": [
        { "value": "215,938", "unit": "$ millions", "period": "source: 10-K …", "computed": null }
      ]
    }
  ],
  "disclaimer": "This note is analysis of public filings, not investment advice. …",
  "dropped": { "excerpt_not_on_page": 1 },
  "run": { "model": "…", "cost": 0.0014, "seconds": 9.5, "…": "…" }
}
```

- `status` is `"answered"` or `"not_found"`. `not_found` is a normal answer: the filings in scope don't
  support one. Show it as such, not as an error.
- Every citation was checked in code: the excerpt appears on that page of that filing.
- `url` is the filing's document on EDGAR, built in code (the model never writes it). EDGAR documents have
  no page anchors, so show "p. N" and the excerpt so the reader can find the passage.
- `page` is the page index within the filing (1-based) as this service splits it, close to the printed page
  number.
- `computed` names the calculation (for example `percent_change(f1, f2)`) when code computed a figure from
  cited inputs.
- Since v1.1 (2026-12-01), for both schema versions: a computed percentage or ratio carries "%" or "x" in
  its `value` and has `unit: null` (it was "%" / "x"); in claim `text`, a dollar figure shows "$" even
  when the filing printed it only in the column header. `figures` keep the value as printed.
- `disclaimer` must be shown with every note. The note is analysis of public filings, written by a
  language model and checked in code; it is not investment advice.
- `dropped` counts claims removed by the validator, by reason; it is informational.
- `run` holds the model ID, prompt version, token counts, cost (USD), timings and the retrieved
  (accession, page) pairs. It holds no filing, question or answer text.

Treat every string as untrusted text: render it as text (no HTML), and allow only `https://www.sec.gov/`
links.

## Errors

A non-200 answer from the agent does not come back as a response: `InvokeAgentRuntime` throws a
`RuntimeClientError` whose message carries the status, for example
`Received error (422) from runtime. Please check your CloudWatch logs for more information.` (measured
2026-11-30 for 422). The error body is not passed through, so read the status from that message.

| Status | Meaning | Caller action |
| --- | --- | --- |
| 422 | Out of scope: unknown ticker, empty question or one over 1,000 characters | Show "not covered". Don't retry |
| 502 | The model's output could not be read | Offer a retry |
| 503 | Model or filings database not reachable (also after 60 s waiting for the database to resume) | Retry once after a few seconds |
| 500 | Other failure | Offer a retry |

Other AWS-side failures (throttling, access denied, validation) are other SDK error types.

## Latency and cost

Measured 2026-11-30 with `make invoke` from the dev container (client wall time, NVDA revenue question):

- cold: 36.1 s. This combines two waits: the database had been paused since the day before, and it was the
  first request to a newly deployed runtime version. The agent itself took 29 s. A cold start from the
  database pause alone (runtime already running) was not measured separately; expect it to be no slower.
- warm: 11.1 s, of which the agent took 8 s (13–14 s on 2026-11-29).

The database pauses after 5 minutes idle, so the first question after a quiet spell is the slow one. The
service waits up to 60 s for the database to resume before answering 503, so allow a function
`maxDuration` of at least 120 s and show progress while waiting.

About $0.0014–0.0015 of model and embedding spend per question (measured), plus AgentCore and Aurora
time. An out-of-scope request costs no model spend. Guard against duplicate submits: each request is a
paid run.

## Schema version 2: chat

A conversation with memory between calls; the company comes from the message, not a ticker field. Same
access as above (the caller role, `InvokeAgentRuntime`). Requirement IDs refer to
`intent/2026-11-30-v1-chat/spec.md`.

### Request

| Parameter | Value |
| --- | --- |
| `runtimeSessionId` | the `conversation_id` below, so a conversation stays on one warm runtime session |
| `contentType` | `application/json` |
| `accept` | `text/event-stream` |
| `payload` | `{"schema_version": 2, "conversation_id": "...", "message": "..."}` |

`schema_version` in a request is the integer `2` (or `1`, or absent, for a single question). Anything else,
such as the string `"1"`, `2.0` or `true`, is rejected with 422. In responses, a note's `schema_version` is
the string `"1"`.

- `conversation_id`: created by the caller, one per chat. 33–100 characters of letters, digits, `-` and
  `_`, starting with a letter or digit, with at least 128 random bits: for example `"chat-"` + 32 hex
  characters from 16 random bytes (a UUID has only 122 random bits). It must carry no user identity.
  Anyone with the caller role and this ID can continue the conversation, so treat it as a secret.
- `message`: 1–1,000 characters after trimming. Name the company in the message ("NVIDIA", "Alphabet",
  "AMZN"); without one, the conversation's last company is used. One company per message.
- Send one message at a time per conversation; wait for `done` (or `error`) before the next.

### Response: server-sent events

The body is `text/event-stream`. Each event is one line `data: <JSON>` followed by a blank line, with a
`type` field. Order:

1. `status` events as the agent works: `{"type": "status", "stage": "...", "text": "..."}`, where `stage`
   is `resolving`, `planning`, `retrieving`, `drafting` or `checking` (`drafting` and `checking` repeat
   when the answer is re-drafted). `text` is a short progress line to show as is.
2. Then either:
   - `{"type": "clarify", "text": "..."}`: the agent needs the company (none named and none earlier, or
     more than one named). The text is fixed and lists the covered companies. Reply with the company
     ("NVIDIA") and the pending question is answered; or
   - `{"type": "summary", "text": "..."}` (optional), then one `{"type": "claim", "claim": {...}}` per
     claim. A claim has the same shape as in schema version 1 (text, citations with `url`, figures); or
   - (since v1.1) for a message about a company outside the five, in a conversation already about a
     covered one ("Tesla revenue?" after NVIDIA): one `summary` with fixed text ("I can only answer from the
     10-K filings of …; Tesla is not covered."), then `done` with `status: "not_covered"`, `ticker: null`
     and `question` = the message. Nothing is searched, and the conversation's company stays the same. The
     uncovered name comes from the model; code shows it only when it looks like a plain company name (up
     to 60 characters and 6 words, no action words), otherwise "that company". Show it as text only.
3. `{"type": "done", "status": "answered" | "not_found" | "clarify" | "not_covered", "ticker": "NVDA" | null,
   "question": "...", "disclaimer": "...", "dropped": {...}, "run": {...} | null}`. It is always the last
   event of a successful turn. `question` is the question that was answered: a follow-up such as "and the
   year before?" comes back rewritten ("What was NVIDIA's total revenue in fiscal 2025?"). Show the
   `disclaimer` with every answer.

Figures (since v1.1): a computed percentage or ratio carries its sign in the value ("65.5%", "1.23x") and
has no `unit`; in claim text, a dollar figure shows "$" even when the filing printed it only in the column
header (`figures` keep the value as printed).

Every claim and the summary are sent only after code has checked them against the filing pages, and after
any re-draft, so nothing sent is ever withdrawn. Claims therefore arrive together at the end of the turn;
the `status` events cover the wait. Render all text as text, and allow only `https://www.sec.gov/` links.

### Errors

- Invalid input (bad `conversation_id`, empty or too long `message`, unknown `schema_version`, extra
  fields) is rejected before the stream starts: `RuntimeClientError` with status 422, as in schema version 1.
  The status is read from AWS's error message text ("Received error (422) from runtime"); if AWS rewords
  it, treat an unreadable status as a failure and offer a retry.
- A failure after the stream has started is one event, `{"type": "error", "code": 502 | 503 | 500,
  "message": "..."}`, and then the stream ends. The codes mean the same as in schema version 1. Nothing is
  remembered for that turn; the user can send the message again.

### Memory

- The agent keeps each conversation's turns for 30 days (AgentCore Memory, short-term only) and uses the
  last 3 turns to resolve the company and rewrite follow-ups.
- A turn is remembered right after `done` is sent, also when the caller closes the stream at that point.
  If the write fails, the answer stands but the next message won't see that turn.
- Closing the stream early does not stop the turn (measured 2026-12-01 on AgentCore: the stream closed
  after the first event at 2.7 s; the agent still finished in 6.9 s, the model run was paid, and the turn
  was remembered). After a lost connection, don't send the next message on the same conversation while
  that turn may still be running; ending the chat and offering a new one avoids an overlap.
- Nothing about the user is stored: only the conversation ID, the messages and the answers.

### Latency and cost

Measured 2026-11-30 against the deployed agent with `make chat-smoke` (client side, through
`InvokeAgentRuntime`, database awake):

- the first turn of a new conversation: first `status` event at 2.6 s, `done` at 8.8 s;
- later turns: first event at 0.2 s, `done` after 4–12 s for an answer, 0.3 s for a clarify.

The first conversation after a new deploy, with the database paused, took 74.7 s, and its events arrived
only at the end: about 44 s before the runtime received the request, then 30 s including the database
resume. Allow `maxDuration` of at least 120 s and show a waiting state until the first event.

Cost per answered turn is about $0.0013–0.0020; a clarify makes no model call. Locally (warm): first
event 0.2 s, `done` after 5–6 s.

## Schema version 3: chat with figures for any SEC filer

The schema version 2 chat, extended: figure questions are answered for any company in SEC's ticker list from
SEC's XBRL data, and up to two companies can be compared. Requirement IDs refer to
`intent/2026-12-03-xbrl-figures/spec.md`. Schema versions 1 and 2 are unchanged.

### Request

As schema version 2, with `"schema_version": 3` (the integer). Same `conversation_id` and `message` rules,
same 422s. Don't mix versions 2 and 3 in one conversation.

### What gets answered

| Question | Answer |
| --- | --- |
| A figure (revenue, cost of revenue, gross profit, R&D, SG&A, operating income, net income, basic or diluted EPS, operating cash flow, capital expenditures, cash, total assets, total liabilities, stockholders' equity, long-term debt, shares outstanding, gross/operating/net margin, R&D to revenue, free cash flow) for any SEC filer | `answered` with claims citing XBRL facts; a value, a change between two periods, or two companies compared |
| A figure for a period SEC has no data for yet | `not_found`; the summary names the latest period held ("SEC's data has no revenue for … for fiscal year 2026 yet; the latest is …") |
| A company with no XBRL figures (ETFs, funds) or reporting under IFRS | `not_found` with a fixed summary |
| A text question (risks, strategy, segments, guidance) about a company whose 10-K pages are loaded (today NVDA, AMD, META, GOOG, AMZN) | as schema version 2, with `kind: "page"` citations |
| A text question about any other company | `not_covered`: "I can answer figure questions about {name} …, but its filing text isn't loaded yet." |
| A name no SEC filer matches | `not_covered`: "No SEC filer matches that name." |
| A name several filers match, no company, or more than two | `clarify` (fixed text; an ambiguity lists up to 5 "Title (TICKER)") |
| Buy, sell, hold, price targets, ratings | `not_found` with a fixed summary |

### Events

The same event types and order as schema version 2. Differences:

- `status` stages: `resolving`, `planning` ("Understanding the question"), then `retrieving` ("Reading SEC's
  XBRL figures for …" or "Finding …'s 10-K pages"), and on the text path `drafting` and `checking`.
- A figure answer has no `summary`; its claims arrive together after the figures are read.
- `done` adds `tickers` (0–2 tickers, the first also in `ticker`). Its `disclaimer` is always set.
- Company names in text are SEC's titles ("Tesla, Inc.", "MICROSOFT CORP"), shown as text.

### Citations

Every citation has `kind`:

- `"page"`: as in schema version 2 (`accession`, `page`, `excerpt`, `form`, `filing_date`, `url`).
- `"xbrl"`: a fact from SEC's XBRL data:

```json
{
  "kind": "xbrl",
  "accession": "0000002488-26-000191",
  "form": "10-Q",
  "filing_date": "2026-11-04",
  "url": "https://www.sec.gov/Archives/edgar/data/2488/000000248826000191/0000002488-26-000191-index.htm",
  "concept": "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
  "period_start": "2026-06-28",
  "period_end": "2026-09-26",
  "value": "13377000000",
  "unit": "USD",
  "page": null,
  "excerpt": null
}
```

  `url` is the filing's index page on EDGAR (the figure has no page). `value` is the number SEC holds,
  unscaled; `period_start` is null for a balance-sheet date. Show it as "10-Q filed 2026-11-04, XBRL
  `RevenueFromContractWithCustomerExcludingAssessedTax`, 2026-06-28 to 2026-09-26".
- A figure claim for a company whose filing pages are loaded may also carry a `"page"` citation where code
  found the value printed.

### Figures

`figures` entries have `value` as written in the claim ("$13,377 million", "$1.46", "44.7%"), `unit`
(`USD`, `USD/shares`, `shares`, or null for a percentage), `period` ("Q3 of fiscal year 2026 (2026-06-28 to
2026-09-26)"), `computed` (how code computed it, e.g. `difference`, `percent_change`,
`gross_profit / revenue`, or "the fiscal year minus the first nine months" for a Q4), and `note`, set when
SEC also holds an earlier, different value for that period ("first reported $528.0 million in the 10-K filed
2019-02-08"). The value shown is the latest filed.

### Cost

Every version 3 turn makes one small model call to read the question (about $0.0003, measured 2026-12-03),
including a clarify. A figure answer makes no other model call; a text answer adds the draft call as in version 2.

### Freshness

SEC's data is read at question time and kept up to 1 hour per company in each runtime session, so a filing
published in the last hour may not show yet. An earnings press release (8-K) carries no XBRL figures; the
figures arrive with the 10-Q or 10-K, often days later. A company that reorganised under a new holding company
(for example XOM, 2026) may have no annual figures under its new CIK yet: that is `not_found`.

### Errors

As schema version 2. An `error` event with code 503 also means SEC's data could not be reached after retries,
or the server has no SEC contact configured.

## Versioning

`schema_version` changes only for a breaking change: a field removed or renamed, or its meaning changed.
New fields can appear without a version change, so ignore fields you don't know.
