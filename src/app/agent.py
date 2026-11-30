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
import time
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from app.company import Clarify, resolve
from app.draft import Draft
from app.edgar import ALIASES, TICKERS
from app.llm import ChatModel, ModelOutputError
from app.memory import ChatMemory
from app.note import Note, RunMeta
from app.policy import DISCLAIMER
from app.prompts import (
    CHAT_PLAN_SYSTEM,
    DRAFT_SYSTEM,
    PLAN_SYSTEM,
    PROMPT_VERSION,
    ChatPlan,
    QueryPlan,
    chat_plan_user,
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


@dataclass(frozen=True)
class ChatTurn:
    """One chat turn's outcome (V1 chat spec R3): a note, or a clarify question."""

    kind: Literal["answered", "not_found", "clarify"]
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
        graph.add_edge("plan_queries", "retrieve")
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
        return self._run(ticker, question, [])[0]

    def chat_turn(self, conversation_id: str, message: str, memory: ChatMemory) -> ChatTurn:
        """One chat turn (V1 chat spec R7, R8, R10, R11). A failure raises and records nothing."""
        message = check_message(message)
        history = memory.history(conversation_id)
        resolved = resolve(message, history.focus, history.pending)
        if isinstance(resolved, Clarify):
            memory.record(
                conversation_id,
                message,
                resolved.text,
                ticker=None,
                status="clarify",
                pending=resolved.pending,
            )
            return ChatTurn("clarify", None, resolved.pending, clarify_text=resolved.text)
        note, question = self._run(resolved.ticker, resolved.question, list(history.turns))
        said = (
            [note.summary, *(c.text for c in note.claims)] if note.status == "answered" else [NOT_FOUND_TEXT]
        )
        memory.record(
            conversation_id,
            message,
            "\n".join(t for t in said if t),
            ticker=resolved.ticker,
            status=note.status,
            pending=None,
        )
        return ChatTurn(note.status, resolved.ticker, question, note=note)

    def _run(self, ticker: str, question: str, history: list[tuple[str, str]]) -> tuple[Note, str]:
        """Run the graph; the question it answered (rewritten when there is history)."""
        began = time.monotonic()
        before = (self.chat.usage.prompt_tokens, self.chat.usage.completion_tokens, self.chat.usage.cost)
        retries_before = self.chat.usage.parse_retries
        embed_usage = getattr(getattr(self.retriever, "embedder", None), "usage", None)
        embed_before = getattr(embed_usage, "tokens", 0)
        start: State = {"ticker": ticker, "question": question}
        if history:
            start["history"] = history
        state: State = self._graph.invoke(start)  # type: ignore[assignment]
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
            note.status,
            len(note.claims),
            sum(note.dropped.values()),
            note.run.drafts,
            note.run.prompt_tokens + note.run.completion_tokens,
            note.run.seconds,
        )
        return note, state.get("question", question)
