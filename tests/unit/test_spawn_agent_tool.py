from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from kama_claude.core.config import SubagentConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, UsageStats
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import AgentResultTool, SpawnAgentParams, SpawnAgentTool


def _make_provider(result_text: str = "child done") -> Any:
    provider = AsyncMock()
    provider.chat = AsyncMock(
        return_value=LlmResponse(
            stop_reason="end_turn",
            tool_calls=[],
            text=result_text,
            usage=UsageStats(
                input_tokens=10,
                output_tokens=5,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
                context_pct=0.01,
            ),
        )
    )
    return provider


def _make_tool(
    tmp_path: Path,
    provider: Any = None,
    depth: int = 0,
    *,
    timeout_s: float = 600.0,
    max_steps: int = 5,
) -> tuple[SpawnAgentTool, BackgroundTaskRegistry, EventBus]:
    bus = EventBus()
    registry = BackgroundTaskRegistry()
    tool = SpawnAgentTool(
        provider=provider or _make_provider(),
        parent_bus=bus,
        parent_run_id="parent-run-01",
        permission_manager=None,
        max_steps=max_steps,
        task_registry=registry,
        runs_dir=tmp_path,
        session_id="sess-test",
        depth=depth,
        subagent_config=SubagentConfig(run_timeout_s=timeout_s),
    )
    return tool, registry, bus


