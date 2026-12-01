"""Company resolution for the chat (V1 chat spec R6-R8): code only, no model."""

import pytest

from app.company import Clarify, Resolved, companies_in, resolve


@pytest.mark.parametrize(
    "message, expected",
    [
        ("What was NVIDIA's revenue?", {"NVDA"}),
        ("nvidia revenue", {"NVDA"}),
        ("Nvidia Corporation headcount", {"NVDA"}),
        ("NVDA revenue", {"NVDA"}),
        ("AMD revenue", {"AMD"}),
        ("amd revenue", {"AMD"}),
        ("Advanced Micro Devices segments", {"AMD"}),
        ("Meta revenue", {"META"}),
        ("META revenue", {"META"}),
        ("meta platforms capex", {"META"}),
        ("Facebook ad revenue", {"META"}),
        ("Alphabet revenue", {"GOOG"}),
        ("google cloud", {"GOOG"}),
        ("GOOG and GOOGL", {"GOOG"}),
        ("Alphabet (Google) revenue", {"GOOG"}),
        ("Amazon's revenue", {"AMZN"}),
        ("Amazon.com net sales", {"AMZN"}),
        ("AMZN", {"AMZN"}),
        ("Compare Meta and Amazon", {"META", "AMZN"}),
    ],
)
def test_names_and_symbols_map_to_tickers(message: str, expected: set[str]) -> None:
    assert companies_in(message) == expected


@pytest.mark.parametrize(
    "message",
    [
        "nvda revenue",
        "the meta question",
        "metadata fields",
        "Metaverse spending",
        "Tesla revenue",
        "a googly eye",
    ],
)
def test_no_company_is_found(message: str) -> None:
    assert companies_in(message) == set()


def test_unicode_spaces_and_full_width_letters_still_match() -> None:
    assert companies_in("Advanced Micro  Devices") == {"AMD"}
    assert companies_in("ＮＶＩＤＩＡ revenue") == {"NVDA"}  # full-width NVIDIA


def test_one_company_resolves_with_the_message_as_question() -> None:
    assert resolve("What was NVIDIA's revenue?", None, None) == Resolved("NVDA", "What was NVIDIA's revenue?")


def test_no_company_follows_the_focus() -> None:
    assert resolve("and the year before?", "NVDA", None) == Resolved("NVDA", "and the year before?")


def test_a_named_company_overrides_the_focus() -> None:
    assert resolve("What about AMD?", "NVDA", None) == Resolved("AMD", "What about AMD?")


@pytest.mark.parametrize("focus", [None, "TSLA"])
def test_no_company_and_no_valid_focus_clarifies_with_the_covered_list(focus: str | None) -> None:
    result = resolve("Tesla revenue?", focus, None)
    assert isinstance(result, Clarify)
    assert result.pending == "Tesla revenue?"
    for name in ("NVIDIA", "AMD", "Meta", "Alphabet", "Amazon"):
        assert name in result.text


def test_several_companies_clarify_one_at_a_time() -> None:
    result = resolve("Compare Meta and Amazon", "NVDA", None)
    assert isinstance(result, Clarify)
    assert result.pending == "Compare Meta and Amazon"
    assert "one company" in result.text


def test_a_company_reply_answers_the_pending_question() -> None:
    assert resolve("NVIDIA", None, "Compare revenue") == Resolved("NVDA", "Compare revenue")


def test_two_companies_after_a_clarify_clarify_again_and_keep_the_question() -> None:
    result = resolve("Meta and Amazon", None, "Compare revenue")
    assert isinstance(result, Clarify)
    assert result.pending == "Compare revenue"


def test_a_new_question_without_a_company_drops_the_pending_one() -> None:
    assert resolve("How many employees?", "AMD", "Compare revenue") == Resolved("AMD", "How many employees?")


def test_clarify_texts_are_fixed_and_name_no_model() -> None:
    first = resolve("Tesla?", None, None)
    second = resolve("Apple?", None, None)
    assert isinstance(first, Clarify) and isinstance(second, Clarify)
    assert first.text == second.text


def test_googl_alone_is_alphabet_via_the_alias() -> None:
    assert companies_in("GOOGL revenue") == {"GOOG"}


@pytest.mark.parametrize("message", ["goog revenue", "googl revenue", "amzn revenue", "MeTa revenue"])
def test_symbols_and_meta_match_only_as_written(message: str) -> None:
    assert companies_in(message) == set()


@pytest.mark.parametrize("reply", ["NVIDIA", "for NVIDIA please", "NVIDIA."])
def test_a_short_company_reply_answers_the_pending_question(reply: str) -> None:
    assert resolve(reply, None, "Compare revenue") == Resolved("NVDA", "Compare revenue")


def test_a_full_new_question_with_a_company_replaces_the_pending_one() -> None:
    message = "What was AMD's revenue in fiscal 2025?"
    assert resolve(message, None, "Compare revenue") == Resolved("AMD", message)


def test_no_covered_company_after_a_clarify_keeps_the_pending_question() -> None:
    result = resolve("Tesla?", None, "Compare revenue")
    assert isinstance(result, Clarify)
    assert result.pending == "Compare revenue"


@pytest.mark.parametrize("message", ["AMD gross margin?", "Amazon capex please", "NVIDIA revenue"])
def test_a_short_new_question_replaces_the_pending_one(message: str) -> None:
    result = resolve(message, None, "Compare revenue")
    assert isinstance(result, Resolved)
    assert result.question == message


@pytest.mark.parametrize("reply", ["AMD's", "I mean AMD", "AMD then", "ok, AMD"])
def test_filler_around_a_company_still_answers_the_pending_question(reply: str) -> None:
    assert resolve(reply, None, "Compare revenue") == Resolved("AMD", "Compare revenue")


def test_a_company_reply_with_an_invalid_focus_answers_the_pending_question() -> None:
    assert resolve("AMD", "TSLA", "Compare revenue") == Resolved("AMD", "Compare revenue")


def test_two_companies_with_filler_after_a_clarify_clarify_again_and_keep_the_question() -> None:
    result = resolve("AMD or NVIDIA", None, "Compare revenue")
    assert isinstance(result, Clarify)
    assert result.pending == "Compare revenue"


@pytest.mark.parametrize("reply", ["yes", "ok", "sure, go"])
def test_a_filler_only_reply_to_a_clarify_clarifies_again_even_with_a_focus(reply: str) -> None:
    result = resolve(reply, "NVDA", "Compare revenue")
    assert isinstance(result, Clarify)
    assert result.pending == "Compare revenue"


@pytest.mark.parametrize("message", ["AWS revenue", "Amazon Web Services operating income"])
def test_aws_is_amazon(message: str) -> None:
    assert companies_in(message) == {"AMZN"}
