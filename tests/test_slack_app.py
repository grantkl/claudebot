"""Tests for src.slack_app module."""

import asyncio
import json
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Mock slack_bolt before importing slack_app
_mock_bolt = MagicMock()
_mock_async_app_cls = MagicMock()


class _FakeAsyncApp:
    """A fake AsyncApp that captures registered handlers."""

    def __init__(self, **kwargs):
        self.token = kwargs.get("token")
        self._handlers = {}
        self._action_handlers = {}

    def event(self, event_type):
        def decorator(func):
            self._handlers[event_type] = func
            return func
        return decorator

    def action(self, action_id):
        def decorator(func):
            # Store by pattern string for regex patterns, or by action_id directly
            key = action_id.pattern if hasattr(action_id, "pattern") else action_id
            self._action_handlers[key] = func
            return func
        return decorator


sys.modules.setdefault("slack_bolt", _mock_bolt)
sys.modules.setdefault("slack_bolt.async_app", MagicMock())
sys.modules.setdefault("claude_agent_sdk", MagicMock())
sys.modules.setdefault("httpx", MagicMock())

from src.rate_limiter import RATE_LIMIT_MESSAGE as RL_MESSAGE  # noqa: E402
from src.slack_app import create_app  # noqa: E402

def _mock_result(text, used_shopping_list_view=False):
    """Create a mock SendMessageResult."""
    result = MagicMock()
    result.text = text
    result.used_shopping_list_view = used_shopping_list_view
    return result


# Non-superuser tiers block filesystem tools to prevent capability discovery
_NON_SUPERUSER_DISALLOWED = ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]


def _make_config(**overrides):
    cfg = MagicMock()
    cfg.slack_bot_token = overrides.get("slack_bot_token", "xoxb-test")
    cfg.authorized_user_ids = overrides.get("authorized_user_ids", {"U001"})
    cfg.superuser_ids = overrides.get("superuser_ids", set())
    return cfg


def _make_rate_limiter(allowed=True):
    rl = MagicMock()
    rl.check_and_record = MagicMock(return_value=allowed)
    return rl


def _make_client():
    client = AsyncMock()
    client.auth_test = AsyncMock(return_value={"user_id": "B001"})
    client.users_info = AsyncMock(return_value={
        "user": {"profile": {"display_name": "TestUser", "real_name": "Test User"}}
    })
    client.files_upload_v2 = AsyncMock()
    client.chat_update = AsyncMock()
    return client


def _make_say():
    return AsyncMock(return_value={"ts": "P001", "channel": "C001"})


def _assert_sent_once(send_message, *args, **kwargs):
    """Assert the one send_message call, ignoring the params that
    TestAutoMemoryParams and TestProgress cover."""
    send_message.assert_called_once()
    call = send_message.call_args
    sent = {k: v for k, v in call.kwargs.items() if k not in ("typed_text", "auto_recall", "previous_reply", "progress")}
    assert (call.args, sent) == (args, kwargs)


def _make_event(**overrides):
    base = {
        "user": "U001",
        "text": "<@B001> hello",
        "channel": "C001",
        "ts": "1234567890.000001",
    }
    base.update(overrides)
    return base


