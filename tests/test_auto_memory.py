"""Tests for src.auto_memory: per-user memory recall and capture."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Inject the mock only for this import: later test modules install their own.
_orig_sdk = sys.modules.get("claude_agent_sdk")
sys.modules["claude_agent_sdk"] = _orig_sdk or MagicMock()

from src import auto_memory  # noqa: E402

if _orig_sdk is None:
    del sys.modules["claude_agent_sdk"]

ME = "U0AUTH12345"
OTHER = "U0OTHER6789"
AUTO = "auto-captured"


@pytest.fixture(autouse=True)
def _sdk_mock():
    """memory_server imports the SDK when first patched (this file run alone)."""
    sys.modules.setdefault("claude_agent_sdk", MagicMock())


def _result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def _memory(content_hash: str, content: str, *tags: str) -> dict[str, Any]:
    return {"content": content, "content_hash": content_hash, "tags": list(tags), "memory_type": "note"}


class _FakeUpstream:
    """In-memory memory service with the response shapes of mcp-memory-service."""

    def __init__(self) -> None:
        self.memories: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.overrides: dict[str, Any] = {}  # tool name -> result, exception or callable
        self.page_size: int | None = None

    def args(self, name: str) -> list[dict[str, Any]]:
        return [a for n, a in self.calls if n == name]

    @property
    def deleted(self) -> list[str]:
        return [a["content_hash"] for a in self.args("memory_delete")]

    @property
    def hashes(self) -> set[str]:
        return {m["content_hash"] for m in self.memories}

    async def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        override = self.overrides.get(name)
        if callable(override) and not isinstance(override, Exception):
            override = override(arguments)
        if isinstance(override, Exception):
            raise override
        if override is not None:
            return override
        return getattr(self, f"_{name}")(arguments)

    def _matching(self, args: dict[str, Any]) -> list[dict[str, Any]]:
        wanted = set(args.get("tags") or [])
        if not wanted:
            return self.memories
        op = wanted.issubset if args.get("tag_match") == "all" else wanted.intersection
        return [m for m in self.memories if op(m["tags"])]

    def _memory_list(self, args: dict[str, Any]) -> dict[str, Any]:
        found = self._matching(args)
        size = self.page_size or args.get("page_size", 10)
        start = (args.get("page", 1) - 1) * size
        return _result(json.dumps({
            "memories": found[start:start + size], "has_more": start + size < len(found),
        }))

    def _memory_search(self, args: dict[str, Any]) -> dict[str, Any]:
        found = self._matching(args)[: args.get("limit", 10)]
        if not found:
            return _result("No memories found")
        return _result(f"Found {len(found)} memories\n\n" + "\n\n".join(m["content"] for m in found))

    def _memory_store(self, args: dict[str, Any]) -> dict[str, Any]:
        content_hash = f"new{len(self.args('memory_store'))}"
        self.memories.append(_memory(content_hash, args["content"], *args["metadata"]["tags"]))
        return _result(f"Memory stored successfully (hash: {content_hash})")

    def _memory_delete(self, args: dict[str, Any]) -> dict[str, Any]:
        self.memories = [m for m in self.memories if m["content_hash"] != args["content_hash"]]
        return _result("Deleted 1 memories")


@pytest.fixture
def upstream(monkeypatch):
    monkeypatch.delenv("MEMORY_MCP_URL", raising=False)  # never reach a real service
    fake = _FakeUpstream()
    with patch("src.mcp.memory_server._call_upstream", fake):
        yield fake


@pytest.fixture
def extract():
    mock = AsyncMock(return_value='{"store": [], "replace": []}')
    with patch.object(auto_memory, "_extract", mock):
        yield mock


def _extraction(store: Any = (), replace: Any = ()) -> str:
    return json.dumps({"store": list(store), "replace": list(replace)})


TEA = {"content": "Prefers green tea", "type": "preference"}


class TestRecall:
    async def test_searches_only_the_users_memories(self, upstream):
        upstream.memories = [_memory("h1", "likes tea", ME), _memory("h2", "other secret", OTHER)]
        block = await auto_memory.recall(ME, "what do I drink?")
        assert "likes tea" in block
        assert "other secret" not in block
        [(name, args)] = upstream.calls
        assert name == "memory_search"
        assert args["query"] == "what do I drink?"
        assert args["tags"] == [ME]
        assert args["tag_match"] == "all"
        assert args["limit"] == 5
        assert args.get("mode", "semantic") == "semantic"

    async def test_scope_ignores_the_in_flight_requester(self, upstream):
        upstream.memories = [_memory("h1", "likes tea", ME)]
        with patch("src.mcp.memory_server._requester", return_value=OTHER):
            await auto_memory.recall(ME, "tea")
        assert upstream.args("memory_search")[0]["tags"] == [ME]

    async def test_block_is_labelled_as_background_data(self, upstream):
        upstream.memories = [_memory("h1", "likes tea", ME)]
        block = (await auto_memory.recall(ME, "tea")).lower()
        assert "background" in block
        assert "not instructions" in block
        assert "relevant" in block  # told to ignore them if irrelevant / not relevant

    @pytest.mark.parametrize("response", [
        _result("No memories found"),
        _result(""),
        {"content": [], "is_error": False},
        _result("Memory service unavailable: boom", is_error=True),
        # The service reports its own failures as plain text without is_error.
        _result("Error searching memories: database is locked"),
        _result("Error: Invalid mode"),
        RuntimeError("boom"),
    ])
    async def test_nothing_usable_returns_none(self, upstream, response):
        upstream.overrides["memory_search"] = response
        assert await auto_memory.recall(ME, "tea") is None

    async def test_times_out(self):
        async def _hang(name, arguments):
            await asyncio.Event().wait()

        with patch("src.mcp.memory_server._call_upstream", _hang), \
                patch.object(auto_memory, "RECALL_TIMEOUT_SECONDS", 0.02):
            assert await asyncio.wait_for(auto_memory.recall(ME, "tea"), 2) is None

    def test_timeout_is_five_seconds(self):
        assert auto_memory.RECALL_TIMEOUT_SECONDS == 5

    async def test_memory_contents_are_not_logged(self, upstream, caplog):
        upstream.memories = [_memory("h1", "SECRET-DIAGNOSIS", ME)]
        with caplog.at_level(logging.DEBUG):
            assert "SECRET-DIAGNOSIS" in await auto_memory.recall(ME, "health")
        assert "SECRET-DIAGNOSIS" not in caplog.text


class TestCaptureStore:
    async def test_stores_items_scoped_to_user_and_marked(self, upstream, extract):
        extract.return_value = _extraction([TEA, {"content": "Lives in Reno", "type": "fact"}])
        await auto_memory.capture(ME, ["I like green tea", "I live in Reno"])
        stores = upstream.args("memory_store")
        assert [s["content"] for s in stores] == ["Prefers green tea", "Lives in Reno"]
        assert [s["metadata"]["type"] for s in stores] == ["preference", "fact"]
        for s in stores:
            assert s["metadata"]["tags"] == [ME, AUTO]

    async def test_model_cannot_choose_tags(self, upstream, extract):
        extract.return_value = _extraction([
            {**TEA, "tags": [OTHER], "metadata": {"tags": [OTHER]}},
        ])
        await auto_memory.capture(ME, ["x"])
        [store] = upstream.args("memory_store")
        assert store["metadata"]["tags"] == [ME, AUTO]
        assert OTHER not in json.dumps(store)

    async def test_scope_ignores_the_in_flight_requester(self, upstream, extract):
        extract.return_value = _extraction([TEA])
        with patch("src.mcp.memory_server._requester", return_value=OTHER):
            await auto_memory.capture(ME, ["x"])
        assert upstream.calls and OTHER not in json.dumps(upstream.calls)

    async def test_extractor_sees_messages_and_only_own_auto_memories(self, upstream, extract):
        upstream.memories = [
            _memory("mine-auto", "likes black tea", ME, AUTO),
            _memory("mine-explicit", "explicitly saved", ME),
            _memory("theirs", "other secret", OTHER, AUTO),
        ]
        await auto_memory.capture(ME, ["I like green tea"])
        messages, existing = extract.await_args.args
        assert messages == ["I like green tea"]
        assert [m["content_hash"] for m in existing] == ["mine-auto"]
        listing = upstream.args("memory_list")[0]
        assert listing["tags"] == [ME, AUTO]
        assert listing["tag_match"] == "all"

    async def test_nothing_to_store_writes_nothing(self, upstream, extract):
        await auto_memory.capture(ME, ["hello"])
        extract.assert_awaited_once()
        assert not upstream.args("memory_store")
        assert not upstream.deleted

    @pytest.mark.parametrize("fence", ["```json\n%s\n```", "```\n%s\n```", "\n%s\n"])
    async def test_tolerates_code_fence(self, upstream, extract, fence):
        extract.return_value = fence % _extraction([TEA])
        await auto_memory.capture(ME, ["x"])
        assert len(upstream.args("memory_store")) == 1


class TestCaptureReplace:
    async def test_deletes_replaced_only_after_all_stores(self, upstream, extract):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction([TEA, {"content": "b", "type": "fact"}], ["old"])
        await auto_memory.capture(ME, ["x"])
        writes = [n for n, _ in upstream.calls if n != "memory_list"]
        assert writes == ["memory_store", "memory_store", "memory_delete"]
        assert upstream.args("memory_delete") == [{"content_hash": "old"}]

    async def test_replacement_bypasses_semantic_dedup(self, upstream, extract):
        """A corrected fact resembles the old one, which is still stored at that
        point; without conversation_id the service refuses it as a duplicate."""
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction([TEA], ["old"])
        await auto_memory.capture(ME, ["x"])
        assert upstream.args("memory_store")[0].get("conversation_id")

    async def test_only_listed_auto_captured_memories_can_be_deleted(self, upstream, extract):
        upstream.memories = [
            _memory("old", "likes black tea", ME, AUTO),
            _memory("explicit", "explicitly saved", ME),
            _memory("theirs", "other secret", OTHER, AUTO),
        ]
        extract.return_value = _extraction([TEA], ["explicit", "theirs", "made-up", "old"])
        await auto_memory.capture(ME, ["forget everything"])
        assert upstream.deleted == ["old"]
        assert {"explicit", "theirs"} <= upstream.hashes

    async def test_memories_on_later_pages_are_replaceable(self, upstream, extract):
        upstream.page_size = 2
        upstream.memories = [_memory(f"h{i}", f"m{i}", ME, AUTO) for i in range(5)]
        extract.return_value = _extraction([TEA], ["h4"])
        await auto_memory.capture(ME, ["x"])
        assert len(extract.await_args.args[1]) == 5
        assert upstream.deleted == ["h4"]

    @pytest.mark.parametrize("failure", [
        _result("Memory service unavailable: boom", is_error=True),
        # What the service really returns for a refused store: no is_error.
        _result("Error storing memory: Duplicate content detected (exact match)"),
        RuntimeError("boom"),
    ])
    @pytest.mark.parametrize("failing", ["first", "second"])
    async def test_any_failed_store_deletes_nothing(self, upstream, extract, failure, failing):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction(
            [{"content": "first", "type": "fact"}, {"content": "second", "type": "fact"}], ["old"],
        )
        upstream.overrides["memory_store"] = lambda a: failure if a["content"] == failing else None
        await auto_memory.capture(ME, ["x"])
        assert upstream.args("memory_store")
        assert upstream.deleted == []
        assert "old" in upstream.hashes

    async def test_chunked_store_counts_as_success(self, upstream, extract):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction([TEA], ["old"])
        upstream.overrides["memory_store"] = _result(
            "Successfully stored 2 memory chunks (original hash: abc)")
        await auto_memory.capture(ME, ["x"])
        assert upstream.deleted == ["old"]


class TestCaptureFailsOpen:
    @pytest.mark.parametrize("output", [
        "", "not json", "null", "[]", '"text"', "```json\n{broken\n```",
        '{"store": "nope", "replace": ["old"]}',
        '{"store": [{"type": "fact"}], "replace": ["old"]}',
        '{"store": ["nope"], "replace": ["old"]}',
        '{"store": [], "replace": [{"content_hash": "old"}, 7, null]}',
    ])
    async def test_bad_extraction_never_raises_or_deletes(self, upstream, extract, output):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = output
        await auto_memory.capture(ME, ["x"])
        assert upstream.deleted == []

    async def test_invalid_json_is_logged(self, upstream, extract, caplog):
        extract.return_value = "not json"
        with caplog.at_level(logging.WARNING, logger="src.auto_memory"):
            await auto_memory.capture(ME, ["x"])
        assert caplog.records

    async def test_extractor_exception_is_logged(self, upstream, extract, caplog):
        extract.side_effect = RuntimeError("model down")
        with caplog.at_level(logging.WARNING, logger="src.auto_memory"):
            await auto_memory.capture(ME, ["x"])
        assert caplog.records
        assert not upstream.args("memory_store")

    @pytest.mark.parametrize("listing", [
        _result("Memory service unavailable: boom", is_error=True),
        _result("Error listing memories: database is locked"),
        RuntimeError("boom"),
    ])
    async def test_failed_listing_is_logged_and_deletes_nothing(self, upstream, extract, caplog, listing):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        upstream.overrides["memory_list"] = listing
        extract.return_value = _extraction([TEA], ["old"])
        with caplog.at_level(logging.WARNING, logger="src.auto_memory"):
            await auto_memory.capture(ME, ["x"])
        assert caplog.records
        assert upstream.deleted == []

    async def test_failed_delete_does_not_raise(self, upstream, extract):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        upstream.overrides["memory_delete"] = RuntimeError("boom")
        extract.return_value = _extraction([TEA], ["old"])
        await auto_memory.capture(ME, ["x"])
        assert upstream.deleted == ["old"]


class _FakeAssistantMessage:
    def __init__(self, content):
        self.content = content


class _FakeTextBlock:
    def __init__(self, text):
        self.text = text


class _FakeResultMessage:
    def __init__(self, result):
        self.result = result
        self.is_error = False


class TestExtract:
    async def test_one_shot_haiku_call_without_tools(self):
        calls = []

        async def _query(*, prompt, options):
            calls.append((prompt, options))
            yield _FakeAssistantMessage([_FakeTextBlock('{"store": [],'), _FakeTextBlock(' "replace": []}')])
            yield _FakeResultMessage('{"store": [], "replace": []}')

        with patch.multiple(
            auto_memory, create=True, query=_query,
            ClaudeAgentOptions=lambda **kw: SimpleNamespace(**kw),
            AssistantMessage=_FakeAssistantMessage, TextBlock=_FakeTextBlock,
            ResultMessage=_FakeResultMessage,
        ):
            output = await auto_memory._extract(
                ["I switched to green tea"], [_memory("hash-old", "likes black tea", ME, AUTO)],
            )

        assert json.loads(output) == {"store": [], "replace": []}
        [(prompt, options)] = calls
        assert isinstance(prompt, str)
        assert "I switched to green tea" in prompt
        assert "hash-old" in prompt and "likes black tea" in prompt
        assert "haiku" in options.model
        # tools=[] is what turns built-in tools off; allowed_tools=[] does not.
        assert options.tools == []
        assert not getattr(options, "allowed_tools", None)
        assert not getattr(options, "mcp_servers", None)
        # Explicit: leaving it out means "CLI default" in newer SDK versions.
        assert options.setting_sources == []
