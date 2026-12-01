"""The v0 filings agent: one LangGraph graph (spec Design, A4, A5).

scope (code) -> plan_queries (model) -> retrieve (code) -> draft (model) -> validate (code)
  -> [more than half the claims dropped and one draft so far: draft again with the reasons] -> finish.

The model only plans queries and drafts claims; scope, retrieval, every citation and number check,
arithmetic, period labels and the advice filter are code. Dependencies are injected so tests run the
graph offline with fakes (A10).

V1 chat (`chat_turn`): the company comes from the message or the conversation (code, `app.company`); with
earlier turns, the plan step also rewrites the message into a standalone question (`ChatPlan`). Turns are
kept in `app.memory`. `answer` (schema version 1) is unchanged.
"""

import logging
import re
import time
from collections.abc import Generator
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from app.company import COVERED_NAMES, Clarify, companies_in, resolve
from app.draft import Draft
from app.edgar import ALIASES, TICKERS
from app.llm import ChatModel, ModelOutputError
from app.memory import ChatMemory
from app.note import Claim, Note, RunMeta
from app.policy import DISCLAIMER, contains_advice
from app.prompts import (
    CHAT_PLAN_SYSTEM,
    DRAFT_SYSTEM,
    NOT_COVERED_TEXT,
    PLAN_SYSTEM,
    PROMPT_VERSION,
    ChatPlan,
    QueryPlan,
    chat_plan_user,
    company,
    draft_user,
    plan_user,
    retry_feedback,
)
from app.retrieve import RetrievedPage, Retriever
from app.validate import Sources, validate

log = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 1000  # spec R12
MAX_DRAFTS = 2  # one re-draft when validation drops more than half (A5)


class ScopeError(ValueError):
    """The request is out of scope (R1, R12); raised before any model call."""


class State(TypedDict, total=False):
    ticker: str
    question: str
    history: list[tuple[str, str]]  # earlier chat turns (user, assistant); absent for schema version 1
    not_covered: str  # the uncovered company a chat message asked about instead (V1 chat R18)
    queries: list[str]
    pages: list[RetrievedPage]
    draft: Draft
    drafts: int
    feedback: str
    note: Note


def check_scope(ticker: str, question: str) -> tuple[str, str]:
    ticker = ticker.strip().upper()
    ticker = ALIASES.get(ticker, ticker)
    if ticker not in TICKERS:
        raise ScopeError(f"ticker must be one of {', '.join(TICKERS)}")
    question = question.strip()
    if not question:
        raise ScopeError("question is empty")
    if len(question) > MAX_QUESTION_CHARS:
        raise ScopeError(f"question is longer than {MAX_QUESTION_CHARS} characters")
    return ticker, question


NEXT_STAGE = {"plan_queries": "retrieving", "retrieve": "drafting", "draft": "checking"}
MAX_COMPANY_NAME = 60  # an uncovered company's name comes from the model: cut, shown as text only


# A company name as the model gave it is shown only if it looks like one: letters, digits, spaces and a few
# punctuation marks, and no advice wording (S10, A12). Anything else becomes "that company".
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,&'()-]{0,59}")


_ACTION_WORDS = frozenset(
    "buy sell hold short invest investing recommend recommended now should must".split()
    + "ignore click visit call".split()
)


def _shown_name(name: str) -> str:
    words = name.casefold().replace("-", " ").split()
    plain = _NAME_RE.fullmatch(name) and len(words) <= 6 and not _ACTION_WORDS.intersection(words)
    return name if plain and not contains_advice(name) else "that company"


def _status(stage: str, text: str) -> dict[str, Any]:
    return {"type": "status", "stage": stage, "text": text}


def _done(status: str, ticker: str | None, question: str, note: Note | None) -> dict[str, Any]:
    return {
        "type": "done",
        "status": status,
        "ticker": ticker,
        "question": question,
        "disclaimer": note.disclaimer if note else "",
        "dropped": dict(note.dropped) if note else {},
        "run": note.run.model_dump() if note and note.run else None,
    }


def _record(
    memory: ChatMemory,
    conversation_id: str,
    message: str,
    said: str,
    ticker: str | None,
    status: str,
    pending: str | None,
) -> None:
    """Write the turn after `done`: a failure is logged without text, and the turn stands (plan-c3)."""
    try:
        memory.record(conversation_id, message, said, ticker=ticker, status=status, pending=pending)
    except Exception as exc:
        log.error("memory write failed conversation=%s error=%s", conversation_id[:12], type(exc).__name__)


def _drain(steps: Generator[str, None, tuple[Note, str, str | None]]) -> tuple[Note, str, str | None]:
    while True:
        try:
            next(steps)
        except StopIteration as stop:
            result: tuple[Note, str, str | None] = stop.value
            return result


@dataclass(frozen=True)
class ChatTurn:
    """One chat turn's outcome (V1 chat spec R3): a note, or a clarify question."""

    kind: Literal["answered", "not_found", "clarify", "not_covered"]
    ticker: str | None
    question: str  # the question answered (standalone) or left pending (clarify)
    note: Note | None = None
    clarify_text: str | None = None