@pytest.mark.parametrize("extra", [
    {"context_mode": "summary"},
    {"context_mode": "full"},
    {"context_summary": {"findings": "unexpected"}},
    {"context_mode": "summary", "context_summary": {"findings": "  "}},
    {"context_mode": "summary", "context_summary": {"findings": "x" * 2001}},
    {"context_mode": "summary", "context_summary": {"findings": "ok", "files": ["x"] * 9}},
    {"context_mode": "summary", "context_summary": {"findings": "ok", "history": []}},
])
def test_invalid_handoffs_are_rejected_before_execution(extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SpawnAgentParams.model_validate({"description": "read", "prompt": "check", **extra})


async def test_project_roles_and_selective_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.core.runtime import execution_directory

    monkeypatch.chdir(tmp_path)
    local = tmp_path / "shop" / ".kama" / "agents"
    local.mkdir(parents=True)
    (local / "order_audit.toml").write_text(
        '[agent]\ndescription="检查订单查询"\nsystem_prompt="PRIVATE_ROLE"\n'
        'allowed_tools=["read_file"]', "utf-8",
    )
    provider = _make_provider()
    token = execution_directory.set(tmp_path / "shop")
    try:
        tool, _, _ = _make_tool(tmp_path, provider)
        assert "order_audit: 检查订单查询" in tool.description
        assert "PRIVATE_ROLE" not in tool.description
        result = await tool.invoke({
            "description": "核对", "prompt": "返回依据", "subagent_type": "order_audit",
            "context_mode": "summary",
            "context_summary": {
                "findings": "之前定位到 get_orders", "files": ["orders.py"], "constraints": "只读",
            },
        })
    finally:
        execution_directory.reset(token)
    other, _, _ = _make_tool(tmp_path)
    assert "order_audit" not in other.description
    assert not result.is_error
    provider.chat.assert_awaited_once()
    call = provider.chat.await_args.kwargs
    assert [t["name"] for t in call["tool_schemas"]] == ["read_file"]
    assert call["system"].startswith("PRIVATE_ROLE") and "get_orders" not in call["system"]
    assert len(call["messages"]) == 1
    goal = call["messages"][0]["content"]
    assert all(key in goal for key in ("返回依据", "get_orders", "只读", "orders.py"))


async def test_parallel_projects_keep_separate_catalogues(tmp_path: Path) -> None:
    from kama_claude.core.runtime import execution_directory

    async def project(label: str) -> str:
        root = tmp_path / label
        roles = root / ".kama" / "agents"
        roles.mkdir(parents=True)
        (roles / "audit.toml").write_text(f'[agent]\ndescription="{label}"', "utf-8")
        token = execution_directory.set(root)
        try:
            await asyncio.sleep(0)
            tool, _, _ = _make_tool(root)
            await asyncio.sleep(0)
            return tool.description
        finally:
            execution_directory.reset(token)

    first, second = await asyncio.gather(project("SHOP_A"), project("SHOP_B"))
    assert "audit: SHOP_A" in first and "SHOP_B" not in first
    assert "audit: SHOP_B" in second and "SHOP_A" not in second


async def test_builtin_explorer_can_only_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kama_claude.core.agents.loader import AgentProfileLoader

    monkeypatch.setattr(AgentProfileLoader, "_directories", lambda self: (self._BUILTIN_DIR,))
    provider = _make_provider()
    tool, _, _ = _make_tool(tmp_path, provider)
    result = await tool.invoke({
        "description": "trace", "prompt": "locate the entry point", "subagent_type": "explorer",
    })
    assert not result.is_error
    call = provider.chat.await_args.kwargs
    assert {t["name"] for t in call["tool_schemas"]} == {"read_file", "list_dir"}
    assert call["messages"][0] == {"role": "user", "content": "locate the entry point"}


# 功能：前台模式下 spawn_agent 应阻塞直到子 agent 完成并返回其结果
# 设计：使用返回 end_turn 的 mock provider，验证 tool_result.content 包含 provider 返回的文字
@pytest.mark.asyncio
async def test_foreground_returns_result(tmp_path: Path) -> None:
    tool, _, _ = _make_tool(tmp_path, _make_provider("analysis complete"))
    result = await tool.invoke({
        "description": "分析代码",
        "prompt": "分析 src/ 目录",
    })
    assert not result.is_error
    assert "analysis complete" in result.content


# 功能：后台模式应立即返回含 run_id 的消息，不阻塞等待子 agent
# 设计：run_in_background=true 后验证返回消息含 "run_id=" 并且任务注册表已有对应条目
@pytest.mark.asyncio
async def test_background_returns_run_id(tmp_path: Path) -> None:
    tool, registry, _ = _make_tool(tmp_path)
    result = await tool.invoke({
        "description": "后台任务",
        "prompt": "做点事",
        "run_in_background": True,
    })
    assert not result.is_error
    assert "run_id=" in result.content
    # extract run_id from message
    run_id = result.content.split("run_id=")[1].split(".")[0]
    assert registry.get(run_id) is not None


# 功能：后台任务未完成时 agent_result 应返回 "still running"
# 设计：用 Event 阻塞 provider.chat，在未等待任务完成时查询 agent_result
@pytest.mark.asyncio
async def test_agent_result_pending(tmp_path: Path) -> None:
    event = asyncio.Event()

    async def slow_chat(*args: Any, **kwargs: Any) -> LlmResponse:
        await event.wait()
        return LlmResponse(
            stop_reason="end_turn",
            tool_calls=[],
            text="done",
            usage=UsageStats(0, 0, 0, 0, 0.0),
        )

    provider = MagicMock()
    provider.chat = slow_chat

    tool, registry, _ = _make_tool(tmp_path, provider)
    spawn_result = await tool.invoke({
        "description": "slow task",
        "prompt": "do something slow",
        "run_in_background": True,
    })
    run_id = spawn_result.content.split("run_id=")[1].split(".")[0]

    result_tool = AgentResultTool(registry)
    result = await result_tool.invoke({"run_id": run_id, "wait_seconds": 0})
    assert result.content == "still running"
    assert not result.is_error

    event.set()
    await asyncio.sleep(0.05)


# 功能：后台任务完成后 agent_result 应返回子 agent 的最终文本
# 设计：等待后台任务 task 完成后调用 agent_result，断言返回内容与 provider 结果一致
@pytest.mark.asyncio
async def test_agent_result_done(tmp_path: Path) -> None:
    tool, registry, _ = _make_tool(tmp_path, _make_provider("final answer"))
    spawn_result = await tool.invoke({
        "description": "bg task",
        "prompt": "do it",
        "run_in_background": True,
    })
    run_id = spawn_result.content.split("run_id=")[1].split(".")[0]

    entry = registry.get(run_id)
    assert entry is not None
    task, _ = entry
    await asyncio.wait_for(task, timeout=5.0)

    result_tool = AgentResultTool(registry)
    result = await result_tool.invoke({"run_id": run_id})
    assert not result.is_error
    assert "final answer" in result.content


# 功能：depth=2 时调用 spawn_agent 应返回 is_error=True（嵌套限制）
# 设计：构造 depth=2 的工具，断言 invoke 直接返回错误而不调用 provider
@pytest.mark.asyncio
async def test_nesting_limit(tmp_path: Path) -> None:
    provider = _make_provider()
    tool, _, _ = _make_tool(tmp_path, provider, depth=2)
    result = await tool.invoke({
        "description": "nested",
        "prompt": "do nested work",
    })
    assert result.is_error
    assert "nesting limit" in result.content
    provider.chat.assert_not_called()


# 功能：agent_result 查询不存在的 run_id 应返回 is_error=True
# 设计：空 registry 中查询随机 run_id，验证错误消息含 "Unknown"
@pytest.mark.asyncio
async def test_agent_result_unknown_run_id(tmp_path: Path) -> None:
    registry = BackgroundTaskRegistry()
    tool = AgentResultTool(registry)
    result = await tool.invoke({"run_id": "nonexistent-id"})
    assert result.is_error
    assert "Unknown" in result.content


# 功能：SubagentStartedEvent 应在前台 spawn 时发布到父 bus
# 设计：订阅父 bus 收集所有事件，断言 subagent.started 出现，且 parent_run_id 和 description 正确
@pytest.mark.asyncio
async def test_foreground_publishes_started_event(tmp_path: Path) -> None:
    from kama_claude.core.bus.events import SubagentStartedEvent

    tool, _, bus = _make_tool(tmp_path)
    events: list[Any] = []

    async def _collect(e: Any) -> None:
        events.append(e)

    bus.subscribe(_collect)

    await tool.invoke({
        "description": "test task",
        "prompt": "test prompt",
    })
    started = [e for e in events if isinstance(e, SubagentStartedEvent)]
    assert len(started) == 1
    assert started[0].parent_run_id == "parent-run-01"
    assert started[0].description == "test task"


@pytest.mark.parametrize("role", ["nonexistent-role", "../executor"])
# 功能：未知角色和路径形态角色明确失败，不能退回拥有全部工具的默认 Agent。
# 设计：检查错误结果并断言 Provider 从未调用，排除先执行后才提示配置无效的实现。
async def test_invalid_profile_does_not_fall_back(tmp_path: Path, role: str) -> None:
    provider = _make_provider()
    tool, _, _ = _make_tool(tmp_path, provider)
    result = await tool.invoke({"description": "配置验证", "prompt": "不要执行", "subagent_type": role})
    assert result.is_error and result.error_type == "schema_error"
    provider.chat.assert_not_called()


# 查询在 Core 内等待一次，就能取得随后完成的结果；无需父模型再次轮询。
async def test_agent_result_waits_for_completion(tmp_path: Path) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def chat(*args: Any, **kwargs: Any) -> LlmResponse:
        entered.set()
        await release.wait()
        return LlmResponse(stop_reason="end_turn", text="waited answer")

    provider = _make_provider()
    provider.chat.side_effect = chat
    tool, registry, _ = _make_tool(tmp_path, provider)
    spawned = await tool.invoke({"description": "wait", "prompt": "work", "run_in_background": True})
    run_id = spawned.content.split("run_id=")[1].split(".")[0]
    await asyncio.wait_for(entered.wait(), 2)
    query = asyncio.create_task(AgentResultTool(registry).invoke({"run_id": run_id}))
    try:
        await asyncio.sleep(0)
        assert not query.done()
        release.set()
        result = await asyncio.wait_for(query, 2)
        assert result.content == "waited answer" and not result.is_error
        assert provider.chat.await_count == 1
    finally:
        query.cancel()
        await asyncio.gather(query, return_exceptions=True)
        await registry.cancel_all()


@pytest.mark.parametrize("cancel_query", [False, True])
# 等待到期和取消查询都不能杀死独立后台 Task，之后仍能正常获取结果。
async def test_result_wait_does_not_cancel_child(tmp_path: Path, cancel_query: bool) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def chat(*args: Any, **kwargs: Any) -> LlmResponse:
        entered.set()
        await release.wait()
        return LlmResponse(stop_reason="end_turn", text="later")

    provider = _make_provider()
    provider.chat.side_effect = chat
    tool, registry, _ = _make_tool(tmp_path, provider)
    await tool.invoke({"description": "independent", "prompt": "work", "run_in_background": True})
    child, context = registry.all()[0]
    run_id = context.run_id
    await asyncio.wait_for(entered.wait(), 2)
    query = asyncio.create_task(AgentResultTool(registry).invoke({
        "run_id": run_id, "wait_seconds": 90 if cancel_query else 0.01,
    }))
    try:
        if cancel_query:
            await asyncio.sleep(0)
            query.cancel()
            with pytest.raises(asyncio.CancelledError):
                await query
        else:
            result = await asyncio.wait_for(query, 2)
            assert result.content == "still running"
        assert not child.done() and context.status == "running"
        release.set()
        await asyncio.wait_for(child, 2)
        result = await AgentResultTool(registry).invoke({"run_id": run_id})
        assert result.content == "later" and context.status == "success"
    finally:
        query.cancel()
        await asyncio.gather(query, return_exceptions=True)
        await registry.cancel_all()


@pytest.mark.parametrize("background", [False, True])
# 独立总时限对两种模式都生效，且日志记录 timeout，不能误记成成功或外部取消。
async def test_child_deadline_has_terminal_events(tmp_path: Path, background: bool) -> None:
    import json

    cancelled = asyncio.Event()

    async def never_finishes(*args: Any, **kwargs: Any) -> LlmResponse:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    provider = _make_provider()
    provider.chat.side_effect = never_finishes
    tool, registry, _ = _make_tool(tmp_path, provider, timeout_s=0.02)
    try:
        result = await asyncio.wait_for(tool.invoke({
            "description": "deadline", "prompt": "work", "run_in_background": background,
        }), 2)
        if background:
            run_id = result.content.split("run_id=")[1].split(".")[0]
            entry = registry.get(run_id)
            assert entry is not None
            task, context = entry
            await asyncio.wait_for(task, 2)
            assert not task.cancelled() and context.reason == "timeout"
            result = await AgentResultTool(registry).invoke({"run_id": run_id})
        assert result.is_error and result.error_type == "timeout"
        assert "reason=timeout" in result.content and cancelled.is_set()
        paths = list(tmp_path.glob("*/events.jsonl"))
        assert len(paths) == 1
        events = [json.loads(line) for line in paths[0].read_text("utf-8").splitlines()]
        assert events[-2]["type"] == "run.finished" and events[-2]["reason"] == "timeout"
        assert events[-1]["type"] == "subagent.finished" and events[-1]["status"] == "failed"
    finally:
        await registry.cancel_all()


# 压缩时间尺度复现原来的 120 秒问题：普通工具仍超时，多轮子任务采用自己的时限。
async def test_spawn_uses_own_timeout_but_explicit_override_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.core.llm.types import ToolCallBlock
    from kama_claude.core.tools import invocation
    from kama_claude.core.tools.registry import ToolRegistry

    async def delayed_chat(*args: Any, **kwargs: Any) -> LlmResponse:
        await asyncio.sleep(0.03)
        return LlmResponse(stop_reason="end_turn", text="not cut off")

    provider = _make_provider()
    provider.chat.side_effect = delayed_chat
    tool, _, bus = _make_tool(tmp_path, provider, timeout_s=1)
    tools = ToolRegistry()
    tools.register(tool)
    monkeypatch.setattr(invocation, "_DEFAULT_TIMEOUT", 0.005)
    call = ToolCallBlock("spawn", "spawn_agent", {"description": "long", "prompt": "work"})
    result = await invocation.invoke_tool(tools, call, bus, "parent")
    assert not result.is_error and result.content == "not cut off"
    other = ToolCallBlock("override", "spawn_agent", call.input)
    result = await invocation.invoke_tool(tools, other, bus, "parent", timeout=0.005)
    assert result.is_error and result.error_type == "timeout"


@pytest.mark.parametrize("background", [False, True])
# 子循环有了部分总结，也必须经前台返回/后台查询作为失败结果交回父模型。
async def test_child_partial_summary_remains_a_failed_tool_result(
    tmp_path: Path, background: bool,
) -> None:
    from kama_claude.core.llm.types import ToolCallBlock

    provider = _make_provider()
    provider.chat.side_effect = [
        LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock("try", "unknown", {})]),
        LlmResponse(stop_reason="end_turn", text="只确认了一部分，其余未完成。"),
    ]
    tool, registry, _ = _make_tool(tmp_path, provider, max_steps=1)
    try:
        result = await tool.invoke({
            "description": "partial", "prompt": "work", "run_in_background": background,
        })
        if background:
            run_id = result.content.split("run_id=")[1].split(".")[0]
            result = await asyncio.wait_for(AgentResultTool(registry).invoke({"run_id": run_id}), 2)
        assert result.is_error and result.error_type == "runtime_error"
        assert "reason=exceeded_max_steps" in result.content
        assert "只确认了一部分，其余未完成" in result.content
        assert provider.chat.call_args_list[-1].kwargs["tool_schemas"] == []
    finally:
        await registry.cancel_all()
