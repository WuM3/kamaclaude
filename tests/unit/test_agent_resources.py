from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from kama_claude.core.compact.budget import RunBudgetExceeded, estimate_request_tokens
from kama_claude.core.config import KamaConfig, SubagentConfig, get_config
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from kama_claude.core.persistence.journal import RunJournal
from kama_claude.core.runner import AgentRunner
from kama_claude.core.session.model import Session
from kama_claude.core.session.store import SessionStore
from kama_claude.core.subagent.budget import BudgetedProvider
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import SpawnAgentTool


@pytest.mark.parametrize("bad", ["-1", "true", "2.5", '"10"'])
def test_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    monkeypatch.setenv("KAMA_CONFIG", str(path))
    monkeypatch.setenv("KAMA_SUBAGENT_MAX_CONCURRENT", "2")
    monkeypatch.delenv("KAMA_SUBAGENT_MAX_TOTAL_TOKENS", raising=False)
    path.write_text("[subagent]\nmax_concurrent=1\nmax_total_tokens=5000")
    assert get_config().subagent == SubagentConfig(max_concurrent=2, max_total_tokens=5000)
    path.write_text(f"[subagent]\nmax_total_tokens={bad}")
    with pytest.raises(SystemExit, match="max_total_tokens"):
        get_config()


async def test_solo_omits_delegation_schemas_and_still_checks_budget(tmp_path: Path) -> None:
    config = KamaConfig()
    config.subagent.max_concurrent = 0
    config.subagent.max_total_tokens = 12_000
    inner = AsyncMock()
    inner.chat.return_value = LlmResponse("end_turn", text="ok")
    runner = AgentRunner(config, provider=inner, runs_dir=tmp_path)
    assert (await runner.run("check")).status == "success"
    names = {t["name"] for t in inner.chat.await_args.kwargs["tool_schemas"]}
    assert "read_file" in names and not {"spawn_agent", "agent_result"} & names
    config.subagent.max_total_tokens = 0
    runner = AgentRunner(config, provider=inner, runs_dir=tmp_path)
    assert (await runner.run("check")).reason == "run_token_budget_exceeded"
    assert inner.chat.await_count == 1


async def test_background_and_foreground_share_capacity(tmp_path: Path) -> None:
    entered = asyncio.Event()

    async def blocked(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    provider = AsyncMock()
    provider.chat.side_effect = blocked
    tasks = BackgroundTaskRegistry()
    spawn = SpawnAgentTool(
        provider, EventBus(), "root", None, 3, tasks, tmp_path, "sess",
        subagent_config=SubagentConfig(max_concurrent=1),
    )
    args = {"description": "review", "prompt": "check upload"}
    await spawn.invoke({**args, "run_in_background": True})
    await asyncio.wait_for(entered.wait(), 3)
    try:
        second = await asyncio.wait_for(spawn.invoke(args), 3)
        assert second.is_error and "subagent_concurrency_limit" in second.content
        assert provider.chat.await_count == 1
    finally:
        await tasks.cancel_all()
    provider.chat.side_effect = None
    provider.chat.return_value = LlmResponse("end_turn", text="finished")
    assert (await spawn.invoke(args)).content == "finished"


async def test_inflight_reservation_excludes_sibling() -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def first(*args, **kwargs):
        started.set()
        await release.wait()
        return LlmResponse("end_turn", usage=UsageStats(1, 2, 3, 4))

    inner = AsyncMock()
    inner.chat.side_effect = first
    cost = estimate_request_tokens([], system="test")
    provider = BudgetedProvider(inner, "root", cost)
    request = asyncio.create_task(provider.chat([], [], EventBus(), "a", system="test"))
    await asyncio.wait_for(started.wait(), 3)
    try:
        with pytest.raises(RunBudgetExceeded):
            await provider.chat([], [], EventBus(), "b", system="test")
    finally:
        release.set()
        await request
    assert inner.chat.await_count == 1 and provider.local_tokens == 10


async def test_parent_and_child_spend_one_persistent_budget(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    store = SessionStore(tmp_path / "sessions", database=path)
    assert store.db
    session = Session(
        id="s", mode="chat", status="running", title="check", created_at="t",
        updated_at="t", run_ids=["root"], project_dir=str(tmp_path),
    )
    config = KamaConfig()
    config.llm.memory_intent_fallback = False
    config.subagent.max_total_tokens = 20_000
    inner = AsyncMock()
    inner.chat.side_effect = [
        LlmResponse("tool_use", tool_calls=[
            ToolCallBlock("spawn", "spawn_agent", {"description": "review", "prompt": "check"})
        ], usage=UsageStats(4000, 2000, 3000, 1000)),
        LlmResponse("end_turn", text="checked", usage=UsageStats(7000, 3000)),
        LlmResponse("end_turn", text="unexpected"),
    ]
    try:
        await store.db.start_instance()
        store.write_meta(session)
        runner = AgentRunner(config, provider=inner, runs_dir=tmp_path / "runs")
        ctx = await runner.run(
            "check", run_id="root", session=session, store=store, tool_whitelist=["spawn_agent"],
        )
        assert ctx.reason == "run_token_budget_exceeded"
        assert inner.chat.await_count == 2
        child = inner.chat.await_args_list[1].kwargs["run_id"]
        assert child != "root"
        assert store.db.get_run(child)["metadata"]["root_run_id"] == "root"
        assert store.db.get_run("root")["metadata"]["budget_tokens"] == 20_000
        # 恢复过程传入较早的配置快照，也不能覆盖后台刚完成的结算。
        await RunJournal(store.db, "s", "root").initialize(ctx, {"budget_tokens": 0})
    finally:
        store.db.close()
    reopened = SessionStore(tmp_path / "sessions", database=path)
    assert reopened.db
    try:
        budget = BudgetedProvider(inner, "root", 20_000, reopened.db)
        with pytest.raises(RunBudgetExceeded):
            await budget.chat([], [], EventBus(), child)
        assert inner.chat.await_count == 2
    finally:
        reopened.db.close()
