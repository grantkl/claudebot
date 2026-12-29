"""Error classification utilities for user-facing messages and structured logging."""

from __future__ import annotations

import re
from dataclasses import dataclass

# Plan-limit notices as built by the Claude CLI bundled with claude-agent-sdk,
# e.g. "You've hit your weekly limit · resets Dec 26, 5am (UTC) · progress saved".
_RESETS = r"(?:your [\w ]+ limit )?resets [^\n·]{1,40}"
_LIMIT_NOTICE = (
    r"(?:You've hit your (?:(?:usage|session|weekly|Opus|Sonnet|Fable"
    r"|org's monthly usage|(?:org's )?monthly spend) )?limit"
    r"|You're out of (?:extra usage|usage credits))"
)
_LIMIT_DETAIL = (
    rf"(?: · (?:{_RESETS}|progress saved"
    r"|(?:contact your admin|ask your admin|raise it at|run /|visit )[^\n·]*))"
)
_WHOLE_NOTICE_RE = re.compile(rf"{_LIMIT_NOTICE}{_LIMIT_DETAIL}*")
# ClaudeManager joins a turn's text blocks without a separator, so a limit hit
# mid-turn arrives glued to earlier text. Quoted notices follow a space or quote.
_GLUED_NOTICE_RE = re.compile(
    rf"(?<=[^\s\"'`“‘*_(\[>]){_LIMIT_NOTICE} · {_RESETS}{_LIMIT_DETAIL}*\Z"
)
_SDK_ERROR_PREFIX = "Claude Code returned an error result: "


@dataclass(frozen=True)
class ClassifiedError:
    """A classified error with separate user-facing and logging messages."""

    category: str  # api_error, auth_error, network_error, rate_limit, internal
    user_message: str
    log_message: str
    retryable: bool


class PartialTurnError(Exception):
    """A Claude turn failed after at least one tool call had already run.

    The turn is not retried automatically, since re-running the prompt could
    repeat side effects (trades, calendar events, deploys, ...).
    """

    def __init__(self, tool_calls: list[str]) -> None:
        self.tool_calls = tool_calls
        super().__init__(f"Turn failed after {len(tool_calls)} tool call(s): {', '.join(tool_calls)}")


class ClaudeUnreachableError(Exception):
    """The Claude API couldn't be reached or returned a server error.

    Raised after the Claude CLI has used up its own retries.
    """


class ClaudeRequestError(Exception):
    """Claude refused the request itself, e.g. because it was too large."""


def is_claude_unreachable(error: BaseException) -> bool:
    """Whether *error* means Claude was unreachable, including partway through a turn."""
    if isinstance(error, PartialTurnError):
        return isinstance(error.__cause__, ClaudeUnreachableError)
    return isinstance(error, ClaudeUnreachableError)


def plan_limit_notice(source: str | BaseException) -> str | None:
    """Return Claude's own plan-limit notice from a response or exception, if any.

    The phrase inside longer text (e.g. a quoted email) doesn't count. For a
    PartialTurnError only the cause is checked: its message has tool inputs.
    """
    if isinstance(source, PartialTurnError):
        source = source.__cause__ or ""
    text = str(source).strip().removeprefix(_SDK_ERROR_PREFIX)
    match = _WHOLE_NOTICE_RE.fullmatch(text) or _GLUED_NOTICE_RE.search(text)
    return match.group() if match else None


