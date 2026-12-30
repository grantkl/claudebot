"""Tests for src.claude_client module."""

import asyncio
import base64
import sys
import time
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# Build mock SDK module before importing claude_client
@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeAssistantMessage:
    content: list
    role: str = "assistant"
    error: str | None = None


@dataclass
class _FakeToolUseBlock:
    name: str
    input: dict
    id: str = "tool_1"
    type: str = "tool_use"


@dataclass
class _FakeToolResultBlock:
    tool_use_id: str


@dataclass
class _FakeUserMessage:
    content: list | str


@dataclass
class _FakeResultMessage:
    stop_reason: str = "end_turn"
    is_error: bool = False
    result: str | None = None


class _FakeClaudeAgentOptions:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakeClaudeSDKClient:
    """A minimal async-capable stub for ClaudeSDKClient."""

    def __init__(self, options=None):
        self.options = options
        self.connect = AsyncMock()
        self.disconnect = AsyncMock()
        self.query = AsyncMock()
        self._responses: list = []

    def set_responses(self, responses):
        self._responses = responses

    async def receive_response(self):
        for r in self._responses:
            yield r


_mock_sdk = MagicMock()
_mock_sdk.ClaudeSDKClient = _FakeClaudeSDKClient
_mock_sdk.ClaudeAgentOptions = _FakeClaudeAgentOptions
_mock_sdk.AssistantMessage = _FakeAssistantMessage
_mock_sdk.TextBlock = _FakeTextBlock
_mock_sdk.ToolUseBlock = _FakeToolUseBlock
_mock_sdk.ResultMessage = _FakeResultMessage
_mock_sdk.ToolResultBlock = _FakeToolResultBlock
_mock_sdk.UserMessage = _FakeUserMessage

# Temporarily inject mock SDK for import, then restore only the claude_agent_sdk
# entry so that src.claude_client remains cached with mock types while other test
# modules can import the real claude_agent_sdk.
_orig_sdk = sys.modules.get("claude_agent_sdk")
sys.modules["claude_agent_sdk"] = _mock_sdk

# Force reimport so claude_client picks up the proper fake types even if another
# test module (e.g. test_slack_app) already imported it with a generic MagicMock.
sys.modules.pop("src.claude_client", None)

from src.claude_client import ClaudeManager, SendMessageResult, SessionEntry  # noqa: E402
from src.error_utils import (  # noqa: E402
    ClaudeRequestError,
    ClaudeUnreachableError,
    PartialTurnError,
    classify_error,
)

if _orig_sdk is not None:
    sys.modules["claude_agent_sdk"] = _orig_sdk
else:
    del sys.modules["claude_agent_sdk"]


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.claude_model = overrides.get("claude_model", "test-model")
    cfg.claude_system_prompt = overrides.get("claude_system_prompt", "test prompt")
    cfg.session_ttl_seconds = overrides.get("session_ttl_seconds", 3600)
    cfg.enable_mcp = overrides.get("enable_mcp", False)
    return cfg


