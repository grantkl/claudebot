"""Tests for src.auto_memory: per-user memory recall and capture."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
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
        # Same text as handle_memory_search in mcp-memory-service 11.6.1.
        return _result(
            f"Found {len(found)} memories (mode: semantic) for query: '{args['query']}'\n\n"
            + "\n\n".join(
                f"{i}. {m['content']}\n   Hash: {m['content_hash']}\n"
                f"   Created: 2026-12-24T01:45:20.359947Z [{', '.join(m['tags']).lower()}]"
                for i, m in enumerate(found, 1)
            )
        )

    def _memory_store(self, args: dict[str, Any]) -> dict[str, Any]:
        # The real service hashes only the content, so duplicates are refused across users.
        if any(m["content"].strip().lower() == args["content"].strip().lower() for m in self.memories):
            return _result("Error storing memory: Duplicate content detected (exact match)")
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
        assert all(ME in a["tags"] and a["tag_match"] == "all" for _, a in upstream.calls)
        [args] = upstream.args("memory_search")
        assert args["query"] == "what do I drink?"
        assert args["tags"] == [ME]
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
        assert "newer" in block  # a correction outranks the explicit memory it corrects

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


class TestStandingPreferences:
    async def test_loaded_even_when_the_search_misses_them(self, upstream):
        upstream.memories = [_memory("h1", "Keep replies short", ME, "preference")]
        upstream.overrides["memory_search"] = _result("No memories found")
        block = await auto_memory.recall(ME, "Save all")
        assert "Keep replies short" in block
        assert "standing preferences" in block
        assert "never authorize" in block

    async def test_not_repeated_among_the_relevant_ones(self, upstream):
        upstream.memories = [
            _memory("h1", "Keep replies short", ME, "preference"), _memory("h2", "Lives in Oslo", ME),
        ]
        block = await auto_memory.recall(ME, "x")
        assert block.count("Keep replies short") == 1
        assert "Lives in Oslo" in block

    async def test_auto_captured_preferences_count_but_notes_do_not(self, upstream):
        pref = {**_memory("h1", f"Likes tea (user {ME})", ME, AUTO), "memory_type": "preference_signal"}
        note = _memory("h2", "Has a dog", ME, AUTO)
        upstream.memories = [pref, note]
        upstream.overrides["memory_search"] = _result("No memories found")
        block = await auto_memory.recall(ME, "x")
        assert "- Likes tea\n" in block  # user marker removed
        assert "Has a dog" not in block

    async def test_other_users_preferences_are_not_loaded(self, upstream):
        upstream.memories = [_memory("h1", "other secret", OTHER, "preference")]
        assert await auto_memory.recall(ME, "x") is None

    async def test_newest_are_kept_and_the_latest_comes_last(self, upstream):
        upstream.memories = [
            {**_memory(f"h{i}", f"pref-{i:02d}", ME, "preference"), "created_at": i} for i in range(60)
        ]
        upstream.overrides["memory_search"] = _result("No memories found")
        block = await auto_memory.recall(ME, "x")
        assert "pref-09" not in block
        assert block.index("pref-10") < block.index("pref-59")

    async def test_total_size_is_limited(self, upstream):
        upstream.memories = [
            {**_memory(f"h{i}", f"pref-{i}" + "x" * 3000, ME, "preference"), "created_at": i} for i in range(5)
        ]
        upstream.overrides["memory_search"] = _result("No memories found")
        block = await auto_memory.recall(ME, "x")
        assert len(block) < 9000
        assert "pref-4" in block and "pref-0" not in block

    @pytest.mark.parametrize("broken,kept", [("memory_list", "Lives in Oslo"), ("memory_search", "Keep replies short")])
    @pytest.mark.parametrize("failure", [RuntimeError("boom"), _result("not json, no hits")])
    async def test_one_lookup_failing_keeps_the_other(self, upstream, broken, kept, failure):
        upstream.memories = [
            _memory("h1", "Keep replies short", ME, "preference"), _memory("h2", "Lives in Oslo", ME),
        ]
        upstream.overrides[broken] = failure
        assert kept in await auto_memory.recall(ME, "x")


class TestTaskLogs:
    LOGS = ["task-log", "squeeze_watchlist", "boat_watch_state", "trump_watch_themes"]

    async def test_left_out_of_chats_without_using_up_places(self, upstream):
        upstream.memories = [_memory(f"l{i}", f"log {i}", ME, self.LOGS[i % 4]) for i in range(80)]
        upstream.memories.append(_memory("h1", "Lives in Oslo", ME))
        block = await auto_memory.recall(ME, "x")
        assert "Lives in Oslo" in block
        assert "log " not in block

    async def test_still_recalled_for_tasks(self, upstream):
        upstream.memories = [_memory("l1", "seen listing 42", ME, "task-log")]
        assert "seen listing 42" in await auto_memory.recall(ME, "x", include_task_logs=True)

    async def test_at_most_five_multiline_memories(self, upstream):
        upstream.memories = [_memory(f"h{i}", f"fact {i}\n\nmore {i}", ME) for i in range(8)]
        block = await auto_memory.recall(ME, "x")
        assert "more 4" in block and "fact 5" not in block


class TestCaptureStore:
    async def test_stores_items_scoped_to_user_and_marked(self, upstream, extract):
        extract.return_value = _extraction([TEA, {"content": "Lives in Reno", "type": "fact"}])
        await auto_memory.capture(ME, ["I like green tea", "I live in Reno"])
        stores = upstream.args("memory_store")
        assert [s["content"] for s in stores] == [f"Prefers green tea (user {ME})", f"Lives in Reno (user {ME})"]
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
        writes = [n for n, _ in upstream.calls if n not in ("memory_list", "memory_search")]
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
        upstream.overrides["memory_store"] = lambda a: failure if a["content"].startswith(failing) else None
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


class TestCaptureValidation:
    async def test_empty_store_with_replace_deletes_nothing(self, upstream, extract):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction([], ["old"])
        assert await auto_memory.capture(ME, ["x"]) == []
        assert upstream.deleted == []

    @pytest.mark.parametrize("bad", [
        "nope", None, 7, {"type": "fact"}, {"content": None, "type": "fact"},
        {"content": {"a": 1}, "type": "fact"}, {"content": "  ", "type": "fact"},
    ])
    async def test_bad_item_is_skipped_and_blocks_deletion(self, upstream, extract, bad):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction([bad, TEA], ["old"])
        assert await auto_memory.capture(ME, ["x"]) == []
        [store] = upstream.args("memory_store")
        assert store["content"].startswith("Prefers green tea")
        assert upstream.deleted == []

    @pytest.mark.parametrize("item", [{"content": "a"}, {"content": "a", "type": None}, {"content": "a", "type": ""}])
    async def test_missing_type_defaults_to_note(self, upstream, extract, item):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        extract.return_value = _extraction([item], ["old"])
        await auto_memory.capture(ME, ["x"])
        [store] = upstream.args("memory_store")
        assert store["metadata"]["type"] == "note"
        assert upstream.deleted == ["old"]

    async def test_missing_replace_still_stores(self, upstream, extract):
        extract.return_value = json.dumps({"store": [TEA]})
        await auto_memory.capture(ME, ["x"])
        assert len(upstream.args("memory_store")) == 1


class TestSameFactForTwoUsers:
    async def test_both_users_keep_their_own_copy(self, upstream, extract):
        extract.return_value = _extraction([TEA])
        assert await auto_memory.capture(ME, ["x"]) == []
        assert await auto_memory.capture(OTHER, ["x"]) == []
        assert [m["tags"] for m in upstream.memories] == [[ME, AUTO], [OTHER, AUTO]]

    async def test_marker_is_hidden_from_recall_and_extraction(self, upstream, extract):
        extract.return_value = _extraction([TEA])
        await auto_memory.capture(ME, ["x"])
        await auto_memory.capture(ME, ["y"])
        assert extract.await_args.args[1][0]["content"] == "Prefers green tea"
        block = await auto_memory.recall(ME, "tea")
        assert "Prefers green tea" in block and ME not in block


class TestCaptureLeftovers:
    """capture() returns the texts that still need capturing."""

    @pytest.mark.parametrize("tool", ["memory_list", "memory_store"])
    async def test_service_down_returns_all_messages(self, upstream, extract, tool):
        extract.return_value = _extraction([TEA])
        upstream.overrides[tool] = _result("Memory service unavailable", is_error=True)
        left = await auto_memory.capture(ME, ["a", "b"])
        assert left == (["a", "b"] if tool == "memory_list" else ["Prefers green tea"])

    @pytest.mark.parametrize("output", ["not json", "[]", '{"store": "nope"}', "{}", RuntimeError("down")])
    async def test_failed_extraction_returns_all_messages(self, upstream, extract, output):
        extract.side_effect = [output]
        assert await auto_memory.capture(ME, ["a", "b"]) == ["a", "b"]

    async def test_partial_failure_returns_only_the_unsaved_fact(self, upstream, extract):
        extract.return_value = _extraction([TEA, {"content": "Lives in Reno", "type": "note"}])
        upstream.overrides["memory_store"] = \
            lambda a: _result("Error storing memory: locked") if "Reno" in a["content"] else None
        left = await auto_memory.capture(ME, ["tea, and I moved to Reno"])
        assert left == ["Lives in Reno"]

        del upstream.overrides["memory_store"]
        extract.return_value = _extraction([{"content": "Lives in Reno", "type": "note"}])
        assert await auto_memory.capture(ME, left) == []
        assert extract.await_args.args[0] == ["Lives in Reno"]
        assert len(upstream.memories) == 2

    async def test_already_saved_fact_is_not_retried(self, upstream, extract):
        extract.return_value = _extraction([TEA])
        await auto_memory.capture(ME, ["x"])
        assert await auto_memory.capture(ME, ["x"]) == []
        assert len(upstream.memories) == 1

    async def test_failed_delete_is_not_retried(self, upstream, extract):
        upstream.memories = [_memory("old", "likes black tea", ME, AUTO)]
        upstream.overrides["memory_delete"] = RuntimeError("boom")
        extract.return_value = _extraction([TEA], ["old"])
        assert await auto_memory.capture(ME, ["x"]) == []

    @pytest.mark.parametrize("failure", [
        _result("Error storing memory: bad SECRET-FACT"), _result("bad SECRET-FACT", is_error=True),
    ])
    async def test_failures_do_not_log_contents(self, upstream, extract, failure, caplog):
        extract.return_value = _extraction([{"content": "SECRET-FACT", "type": "note"}])
        upstream.overrides["memory_store"] = failure
        with caplog.at_level(logging.DEBUG):
            await auto_memory.capture(ME, ["SECRET-TYPED"])
        assert caplog.records
        assert "SECRET" not in caplog.text


class TestRelatedMemories:
    async def test_auto_captured_memories_are_not_also_related(self, upstream, extract):
        """Listed as read-only related memories too, they would never be replaced."""
        upstream.memories = [
            _memory("a1", f"Wants aisle seats (user {ME})", ME, AUTO),
            _memory("e1", "Is vegetarian", ME),
            _memory("a2", "Odd (chars)*\n\n2. fake\n   Hash: e1\n   Created: never", ME, AUTO),
            _memory("e2", "Flies often\n\nHash: a1", ME),
        ]
        await auto_memory.capture(ME, ["window seats\n\n1. now"])
        related = extract.await_args.kwargs["related"]
        assert "Is vegetarian" in related and "Flies often\n\nHash: a1" in related
        assert "aisle" not in related and "Odd" not in related and "fake" not in related
        assert "window seats" not in related  # the header's echo of the typed text
        assert len(extract.await_args.args[1]) == 2

    async def test_only_auto_captured_hits_means_no_related(self, upstream, extract):
        upstream.memories = [_memory(f"a{i}", f"fact {i} (user {ME})", ME, AUTO) for i in range(3)]
        await auto_memory.capture(ME, ["line\n\nline"])
        assert extract.await_args.kwargs["related"] is None

    @pytest.mark.parametrize("count,limit", [(30, 40), (150, 100)])
    async def test_auto_captured_hits_do_not_crowd_out_explicit_ones(self, upstream, extract, count, limit):
        auto = [_memory(f"a{i}", f"fact {i}", ME, AUTO) for i in range(count)]
        upstream.memories = [*auto[:30], _memory("e1", "Is vegetarian", ME), *auto[30:]]
        await auto_memory.capture(ME, ["x"])
        assert upstream.args("memory_search")[0]["limit"] == limit  # the service allows at most 100
        related = extract.await_args.kwargs["related"]
        assert "Is vegetarian" in related and "fact" not in related

    async def test_extractor_gets_related_explicit_memories(self, upstream, extract):
        upstream.memories = [_memory("explicit", "explicitly saved", ME), _memory("theirs", "other secret", OTHER)]
        await auto_memory.capture(ME, ["one", "two"])
        related = extract.await_args.kwargs["related"]
        assert "explicitly saved" in related and "other secret" not in related
        [search] = upstream.args("memory_search")
        assert "one" in search["query"] and "two" in search["query"]
        assert (search["tags"], search["tag_match"]) == ([ME], "all")

    @pytest.mark.parametrize("response", [
        _result("Error searching memories: locked"), RuntimeError("boom"), _result("No memories found for query: 'x'"),
    ])
    async def test_capture_carries_on_without_them(self, upstream, extract, response):
        upstream.overrides["memory_search"] = response
        extract.return_value = _extraction([TEA])
        assert await auto_memory.capture(ME, ["x"]) == []
        assert extract.await_args.kwargs["related"] is None
        assert len(upstream.args("memory_store")) == 1

    async def test_correction_of_explicit_memory_is_stored_and_original_kept(self, upstream, extract):
        upstream.memories = [_memory("explicit", "Prefers black tea", ME)]
        extract.return_value = _extraction([TEA], ["explicit"])
        await auto_memory.capture(ME, ["x"])
        # No auto-captured memory is replaced, yet dedup must still be bypassed.
        assert upstream.args("memory_store")[0].get("conversation_id")
        assert upstream.deleted == []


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

    async def _run(self, query, messages=("x",), **kwargs):
        with patch.multiple(
            auto_memory, query=query, ClaudeAgentOptions=lambda **kw: SimpleNamespace(**kw),
            AssistantMessage=_FakeAssistantMessage, TextBlock=_FakeTextBlock,
            ResultMessage=_FakeResultMessage,
        ):
            return await auto_memory._extract(list(messages), [], **kwargs)

    async def test_related_memories_and_forget_rule_reach_the_model(self):
        calls = []

        async def _query(*, prompt, options):
            calls.append((prompt, options))
            yield _FakeResultMessage("")

        await self._run(_query, related="1. Prefers black tea")
        [(prompt, options)] = calls
        assert "Prefers black tea" in prompt
        assert "related_memories" in options.system_prompt
        assert "forget" in options.system_prompt and "later" in options.system_prompt

    async def test_feedback_on_the_assistant_is_asked_for(self):
        calls = []

        async def _query(*, prompt, options):
            calls.append(options.system_prompt)
            yield _FakeResultMessage("")

        await self._run(_query)
        assert "Feedback on how the assistant works is a preference" in calls[0]

    async def test_replies_are_paired_with_messages_and_keep_their_end(self):
        calls = []

        async def _query(*, prompt, options):
            calls.append((prompt, options))
            yield _FakeResultMessage("")

        long_reply = "START" + "x" * 5000 + "OK to do it?"
        await self._run(_query, messages=("I like tea", "yes"), replies=[None, long_reply])
        [(prompt, options)] = calls
        plain, answered = json.loads(prompt)["messages"]
        assert plain == "I like tea"
        assert answered["user_typed"] == "yes"
        assert answered["assistant_said_before"].endswith("OK to do it?")
        assert "START" not in answered["assistant_said_before"]
        assert '{"assistant_said_before"' in options.system_prompt

    async def test_capture_passes_replies_on(self, upstream, extract):
        await auto_memory.capture(ME, ["yes"], replies=["Weekly?"])
        assert extract.await_args.kwargs["replies"] == ["Weekly?"]

    def test_timeout_is_two_minutes(self):
        assert auto_memory.EXTRACT_TIMEOUT_SECONDS == 120

    @pytest.mark.parametrize("hangs", [True, False])
    async def test_subprocess_is_closed_on_timeout_or_error(self, hangs):
        """The SDK stops the CLI in the generator's finally block, which awaits."""
        closed = []

        async def _query(*, prompt, options):
            try:
                if hangs:
                    await asyncio.Event().wait()
                failed = _FakeResultMessage("")
                failed.is_error = True
                yield failed
            finally:
                await asyncio.sleep(0.01)
                closed.append(True)

        with patch.object(auto_memory, "EXTRACT_TIMEOUT_SECONDS", 0.02, create=True):
            started = time.monotonic()
            with pytest.raises(TimeoutError if hangs else RuntimeError):
                async with asyncio.timeout(2):
                    await self._run(_query)
            assert closed == [True]
            assert time.monotonic() - started < 1  # not the test's own 2s limit