NOT_FOUND_TEXT = "The filings in scope don't answer this question."


def check_message(message: str) -> str:
    message = message.strip()
    if not message:
        raise ScopeError("message is empty")
    if len(message) > MAX_QUESTION_CHARS:
        raise ScopeError(f"message is longer than {MAX_QUESTION_CHARS} characters")
    return message


@dataclass
class Agent:
    chat: ChatModel
    retriever: Retriever
    sources: Sources

    def __post_init__(self) -> None:
        graph = StateGraph(State)
        graph.add_node("plan_queries", self._plan)
        graph.add_node("retrieve", self._retrieve)
        graph.add_node("draft", self._draft)
        graph.add_node("validate", self._validate)
        graph.add_edge(START, "plan_queries")
        graph.add_conditional_edges(
            "plan_queries",
            lambda st: "finish" if st.get("not_covered") else "retrieve",
            {"retrieve": "retrieve", "finish": END},
        )
        graph.add_edge("retrieve", "draft")
        graph.add_edge("draft", "validate")
        graph.add_conditional_edges("validate", self._after_validate, {"draft": "draft", "finish": END})
        self._graph = graph.compile()

    # --- nodes ---

    def _plan(self, state: State) -> dict[str, Any]:
        if state.get("history"):
            chat_plan = self.chat.structured(
                CHAT_PLAN_SYSTEM,
                chat_plan_user(state["ticker"], state["question"], state["history"]),
                ChatPlan,
                "chat_plan",
            )
            other = (chat_plan.other_company or "").strip()[:MAX_COMPANY_NAME]
            if other.lower() in ("null", "none", "n/a", "unknown"):
                other = ""  # a JSON null written as a string
            if other and not companies_in(other):  # a covered company is never "not covered" (code check)
                return {"not_covered": other, "queries": []}
            question = chat_plan.standalone_question.strip() or state["question"]
            queries = [q.strip() for q in chat_plan.queries if q.strip()][:4]
            return {"question": question, "queries": [question, *queries]}
        plan = self.chat.structured(
            PLAN_SYSTEM, plan_user(state["ticker"], state["question"]), QueryPlan, "plan"
        )
        queries = [q.strip() for q in plan.queries if q.strip()][:4]
        return {"queries": [state["question"], *queries]}  # the question itself is always searched

    def _retrieve(self, state: State) -> dict[str, Any]:
        return {"pages": self.retriever.retrieve(state["ticker"], state["queries"])}

    def _draft(self, state: State) -> dict[str, Any]:
        drafts = state.get("drafts", 0) + 1
        if not state["pages"]:
            return {"draft": Draft(status="not_found"), "drafts": drafts}
        user = draft_user(state["ticker"], state["question"], state["pages"])
        if state.get("feedback"):
            user += "\n\n" + state["feedback"]
        try:
            draft = self.chat.structured(DRAFT_SYSTEM, user, Draft, "draft")
        except ModelOutputError:
            if state.get("note") is None:
                raise  # the first draft failed: the run returns an error (R18)
            # A failed re-draft never makes the answer worse: keep the previous draft, whose note the
            # next validation reproduces; the draft count is spent, so the graph then finishes.
            log.info("re-draft failed parsing; keeping the first draft")
            return {"drafts": drafts}
        return {"draft": draft, "drafts": drafts}

    def _validate(self, state: State) -> dict[str, Any]:
        note = validate(state["draft"], state["ticker"], self.sources)
        claim_drops = sum(n for reason, n in note.dropped.items() if reason != "summary_dropped")
        previous = state.get("note")
        # A re-draft never makes the answer worse: keep the note with more surviving claims.
        best = previous if previous is not None and len(previous.claims) > len(note.claims) else note
        update: dict[str, Any] = {"note": best}
        if state["drafts"] < MAX_DRAFTS and claim_drops * 2 > len(state["draft"].claims):
            update["feedback"] = retry_feedback(
                {k: v for k, v in note.dropped.items() if k != "summary_dropped"}
            )
        else:
            update["feedback"] = ""
        return update

    def _after_validate(self, state: State) -> str:
        return "draft" if state.get("feedback") else "finish"

    # --- entry point ---

    def answer(self, ticker: str, question: str) -> Note:
        ticker, question = check_scope(ticker, question)
        return _drain(self._steps(ticker, question, []))[0]

    def chat_events(
        self, conversation_id: str, message: str, memory: ChatMemory
    ) -> Generator[dict[str, Any]]:
        """One chat turn as events (V1 chat spec R3, R5, R13): progress, then checked output, then `done`.

        Claims are sent only after validation and any re-draft. The turn is written to memory after `done`
        (a failed write is logged; the turn stands). A failure before `done` raises and writes nothing.
        """
        message = check_message(message)
        yield _status("resolving", "Reading the conversation")
        history = memory.history(conversation_id)
        resolved = resolve(message, history.focus, history.pending)
        if isinstance(resolved, Clarify):
            yield {"type": "clarify", "text": resolved.text}
            try:
                yield _done("clarify", None, resolved.pending, None)
            finally:  # also when the caller closes the stream right after done
                _record(memory, conversation_id, message, resolved.text, None, "clarify", resolved.pending)
            return
        name = company(resolved.ticker)
        texts = {
            "planning": f"Planning the search in {name}'s 10-K filings",
            "retrieving": f"Finding {name}'s 10-K pages",
            "drafting": "Drafting the answer from the cited pages",
            "checking": "Checking every citation and figure against the filings",
        }
        yield _status("planning", texts["planning"])
        steps = self._steps(resolved.ticker, resolved.question, list(history.turns))
        while True:
            try:
                stage = next(steps)
            except StopIteration as stop:
                note, question, not_covered = stop.value
                break
            yield _status(stage, texts[stage])
        if not_covered:
            text = NOT_COVERED_TEXT.format(covered=COVERED_NAMES, other=_shown_name(not_covered))
            yield {"type": "summary", "text": text}
            try:
                yield _done("not_covered", None, message, note)
            finally:  # also when the caller closes the stream right after done
                _record(memory, conversation_id, message, text, None, "not_covered", None)
            return
        if note.summary:
            yield {"type": "summary", "text": note.summary}
        for claim in note.claims:
            yield {"type": "claim", "claim": claim.model_dump()}
        said = [note.summary, *(c.text for c in note.claims)] if note.status == "answered" else []
        text = "\n".join(t for t in said if t) or NOT_FOUND_TEXT
        try:
            yield _done(note.status, resolved.ticker, question, note)
        finally:  # also when the caller closes the stream right after done
            _record(memory, conversation_id, message, text, resolved.ticker, note.status, None)

    def chat_turn(self, conversation_id: str, message: str, memory: ChatMemory) -> ChatTurn:
        """One chat turn, collected (V1 chat spec R7, R8, R10, R11). A failure raises and records nothing."""
        events = list(self.chat_events(conversation_id, message, memory))
        done = events[-1]
        if done["status"] == "not_covered":
            text = next(e["text"] for e in events if e["type"] == "summary")
            return ChatTurn("not_covered", None, done["question"], clarify_text=text)
        if done["status"] == "clarify":
            text = next(e["text"] for e in events if e["type"] == "clarify")
            return ChatTurn("clarify", None, done["question"], clarify_text=text)
        note = Note(
            status=done["status"],
            summary=next((e["text"] for e in events if e["type"] == "summary"), ""),
            claims=[Claim.model_validate(e["claim"]) for e in events if e["type"] == "claim"],
            disclaimer=done["disclaimer"],
            dropped=done["dropped"],
            run=RunMeta.model_validate(done["run"]) if done["run"] else None,
        )
        return ChatTurn(done["status"], done["ticker"], done["question"], note=note)

    def _steps(
        self, ticker: str, question: str, history: list[tuple[str, str]]
    ) -> Generator[str, None, tuple[Note, str, str | None]]:
        """Run the graph, yielding the next stage as nodes finish; return the note, the question answered
        (rewritten when there is history) and the uncovered company a chat message asked about, if any."""
        began = time.monotonic()
        before = (self.chat.usage.prompt_tokens, self.chat.usage.completion_tokens, self.chat.usage.cost)
        retries_before = self.chat.usage.parse_retries
        embed_usage = getattr(getattr(self.retriever, "embedder", None), "usage", None)
        embed_before = getattr(embed_usage, "tokens", 0)
        start: State = {"ticker": ticker, "question": question}
        if history:
            start["history"] = history
        state: dict[str, Any] = dict(start)
        for chunk in self._graph.stream(start, stream_mode="updates"):
            for node, update in chunk.items():
                state.update(update or {})
                if node in NEXT_STAGE and not state.get("not_covered"):
                    yield NEXT_STAGE[node]
                elif node == "validate" and state.get("feedback"):
                    yield "drafting"  # a re-draft

        note = state.get("note") or Note(status="not_found", disclaimer=DISCLAIMER)
        note.run = RunMeta(
            model=self.chat.model,
            prompt_version=PROMPT_VERSION,
            prompt_tokens=self.chat.usage.prompt_tokens - before[0],
            completion_tokens=self.chat.usage.completion_tokens - before[1],
            cost=round(self.chat.usage.cost - before[2], 6),
            embedding_tokens=getattr(embed_usage, "tokens", 0) - embed_before,
            seconds=round(time.monotonic() - began, 2),
            drafts=state.get("drafts", 0),
            parse_retries=self.chat.usage.parse_retries - retries_before,
            retrieved=[(p.accession, p.page) for p in state.get("pages", [])],
        )
        log.info(
            "answered ticker=%s status=%s claims=%d dropped=%d drafts=%d tokens=%d seconds=%.1f",
            ticker,
            "not_covered" if state.get("not_covered") else note.status,
            len(note.claims),
            sum(note.dropped.values()),
            note.run.drafts,
            note.run.prompt_tokens + note.run.completion_tokens,
            note.run.seconds,
        )
        return note, state.get("question", question), state.get("not_covered") or None