class TestClaudeManager:
    @pytest.mark.asyncio
    async def test_session_created_on_first_message(self):
        config = _make_config()
        manager = ClaudeManager(config)
        # Patch internal ClaudeSDKClient creation
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "hello")
        assert result.text == "hi"
        assert "t1" in manager._sessions

    @pytest.mark.asyncio
    async def test_send_message_returns_collected_text(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeTextBlock(text="part1"),
                _FakeTextBlock(text="part2"),
            ]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "hello")
        assert result.text == "part1part2"

    @pytest.mark.asyncio
    async def test_session_reuse_for_same_thread(self):
        config = _make_config()
        manager = ClaudeManager(config)

        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="r1")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "msg1")

        # The session now exists; send_message should reuse it
        entry = manager._sessions["t1"]
        # Re-set responses on the existing client
        entry.client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="r2")]),
            _FakeResultMessage(),
        ])
        result = await manager.send_message("t1", "msg2")
        assert result.text == "r2"
        # Still the same client object
        assert manager._sessions["t1"].client is entry.client

    @pytest.mark.asyncio
    async def test_error_handling_retries_then_raises(self):
        config = _make_config()
        manager = ClaudeManager(config)

        fake_client = _FakeClaudeSDKClient()
        fake_client.query = AsyncMock(side_effect=RuntimeError("boom"))

        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            with pytest.raises(RuntimeError, match="boom"):
                await manager.send_message("t1", "hello")

        # Session removed after both attempts fail
        assert "t1" not in manager._sessions
        # query called twice: initial + retry
        assert fake_client.query.call_count == 2

    @pytest.mark.asyncio
    async def test_error_handling_retry_succeeds(self):
        config = _make_config()
        manager = ClaudeManager(config)

        fail_client = _FakeClaudeSDKClient()
        fail_client.query = AsyncMock(side_effect=RuntimeError("disconnect"))

        ok_client = _FakeClaudeSDKClient()
        ok_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="recovered")]),
            _FakeResultMessage(),
        ])

        clients = iter([fail_client, ok_client])
        with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: next(clients)):
            result = await manager.send_message("t1", "hello")

        assert result.text == "recovered"
        assert "t1" in manager._sessions

    @pytest.mark.asyncio
    async def test_no_retry_after_tool_call_ran(self):
        """A turn that fails after a tool ran must not be re-run (duplicate side effects)."""
        config = _make_config()
        manager = ClaudeManager(config)

        class _ToolThenCrashClient(_FakeClaudeSDKClient):
            async def receive_response(self):
                yield _FakeAssistantMessage(content=[
                    _FakeToolUseBlock(name="mcp__webull__options_buy", input={"ticker": "SPY"}),
                ])
                raise RuntimeError("stream died")

        clients = [_ToolThenCrashClient(), _FakeClaudeSDKClient()]
        it = iter(clients)
        with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: next(it)):
            with pytest.raises(PartialTurnError) as excinfo:
                await manager.send_message("t1", "buy SPY")

        assert clients[0].query.call_count == 1
        # No fresh session was created to re-run the prompt
        assert clients[1].query.call_count == 0
        assert "t1" not in manager._sessions
        assert isinstance(excinfo.value.__cause__, RuntimeError)
        assert "options_buy" in str(excinfo.value)
        assert "may have" in classify_error(excinfo.value).user_message
        assert classify_error(excinfo.value).retryable is False

    @staticmethod
    def _api_failure(error):
        """What the CLI sends when an API call fails: reply text plus error flags."""
        text = "API Error: 502 Bad Gateway"
        return [
            _FakeAssistantMessage(content=[_FakeTextBlock(text=text)], error=error),
            _FakeResultMessage(stop_reason="stop_sequence", is_error=True, result=text),
        ]

    @pytest.mark.asyncio
    async def test_unreachable_api_raises_instead_of_replying(self):
        """The CLI's error text is not an answer, and it already did its own retries."""
        manager = ClaudeManager(_make_config())
        client = _FakeClaudeSDKClient()
        client.set_responses(self._api_failure("server_error"))
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            with pytest.raises(ClaudeUnreachableError, match="502") as excinfo:
                await manager.send_message("t1", "hello")

        assert client.query.call_count == 1
        assert "t1" not in manager._sessions
        assert "502" not in classify_error(excinfo.value).user_message

    @pytest.mark.asyncio
    async def test_unreachable_api_after_tool_call_is_a_partial_turn(self):
        manager = ClaudeManager(_make_config())
        client = _FakeClaudeSDKClient()
        client.set_responses([
            _FakeAssistantMessage(content=[_FakeToolUseBlock(name="gmail_list", input={})]),
            *self._api_failure("server_error"),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            with pytest.raises(PartialTurnError) as excinfo:
                await manager.send_message("t1", "hello")
        assert isinstance(excinfo.value.__cause__, ClaudeUnreachableError)

    @pytest.mark.asyncio
    async def test_refused_request_is_a_failure_not_reply_text(self):
        """A too-large request used to be glued onto Claude's last remark and logged as ok."""
        manager = ClaudeManager(_make_config())
        client = _FakeClaudeSDKClient()
        notice = "Request too large (max 32MB)."
        client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeTextBlock(text="Checking the frames."), _FakeToolUseBlock(name="Read", input={}),
                _FakeToolUseBlock(name="Read", input={}),
            ]),
            _FakeAssistantMessage(content=[_FakeTextBlock(text=notice)], error="invalid_request"),
            _FakeResultMessage(is_error=True, result=notice),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            with pytest.raises(PartialTurnError) as excinfo:
                await manager.send_message("t1", "hello")
        assert isinstance(excinfo.value.__cause__, ClaudeRequestError)
        message = classify_error(excinfo.value).user_message
        assert "too large" in message
        assert "tools: Read." in message

    @staticmethod
    async def _reply_with_progress(messages, shown=True):
        progress = MagicMock()
        progress.comment.return_value = shown
        client = _FakeClaudeSDKClient()
        client.set_responses([*messages, _FakeResultMessage()])
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            result = await ClaudeManager(_make_config()).send_message("t1", "hello", progress=progress)
        return result.text, progress

    @pytest.mark.asyncio
    @pytest.mark.parametrize("shown,expected", [(True, "The answer"), (False, "Looking.\n\nThe answer")])
    async def test_remarks_between_steps_leave_the_reply_only_if_shown(self, shown, expected):
        text, progress = await self._reply_with_progress([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="Looking.")]),
            _FakeAssistantMessage(content=[_FakeToolUseBlock(name="Read", input={}, id="a")]),
            _FakeUserMessage(content=[_FakeToolResultBlock(tool_use_id="a")]),
            _FakeAssistantMessage(content=[_FakeTextBlock(text="The "), _FakeTextBlock(text="answer")]),
        ], shown)
        assert text == expected
        progress.comment.assert_called_once_with("Looking.")
        progress.tool.assert_called_once_with("a", "Read")
        progress.tool_done.assert_called_once_with("a")

    @pytest.mark.asyncio
    async def test_text_introducing_a_question_stays_in_the_reply(self):
        question = {"questions": [{"question": "Which one?", "options": []}]}
        text, _ = await self._reply_with_progress([
            _FakeAssistantMessage(content=[
                _FakeTextBlock(text="Two matches."), _FakeToolUseBlock(name="AskUserQuestion", input=question),
            ]),
        ])
        assert "Two matches." in text and "Which one?" in text

    @pytest.mark.asyncio
    async def test_plan_limit_is_still_returned_as_text(self):
        """The scheduler pauses on the notice text, so it must not become an exception."""
        manager = ClaudeManager(_make_config())
        client = _FakeClaudeSDKClient()
        client.set_responses(self._api_failure("rate_limit"))
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            result = await manager.send_message("t1", "hello")
        assert "API Error" in result.text

    @pytest.mark.asyncio
    async def test_retry_when_failure_before_any_tool_call(self):
        """Failure mid-stream with only text (no tools) still gets one retry."""
        config = _make_config()
        manager = ClaudeManager(config)

        class _TextThenCrashClient(_FakeClaudeSDKClient):
            async def receive_response(self):
                yield _FakeAssistantMessage(content=[_FakeTextBlock(text="thinking...")])
                raise RuntimeError("stream died")

        ok_client = _FakeClaudeSDKClient()
        ok_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="recovered")]),
            _FakeResultMessage(),
        ])
        it = iter([_TextThenCrashClient(), ok_client])
        with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: next(it)):
            result = await manager.send_message("t1", "hello")

        assert result.text == "recovered"
        ok_client.query.assert_awaited_once_with("hello")

    @pytest.mark.asyncio
    async def test_cleanup_evicts_old_sessions(self):
        config = _make_config(session_ttl_seconds=10)
        manager = ClaudeManager(config)

        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hi")

        # Artificially age the session
        manager._sessions["t1"].last_accessed = time.time() - 20

        # Run the internal cleanup logic directly
        now = time.time()
        expired = [
            ts
            for ts, entry in manager._sessions.items()
            if now - entry.last_accessed > config.session_ttl_seconds
        ]
        for ts in expired:
            await manager._remove_session(ts)

        assert "t1" not in manager._sessions

    @pytest.mark.asyncio
    async def test_start_creates_cleanup_task(self):
        config = _make_config()
        manager = ClaudeManager(config)
        await manager.start()
        assert manager._cleanup_task is not None
        assert not manager._cleanup_task.done()
        # Clean up
        await manager.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_cleanup_and_removes_sessions(self):
        config = _make_config()
        manager = ClaudeManager(config)
        await manager.start()

        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hi")

        await manager.stop()
        assert manager._cleanup_task.cancelled() or manager._cleanup_task.done()
        assert len(manager._sessions) == 0

    @pytest.mark.asyncio
    async def test_model_param_used_for_new_session(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", model="opus")
        # Verify the options passed to ClaudeSDKClient used "opus"
        call_kwargs = mock_cls.call_args
        assert call_kwargs[1]["options"].model == "opus" or call_kwargs.kwargs["options"].model == "opus"

    @pytest.mark.asyncio
    async def test_model_param_ignored_for_existing_session(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="r1")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "msg1", model="opus")

        # Reuse session with different model - should keep original
        entry = manager._sessions["t1"]
        entry.client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="r2")]),
            _FakeResultMessage(),
        ])
        result = await manager.send_message("t1", "msg2", model="haiku")
        assert result.text == "r2"
        # Original client kept (no new ClaudeSDKClient created)
        assert manager._sessions["t1"].client is entry.client

    @pytest.mark.asyncio
    async def test_has_session_returns_true_for_existing(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello")
        assert manager.has_session("t1") is True

    @pytest.mark.asyncio
    async def test_has_session_returns_false_for_missing(self):
        config = _make_config()
        manager = ClaudeManager(config)
        assert manager.has_session("nonexistent") is False

    @pytest.mark.asyncio
    async def test_thread_context_prepended_to_first_message(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", thread_context="[Previous context]")
        fake_client.query.assert_called_once_with("[Previous context]\n\n[NEW MESSAGE — respond to this only:]\nhello")

    @pytest.mark.asyncio
    async def test_thread_context_ignored_for_existing_session(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="r1")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "msg1")

        # Re-set responses for second message
        entry = manager._sessions["t1"]
        entry.client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="r2")]),
            _FakeResultMessage(),
        ])
        await manager.send_message("t1", "msg2", thread_context="[context]")
        # The second query call should have just "msg2", not prepended with context
        assert entry.client.query.call_args_list[1].args[0] == "msg2"

    @pytest.mark.asyncio
    async def test_thread_context_none_sends_text_only(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", thread_context=None)
        fake_client.query.assert_called_once_with("hello")

    @pytest.mark.asyncio
    async def test_none_model_falls_back_to_config(self):
        config = _make_config(claude_model="sonnet")
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello")
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert options.model == "sonnet"

    @pytest.mark.asyncio
    async def test_images_uses_async_iterable_query_path(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="got it")]),
            _FakeResultMessage(),
        ])
        images = [("image/png", b"\x89PNG")]
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "describe this", images=images)
        assert result.text == "got it"
        # query() should have received an async iterable, not a string
        arg = fake_client.query.call_args[0][0]
        assert not isinstance(arg, str)
        items = [item async for item in arg]
        assert len(items) == 1
        assert items[0]["type"] == "user"

    @pytest.mark.asyncio
    async def test_image_content_blocks_correctly_structured(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")]),
            _FakeResultMessage(),
        ])
        raw_bytes = b"\x89PNG\r\n"
        images = [("image/png", raw_bytes)]
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "look", images=images)
        arg = fake_client.query.call_args[0][0]
        items = [item async for item in arg]
        content = items[0]["message"]["content"]
        # First block is text
        assert content[0] == {"type": "text", "text": "look"}
        # Second block is the image
        img_block = content[1]
        assert img_block["type"] == "image"
        assert img_block["source"]["type"] == "base64"
        assert img_block["source"]["media_type"] == "image/png"
        assert img_block["source"]["data"] == base64.b64encode(raw_bytes).decode()

    @pytest.mark.asyncio
    async def test_no_images_uses_string_query_path(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", images=None)
        # query() should have received a plain string
        fake_client.query.assert_called_once_with("hello")

    @pytest.mark.asyncio
    async def test_multiple_images_all_included(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="seen")]),
            _FakeResultMessage(),
        ])
        images = [
            ("image/png", b"img1"),
            ("image/jpeg", b"img2"),
            ("image/gif", b"img3"),
        ]
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "multi", images=images)
        arg = fake_client.query.call_args[0][0]
        items = [item async for item in arg]
        content = items[0]["message"]["content"]
        # 1 text block + 3 image blocks
        assert len(content) == 4
        assert content[0]["type"] == "text"
        for i, (mt, raw) in enumerate(images, start=1):
            assert content[i]["type"] == "image"
            assert content[i]["source"]["media_type"] == mt
            assert content[i]["source"]["data"] == base64.b64encode(raw).decode()

    @pytest.mark.asyncio
    async def test_images_with_thread_context(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")]),
            _FakeResultMessage(),
        ])
        images = [("image/png", b"pic")]
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message(
                "t1", "describe", thread_context="[Previous context]", images=images
            )
        arg = fake_client.query.call_args[0][0]
        items = [item async for item in arg]
        content = items[0]["message"]["content"]
        # Thread context should be prepended in the text block
        assert content[0]["type"] == "text"
        assert content[0]["text"] == "[Previous context]\n\n[NEW MESSAGE — respond to this only:]\ndescribe"
        # Image block still present
        assert content[1]["type"] == "image"

    @pytest.mark.asyncio
    async def test_disallowed_tools_passed_to_options(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", disallowed_tools=["Bash"])
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert options.disallowed_tools == ["Bash"]

    @pytest.mark.asyncio
    async def test_disallowed_tools_none_defaults_to_empty_list(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello")
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert options.disallowed_tools == []

    @pytest.mark.asyncio
    async def test_authorized_flag_stored_on_session(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", authorized=True)
        assert manager.is_authorized_session("t1") is True

    @pytest.mark.asyncio
    async def test_is_authorized_session_returns_none_for_missing(self):
        config = _make_config()
        manager = ClaudeManager(config)
        assert manager.is_authorized_session("nonexistent") is None

    @pytest.mark.asyncio
    async def test_unauthorized_session_flag(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello")
        assert manager.is_authorized_session("t1") is False

    @pytest.mark.asyncio
    async def test_superuser_flag_stored_on_session(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", superuser=True)
        assert manager.is_superuser_session("t1") is True

    @pytest.mark.asyncio
    async def test_is_superuser_session_returns_false_by_default(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello")
        assert manager.is_superuser_session("t1") is False

    @pytest.mark.asyncio
    async def test_is_superuser_session_returns_none_for_missing(self):
        config = _make_config()
        manager = ClaudeManager(config)
        assert manager.is_superuser_session("nonexistent") is None

    @pytest.mark.asyncio
    async def test_mcp_server_names_filters_servers(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv", "homekit": "hk_srv", "gmail": "gmail_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"sonos", "homekit"})
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert options.mcp_servers == {"sonos": "sonos_srv", "homekit": "hk_srv"}

    @pytest.mark.asyncio
    async def test_mcp_server_names_none_gives_no_servers(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv", "homekit": "hk_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names=None)
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert options.mcp_servers == {}

    @pytest.mark.asyncio
    async def test_mcp_server_names_empty_set_gives_no_servers(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv", "homekit": "hk_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names=set())
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert options.mcp_servers == {}

    @pytest.mark.asyncio
    async def test_gmail_system_prompt_included_when_gmail_in_mcp_server_names(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"gmail": "gmail_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"gmail"}, authorized=True)
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "Gmail capabilities" in options.system_prompt
        assert "CANNOT send emails" in options.system_prompt

    @pytest.mark.asyncio
    async def test_flights_system_prompt_included_when_flights_in_mcp_server_names(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"flights": "flights_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"flights"})
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "flight search capabilities" in options.system_prompt
        assert "Amadeus API" in options.system_prompt
        assert "search-flights" in options.system_prompt

    @pytest.mark.asyncio
    async def test_flight_watch_system_prompt_included(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"flight_watch": "fw_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"flight_watch"})
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "flight price watch tools" in options.system_prompt
        assert "flight_watch_add" in options.system_prompt

    @pytest.mark.asyncio
    async def test_flights_prompt_not_included_without_flights(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"sonos"})
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "flight search" not in options.system_prompt

    @pytest.mark.asyncio
    async def test_partial_mcp_access_gets_hide_prompt(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv", "gmail": "gmail_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"sonos"}, authorized=True)
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "You have access to Gmail capabilities" not in options.system_prompt
        assert "You only have the tools explicitly provided to you" in options.system_prompt

    @pytest.mark.asyncio
    async def test_no_mcp_access_gets_hide_prompt(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names=set(), authorized=False)
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "You only have the tools explicitly provided to you" in options.system_prompt

    @pytest.mark.asyncio
    async def test_full_mcp_access_gets_no_hide_prompt(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv", "homekit": "hk_srv", "gmail": "gmail_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"sonos", "homekit", "gmail"}, authorized=True, superuser=True)
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "You only have the tools explicitly provided" not in options.system_prompt
        assert "You have access to Gmail capabilities" in options.system_prompt

    @pytest.mark.asyncio
    async def test_scheduler_prompt_does_not_ask_model_for_created_by(self):
        # Task ownership comes from the real requester, never from the model.
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"scheduler": "sched_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"scheduler"}, user_id="U123")
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "created_by" not in options.system_prompt

    @pytest.mark.asyncio
    async def test_user_id_system_prompt_not_injected_without_scheduler(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"sonos"}, user_id="U123")
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "current user" not in options.system_prompt

    @pytest.mark.asyncio
    async def test_user_id_system_prompt_not_injected_when_user_id_none(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"scheduler": "sched_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"scheduler"}, user_id=None)
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "current user" not in options.system_prompt

    @pytest.mark.asyncio
    async def test_playwright_system_prompt_included_when_playwright_enabled(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch.dict("os.environ", {"PLAYWRIGHT_ENABLED": "true"}), \
             patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello")
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "browser automation" in options.system_prompt
        assert "Playwright" in options.system_prompt

    @pytest.mark.asyncio
    async def test_playwright_prompt_not_included_without_playwright(self):
        config = _make_config()
        manager = ClaudeManager(config)
        manager._mcp_servers = {"sonos": "sonos_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names={"sonos"})
        call_kwargs = mock_cls.call_args
        options = call_kwargs.kwargs.get("options") or call_kwargs[1]["options"]
        assert "Playwright" not in options.system_prompt

    @pytest.mark.asyncio
    @pytest.mark.parametrize("superuser", [True, False])
    @pytest.mark.parametrize("names", [{"image_search", "sonos"}, {"sonos"}])
    async def test_image_search_and_existing_tools_guidance(self, superuser, names):
        manager = ClaudeManager(_make_config())
        manager._mcp_servers = {"sonos": "sonos_srv", "image_search": "img_srv"}
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client) as mock_cls:
            await manager.send_message("t1", "hello", mcp_server_names=names, superuser=superuser)
        prompt = mock_cls.call_args.kwargs["options"].system_prompt
        has_search = "image_search" in names
        assert ("reverse_image_search" in prompt) is has_search
        # Lower tiers must not be told about keys or how to look for them.
        assert ("CHECK WHAT WE ALREADY HAVE" in prompt) is superuser
        assert ("SERPAPI_API_KEY" in prompt) is (has_search and superuser)

    @pytest.mark.asyncio
    async def test_screenshot_tool_use_block_paths_appended_to_response(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeToolUseBlock(
                    name="mcp__playwright__browser_take_screenshot",
                    input={"filename": "page.png"},
                ),
                _FakeTextBlock(text="Here is the screenshot."),
            ]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "take a screenshot")
        import os
        expected_path = os.path.abspath("page.png")
        assert "Here is the screenshot." in result.text
        assert expected_path in result.text

    @pytest.mark.asyncio
    async def test_non_screenshot_tool_use_block_ignored(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeToolUseBlock(
                    name="mcp__playwright__browser_click",
                    input={"ref": "btn1"},
                ),
                _FakeTextBlock(text="Clicked the button."),
            ]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "click the button")
        assert result.text == "Clicked the button."

    @pytest.mark.asyncio
    async def test_screenshot_tool_use_block_without_filename_ignored(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeToolUseBlock(
                    name="mcp__playwright__browser_take_screenshot",
                    input={"type": "png"},
                ),
                _FakeTextBlock(text="Screenshot taken."),
            ]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "screenshot without filename")
        assert result.text == "Screenshot taken."


class TestCurrentUserIdContextVar:
    """Tests for the `_current_user_id` ContextVar in claude_client.

    The contextvar should be set to the user_id at the start of send_message
    and reset to None after send_message returns.
    """

    @pytest.mark.asyncio
    async def test_contextvar_set_during_send_message(self):
        from src.claude_client import _current_user_id

        config = _make_config()
        manager = ClaudeManager(config)

        observed: dict[str, Any] = {}

        async def _capture_query(*args, **kwargs):
            observed["user_id"] = _current_user_id.get()

        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        fake_client.query = AsyncMock(side_effect=_capture_query)

        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", user_id="U123")

        assert observed["user_id"] == "U123"

    @pytest.mark.asyncio
    async def test_contextvar_reset_after_send_message(self):
        from src.claude_client import _current_user_id

        config = _make_config()
        manager = ClaudeManager(config)

        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])

        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello", user_id="U123")

        assert _current_user_id.get() is None

    @pytest.mark.asyncio
    async def test_contextvar_reset_after_send_message_raises(self):
        """Even if send_message raises, contextvar should be reset."""
        from src.claude_client import _current_user_id

        config = _make_config()
        manager = ClaudeManager(config)

        fake_client = _FakeClaudeSDKClient()
        fake_client.query = AsyncMock(side_effect=RuntimeError("boom"))

        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            with pytest.raises(RuntimeError):
                await manager.send_message("t1", "hello", user_id="U123")

        assert _current_user_id.get() is None

    @pytest.mark.asyncio
    async def test_contextvar_none_when_user_id_not_provided(self):
        from src.claude_client import _current_user_id

        config = _make_config()
        manager = ClaudeManager(config)

        observed: dict[str, Any] = {}

        async def _capture_query(*args, **kwargs):
            observed["user_id"] = _current_user_id.get()

        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="hi")]),
            _FakeResultMessage(),
        ])
        fake_client.query = AsyncMock(side_effect=_capture_query)

        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            await manager.send_message("t1", "hello")

        assert observed["user_id"] is None