def classify_error(error: Exception) -> ClassifiedError:
    """Classify an exception into a structured error with user-friendly messaging.

    Inspects the exception type and message to determine the error category,
    produce a friendly user-facing message, and a detailed log message.
    """
    error_type = type(error).__name__
    error_str = str(error)
    error_str_lower = error_str.lower()

    if isinstance(error, ClaudeRequestError):
        return ClassifiedError(
            category="api_error",
            user_message=_refused_message(error),
            log_message=f"Claude refused the request: {_truncate(error_str, 300)}",
            retryable=False,
        )

    if isinstance(error, PartialTurnError):
        cause = error.__cause__
        problem = (
            _refused_message(cause) if isinstance(cause, ClaudeRequestError)
            else "Something went wrong partway through your request."
        )
        tools = ", ".join(dict.fromkeys(_tool_name(c) for c in error.tool_calls))
        return ClassifiedError(
            category="partial_completion",
            user_message=(
                f"{problem} I had already used these tools: {tools}. Some actions may have"
                " completed. Please check before asking me to try again."
            ),
            log_message=f"PartialTurnError: {_truncate(error_str, 300)} (cause: {error.__cause__!r})",
            retryable=False,
        )

    if isinstance(error, ClaudeUnreachableError):
        return ClassifiedError(
            category="network_error",
            user_message="I couldn't reach Claude just now. This is usually temporary, so please try again in a few minutes.",
            log_message=f"Claude unreachable: {_truncate(error_str, 300)}",
            retryable=True,
        )

    # Google API HTTP errors (googleapiclient.errors.HttpError)
    if error_type == "HttpError" and hasattr(error, "resp"):
        status = int(getattr(error.resp, "status", 0))  # type: ignore[union-attr]
        reason = _get_http_error_reason(error)
        log_msg = f"Google API HttpError (HTTP {status}): {reason}"

        if status == 401 or status == 403:
            return ClassifiedError(
                category="auth_error",
                user_message=(
                    "There's an authentication issue with a Google API integration. "
                    "The credentials may need to be refreshed."
                ),
                log_message=log_msg,
                retryable=False,
            )
        if status == 429:
            return ClassifiedError(
                category="rate_limit",
                user_message="A Google API is rate-limiting requests. Try again in a minute.",
                log_message=log_msg,
                retryable=True,
            )
        if status in (500, 502, 503):
            return ClassifiedError(
                category="api_error",
                user_message=(
                    "A Google API returned a temporary server error. "
                    "This usually resolves on its own — try again in a moment."
                ),
                log_message=log_msg,
                retryable=True,
            )
        return ClassifiedError(
            category="api_error",
            user_message=f"A Google API request failed (HTTP {status}).",
            log_message=log_msg,
            retryable=False,
        )

    # Generic HTTP/API status codes in the error message
    if _matches_any(error_type, ("HTTPError", "HTTPStatusError")):
        status = _extract_status_code(error)
        log_msg = f"{error_type}: {_truncate(error_str, 300)}"
        if status and status in (500, 502, 503):
            return ClassifiedError(
                category="api_error",
                user_message=(
                    "An external API returned a temporary server error. "
                    "This usually resolves on its own — try again in a moment."
                ),
                log_message=log_msg,
                retryable=True,
            )
        if status and status == 429:
            return ClassifiedError(
                category="rate_limit",
                user_message="An external service is rate-limiting requests. Try again in a minute.",
                log_message=log_msg,
                retryable=True,
            )

    # Network / connectivity errors
    if _matches_any(error_type, ("ConnectError", "ConnectionError", "OSError", "socket.error")):
        return ClassifiedError(
            category="network_error",
            user_message="Couldn't reach an external service. It may be temporarily down.",
            log_message=f"Network error ({error_type}): {_truncate(error_str, 300)}",
            retryable=True,
        )

    # Timeout errors
    if "timeout" in error_type.lower() or "timeout" in error_str_lower:
        return ClassifiedError(
            category="network_error",
            user_message="A request to an external service timed out. Try again in a moment.",
            log_message=f"Timeout ({error_type}): {_truncate(error_str, 300)}",
            retryable=True,
        )

    # Auth / credential errors
    if _matches_any(error_type, ("RefreshError", "InvalidGrantError", "AuthError")):
        return ClassifiedError(
            category="auth_error",
            user_message="There's an authentication issue with one of my integrations.",
            log_message=f"Auth error ({error_type}): {_truncate(error_str, 300)}",
            retryable=False,
        )

    # Check for status-code-like patterns in the string (e.g. "500 Internal Server Error")
    if "500" in error_str and ("internal server error" in error_str_lower or "server error" in error_str_lower):
        return ClassifiedError(
            category="api_error",
            user_message=(
                "An external API returned a temporary server error. "
                "This usually resolves on its own — try again in a moment."
            ),
            log_message=f"API error ({error_type}): {_truncate(error_str, 300)}",
            retryable=True,
        )

    # Fallback: internal / unknown error
    return ClassifiedError(
        category="internal",
        user_message="Something unexpected went wrong. The error has been logged.",
        log_message=f"Unclassified error ({error_type}): {_truncate(error_str, 300)}",
        retryable=False,
    )


def _refused_message(error: ClaudeRequestError) -> str:
    if "too large" in str(error).lower():
        return "This conversation got too large for Claude, usually because of images."
    return "Claude couldn't accept this request."


def _get_http_error_reason(error: Exception) -> str:
    """Extract a reason string from a googleapiclient HttpError."""
    if hasattr(error, "_get_reason"):
        try:
            return error._get_reason()  # type: ignore[union-attr]
        except Exception:
            pass
    return str(error)[:200]


def _extract_status_code(error: Exception) -> int | None:
    """Try to extract an HTTP status code from an exception."""
    # httpx.HTTPStatusError
    if hasattr(error, "response") and hasattr(error.response, "status_code"):  # type: ignore[union-attr]
        return int(error.response.status_code)  # type: ignore[union-attr]
    return None


def _tool_name(call: str) -> str:
    """Strip the input summary from a logged tool call like ``name({...})``."""
    return call.split("(", 1)[0]


def _matches_any(name: str, candidates: tuple[str, ...]) -> bool:
    return name in candidates


def _truncate(s: str, max_len: int) -> str:
    return s if len(s) <= max_len else s[:max_len] + "..."
