"""Slack app event handlers and bot wiring."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx
from slack_bolt.async_app import AsyncApp

from . import activity_log
from .authorized_users import (
    AUTHORIZED_MCP_SERVERS,
    EVERYONE_MCP_SERVERS,
    FILESYSTEM_TOOLS,
    is_authorized,
    is_superuser,
)
from .mcp.shopping_list_server import _get_store, build_shopping_list_blocks
from .claude_client import ClaudeManager
from .config import Config
from .error_utils import classify_error, plan_limit_notice
from .message_utils import (
    extract_image_paths,
    extract_large_code_blocks,
    extract_pdf_text,
    format_error_message,
    format_file_attachments,
    format_thread_context,
    split_message,
    strip_bold_links,
    strip_bot_mention,
)
from .rate_limiter import RATE_LIMIT_MESSAGE, RateLimiter

logger = logging.getLogger(__name__)


def _failure(exc: Exception) -> dict[str, str]:
    """Activity log fields for a turn that raised *exc*."""
    if plan_limit_notice(exc):
        return {"outcome": "rate_limited"}
    return {"outcome": "failed", "error_category": classify_error(exc).category}


def create_app(config: Config, claude_manager: ClaudeManager, rate_limiter: RateLimiter) -> AsyncApp:
    app = AsyncApp(token=config.slack_bot_token)
    bot_info: dict[str, str | None] = {"id": None}
    user_names: dict[str, str] = {}

    _SKIP_SUBTYPES = {"message_changed", "message_deleted", "message_replied", "channel_join", "channel_leave"}

    async def _handle_message(event: dict[str, Any], say: Any, client: Any) -> None:
        """Handle a message and record the turn in the activity log."""
        activity: dict[str, Any] = {}  # stays empty if the message is ignored
        started = time.monotonic()
        try:
            await _run_turn(event, say, client, activity)
        except Exception as exc:
            if activity and "outcome" not in activity:
                activity.update(_failure(exc))
            raise
        finally:
            if "outcome" in activity:
                activity_log.record(
                    "message", duration_s=round(time.monotonic() - started, 2), **activity,
                )

    async def _run_turn(
        event: dict[str, Any], say: Any, client: Any, activity: dict[str, Any],
    ) -> None:
        event_ts = event.get("ts", "?")
        event_id = event.get("client_msg_id") or event_ts
        logger.info(
            "_handle_message entered: event_id=%s ts=%s thread_ts=%s subtype=%s text=%r",
            event_id, event_ts, event.get("thread_ts"), event.get("subtype"),
            (event.get("text") or "")[:80],
        )
        if event.get("bot_id") or event.get("subtype") in _SKIP_SUBTYPES:
            logger.info("_handle_message skipped: event_id=%s reason=bot_or_subtype", event_id)
            return

        if bot_info["id"] is None:
            result = await client.auth_test()
            bot_info["id"] = result["user_id"]

        text: str = event.get("text", "")
        cleaned_text = strip_bot_mention(text, str(bot_info["id"]))
        if not cleaned_text:
            return

        # What the user typed, before attachment contents are appended below.
        typed_text = cleaned_text

        thread_ts = event.get("thread_ts") or event["ts"]

        superuser = is_superuser(event["user"], config.superuser_ids)
        authorized = superuser or is_authorized(event["user"], config.authorized_user_ids)
        if not authorized:
            if not rate_limiter.check_and_record(event["user"]):
                await say(text=RATE_LIMIT_MESSAGE, thread_ts=thread_ts)
                return

        activity["user_id"] = event["user"]
        if superuser:  # only superusers' text is kept, without attachments
            activity["text"] = cleaned_text[:500]

        model = "opus" if superuser else ("sonnet" if authorized else "haiku")
        if superuser:
            disallowed_tools = None
        else:
            disallowed_tools = list(FILESYSTEM_TOOLS)

        # Determine the full set of servers this user is *allowed* to use
        # (authorization gate — unchanged from before).
        if superuser:
            # Superusers get every registered MCP — no allowlist maintenance.
            mcp_server_names: set[str] = claude_manager.registered_mcp_server_names
        elif authorized:
            mcp_server_names = set(AUTHORIZED_MCP_SERVERS)
        else:
            mcp_server_names = set(EVERYONE_MCP_SERVERS)

        # Thread history hydration for cold sessions in existing threads
        thread_context: str | None = None
        previous_reply: str | None = None
        if not claude_manager.has_session(thread_ts) and "thread_ts" in event:
            result = await client.conversations_replies(
                channel=event["channel"], ts=thread_ts
            )
            messages = result.get("messages", [])
            logger.info(
                "Thread hydration for %s: conversations_replies returned %d messages from channel %s",
                thread_ts, len(messages), event["channel"],
            )
            context_messages = messages[:-1]
            if context_messages:
                thread_context = format_thread_context(
                    context_messages, str(bot_info["id"])
                )
            # What the user is answering, for memory capture. Only in DMs: in a
            # channel the bot's last message may have been for someone else.
            if event.get("channel_type") == "im":
                parts: list[str] = []
                for message in reversed(context_messages):
                    if message.get("user") != bot_info["id"]:
                        break
                    parts.append(message.get("text", ""))
                previous_reply = "\n".join(reversed(parts)) or None

        # File attachment reading
        TEXT_MIMETYPES = {
            "application/json",
            "application/xml",
            "application/javascript",
            "application/x-yaml",
            "application/x-python",
        }
        IMAGE_MIMETYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
        images: list[tuple[str, bytes]] = []
        files = event.get("files", [])
        if files:
            files_content: list[tuple[str, str, str]] = []
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {config.slack_bot_token}"},
                follow_redirects=True,
            ) as http_client:
                for file in files:
                    mimetype = file.get("mimetype", "")
                    url = file.get("url_private_download") or file["url_private"]
                    if mimetype.startswith("text/") or mimetype in TEXT_MIMETYPES:
                        resp = await http_client.get(url)
                        files_content.append(
                            (file["name"], mimetype, resp.text)
                        )
                    elif mimetype == "application/pdf":
                        resp = await http_client.get(url)
                        if resp.status_code == 200 and resp.content:
                            pdf_text = extract_pdf_text(resp.content, file["name"])
                            files_content.append(
                                (file["name"], "text/plain", pdf_text)
                            )
                        else:
                            logger.warning("Failed to download PDF %s: HTTP %d", file["name"], resp.status_code)
                            cleaned_text += f"\n\n[Attached PDF: {file['name']} - failed to download]"
                    elif mimetype in IMAGE_MIMETYPES:
                        resp = await http_client.get(url)
                        if resp.status_code == 200 and resp.content:
                            images.append((mimetype, resp.content))
                        else:
                            logger.warning("Failed to download image %s: HTTP %d", file["name"], resp.status_code)
                            cleaned_text += f"\n\n[Attached image: {file['name']} - failed to download]"
                    else:
                        cleaned_text += f"\n\n[Attached file: {file['name']} ({mimetype}) - binary file, contents not included]"
            if files_content:
                cleaned_text += "\n\n" + format_file_attachments(files_content)

        # Tier-mismatch eviction happens inside send_message, under the
        # session lock, so a lower-tier message can never run in (or tear
        # down an in-flight turn of) a higher-tier session.

        user_id = event["user"]
        if user_id not in user_names:
            try:
                info = await client.users_info(user=user_id)
                profile = info["user"].get("profile", {})
                user_names[user_id] = profile.get("display_name") or profile.get("real_name") or user_id
            except Exception:
                user_names[user_id] = user_id

        # Placeholder message — chat.update'd with the real reply when ready.
        # This avoids the Slack client-side race where reaction-remove events
        # render before the reply post does, creating a "no response" illusion.
        placeholder_resp = await say(text="_…_", thread_ts=thread_ts)
        placeholder_ts = placeholder_resp["ts"]
        placeholder_channel = placeholder_resp.get("channel") or event["channel"]
        logger.info(
            "placeholder posted: event_id=%s placeholder_ts=%s channel=%s",
            event_id, placeholder_ts, placeholder_channel,
        )

        try:
            result = await claude_manager.send_message(
                thread_ts, cleaned_text, thread_context=thread_context,
                model=model, mcp_server_names=mcp_server_names,
                images=images if images else None,
                disallowed_tools=disallowed_tools,
                authorized=authorized,
                superuser=superuser,
                user_id=user_id,
                user_name=user_names.get(user_id),
                typed_text=typed_text,
                # Memories are private: never recall them into a shared channel.
                auto_recall=event.get("channel_type") == "im",
                previous_reply=previous_reply,
            )
            response = result.text

            # Extract large code blocks and post as files
            modified_text, code_blocks = extract_large_code_blocks(response)
            for block in code_blocks:
                filename = block.filename or f"code.{block.language}"
                await client.files_upload_v2(
                    channel=event["channel"],
                    content=block.content,
                    filename=filename,
                    thread_ts=thread_ts,
                    title=filename,
                )
            post_text = modified_text if code_blocks else response

            # Extract and upload screenshot images. Opening a path from the
            # reply is a file read, so only superusers (who have Read and the
            # Playwright CLI anyway) get it; other tiers keep the path as text.
            if superuser:
                modified_text2, image_files = extract_image_paths(post_text)
            else:
                modified_text2, image_files = post_text, []
            for img in image_files:
                try:
                    with open(img.path, "rb") as f:
                        await client.files_upload_v2(
                            channel=event["channel"],
                            file=f,
                            filename=img.filename,
                            thread_ts=thread_ts,
                            title=img.filename,
                        )
                except FileNotFoundError:
                    logger.warning("Screenshot not found: %s", img.path)
            post_text = modified_text2 if image_files else post_text
            post_text = strip_bold_links(post_text)

            if result.used_shopping_list_view:
                store = _get_store()
                items = store.get_items()
                blocks = build_shopping_list_blocks(items)
                await client.chat_update(
                    channel=placeholder_channel, ts=placeholder_ts,
                    text=post_text or " ", blocks=blocks,
                )
            else:
                chunks = split_message(post_text) if post_text else []
                first = chunks[0] if chunks else "_(no response)_"
                await client.chat_update(
                    channel=placeholder_channel, ts=placeholder_ts, text=first,
                )
                for chunk in chunks[1:]:
                    await say(text=chunk, thread_ts=thread_ts)
            activity["outcome"] = "rate_limited" if plan_limit_notice(response) else "ok"
        except Exception as exc:
            activity.update(_failure(exc))  # first: the reply below can fail too
            await client.chat_update(
                channel=placeholder_channel, ts=placeholder_ts,
                text=format_error_message(exc),
            )
            logger.exception("Error handling message in thread %s event_id=%s", thread_ts, event_id)

    @app.event("app_mention")
    async def handle_mention(event: dict[str, Any], say: Any, client: Any) -> None:
        await _handle_message(event, say, client)

    @app.action(re.compile(r"shopping_list_check_item.*"))
    async def handle_shopping_list_check(ack: Any, body: dict[str, Any], client: Any) -> None:
        await ack()
        action = body["actions"][0]
        selected_names = {opt["value"] for opt in action.get("selected_options", [])}
        # Determine which category's checkboxes these are from the action_id options
        all_names = {opt["value"] for opt in action.get("options", [])}
        # Check selected, uncheck deselected within this category
        store = _get_store()
        to_check = list(selected_names)
        to_uncheck = list(all_names - selected_names)
        if to_check:
            store.check(to_check)
        if to_uncheck:
            store.uncheck(to_uncheck)
        items = store.get_items()
        blocks = build_shopping_list_blocks(items)
        channel = body["channel"]["id"]
        ts = body["message"]["ts"]
        await client.chat_update(channel=channel, ts=ts, text="Shopping List", blocks=blocks)

    @app.event("message")
    async def handle_message(event: dict[str, Any], say: Any, client: Any) -> None:
        if event.get("channel_type") == "im":
            await _handle_message(event, say, client)
            return
        thread_ts = event.get("thread_ts")
        if thread_ts:
            has_session = claude_manager.has_session(thread_ts)
            in_channel = event.get("channel") in config.auto_reply_channel_ids
            logger.info(
                "Thread reply in channel %s thread %s: has_session=%s in_auto_reply=%s auto_reply_channels=%s",
                event.get("channel"), thread_ts, has_session, in_channel, config.auto_reply_channel_ids,
            )
            if has_session and in_channel:
                await _handle_message(event, say, client)

    return app