class TestResponseLogging:
    @pytest.mark.asyncio
    async def test_tool_use_and_response_logged(self, caplog):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeTextBlock(text="hello"),
                _FakeToolUseBlock(name="ExitPlanMode", input={"plan": "do stuff"}),
            ]),
            _FakeResultMessage(stop_reason="end_turn"),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            with caplog.at_level("INFO", logger="src.claude_client"):
                await manager.send_message("t1", "hi")

        messages = [r.getMessage() for r in caplog.records]
        assert any("tool_use: ExitPlanMode" in m for m in messages)
        assert any("response:" in m and "stop_reason=end_turn" in m for m in messages)


class TestPlanModeSurfacing:
    @pytest.mark.asyncio
    async def test_exit_plan_mode_plan_appended_to_response(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        plan_md = "# Plan\n\n- step 1\n- step 2"
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeTextBlock(text="Plan ready."),
                _FakeToolUseBlock(name="ExitPlanMode", input={"plan": plan_md}),
            ]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "do it")
        assert "Plan ready." in result.text
        assert plan_md in result.text
        assert "Reply to approve" in result.text

    @pytest.mark.asyncio
    async def test_ask_user_question_rendered_to_response(self):
        config = _make_config()
        manager = ClaudeManager(config)
        fake_client = _FakeClaudeSDKClient()
        fake_client.set_responses([
            _FakeAssistantMessage(content=[
                _FakeToolUseBlock(name="AskUserQuestion", input={
                    "questions": [{
                        "header": "Fixtures",
                        "question": "How to source email fixtures?",
                        "options": [
                            {"label": "Fetch real ones", "description": "Pull live samples"},
                            {"label": "Synthetic", "description": "Generate fakes"},
                        ],
                    }],
                }),
            ]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=fake_client):
            result = await manager.send_message("t1", "go")
        assert "Fixtures" in result.text
        assert "How to source email fixtures?" in result.text
        assert "Fetch real ones" in result.text
        assert "Pull live samples" in result.text
        assert "Synthetic" in result.text


def _ok_client(text="ok"):
    c = _FakeClaudeSDKClient()
    c.set_responses([
        _FakeAssistantMessage(content=[_FakeTextBlock(text=text)]),
        _FakeResultMessage(),
    ])
    return c


class _BlockingClient(_FakeClaudeSDKClient):
    """Client whose turn blocks until ``release`` is set."""

    def __init__(self, options=None):
        super().__init__(options)
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.turn_done = False

    async def receive_response(self):
        self.started.set()
        await self.release.wait()
        yield _FakeAssistantMessage(content=[_FakeTextBlock(text="super reply")])
        self.turn_done = True
        yield _FakeResultMessage()


class TestSessionTierRace:
    @pytest.mark.asyncio
    async def test_lower_tier_message_does_not_reuse_superuser_session(self):
        manager = ClaudeManager(_make_config())
        super_client = _ok_client("super")
        auth_client = _ok_client("auth")
        clients = iter([super_client, auth_client])
        with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: next(clients)):
            await manager.send_message("t1", "hi", authorized=True, superuser=True, user_id="U_SUPER")
            result = await manager.send_message("t1", "hi", authorized=True, superuser=False, user_id="U_AUTH")
        assert result.text == "auth"
        assert super_client.query.call_count == 1
        super_client.disconnect.assert_awaited()
        assert manager._sessions["t1"].client is auth_client
        assert manager._sessions["t1"].superuser is False

    @pytest.mark.asyncio
    async def test_concurrent_lower_tier_message_waits_and_gets_own_session(self):
        manager = ClaudeManager(_make_config())
        super_client = _BlockingClient()
        auth_client = _ok_client("auth")
        clients = iter([super_client, auth_client])
        with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: next(clients)):
            super_task = asyncio.create_task(manager.send_message(
                "t1", "secret", authorized=True, superuser=True, user_id="U_SUPER",
            ))
            await super_client.started.wait()
            auth_task = asyncio.create_task(manager.send_message(
                "t1", "hi", authorized=True, superuser=False, user_id="U_AUTH",
            ))
            await asyncio.sleep(0.01)
            # The superuser's in-flight turn must not be torn down.
            super_client.disconnect.assert_not_awaited()
            super_client.release.set()
            super_result = await super_task
            auth_result = await auth_task
        assert super_result.text == "super reply"
        assert auth_result.text == "auth"
        # The lower-tier message never ran on the superuser's client.
        assert super_client.query.call_count == 1
        super_client.disconnect.assert_awaited()
        assert manager._sessions["t1"].client is auth_client

    @pytest.mark.asyncio
    async def test_remove_session_waits_for_in_flight_turn(self):
        manager = ClaudeManager(_make_config())
        client = _BlockingClient()
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            turn = asyncio.create_task(manager.send_message("t1", "hi", user_id="U1"))
            await client.started.wait()
            remover = asyncio.create_task(manager.remove_session("t1"))
            await asyncio.sleep(0.01)
            client.disconnect.assert_not_awaited()
            client.release.set()
            result = await turn
            await remover
        assert result.text == "super reply"
        assert client.turn_done
        client.disconnect.assert_awaited()
        assert "t1" not in manager._sessions

    @pytest.mark.asyncio
    async def test_failed_turn_does_not_remove_a_newer_session(self):
        manager = ClaudeManager(_make_config())
        failing = _FakeClaudeSDKClient()
        newer = _FakeClaudeSDKClient()

        async def _fail_after_replacement(*args, **kwargs):
            # Simulate the session having been replaced while this turn ran.
            manager._sessions["t1"] = SessionEntry(client=newer, last_accessed=time.time())
            raise RuntimeError("boom")

        failing.query = AsyncMock(side_effect=_fail_after_replacement)
        with patch("src.claude_client.ClaudeSDKClient", return_value=failing):
            with pytest.raises(RuntimeError):
                await manager.send_message("t1", "hi", _retry=False)
        assert manager._sessions["t1"].client is newer
        newer.disconnect.assert_not_awaited()


