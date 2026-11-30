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

## Versioning

`schema_version` changes only for a breaking change: a field removed or renamed, or its meaning changed.
New fields can appear without a version change, so ignore fields you don't know.
