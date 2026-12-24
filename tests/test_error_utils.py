"""Tests for src.error_utils.plan_limit_notice."""

import pytest

from src.error_utils import PartialTurnError, plan_limit_notice

# Formats built by the Claude CLI bundled with claude-agent-sdk 0.1.80-0.2.174.
NOTICES = [
    "You've hit your limit",
    "You've hit your limit \u00b7 resets 5am (UTC)",
    "You've hit your session limit \u00b7 resets 5:30am (UTC)",
    "You've hit your weekly limit \u00b7 resets Dec 26, 5am (UTC) \u00b7 progress saved",
    "You've hit your Opus limit \u00b7 resets Jan 2, 2027, 5am (UTC)",
    "You've hit your Sonnet limit \u00b7 resets 5am (America/Los_Angeles)",
    "You've hit your Fable limit \u00b7 resets 5am (UTC)",
    "You've hit your usage limit \u00b7 contact your admin to increase it",
    "You've hit your org's monthly usage limit \u00b7 resets Jan 1, 12am (UTC)",
    "You've hit your monthly spend limit \u00b7 raise it at claude.ai/settings/usage"
    " \u00b7 your weekly limit resets 5am (UTC)",
    "You're out of extra usage \u00b7 resets 5am (UTC)",
    "You're out of usage credits \u00b7 resets 5am (UTC) \u00b7 progress saved",
]

NOT_NOTICES = [
    "",
    "Your bank says you've hit your limit",
    "You've hit your limit on groceries this month.",
    "You've hit your credit limit \u00b7 resets 5am (UTC)",
    "You've hit your limit \u00b7 your card is frozen",
    "You've hit your limit \u00b7 resets 5am (UTC)\nThat was the subject of one email.",
    "1 new alert:\nYou've hit your limit \u00b7 resets 5am (UTC)",
    "The last error was: You've hit your limit \u00b7 resets 5am (UTC)",
    'The email said "You\'ve hit your limit \u00b7 resets 5am (UTC)',
    "The flash sale resets 5am (UTC)",
    "resets 5am (UTC)",
]


@pytest.mark.parametrize("text", NOTICES)
def test_accepts_claude_notices(text):
    assert plan_limit_notice(text) == text
    assert plan_limit_notice(f"\n{text}\n") == text
    assert plan_limit_notice(RuntimeError(text)) == text


@pytest.mark.parametrize("text", NOT_NOTICES)
def test_rejects_other_text(text):
    assert plan_limit_notice(text) is None
    assert plan_limit_notice(RuntimeError(text)) is None


def test_accepts_sdk_error_result_wrapper():
    notice = "You've hit your limit \u00b7 resets 5am (UTC)"
    error = RuntimeError(f"Claude Code returned an error result: {notice}")
    assert plan_limit_notice(error) == notice


def test_accepts_notice_glued_to_earlier_text_of_the_turn():
    """ClaudeManager joins a turn's text blocks without a separator, so a limit
    hit mid-turn arrives glued to the narration before it."""
    notice = "You've hit your limit \u00b7 resets 5am (UTC)"
    assert plan_limit_notice(f"Let me check your email.{notice}") == notice
    # Without a reset time that is too weak a signal.
    assert plan_limit_notice("Let me check.You've hit your limit") is None


class TestPartialTurnError:
    def test_ignores_tool_inputs(self):
        error = PartialTurnError(["Bash({'q': '.You've hit your limit \u00b7 resets 5am (UTC)"])
        assert plan_limit_notice(error) is None
        error.__cause__ = RuntimeError("Connection refused")
        assert plan_limit_notice(error) is None

    def test_detects_notice_in_cause(self):
        notice = "You've hit your limit \u00b7 resets 5am (UTC)"
        error = PartialTurnError(["Bash({})"])
        error.__cause__ = RuntimeError(notice)
        assert plan_limit_notice(error) == notice