class TestRequesterIdentity:
    @pytest.mark.asyncio
    async def test_tools_see_current_turn_user_not_session_creator(self):
        """SDK tool handlers run in a task spawned at connect() time, so they
        inherit the context of the *first* message. current_user_id() must
        still report the user of the in-flight turn."""
        import contextvars

        from src.claude_client import current_user_id

        seen: list = []

        class _CtxClient(_FakeClaudeSDKClient):
            def __init__(self, options=None):
                super().__init__(options)
                self.ctx = None

                async def _connect():
                    self.ctx = contextvars.copy_context()

                async def _query(*a, **k):
                    seen.append(self.ctx.run(current_user_id))

                self.connect = AsyncMock(side_effect=_connect)
                self.query = AsyncMock(side_effect=_query)

            async def receive_response(self):
                yield _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")])
                yield _FakeResultMessage()

        manager = ClaudeManager(_make_config())
        with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: _CtxClient()):
            await manager.send_message("t1", "a", authorized=True, user_id="U_A")
            await manager.send_message("t1", "b", authorized=True, user_id="U_B")
        assert seen == ["U_A", "U_B"]

    def test_current_user_id_outside_session_uses_contextvar(self):
        from src.claude_client import _current_user_id, current_user_id

        assert current_user_id() is None
        token = _current_user_id.set("U_X")
        try:
            assert current_user_id() == "U_X"
        finally:
            _current_user_id.reset(token)


