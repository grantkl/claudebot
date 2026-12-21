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


@dataclass
class _FakeToolUseBlock:
    name: str
    input: dict
    id: str = "tool_1"
    type: str = "tool_use"


@dataclass
class _FakeResultMessage:
    stop_reason: str = "end_turn"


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

# Temporarily inject mock SDK for import, then restore only the claude_agent_sdk
# entry so that src.claude_client remains cached with mock types while other test
# modules can import the real claude_agent_sdk.
_orig_sdk = sys.modules.get("claude_agent_sdk")
sys.modules["claude_agent_sdk"] = _mock_sdk

# Force reimport so claude_client picks up the proper fake types even if another
# test module (e.g. test_slack_app) already imported it with a generic MagicMock.
sys.modules.pop("src.claude_client", None)

from src.claude_client import ClaudeManager, SendMessageResult, SessionEntry  # noqa: E402
from src.error_utils import PartialTurnError, classify_error  # noqa: E402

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


def test_deploy_is_always_on():
    """Deploy MCP must stay enabled throughout the session — toggling it off
    breaks the trigger_deploy tool because SDK toggle calls don't reliably
    re-enable SDK-created MCP servers."""
    from src.claude_client import _ALWAYS_ON_SERVERS
    assert "deploy" in _ALWAYS_ON_SERVERS


class TestStickyMcpServers:
    """Servers enabled for a message stay on for a few follow-up turns."""

    async def _send(self, manager, client, text, needed):
        client.set_responses([
            _FakeAssistantMessage(content=[_FakeTextBlock(text="ok")]),
            _FakeResultMessage(),
        ])
        with patch("src.claude_client.ClaudeSDKClient", return_value=client):
            await manager.send_message(
                "t1", text, mcp_server_names={"scheduler", "sonos", "memory"},
                needed_servers=needed,
            )
        return manager._sessions["t1"].enabled_servers

    @pytest.mark.asyncio
    async def test_short_followup_keeps_previous_servers(self):
        manager = ClaudeManager(_make_config())
        manager._mcp_servers = {"scheduler": "s", "sonos": "so", "memory": "m"}
        client = _FakeClaudeSDKClient()
        client.toggle_mcp_server = AsyncMock()
        assert "scheduler" in await self._send(manager, client, "schedule it", {"scheduler", "memory"})
        assert "scheduler" in await self._send(manager, client, "2", {"memory"})

    @pytest.mark.asyncio
    async def test_servers_expire_after_sticky_window(self):
        from src.claude_client import _STICKY_SERVER_TURNS
        manager = ClaudeManager(_make_config())
        manager._mcp_servers = {"scheduler": "s", "sonos": "so", "memory": "m"}
        client = _FakeClaudeSDKClient()
        client.toggle_mcp_server = AsyncMock()
        await self._send(manager, client, "schedule it", {"scheduler"})
        for _ in range(_STICKY_SERVER_TURNS):
            enabled = await self._send(manager, client, "ok", set())
        assert "scheduler" in enabled
        enabled = await self._send(manager, client, "ok", set())
        assert "scheduler" not in enabled
        client.toggle_mcp_server.assert_any_await("scheduler", enabled=False)
