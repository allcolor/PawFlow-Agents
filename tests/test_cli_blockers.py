"""Blocker detection for an interactive CLI pane.

A turn whose stream went silent because the TUI is waiting for input (a
rate-limit banner, a question, a model menu) never ends on its own: nothing on
the wire says why. These tests pin the conservative reading of the pane.
"""

import pytest

from core.llm_providers._cli_blockers import detect_cli_blocker, tail_lines


@pytest.mark.parametrize("pane", [
    "• The previous read still exceeded the output limit. I’ll read the missing middle sections separately.",
    "The tool output exceeded the maximum output limit.",
    "The file exceeded the size limit; reading a smaller slice.",
    "The process reached its memory limit.",
    "The response exceeded the context limit.",
])
def test_tool_output_limit_prose_is_not_a_provider_quota(pane):
    assert detect_cli_blocker(pane) is None


@pytest.mark.parametrize("pane", [
    "You have reached your session usage limit.",
    "You have exceeded your usage limit.",
    "You have reached the daily limit.",
    "Weekly limit reached.",
    "API Error: 429 Too Many Requests",
    "You've hit your usage limit. Try again at 3:05 PM.",
])
def test_actual_provider_quota_banners_remain_detected(pane):
    assert detect_cli_blocker(pane).kind == "rate_limited"


def test_rate_limit_banner_in_the_tail_is_detected():
    pane = "Claude Code\nThinking...\nAPI Error: 429 Too Many Requests\n"
    blocker = detect_cli_blocker(pane)
    assert blocker is not None
    assert blocker.kind == "rate_limited"
    assert "429" in blocker.excerpt


def test_usage_limit_wording_is_detected():
    pane = ("you have reached your session usage limit, upgrade for higher "
            "limits\n")
    assert detect_cli_blocker(pane).kind == "rate_limited"


def test_a_reset_notice_alone_is_detected():
    pane = "[1308][Usage limit reached for 5 hour] limit will reset at 00:30\n"
    assert detect_cli_blocker(pane).kind == "rate_limited"


def test_rate_limit_discussed_higher_up_is_not_a_blocked_turn():
    """An answer that merely mentions a 429 must not fail the turn."""
    lines = ["the API answered 429 earlier, we retried and recovered"]
    lines += [f"output line {index}" for index in range(30)]
    assert detect_cli_blocker("\n".join(lines)) is None


def test_a_working_pane_is_not_a_blocked_turn():
    """A long local tool is silent for minutes: that is not a rate limit.

    The probe only reads the pane after the stream went idle, and a pytest or
    build run emits nothing for exactly that long.
    """
    pane = ("I will look at how the client handles a 429\n"
            "Running pytest tests/ (2m 11s)\n"
            "esc to interrupt\n")
    assert detect_cli_blocker(pane) is None


def test_the_status_footer_is_not_a_banner():
    pane = ("Reading core/rate_limit.py\n"
            "Approaching usage limit - resets at 5pm\n"
            "esc to interrupt\n")
    assert detect_cli_blocker(pane) is None


def test_the_footer_wording_alone_is_not_a_banner():
    """With no run hint, the wording still has to look like a reached limit."""
    assert detect_cli_blocker("Approaching usage limit - resets at 5pm") is None


def test_the_resume_notice_after_a_limit_is_not_a_banner():
    """A CLI that just resumed must not have its turn killed by its own notice."""
    pane = ("Your claude.ai usage limit has reset. Continue the task you were "
            "working on when the limit was reached.\n")
    assert detect_cli_blocker(pane) is None


def test_prose_that_reads_like_a_question_during_a_tool_run_is_not_a_prompt():
    pane = ("Would you like to keep the old name? I will assume yes\n"
            "Running bash tests/ (48s)\n"
            "esc to interrupt\n")
    assert detect_cli_blocker(pane) is None


def test_question_in_the_last_lines_is_detected():
    blocker = detect_cli_blocker("Do you want to continue? [y/n]")
    assert blocker is not None
    assert blocker.kind == "question"
    assert "[y/n]" in blocker.excerpt


def test_menu_hint_in_the_last_lines_is_a_question():
    pane = "1. Switch to Sonnet\n2. Keep the current model\nEsc to cancel\n"
    assert detect_cli_blocker(pane).kind == "question"


def test_codex_usage_limit_menu_is_a_rate_limit():
    """The Codex 0.179 menu GameDev sat on for 66 minutes (2026-12-19)."""
    pane = ("• I will continue with the next asset.\n"
            "Usage limit reached\n"
            "Your included usage is exhausted. Choose an option below to "
            "continue.\n"
            "› 1. Switch to gpt-6-luna\n"
            "  2. Use a usage limit reset\n"
            "  3. Purchase more credits\n"
            "Press a number to choose · esc to dismiss · type to continue\n")
    blocker = detect_cli_blocker(pane)
    assert blocker.kind == "rate_limited"
    assert blocker.excerpt == "Usage limit reached"


@pytest.mark.parametrize("pane", [
    "Your workspace is out of credits. Add credits to continue using Codex.",
    "You hit your spend cap set in your workspace.",
    "You've reached your workspace credit limit",
])
def test_codex_credit_and_spend_blocks_are_rate_limits(pane):
    assert detect_cli_blocker(pane).kind == "rate_limited"


@pytest.mark.parametrize("footer", [
    "Press a number to choose · esc to dismiss · type to continue",
    "↑↓ choose · enter select · esc dismiss · type to continue",
])
def test_codex_menu_footers_are_questions(footer):
    pane = f"Resume paused goal?\n› 1. Resume\n  2. Keep it paused\n{footer}\n"
    assert detect_cli_blocker(pane).kind == "question"


def test_a_codex_menu_footer_while_working_is_not_a_question():
    pane = ("↑↓ choose · enter select · esc dismiss\n"
            "• Working (12s • esc to interrupt)\n")
    assert detect_cli_blocker(pane) is None


def test_a_question_that_scrolled_up_is_not_a_question():
    """Only the lines a live prompt could occupy count."""
    lines = ["Do you want to apply this change? [y/n]"]
    lines += [f"later output {index}" for index in range(10)]
    assert detect_cli_blocker("\n".join(lines)) is None


def test_numbered_plan_steps_are_not_a_question():
    pane = "\n".join(f"{index}. step {index}" for index in range(1, 9))
    assert detect_cli_blocker(pane) is None


def test_an_empty_pane_is_not_blocked():
    assert detect_cli_blocker("") is None
    assert detect_cli_blocker("   \n\n") is None


def test_tail_lines_keeps_the_last_non_empty_lines():
    assert tail_lines("a\n\n b \n\n", 2) == ["a", "b"]
    assert tail_lines("", 5) == []