class TestMcpServersStayConnected:
    @pytest.mark.asyncio
    async def test_all_allowed_servers_connected_and_never_toggled(self):
        manager = ClaudeManager(_make_config())
        manager._mcp_servers = {"scheduler": "s", "sonos": "so", "gmail": "g"}
        client = _FakeClaudeSDKClient()
        client.toggle_mcp_server = AsyncMock()
        client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=client) as sdk_client:
            await manager.send_message(
                "t1", "kill this watch", mcp_server_names={"scheduler", "sonos"},
            )
        options = sdk_client.call_args.kwargs["options"]
        # Limited to the tier's servers, with schemas deferred via tool search.
        assert options.mcp_servers == {"scheduler": "s", "sonos": "so"}
        assert options.env["ENABLE_TOOL_SEARCH"] == "true"
        # The SDK's 1 MB default ended sessions that opened a large image.
        assert options.max_buffer_size == 32 * 1024 * 1024
        client.toggle_mcp_server.assert_not_awaited()


BLOCK = "[memories] SECRET-MEMORY"


@pytest.fixture
def memory():
    """Patch recall/capture on the module claude_client uses."""
    with patch("src.claude_client.auto_memory.recall", AsyncMock(return_value=BLOCK)) as recall, \
            patch("src.claude_client.auto_memory.capture", AsyncMock(return_value=[])) as capture:
        yield MagicMock(recall=recall, capture=capture)


