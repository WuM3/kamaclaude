from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from kama_claude.core.config import get_config
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.memory import fallback
from kama_claude.core.memory.project import ProjectMemoryStore
from kama_claude.core.persistence.database import Database

QUERY = "只跑静态检查，测试就免了"
DECISION = '{"required":["lint_command"],"excluded":["test_command"]}'


@pytest.fixture
async def memory(tmp_path: Path):
    db = Database(tmp_path / "db.sqlite3")
    try:
        store = ProjectMemoryStore(db)
        await store.save(tmp_path, "lint_command", "ruff check internal_path", "sess")
        await store.save(tmp_path, "test_command", "pytest -q", "sess")
        await store.save(tmp_path, "build_command", "npm run build", "sess")
        yield store
    finally:
        db.close()


async def test_uncertain_request_is_read_only(memory, tmp_path):
    before = await memory.entries(tmp_path)
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse("end_turn", text=DECISION)
    ref = await memory.reference(tmp_path, QUERY, provider=provider, run_id="one")
    assert "lint_command" in ref and "test_command" not in ref
    provider.chat.assert_awaited_once()
    messages, tools, _, run = provider.chat.await_args.args
    assert run == "one:intent" and not tools
    assert len(messages) == 1 and QUERY in messages[0]["content"]
    assert "internal_path" not in str(provider.chat.await_args)
    assert await memory.entries(tmp_path) == before


async def test_clear_or_ineligible_queries_never_call_llm(memory, tmp_path):
    provider = AsyncMock()
    for query in (
        "你好",
        "跑测试",
        "运行单测和静态检查",
        "先别跑测试，只做静态检查",
        "用 jest 跑测试",
        "使用 Python 解析 CSV",
        "要运行哪条类型检查命令？",
        "测试就免了" + "字" * 1000,
    ):
        await memory.reference(tmp_path, query, provider=provider)
    await memory.reference(tmp_path / "other", QUERY, provider=provider)
    provider.chat.assert_not_awaited()


async def test_miss_can_select_only_available_keys(memory, tmp_path):
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse(
        "end_turn", text='{"required":["test_command","dev_command"],"excluded":[]}'
    )
    ref = await memory.reference(tmp_path, "把自动化用例过一遍", provider=provider)
    assert "test_command" in ref and "dev_command" not in ref
    # A strong local category cannot be redirected to an unrelated saved command.
    provider.chat.return_value = LlmResponse(
        "end_turn", text='{"required":["build_command"],"excluded":[]}'
    )
    assert await memory.reference(tmp_path, QUERY, provider=provider) == ""
    provider.chat.return_value = LlmResponse("end_turn", text='{"required":[],"excluded":[]}')
    assert await memory.reference(tmp_path, QUERY, provider=provider) == ""


@pytest.mark.parametrize(
    "reply",
    [
        LlmResponse("end_turn", text="not JSON"),
        LlmResponse("end_turn", text='{"required":["unknown"],"excluded":[]}'),
        LlmResponse("end_turn", text='{"required":["lint_command"],"excluded":["lint_command"]}'),
        LlmResponse("end_turn", text='{"required":[],"excluded":[],"command":"invented"}'),
        LlmResponse("max_tokens", text=DECISION),
        LlmResponse("end_turn", [ToolCallBlock("1", "shell", {})], text=DECISION),
        RuntimeError("unavailable"),
    ],
)
async def test_provider_errors_keep_local_decision(memory, tmp_path, reply):
    provider = AsyncMock()
    provider.chat.side_effect = [reply]
    original = await memory.reference(tmp_path, QUERY)
    assert await memory.reference(tmp_path, QUERY, provider=provider) == original
    provider.chat.assert_awaited_once()


async def test_timeout_falls_back_but_cancellation_propagates(memory, tmp_path, monkeypatch):
    async def wait(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(fallback, "_TIMEOUT_S", 0.01)
    provider = AsyncMock()
    provider.chat.side_effect = wait
    expected = await memory.reference(tmp_path, QUERY)
    assert await memory.reference(tmp_path, QUERY, provider=provider) == expected
    provider.chat.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await memory.reference(tmp_path, QUERY, provider=provider)


def test_memory_intent_switch(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text("[llm]\nmemory_intent_fallback = false\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAMA_CONFIG", str(config))
    monkeypatch.delenv("KAMA_MEMORY_INTENT_FALLBACK", raising=False)
    assert not get_config().llm.memory_intent_fallback
    monkeypatch.setenv("KAMA_MEMORY_INTENT_FALLBACK", "1")
    assert get_config().llm.memory_intent_fallback
    monkeypatch.setenv("KAMA_MEMORY_INTENT_FALLBACK", "wrong")
    with pytest.raises(SystemExit, match="boolean"):
        get_config()
