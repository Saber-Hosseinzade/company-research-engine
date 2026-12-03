"""`make eval-xbrl`: schema version 3 chat turns on `golden/xbrl.jsonl` (XBRL spec, Evaluation; A11).

Each item is one new conversation. The gate is completion: every turn ends with `done` and no `error` event
(target 1.0). Status, companies, metric and fiscal year are reported, not gated (answer quality is not a goal
in this phase, user 2026-12-03). Runs in-process (local Postgres, live SEC and model) or against the deployed
runtime with `--runtime-arn`. Costs model tokens.
"""

import argparse
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.xbrl import FREE_CASH_FLOW, METRICS, RATIOS

GOLDEN_XBRL = Path("golden/xbrl.jsonl")

Turn = Callable[[str, str], list[dict[str, Any]]]  # (conversation_id, message) -> events


class XbrlItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    question: str
    status: Literal["answered", "not_found", "not_covered", "clarify"]
    tickers: list[str] = []
    metric: str | None = None
    fiscal_year: int | None = None


def load(path: Path = GOLDEN_XBRL) -> list[XbrlItem]:
    return [XbrlItem.model_validate_json(line) for line in path.read_text().splitlines() if line.strip()]


def concepts(metric: str) -> set[str]:
    if metric in METRICS:
        return set(METRICS[metric].concepts)
    parts = RATIOS[metric][1:] if metric in RATIOS else ("operating_cash_flow", "capital_expenditures")
    assert metric in RATIOS or metric == FREE_CASH_FLOW, metric
    return {c for p in parts for c in METRICS[p].concepts}


@dataclass(frozen=True)
class Score:
    id: str
    completed: bool
    status_ok: bool
    tickers_ok: bool
    metric_ok: bool | None  # None when the item names no metric
    year_ok: bool | None
    cost: float
    seconds: float
    got: str


def score(item: XbrlItem, events: Sequence[dict[str, Any]], seconds: float) -> Score:
    done = next((e for e in events if e.get("type") == "done"), None)
    error = any(e.get("type") == "error" for e in events)
    if done is None or error:
        return Score(item.id, False, False, False, None, None, 0.0, seconds, "error" if error else "no done")
    claims = [e["claim"] for e in events if e.get("type") == "claim"]
    cited = {c.get("concept") for claim in claims for c in claim.get("citations", [])}
    periods = " ".join(str(f.get("period") or "") for claim in claims for f in claim.get("figures", []))
    metric_ok = bool(cited & concepts(item.metric)) if item.metric else None
    year_ok = f"fiscal year {item.fiscal_year}" in periods if item.fiscal_year else None
    status = done.get("status")
    tickers = list(done.get("tickers") or ([done["ticker"]] if done.get("ticker") else []))
    return Score(
        item.id,
        True,
        status == item.status,
        tickers == item.tickers,
        metric_ok,
        year_ok,
        float((done.get("run") or {}).get("cost") or 0.0),
        seconds,
        f"{status} {','.join(tickers) or '-'}",
    )


def _rate(flags: Sequence[bool | None]) -> str:
    known = [f for f in flags if f is not None]
    return f"{sum(known) / len(known):.3f} ({sum(known)}/{len(known)})" if known else "n/a"


def run(items: Sequence[XbrlItem], turn: Turn) -> list[Score]:
    scores = []
    for item in items:
        began = time.monotonic()
        try:
            events = turn("eval-" + secrets.token_hex(16), item.question)
        except Exception as exc:  # a failed turn counts against completion; type only (S9)
            events = [{"type": "error", "message": type(exc).__name__}]
        s = score(item, events, time.monotonic() - began)
        scores.append(s)
        print(
            f"{s.id} expected={item.status} {','.join(item.tickers) or '-'} got={s.got} "
            f"completed={s.completed} status={s.status_ok} tickers={s.tickers_ok} metric={s.metric_ok} "
            f"year={s.year_ok} seconds={s.seconds:.1f} cost=${s.cost:.4f}",
            flush=True,
        )
    return scores


def summary(scores: Sequence[Score]) -> int:
    completion = sum(s.completed for s in scores) / len(scores) if scores else 0.0
    print(
        f"items={len(scores)} completion={completion:.3f} (target 1.0, gate) "
        f"status={_rate([s.status_ok for s in scores])} tickers={_rate([s.tickers_ok for s in scores])} "
        f"metric={_rate([s.metric_ok for s in scores])} year={_rate([s.year_ok for s in scores])} "
        f"cost=${sum(s.cost for s in scores):.4f} seconds={sum(s.seconds for s in scores):.0f}"
    )
    return 0 if completion == 1.0 else 1


def local_turn() -> Turn:
    from app.api import db_agent
    from app.memory import InMemoryChatMemory

    memory = InMemoryChatMemory()

    def turn(conversation_id: str, message: str) -> list[dict[str, Any]]:
        with db_agent() as agent:
            return list(agent.chat_events_v3(conversation_id, message, memory))

    return turn


def runtime_turn(runtime_arn: str) -> Turn:
    from app.config import get_settings
    from app.runtime_client import chat_stream, runtime_client

    client = runtime_client(get_settings().aws_region)
    return lambda cid, message: chat_stream(client, runtime_arn, cid, message, schema_version=3).events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runtime-arn", help="evaluate the deployed agent instead of in-process")
    parser.add_argument("--ids", help="comma-separated item IDs")
    args = parser.parse_args(argv)
    items = load()
    if args.ids:
        wanted = set(args.ids.split(","))
        items = [i for i in items if i.id in wanted]
    turn = runtime_turn(args.runtime_arn) if args.runtime_arn else local_turn()
    return summary(run(items, turn))


if __name__ == "__main__":
    sys.exit(main())