def _reply_client(text="ok"):
    client = _FakeClaudeSDKClient()
    client.set_responses([
        _FakeAssistantMessage(content=[_FakeTextBlock(text=text)]), _FakeResultMessage(),
    ])
    return client


def _failing_client():
    client = _FakeClaudeSDKClient()
    client.query = AsyncMock(side_effect=RuntimeError("disconnect"))
    return client


def _memory_manager():
    manager = ClaudeManager(_make_config())
    manager._mcp_servers = {"memory": MagicMock(), "stocks": MagicMock()}
    return manager


async def _send(manager, clients, text="hello", thread="t1", **kwargs):
    kwargs.setdefault("mcp_server_names", {"memory", "stocks"})
    kwargs.setdefault("user_id", "U1")
    it = iter(clients)
    with patch("src.claude_client.ClaudeSDKClient", side_effect=lambda **kw: next(it)):
        return await manager.send_message(thread, text, **kwargs)


async def _settle():
    """Let background tasks run."""
    for _ in range(10):
        await asyncio.sleep(0)


def _captured(memory):
    return [(c.args[0], c.args[1]) for c in memory.capture.await_args_list]


def _queries(client):
    return [c.args[0] for c in client.query.await_args_list]


_MEMORY_UNAVAILABLE = pytest.mark.parametrize("registered,kwargs", [
    (True, {"user_id": None}),
    (True, {"mcp_server_names": {"stocks"}}),
    (True, {"mcp_server_names": None}),
    (False, {}),
])


class TestAutoRecall:
    async def test_block_prepended_on_first_turn_only(self, memory):
        manager, client = _memory_manager(), _reply_client()
        await _send(manager, [client], "one", typed_text="one", auto_recall=True)
        await _send(manager, [], "two", typed_text="two", auto_recall=True)
        memory.recall.assert_awaited_once_with("U1", "one", include_task_logs=False)
        first, second = _queries(client)
        assert first.startswith(BLOCK) and first.endswith("one")
        assert second == "two"

    async def test_searches_with_typed_text_not_attachments(self, memory):
        await _send(_memory_manager(), [_reply_client()], "hi\n\n[file dump]",
                    typed_text="hi", auto_recall=True)
        memory.recall.assert_awaited_once_with("U1", "hi", include_task_logs=False)

    async def test_automated_turn_searches_with_its_text_and_includes_logs(self, memory):
        await _send(_memory_manager(), [_reply_client()], "task prompt", auto_recall=True)
        memory.recall.assert_awaited_once_with("U1", "task prompt", include_task_logs=True)

    async def test_off_by_default(self, memory):
        client = _reply_client()
        await _send(_memory_manager(), [client], typed_text="hello")
        memory.recall.assert_not_awaited()
        assert _queries(client) == ["hello"]

    @_MEMORY_UNAVAILABLE
    async def test_requires_user_and_available_memory(self, memory, registered, kwargs):
        manager, client = _memory_manager(), _reply_client()
        if not registered:
            del manager._mcp_servers["memory"]
        await _send(manager, [client], typed_text="hello", auto_recall=True, **kwargs)
        memory.recall.assert_not_awaited()
        assert _queries(client) == ["hello"]

    async def test_no_memories_leaves_query_alone_and_is_not_repeated(self, memory):
        memory.recall.return_value = None
        manager, client = _memory_manager(), _reply_client()
        await _send(manager, [client], "one", auto_recall=True)
        await _send(manager, [], "two", auto_recall=True)
        assert _queries(client) == ["one", "two"]
        memory.recall.assert_awaited_once()

    async def test_each_user_gets_their_own_recall_once(self, memory):
        memory.recall.side_effect = lambda user_id, query, **_: f"[memories of {user_id}]"
        manager, client = _memory_manager(), _reply_client()
        for user, text in [("U1", "a"), ("U2", "b"), ("U2", "c"), ("U1", "d")]:
            await _send(manager, [client], text, user_id=user, auto_recall=True)
        assert [c.args for c in memory.recall.await_args_list] == [("U1", "a"), ("U2", "b")]
        a, b, c, d = _queries(client)
        assert "memories of U1" in a and "memories of U2" not in a
        assert "memories of U2" in b and "memories of U1" not in b
        assert (c, d) == ("c", "d")

    async def test_retry_recalls_again_without_duplicating(self, memory):
        ok = _reply_client()
        await _send(_memory_manager(), [_failing_client(), ok], typed_text="hello", auto_recall=True)
        assert [c.args for c in memory.recall.await_args_list] == [("U1", "hello")] * 2
        [query] = _queries(ok)
        assert query.count(BLOCK) == 1

    async def test_combined_with_thread_context(self, memory):
        client = _reply_client()
        await _send(_memory_manager(), [client], thread_context="CONTEXT", auto_recall=True)
        [query] = _queries(client)
        assert query.startswith(BLOCK)
        assert "CONTEXT" in query and query.endswith("hello")

    async def test_included_when_images_attached(self, memory):
        client = _reply_client()
        await _send(_memory_manager(), [client], images=[("image/png", b"x")], auto_recall=True)
        [msg] = [m async for m in client.query.await_args.args[0]]
        assert msg["message"]["content"][0]["text"].startswith(BLOCK)

    async def test_contents_not_logged(self, memory, caplog):
        client = _reply_client()
        with caplog.at_level("DEBUG"):
            await _send(_memory_manager(), [client], auto_recall=True)
        assert "SECRET-MEMORY" in _queries(client)[0]
        assert "SECRET-MEMORY" not in caplog.text
        assert "hello" in caplog.text