class TestSlackApp:
    @pytest.mark.asyncio
    async def test_bot_messages_are_ignored(self):
        config = _make_config()
        claude_manager = AsyncMock()
        say = AsyncMock()
        client = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(bot_id="B999")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        say.assert_not_called()
        claude_manager.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_subtype_messages_are_ignored(self):
        config = _make_config()
        claude_manager = AsyncMock()
        say = AsyncMock()
        client = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(subtype="message_changed")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        say.assert_not_called()
        claude_manager.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_message_flow(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("Claude response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = _make_say()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        # Claude called with stripped text and sonnet model for authorized user
        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="sonnet", mcp_server_names={"sonos", "homekit", "flights", "flight_watch", "google_flights", "scheduler", "stocks", "web_search", "shopping_list", "memory"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED, authorized=True, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

        # Posted as a new message, since Slack doesn't notify on edits
        say.assert_called_once_with(text="Claude response", thread_ts=event["ts"])
        client.chat_update.assert_not_called()

    @pytest.mark.asyncio
    async def test_dm_handler_only_processes_im_channel_type(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("dm response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        # channel_type != im should be ignored by the "message" handler
        event_not_im = _make_event(channel_type="channel", text="<@B001> hello")
        handler = app._handlers["message"]
        await handler(event=event_not_im, say=say, client=client)
        say.assert_not_called()

        # channel_type == im should be processed
        event_im = _make_event(channel_type="im", text="<@B001> hello")
        await handler(event=event_im, say=say, client=client)
        say.assert_called()

    @pytest.mark.asyncio
    async def test_error_in_claude_sends_error_message(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(side_effect=RuntimeError("boom"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = _make_say()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        say.assert_called_once_with(
            text="Something unexpected went wrong. The error has been logged.",
            thread_ts=event["ts"],
        )

    @pytest.mark.asyncio
    async def test_authorized_user_gets_sonnet_no_rate_limit(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        rate_limiter = _make_rate_limiter()
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="sonnet", mcp_server_names={"sonos", "homekit", "flights", "flight_watch", "google_flights", "scheduler", "stocks", "web_search", "shopping_list", "memory"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED, authorized=True, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )
        rate_limiter.check_and_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_authorized_user_gets_haiku_with_rate_limit(self):
        config = _make_config(authorized_user_ids={"UOTHER"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        rate_limiter = _make_rate_limiter(allowed=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        rate_limiter.check_and_record.assert_called_once_with("U001")
        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="haiku", mcp_server_names={"stocks", "web_search"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED,
            authorized=False, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

    @pytest.mark.asyncio
    async def test_non_authorized_rate_limited_user_rejected(self):
        config = _make_config(authorized_user_ids={"UOTHER"})
        claude_manager = AsyncMock()
        rate_limiter = _make_rate_limiter(allowed=False)
        say = AsyncMock()
        client = AsyncMock()
        client.auth_test = AsyncMock(return_value={"user_id": "B001"})

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        say.assert_called_once_with(
            text=RL_MESSAGE,
            thread_ts=event["ts"],
        )
        claude_manager.send_message.assert_not_called()

    # --- New tests ---

    @pytest.mark.asyncio
    async def test_file_share_subtype_not_filtered(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(subtype="file_share", files=[])
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        claude_manager.send_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_message_changed_subtype_still_filtered(self):
        config = _make_config()
        claude_manager = AsyncMock()
        say = AsyncMock()
        client = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(subtype="message_changed")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        say.assert_not_called()
        claude_manager.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_thread_history_hydration_on_cold_session(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.has_session = MagicMock(return_value=False)
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        say = AsyncMock()
        client = _make_client()
        client.conversations_replies = AsyncMock(return_value={
            "messages": [
                {"user": "U001", "text": "first msg"},
                {"user": "B001", "text": "response"},
                {"user": "U001", "text": "<@B001> follow up"},
            ]
        })

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(
            user="U001", text="<@B001> follow up",
            thread_ts="parent_ts",
        )
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        client.conversations_replies.assert_called_once_with(
            channel="C001", ts="parent_ts",
        )
        call_args = claude_manager.send_message.call_args
        thread_ctx = call_args.kwargs.get("thread_context") or call_args[1].get("thread_context")
        assert thread_ctx is not None
        assert "first msg" in thread_ctx

    @pytest.mark.asyncio
    async def test_thread_history_not_fetched_for_existing_session(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        say = AsyncMock()
        client = _make_client()
        client.conversations_replies = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(
            user="U001", text="<@B001> follow up",
            thread_ts="parent_ts",
        )
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        client.conversations_replies.assert_not_called()
        _assert_sent_once(
            claude_manager.send_message,
            "parent_ts", "follow up", thread_context=None,
            model="sonnet", mcp_server_names={"sonos", "homekit", "flights", "flight_watch", "google_flights", "scheduler", "stocks", "web_search", "shopping_list", "memory"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED, authorized=True, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

    @pytest.mark.asyncio
    async def test_file_download_and_content_inclusion(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        mock_response = MagicMock()
        mock_response.text = '{"key": "value"}'
        mock_http_client = AsyncMock()
        mock_http_client.get = AsyncMock(return_value=mock_response)
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp), \
             patch("src.slack_app.httpx.AsyncClient", return_value=mock_http_client):
            app = create_app(config, claude_manager, _make_rate_limiter())

            event = _make_event(
                user="U001", text="<@B001> check this file",
                files=[{
                    "name": "test.json",
                    "mimetype": "application/json",
                    "url_private": "https://files.slack.com/test.json",
                }],
            )
            handler = app._handlers["app_mention"]
            await handler(event=event, say=say, client=client)

        call_args = claude_manager.send_message.call_args
        sent_text = call_args[0][1]
        assert '{"key": "value"}' in sent_text

    # --- Image support tests ---

    @pytest.mark.asyncio
    async def test_image_file_downloaded_and_passed_to_send_message(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("I see an image"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        mock_response = MagicMock()
        mock_response.content = b"fake-png-bytes"
        mock_response.status_code = 200
        mock_http_client = AsyncMock()
        mock_http_client.get = AsyncMock(return_value=mock_response)
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp), \
             patch("src.slack_app.httpx.AsyncClient", return_value=mock_http_client):
            app = create_app(config, claude_manager, _make_rate_limiter())

            event = _make_event(
                user="U001", text="<@B001> what is this",
                files=[{
                    "name": "photo.png",
                    "mimetype": "image/png",
                    "url_private": "https://files.slack.com/photo.png",
                }],
            )
            handler = app._handlers["app_mention"]
            await handler(event=event, say=say, client=client)

        call_kwargs = claude_manager.send_message.call_args.kwargs
        assert call_kwargs["images"] == [("image/png", b"fake-png-bytes")]

    @pytest.mark.asyncio
    async def test_multiple_image_files_all_forwarded(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("I see images"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        png_response = MagicMock()
        png_response.content = b"png-bytes"
        png_response.status_code = 200
        jpeg_response = MagicMock()
        jpeg_response.content = b"jpeg-bytes"
        jpeg_response.status_code = 200

        mock_http_client = AsyncMock()
        mock_http_client.get = AsyncMock(side_effect=[png_response, jpeg_response])
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp), \
             patch("src.slack_app.httpx.AsyncClient", return_value=mock_http_client):
            app = create_app(config, claude_manager, _make_rate_limiter())

            event = _make_event(
                user="U001", text="<@B001> compare these",
                files=[
                    {
                        "name": "a.png",
                        "mimetype": "image/png",
                        "url_private": "https://files.slack.com/a.png",
                    },
                    {
                        "name": "b.jpg",
                        "mimetype": "image/jpeg",
                        "url_private": "https://files.slack.com/b.jpg",
                    },
                ],
            )
            handler = app._handlers["app_mention"]
            await handler(event=event, say=say, client=client)

        call_kwargs = claude_manager.send_message.call_args.kwargs
        assert call_kwargs["images"] == [
            ("image/png", b"png-bytes"),
            ("image/jpeg", b"jpeg-bytes"),
        ]

    @pytest.mark.asyncio
    async def test_non_image_binary_file_gets_metadata_note(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(
            user="U001", text="<@B001> check this",
            files=[{
                "name": "archive.zip",
                "mimetype": "application/zip",
                "url_private": "https://files.slack.com/archive.zip",
            }],
        )
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        call_args = claude_manager.send_message.call_args
        sent_text = call_args[0][1]
        assert "[Attached file: archive.zip (application/zip) - binary file, contents not included]" in sent_text
        # images should be None (empty list → None)
        assert call_args.kwargs["images"] is None

    @pytest.mark.asyncio
    async def test_mixed_text_and_image_files(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        text_response = MagicMock()
        text_response.text = "file content here"
        text_response.status_code = 200
        image_response = MagicMock()
        image_response.content = b"gif-bytes"
        image_response.status_code = 200

        mock_http_client = AsyncMock()
        mock_http_client.get = AsyncMock(side_effect=[text_response, image_response])
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp), \
             patch("src.slack_app.httpx.AsyncClient", return_value=mock_http_client):
            app = create_app(config, claude_manager, _make_rate_limiter())

            event = _make_event(
                user="U001", text="<@B001> look at these",
                files=[
                    {
                        "name": "data.json",
                        "mimetype": "application/json",
                        "url_private": "https://files.slack.com/data.json",
                    },
                    {
                        "name": "diagram.gif",
                        "mimetype": "image/gif",
                        "url_private": "https://files.slack.com/diagram.gif",
                    },
                ],
            )
            handler = app._handlers["app_mention"]
            await handler(event=event, say=say, client=client)

        call_args = claude_manager.send_message.call_args
        sent_text = call_args[0][1]
        # Text file content should be in the message text
        assert "file content here" in sent_text
        # Image should be in images param
        assert call_args.kwargs["images"] == [("image/gif", b"gif-bytes")]

    @pytest.mark.asyncio
    async def test_no_files_sends_no_images(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        call_kwargs = claude_manager.send_message.call_args.kwargs
        assert call_kwargs["images"] is None

    @pytest.mark.asyncio
    async def test_supported_image_mimetypes(self):
        """All four supported image types (png, jpeg, gif, webp) are downloaded."""
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        say = AsyncMock()
        client = _make_client()

        mimetypes = ["image/png", "image/jpeg", "image/gif", "image/webp"]
        responses = []
        for mt in mimetypes:
            r = MagicMock()
            r.content = f"{mt}-bytes".encode()
            r.status_code = 200
            responses.append(r)

        mock_http_client = AsyncMock()
        mock_http_client.get = AsyncMock(side_effect=responses)
        mock_http_client.__aenter__ = AsyncMock(return_value=mock_http_client)
        mock_http_client.__aexit__ = AsyncMock(return_value=False)

        files = [
            {"name": f"img.{mt.split('/')[1]}", "mimetype": mt, "url_private": f"https://files.slack.com/img.{mt.split('/')[1]}"}
            for mt in mimetypes
        ]

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp), \
             patch("src.slack_app.httpx.AsyncClient", return_value=mock_http_client):
            app = create_app(config, claude_manager, _make_rate_limiter())

            event = _make_event(
                user="U001", text="<@B001> check all images",
                files=files,
            )
            handler = app._handlers["app_mention"]
            await handler(event=event, say=say, client=client)

        call_kwargs = claude_manager.send_message.call_args.kwargs
        images = call_kwargs["images"]
        assert len(images) == 4
        assert [mt for mt, _ in images] == mimetypes
        for mt, data in images:
            assert data == f"{mt}-bytes".encode()

    @pytest.mark.asyncio
    async def test_large_code_block_posted_as_file(self):
        config = _make_config(authorized_user_ids={"U001"})
        # Build a response with a code block that exceeds 50 lines
        large_code = "\n".join([f"line {i}" for i in range(60)])
        response_text = f"Here is the code:\n```python\n{large_code}\n```"
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result(response_text))
        claude_manager.has_session = MagicMock(return_value=True)
        say = _make_say()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        event = _make_event(user="U001", text="<@B001> show me code")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        client.files_upload_v2.assert_called_once()
        upload_kwargs = client.files_upload_v2.call_args.kwargs
        assert upload_kwargs["channel"] == "C001"
        assert upload_kwargs["filename"] == "code.python"

        assert "[Code uploaded as file:" in say.call_args.kwargs["text"]

    @pytest.mark.asyncio
    async def test_unauthorized_user_gets_filesystem_tools_blocked(self):
        config = _make_config(authorized_user_ids={"UOTHER"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        rate_limiter = _make_rate_limiter(allowed=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="haiku", mcp_server_names={"stocks", "web_search"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED,
            authorized=False, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

    @pytest.mark.asyncio
    async def test_authorized_non_superuser_gets_filesystem_tools_blocked(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        rate_limiter = _make_rate_limiter()
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="sonnet", mcp_server_names={"sonos", "homekit", "flights", "flight_watch", "google_flights", "scheduler", "stocks", "web_search", "shopping_list", "memory"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED, authorized=True, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

    @pytest.mark.asyncio
    async def test_unauthorized_user_in_authorized_thread_passes_own_tier(self):
        config = _make_config(authorized_user_ids={"UOTHER"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.is_authorized_session = MagicMock(return_value=True)
        claude_manager.remove_session = AsyncMock()
        rate_limiter = _make_rate_limiter(allowed=True)
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        # Tier-mismatch eviction now happens inside send_message under the session lock.
        claude_manager.remove_session.assert_not_called()
        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="haiku", mcp_server_names={"stocks", "web_search"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED,
            authorized=False, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

    @pytest.mark.asyncio
    async def test_authorized_user_does_not_evict_session(self):
        config = _make_config(authorized_user_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.is_authorized_session = MagicMock(return_value=True)
        claude_manager.is_superuser_session = MagicMock(return_value=False)
        claude_manager.remove_session = AsyncMock()
        rate_limiter = _make_rate_limiter()
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        claude_manager.remove_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_superuser_gets_opus_and_all_mcp_servers(self):
        config = _make_config(authorized_user_ids={"U001"}, superuser_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.registered_mcp_server_names = {
            "sonos", "homekit", "gmail", "scheduler", "flights", "flight_watch",
            "google_flights", "seats_aero", "fb_marketplace", "stocks", "web_search",
            "shopping_list", "calendar", "memory",
        }
        rate_limiter = _make_rate_limiter()
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="opus", mcp_server_names={"sonos", "homekit", "gmail", "scheduler", "flights", "flight_watch", "google_flights", "seats_aero", "fb_marketplace", "stocks", "web_search", "shopping_list", "calendar", "memory"}, images=None,
            disallowed_tools=None, authorized=True, superuser=True,
            user_id="U001",
            user_name="TestUser",
        )
        rate_limiter.check_and_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_authorized_non_superuser_gets_sonnet_and_limited_mcp(self):
        config = _make_config(authorized_user_ids={"U001"}, superuser_ids={"UOTHER"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        rate_limiter = _make_rate_limiter()
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="sonnet", mcp_server_names={"sonos", "homekit", "flights", "flight_watch", "google_flights", "scheduler", "stocks", "web_search", "shopping_list", "memory"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED, authorized=True, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )

    @pytest.mark.asyncio
    async def test_non_superuser_in_superuser_thread_passes_own_tier(self):
        config = _make_config(authorized_user_ids={"U001"}, superuser_ids={"UOTHER"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.is_authorized_session = MagicMock(return_value=True)
        claude_manager.is_superuser_session = MagicMock(return_value=True)
        claude_manager.remove_session = AsyncMock()
        rate_limiter = _make_rate_limiter()
        say = AsyncMock()
        client = _make_client()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, rate_limiter)

        event = _make_event(user="U001", text="<@B001> hello")
        handler = app._handlers["app_mention"]
        await handler(event=event, say=say, client=client)

        # Tier-mismatch eviction now happens inside send_message under the session lock.
        claude_manager.remove_session.assert_not_called()
        _assert_sent_once(
            claude_manager.send_message,
            event["ts"], "hello", thread_context=None,
            model="sonnet", mcp_server_names={"sonos", "homekit", "flights", "flight_watch", "google_flights", "scheduler", "stocks", "web_search", "shopping_list", "memory"}, images=None,
            disallowed_tools=_NON_SUPERUSER_DISALLOWED, authorized=True, superuser=False,
            user_id="U001",
            user_name="TestUser",
        )


# ---------------------------------------------------------------------------
# TestShoppingListActionHandler
# ---------------------------------------------------------------------------
class TestShoppingListActionHandler:
    """Tests for the interactive Block Kit shopping list action handler."""

    _ACTION_KEY = r"shopping_list_check_item.*"

    def _make_checkbox_body(self, selected_names, all_names):
        """Build a Slack checkbox action body."""
        return {
            "actions": [{
                "action_id": "shopping_list_check_item_Dairy",
                "selected_options": [{"value": n} for n in selected_names],
                "options": [{"value": n} for n in all_names],
            }],
            "channel": {"id": "C001"},
            "message": {"ts": "1234567890.000001"},
        }

    @pytest.mark.asyncio
    async def test_action_handler_registered(self):
        """The app registers a handler for the shopping list check action."""
        config = _make_config()
        claude_manager = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        assert self._ACTION_KEY in app._action_handlers

    @pytest.mark.asyncio
    async def test_handler_checks_and_unchecks_items(self):
        """Checks selected items and unchecks deselected items."""
        config = _make_config()
        claude_manager = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        handler = app._action_handlers[self._ACTION_KEY]
        ack = AsyncMock()
        client = _make_client()
        client.chat_update = AsyncMock()
        body = self._make_checkbox_body(
            selected_names=["milk"],
            all_names=["milk", "eggs"],
        )

        mock_store = MagicMock()
        mock_store.get_items = MagicMock(return_value=[])

        with patch("src.slack_app._get_store", return_value=mock_store):
            await handler(ack=ack, body=body, client=client)

        mock_store.check.assert_called_once_with(["milk"])
        mock_store.uncheck.assert_called_once_with(["eggs"])

    @pytest.mark.asyncio
    async def test_handler_updates_message(self):
        """After checking, calls client.chat_update() with channel, ts, and updated blocks."""
        config = _make_config()
        claude_manager = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        handler = app._action_handlers[self._ACTION_KEY]
        ack = AsyncMock()
        client = _make_client()
        client.chat_update = AsyncMock()
        body = self._make_checkbox_body(
            selected_names=["milk"],
            all_names=["milk"],
        )

        mock_store = MagicMock()
        mock_store.get_items = MagicMock(return_value=[
            {"name": "milk", "quantity": 1, "unit": "", "category": "Dairy", "checked": True},
        ])

        with patch("src.slack_app._get_store", return_value=mock_store):
            await handler(ack=ack, body=body, client=client)

        client.chat_update.assert_called_once()
        call_kwargs = client.chat_update.call_args.kwargs
        assert call_kwargs["channel"] == "C001"
        assert call_kwargs["ts"] == "1234567890.000001"
        assert "blocks" in call_kwargs

    @pytest.mark.asyncio
    async def test_handler_acknowledges(self):
        """Handler calls ack() to acknowledge the Slack action."""
        config = _make_config()
        claude_manager = AsyncMock()

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())

        handler = app._action_handlers[self._ACTION_KEY]
        ack = AsyncMock()
        client = _make_client()
        client.chat_update = AsyncMock()
        body = self._make_checkbox_body(
            selected_names=["milk"],
            all_names=["milk"],
        )

        mock_store = MagicMock()
        mock_store.get_items = MagicMock(return_value=[])

        with patch("src.slack_app._get_store", return_value=mock_store):
            await handler(ack=ack, body=body, client=client)

        ack.assert_called_once()


class TestToolAvailability:
    """Tools depend on the user's tier, never on how the message is worded."""

    @pytest.mark.parametrize("text", [
        "Let's kill this watch off, it's not providing value",
        "yes",
        "buy 1 SPY 700 call option",
    ])
    @pytest.mark.asyncio
    async def test_superuser_gets_every_registered_server(self, text):
        registered = {"scheduler", "webull", "credit_card", "memory", "web_search"}
        config = _make_config(authorized_user_ids={"U001"}, superuser_ids={"U001"})
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("response"))
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.registered_mcp_server_names = registered

        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())
        await app._handlers["app_mention"](
            event=_make_event(user="U001", text=f"<@B001> {text}"),
            say=AsyncMock(), client=_make_client(),
        )

        assert claude_manager.send_message.call_args.kwargs["mcp_server_names"] == registered


class TestImagePathUpload:
    """Absolute image paths in a reply are opened and uploaded to Slack —
    that is a file read, so only superusers (who have Read anyway) get it."""

    async def _reply(self, tmp_path, user, superuser_ids):
        img = tmp_path / "secret.png"
        img.write_bytes(b"\x89PNG")
        config = _make_config(authorized_user_ids={"U001", "USUPER"}, superuser_ids=superuser_ids)
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result(f"here {img}"))
        claude_manager.has_session = MagicMock(return_value=True)
        claude_manager.registered_mcp_server_names = {"stocks"}
        client = _make_client()
        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter())
        client.say = _make_say()
        await app._handlers["app_mention"](
            event=_make_event(user=user), say=client.say, client=client,
        )
        return client, img

    @pytest.mark.asyncio
    async def test_non_superuser_reply_path_is_not_uploaded(self, tmp_path):
        client, img = await self._reply(tmp_path, "U001", superuser_ids={"USUPER"})
        assert not any("file" in c.kwargs for c in client.files_upload_v2.call_args_list)
        text = client.say.call_args.kwargs["text"]
        assert "[Screenshot:" not in text

    @pytest.mark.asyncio
    async def test_superuser_screenshot_is_uploaded(self, tmp_path):
        client, img = await self._reply(tmp_path, "USUPER", superuser_ids={"USUPER"})
        uploads = [c for c in client.files_upload_v2.call_args_list if "file" in c.kwargs]
        assert len(uploads) == 1
        assert uploads[0].kwargs["filename"] == "secret.png"


class TestAutoMemoryParams:
    """What _handle_message tells send_message about recall and capture."""

    async def _handle(self, handler="message", file_response=None, history=None, **event):
        claude_manager = AsyncMock()
        claude_manager.send_message = AsyncMock(return_value=_mock_result("ok"))
        claude_manager.has_session = MagicMock(return_value=False)
        client = _make_client()
        client.conversations_replies = AsyncMock(return_value={"messages": [
            *(history or [{"user": "U777", "text": "EARLIER MESSAGE", "ts": "1"}]),
            {"user": "U001", "text": "latest", "ts": "2"},
        ]})
        http_client = AsyncMock()
        http_client.get = AsyncMock(return_value=file_response)
        http_client.__aenter__ = AsyncMock(return_value=http_client)
        http_client.__aexit__ = AsyncMock(return_value=False)
        config = _make_config()
        config.auto_reply_channel_ids = {"C001"}
        with patch("src.slack_app.AsyncApp", _FakeAsyncApp), \
                patch("src.slack_app.httpx.AsyncClient", return_value=http_client):
            app = create_app(config, claude_manager, _make_rate_limiter())
            if handler == "message" and event.get("channel_type") != "im":
                claude_manager.has_session.return_value = True
            await app._handlers[handler](
                event=_make_event(**event), say=_make_say(), client=client,
            )
        return claude_manager.send_message.call_args

    @pytest.mark.asyncio
    async def test_dm_enables_recall(self):
        call = await self._handle(channel_type="im", text="hello")
        assert call.kwargs.get("auto_recall") is True
        assert call.kwargs.get("typed_text") == "hello"

    @pytest.mark.asyncio
    async def test_channel_mention_captures_without_recall(self):
        call = await self._handle("app_mention", text="<@B001> hello")
        assert call.kwargs.get("typed_text") == "hello"
        assert not call.kwargs.get("auto_recall")

    @pytest.mark.asyncio
    async def test_channel_thread_auto_reply_captures_without_recall(self):
        call = await self._handle(channel_type="channel", text="hello", thread_ts="1")
        assert call.kwargs.get("typed_text") == "hello"
        assert not call.kwargs.get("auto_recall")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("history,expected", [
        ([("U001", "q"), ("B001", "Do it?")], "Do it?"),
        ([("B001", "old"), ("U001", "q"), ("B001", "part 1"), ("B001", "part 2")], "part 1\npart 2"),
        ([("B001", "old"), ("U001", "q")], None),
    ])
    async def test_dm_passes_the_reply_being_answered(self, history, expected):
        messages = [{"user": u, "text": t, "ts": "1"} for u, t in history]
        call = await self._handle(channel_type="im", text="yes", thread_ts="1", history=messages)
        assert call.kwargs["previous_reply"] == expected

    @pytest.mark.asyncio
    async def test_channel_never_passes_a_previous_reply(self):
        call = await self._handle(
            "app_mention", text="<@B001> yes", thread_ts="1",
            history=[{"user": "B001", "text": "Do it?", "ts": "1"}],
        )
        assert "Do it?" in call.kwargs["thread_context"]  # it was there to be used
        assert call.kwargs["previous_reply"] is None

    @pytest.mark.asyncio
    async def test_thread_context_not_in_typed_text(self):
        call = await self._handle(channel_type="im", text="hello", thread_ts="1")
        assert "EARLIER MESSAGE" in call.kwargs["thread_context"]
        assert call.kwargs.get("typed_text") == "hello"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mimetype,status", [
        ("text/plain", 200),       # contents appended
        ("application/pdf", 500),  # failed-download note appended
        ("image/png", 500),        # failed-download note appended
        ("application/zip", 200),  # binary-file note appended
    ])
    async def test_attachments_not_in_typed_text(self, mimetype, status):
        response = MagicMock(text="FILE CONTENTS", content=b"x", status_code=status)
        call = await self._handle(
            channel_type="im", text="check this", file_response=response,
            files=[{"name": "f.bin", "mimetype": mimetype, "url_private": "https://files.example/f"}],
        )
        assert "f.bin" in call.args[1]
        assert call.kwargs.get("typed_text") == "check this"


class TestActivityRecording:
    """One activity entry per handled turn; only superusers' text is stored."""

    async def _handle(self, user="USUPER", text="SECRET_TEXT", send=None, client=None,
                      allowed=True, say=None, has_session=True, **event):
        config = _make_config(authorized_user_ids={"UAUTH"}, superuser_ids={"USUPER"})
        claude_manager = AsyncMock()
        claude_manager.send_message = send or AsyncMock(return_value=_mock_result("SECRET_REPLY"))
        claude_manager.has_session = MagicMock(return_value=has_session)
        claude_manager.registered_mcp_server_names = {"stocks"}
        client = client or _make_client()
        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(config, claude_manager, _make_rate_limiter(allowed))
        await app._handlers["app_mention"](
            event=_make_event(user=user, text=f"<@B001> {text}", **event),
            say=say or _make_say(), client=client,
        )
        return client

    def _entries(self, path):
        assert path.exists(), "no activity recorded"
        return [json.loads(line) for line in path.read_text().splitlines()]

    @pytest.mark.asyncio
    async def test_superuser_turn_records_mention_stripped_text(self, activity_log_path):
        await self._handle(text="turn on the lights")
        [entry] = self._entries(activity_log_path)
        assert entry["kind"] == "message"
        assert entry["user_id"] == "USUPER"
        assert entry["outcome"] == "ok"
        assert entry["duration_s"] >= 0
        assert entry["text"] == "turn on the lights"
        assert "error_category" not in entry
        assert "SECRET_REPLY" not in activity_log_path.read_text()

    @pytest.mark.asyncio
    async def test_superuser_text_is_truncated(self, activity_log_path):
        await self._handle(text="y" * 2000)
        [entry] = self._entries(activity_log_path)
        assert entry["text"] == "y" * 500

    @pytest.mark.asyncio
    async def test_attachments_are_not_recorded(self, activity_log_path):
        http_client = AsyncMock()
        http_client.get = AsyncMock(return_value=MagicMock(text="FILE_CONTENTS"))
        http_client.__aenter__ = AsyncMock(return_value=http_client)
        http_client.__aexit__ = AsyncMock(return_value=False)
        send = AsyncMock(return_value=_mock_result("ok"))
        with patch("src.slack_app.httpx.AsyncClient", return_value=http_client):
            await self._handle(text="check these", send=send, files=[
                {"name": "a.txt", "mimetype": "text/plain", "url_private": "https://x/a.txt"},
                {"name": "b.zip", "mimetype": "application/zip", "url_private": "https://x/b.zip"},
            ])
        assert "FILE_CONTENTS" in send.call_args.args[1]
        [entry] = self._entries(activity_log_path)
        assert entry["text"] == "check these"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user", ["UAUTH", "USTRANGER"])
    @pytest.mark.parametrize("error,outcome", [(None, "ok"), (RuntimeError("SECRET_TEXT"), "failed")])
    async def test_non_superuser_text_is_never_recorded(self, activity_log_path, user, error, outcome):
        send = AsyncMock(return_value=_mock_result("SECRET_REPLY"), side_effect=error)
        await self._handle(user=user, send=send)
        [entry] = self._entries(activity_log_path)
        assert entry["user_id"] == user
        assert entry["outcome"] == outcome
        assert "text" not in entry
        assert "SECRET" not in activity_log_path.read_text()

    @pytest.mark.asyncio
    async def test_failure_records_category(self, activity_log_path):
        await self._handle(send=AsyncMock(side_effect=ConnectionError("down")))
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "failed"
        assert entry["error_category"] == "network_error"
        assert entry["duration_s"] >= 0
        assert entry["text"] == "SECRET_TEXT"

    @pytest.mark.asyncio
    async def test_failure_is_recorded_when_slack_is_down_too(self, activity_log_path):
        """The error reply can fail as well; the turn must still be recorded."""
        try:
            await self._handle(say=AsyncMock(side_effect=ConnectionError("slack down")))
        except ConnectionError:
            pass  # existing behavior: the handler lets this propagate
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "failed"
        assert entry["error_category"] == "network_error"

    @pytest.mark.asyncio
    async def test_duration_covers_the_claude_turn(self, activity_log_path):
        async def slow(*args, **kwargs):
            await asyncio.sleep(0.2)
            return _mock_result("done")

        await self._handle(send=slow)
        [entry] = self._entries(activity_log_path)
        assert 0.1 <= entry["duration_s"] < 10

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_error", [False, True])
    async def test_plan_limit_is_rate_limited(self, activity_log_path, as_error):
        notice = "You've hit your limit · resets 5am (UTC)"
        send = AsyncMock(
            return_value=_mock_result(notice), side_effect=RuntimeError(notice) if as_error else None,
        )
        await self._handle(send=send)
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "rate_limited"
        assert "error_category" not in entry

    @pytest.mark.asyncio
    async def test_reply_quoting_a_limit_is_ok(self, activity_log_path):
        send = AsyncMock(return_value=_mock_result("Your bank says you've hit your limit"))
        await self._handle(send=send)
        [entry] = self._entries(activity_log_path)
        assert entry["outcome"] == "ok"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stage", ["history", "attachment"])
    @pytest.mark.parametrize("user", ["USUPER", "UAUTH"])
    async def test_failure_before_claude_is_recorded_and_raised(self, activity_log_path, stage, user):
        down = AsyncMock(side_effect=ConnectionError("slack down"))
        client, say = _make_client(), _make_say()
        http_client = AsyncMock()
        http_client.__aenter__ = AsyncMock(return_value=http_client)
        http_client.__aexit__ = AsyncMock(return_value=False)
        if stage == "history":
            client.conversations_replies = down
            event = {"thread_ts": "1.0", "has_session": False}
        else:
            http_client.get = down
            event = {"files": [{"name": "a.txt", "mimetype": "text/plain", "url_private": "https://x/a"}]}
        send = AsyncMock()
        with (
            patch("src.slack_app.httpx.AsyncClient", return_value=http_client),
            pytest.raises(ConnectionError, match="slack down"),
        ):
            await self._handle(user=user, send=send, client=client, say=say, **event)
        send.assert_not_called()
        say.assert_not_called()
        [entry] = self._entries(activity_log_path)
        assert entry["user_id"] == user
        assert entry["outcome"] == "failed"
        assert entry["error_category"] == "network_error"
        assert entry.get("text") == ("SECRET_TEXT" if user == "USUPER" else None)

    @pytest.mark.asyncio
    async def test_unhandled_events_are_not_recorded(self, activity_log_path):
        await self._handle(bot_id="B999")
        await self._handle(text="")
        await self._handle(user="USTRANGER", allowed=False)
        assert not activity_log_path.exists()

    @pytest.mark.asyncio
    async def test_logging_failure_does_not_break_turn(self, tmp_path, monkeypatch, caplog):
        blocker = tmp_path / "file"
        blocker.write_text("")
        monkeypatch.setattr("src.activity_log.ACTIVITY_LOG_PATH", blocker / "activity.jsonl")
        with caplog.at_level("WARNING"):
            say = _make_say()
            await self._handle(send=AsyncMock(return_value=_mock_result("the reply")), say=say)
        assert any(r.name == "src.activity_log" for r in caplog.records)
        say.assert_called_once_with(text="the reply", thread_ts="1234567890.000001")


class TestProgress:
    async def _run(self, send, channel_type, **event):
        calls = []
        client, say = _make_client(), _make_say()
        for name in ("assistant_threads_setStatus", "chat_startStream", "chat_stopStream"):
            getattr(client, name).side_effect = lambda _n=name, **kw: calls.append(_n) or {"ts": "S1"}
        say.side_effect = lambda **kw: calls.append("reply")
        manager = AsyncMock()
        manager.send_message = send
        manager.has_session = MagicMock(return_value="thread_ts" not in event)
        client.conversations_replies = AsyncMock(return_value={"messages": event.pop("history", [])})
        with patch("src.slack_app.AsyncApp", _FakeAsyncApp):
            app = create_app(_make_config(), manager, _make_rate_limiter())
        handler = app._handlers["message" if channel_type == "im" else "app_mention"]
        await handler(event=_make_event(channel_type=channel_type, **event), say=say, client=client)
        return calls, client, manager

    @staticmethod
    async def _one_step(*args, progress, **kwargs):
        progress.tool("t1", "WebSearch")
        await asyncio.sleep(0.05)
        return _mock_result("answer")

    @pytest.mark.asyncio
    async def test_dm_closes_the_step_list_before_replying(self):
        calls, _, _ = await self._run(self._one_step, "im")
        assert calls == ["assistant_threads_setStatus", "chat_startStream", "chat_stopStream", "reply"]

    @pytest.mark.asyncio
    async def test_channel_shows_only_the_status(self):
        calls, _, _ = await self._run(self._one_step, "channel")
        assert calls == ["assistant_threads_setStatus", "reply"]

    @pytest.mark.asyncio
    async def test_failed_turn_closes_the_step_list_too(self):
        async def fail(*args, progress, **kwargs):
            await self._one_step(progress=progress)
            raise RuntimeError("boom")

        calls, client, _ = await self._run(fail, "im")
        assert calls[-2:] == ["chat_stopStream", "reply"]
        assert client.chat_stopStream.call_args.kwargs["chunks"][-1]["title"] == "Stopped"

    @pytest.mark.asyncio
    async def test_step_lists_are_left_out_of_thread_history(self):
        send = AsyncMock(return_value=_mock_result("ok"))
        await self._run(send, "im", thread_ts="1.0", history=[
            {"user": "U001", "text": "question"},
            {"user": "B001", "text": "Done", "blocks": [{"type": "plan"}]},
            {"user": "B001", "text": "the answer", "blocks": [{"type": "rich_text"}]},
            {"user": "U001", "text": "hello"},
        ])
        assert "Done" not in send.call_args.kwargs["thread_context"]
        assert send.call_args.kwargs["previous_reply"] == "the answer"