async def _go_idle(manager, seconds=601):
    """Run the idle pass as if every user had been quiet for *seconds*."""
    for queue in manager._capture_queues.values():
        queue.last_active = time.time() - seconds
    await manager._flush_idle_captures()
    await _settle()

    @pytest.mark.parametrize("typed,automated", [(None, True), ("", False), ("hi", False)])
    async def test_tools_can_tell_automated_turns(self, memory, typed, automated):
        """An image without text is still a chat; the flag follows the current turn."""
        manager = _memory_manager()
        await _send(manager, [_reply_client()], typed_text="first" if automated else None)
        await _send(manager, [], typed_text=typed)
        assert manager._sessions["t1"].requester.automated is automated


class _GatedClient(_FakeClaudeSDKClient):
    """Replies only once *release* is set."""

    def __init__(self):
        super().__init__()
        self.release = asyncio.Event()

    async def receive_response(self):
        await self.release.wait()
        yield _FakeResultMessage()


class TestAutoCapture:
    async def test_not_captured_until_idle(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client()], typed_text="hello")
        await _go_idle(manager, 500)
        memory.capture.assert_not_awaited()
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["hello"])]

    async def test_captures_only_typed_text(self, memory):
        manager = _memory_manager()
        client = _reply_client("ASSISTANT OUTPUT")
        await _send(manager, [client], "typed\n\nATTACHMENT", typed_text="typed",
                    thread_context="CONTEXT", auto_recall=True)
        await _send(manager, [], "second", typed_text="second")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["typed", "second"])]

    async def test_text_without_typed_text_is_not_captured(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client()], "task prompt", auto_recall=True)
        await _send(manager, [], "typed", typed_text="typed")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["typed"])]

    @_MEMORY_UNAVAILABLE
    async def test_requires_user_and_available_memory(self, memory, registered, kwargs):
        manager = _memory_manager()
        if not registered:
            del manager._mcp_servers["memory"]
        await _send(manager, [_reply_client()], typed_text="hidden", **kwargs)
        # A turn that does qualify, so this can't pass just because nothing is captured.
        manager._mcp_servers["memory"] = MagicMock()
        await _send(manager, [], typed_text="kept", user_id="U9")
        await _go_idle(manager)
        assert _captured(memory) == [("U9", ["kept"])]

    async def test_users_in_one_session_are_captured_separately(self, memory):
        manager, client = _memory_manager(), _reply_client()
        for user, text in [("U1", "a"), ("U2", "b"), ("U1", "c")]:
            await _send(manager, [client], text, typed_text=text, user_id=user)
        await _go_idle(manager)
        assert sorted(_captured(memory)) == [("U1", ["a", "c"]), ("U2", ["b"])]

    async def test_one_users_threads_are_captured_together(self, memory):
        """So "forget that" in a second thread is seen with what it refers to."""
        manager = _memory_manager()
        await _send(manager, [_reply_client()], thread="t1", typed_text="I like tea")
        await _send(manager, [_reply_client()], thread="t2", typed_text="forget the tea")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["I like tea", "forget the tea"])]

    async def test_typing_order_kept_when_turns_overlap(self, memory):
        manager, slow = _memory_manager(), _GatedClient()
        first = asyncio.create_task(_send(manager, [slow], thread="t1", typed_text="first"))
        await _settle()
        await _send(manager, [_reply_client()], thread="t2", typed_text="second")
        # Not idle while a turn is still running, however old it is.
        await _go_idle(manager)
        memory.capture.assert_not_awaited()
        slow.release.set()
        await first
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["first", "second"])]

    async def test_failed_turn_is_dropped_but_earlier_text_is_kept(self, memory):
        manager, client = _memory_manager(), _reply_client()
        await _send(manager, [client], "good", typed_text="good")
        client.query = AsyncMock(side_effect=RuntimeError("disconnect"))
        with pytest.raises(RuntimeError):
            await _send(manager, [_failing_client()], "bad", typed_text="bad")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["good"])]

    async def test_retried_turn_is_captured_once(self, memory):
        manager = _memory_manager()
        await _send(manager, [_failing_client(), _reply_client()], typed_text="hello")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["hello"])]

    async def test_eviction_neither_flushes_nor_loses_text(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client()], typed_text="hello")
        await manager.remove_session("t1")
        await _settle()
        memory.capture.assert_not_awaited()
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["hello"])]


class TestIdleFlush:
    def test_constants(self):
        from src import claude_client
        assert claude_client.CAPTURE_IDLE_SECONDS == 600
        assert claude_client.CAPTURE_SHUTDOWN_TIMEOUT_SECONDS == 8
        assert claude_client.CAPTURE_MAX_ATTEMPTS == 3

    async def test_captured_once_and_session_kept(self, memory):
        manager, client = _memory_manager(), _reply_client()
        await _send(manager, [client], "a", typed_text="a")
        entry = manager._sessions["t1"]
        await _go_idle(manager)
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["a"])]
        assert manager._sessions["t1"] is entry
        client.disconnect.assert_not_awaited()

        # Later text is captured on its own; "a" is not captured again.
        await _send(manager, [], "b", typed_text="b")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["a"]), ("U1", ["b"])]

    async def test_activity_in_another_session_delays_the_flush(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client()], thread="t1", typed_text="a")
        manager._capture_queues["U1"].last_active = time.time() - 601
        await _send(manager, [_reply_client()], thread="t2", typed_text="b")
        await manager._flush_idle_captures()
        await _settle()
        memory.capture.assert_not_awaited()

    async def test_cleanup_loop_runs_idle_pass(self, memory):
        manager = _memory_manager()
        manager._flush_idle_captures = AsyncMock()
        with patch("src.claude_client.asyncio.sleep",
                   AsyncMock(side_effect=[None, asyncio.CancelledError()])):
            with pytest.raises(asyncio.CancelledError):
                await manager._cleanup_loop()
        manager._flush_idle_captures.assert_awaited_once()

    async def test_slow_capture_blocks_no_turn_and_runs_alone(self, memory):
        release = asyncio.Event()

        async def _slow(user_id, messages, **_):
            if user_id == "U1":
                await release.wait()
            return []

        memory.capture.side_effect = _slow
        manager, client = _memory_manager(), _reply_client()
        await _send(manager, [client], "a", typed_text="a")
        await asyncio.wait_for(_go_idle(manager), 1)
        assert memory.capture.call_count == 1
        result = await asyncio.wait_for(_send(manager, [], "b", typed_text="b"), 1)
        assert result.text == "ok"
        await _send(manager, [], "c", typed_text="c", user_id="U2")
        # U1's second batch waits for the first; U2 is not held up.
        await _go_idle(manager)
        assert _calls(memory) == [("U1", ["a"]), ("U2", ["c"])]
        release.set()
        await _settle()
        await _go_idle(manager)
        assert _calls(memory) == [("U1", ["a"]), ("U2", ["c"]), ("U1", ["b"])]


def _calls(memory):
    """Like _captured, but includes captures still running."""
    return [c.args for c in memory.capture.call_args_list]


class TestCaptureRetry:
    async def test_failed_text_goes_back_to_the_front(self, memory):
        manager, client = _memory_manager(), _reply_client()
        release = asyncio.Event()

        async def _fail(user_id, messages, **_):
            await release.wait()
            return messages

        memory.capture.side_effect = _fail
        await _send(manager, [client], "a", typed_text="a")
        await _go_idle(manager)
        await _send(manager, [], "b", typed_text="b")
        release.set()
        await _settle()
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["a"]), ("U1", ["a", "b"])]

    async def test_dropped_after_three_attempts_without_logging_text(self, memory, caplog):
        manager = _memory_manager()
        memory.capture.side_effect = lambda user_id, messages, **_: messages
        await _send(manager, [_reply_client()], typed_text="SECRET-TYPED")
        caplog.clear()
        for _ in range(5):
            await _go_idle(manager)
        assert _captured(memory) == [("U1", ["SECRET-TYPED"])] * 3
        assert [r for r in caplog.records if r.levelname == "WARNING"]
        assert "SECRET-TYPED" not in caplog.text

    async def test_later_text_gets_its_own_three_attempts(self, memory):
        manager, client = _memory_manager(), _reply_client()
        memory.capture.side_effect = lambda user_id, messages, **_: messages
        await _send(manager, [client], "a", typed_text="a")
        await _go_idle(manager)
        await _go_idle(manager)
        await _send(manager, [], "b", typed_text="b")
        for _ in range(5):
            await _go_idle(manager)
        assert [m for _, m in _captured(memory)] == [["a"], ["a"], ["a", "b"], ["b"], ["b"]]

    async def test_unsaved_fact_from_partial_failure_is_also_bounded(self, memory):
        manager = _memory_manager()
        memory.capture.side_effect = lambda user_id, messages, **_: ["Lives in Reno"]
        await _send(manager, [_reply_client()], typed_text="long message")
        for _ in range(5):
            await _go_idle(manager)
        assert [m for _, m in _captured(memory)] == [["long message"], ["Lives in Reno"], ["Lives in Reno"]]

    async def test_retry_waits_for_another_idle_period(self, memory):
        manager = _memory_manager()
        memory.capture.side_effect = lambda user_id, messages, **_: messages
        await _send(manager, [_reply_client()], typed_text="a")
        await _go_idle(manager)
        await manager._flush_idle_captures()
        await _settle()
        assert memory.capture.call_count == 1


def _replies(memory):
    return [c.kwargs["replies"] for c in memory.capture.await_args_list]


class TestCaptureReplyContext:
    """Capture is told which bot reply each message answers."""

    async def test_reply_comes_from_the_session(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client("Weekly, OK?")], "a", typed_text="a")
        await _send(manager, [], "yes", typed_text="yes")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["a", "yes"])]
        assert _replies(memory) == [[None, "Weekly, OK?"]]

    async def test_cold_session_uses_the_callers_reply(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client()], "yes", typed_text="yes", previous_reply="From Slack")
        await _go_idle(manager)
        assert _replies(memory) == [["From Slack"]]

    async def test_reply_to_another_user_is_never_used(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client("PRIVATE TO U1")], "a", typed_text="a")
        await _send(manager, [], "yes", typed_text="yes", user_id="U2")
        await _go_idle(manager)
        assert _captured(memory) == [("U1", ["a"]), ("U2", ["yes"])]
        assert _replies(memory) == [[None], [None]]

    async def test_failed_capture_is_retried_with_its_reply(self, memory):
        manager = _memory_manager()
        memory.capture.side_effect = lambda user_id, messages, **_: messages
        await _send(manager, [_reply_client()], "yes", typed_text="yes", previous_reply="OK?")
        await _go_idle(manager)
        await _go_idle(manager)
        assert _replies(memory) == [["OK?"], ["OK?"]]

    async def test_leftover_fact_is_retried_without_a_reply(self, memory):
        manager = _memory_manager()
        memory.capture.side_effect = lambda user_id, messages, **_: ["Lives in Reno"]
        await _send(manager, [_reply_client()], "yes", typed_text="yes", previous_reply="OK?")
        await _go_idle(manager)
        await _go_idle(manager)
        assert _replies(memory) == [["OK?"], [None]]


class TestFinishCaptures:
    async def test_waits_for_every_users_capture(self, memory):
        done = []

        async def _slow(user_id, messages, **_):
            await asyncio.sleep(0.02)
            done.append(user_id)
            return []

        memory.capture.side_effect = _slow
        manager = _memory_manager()
        await _send(manager, [_reply_client()], thread="t1", typed_text="a")
        await _go_idle(manager)  # already running in the background
        await _send(manager, [_reply_client()], thread="t2", typed_text="b", user_id="U2")
        await manager.finish_captures()
        assert sorted(done) == ["U1", "U2"]

    async def test_stop_does_not_capture_twice(self, memory):
        manager = _memory_manager()
        await _send(manager, [_reply_client()], typed_text="a")
        await manager.finish_captures()
        await manager.stop()
        assert _captured(memory) == [("U1", ["a"])]

    async def test_stop_captures_turns_that_finished_meanwhile(self, memory):
        manager, slow = _memory_manager(), _GatedClient()
        turn = asyncio.create_task(_send(manager, [slow], typed_text="late"))
        await _settle()
        await manager.finish_captures()
        memory.capture.assert_not_called()
        slow.release.set()
        await turn
        await manager.stop()
        assert _captured(memory) == [("U1", ["late"])]

    async def test_wait_is_bounded_across_both_calls(self, memory):
        async def _hang(user_id, messages, **_):
            await asyncio.Event().wait()

        memory.capture.side_effect = _hang
        manager = _memory_manager()
        await _send(manager, [_reply_client()], typed_text="a")
        with patch("src.claude_client.CAPTURE_SHUTDOWN_TIMEOUT_SECONDS", 0.1):
            started = time.monotonic()
            await asyncio.wait_for(manager.finish_captures(), 2)
            await asyncio.wait_for(manager.stop(), 2)
        assert 0.09 <= time.monotonic() - started < 0.18
        memory.capture.assert_called_once()

    async def test_failed_capture_does_not_break_stop(self, memory):
        memory.capture.side_effect = RuntimeError("boom")
        manager = _memory_manager()
        await _send(manager, [_reply_client()], typed_text="a")
        await manager.stop()
        memory.capture.assert_called_once()
        assert manager._sessions == {}
