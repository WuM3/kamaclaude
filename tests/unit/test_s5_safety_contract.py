from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict

from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.tools.base import BaseTool, ToolResult
from kama_claude.core.tools.invocation import invoke_tool
from kama_claude.core.tools.registry import ToolRegistry


class _Params(BaseModel):
    model_config = ConfigDict(extra="ignore")
    count: int = 2


class _RecordingTool(BaseTool):
    name = "record"
    description = "Records the actual parameters passed to a tool"
    input_schema: dict[str, object] = {"type": "object", "properties": {}}
    params_model = _Params
    retry_safe = True

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        self.calls.append(params)
        return ToolResult(content="recorded")


def _registry(tool: BaseTool) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(tool)
    return registry


# 功能：审批展示与实际执行使用同一份校验结果，默认值、类型转换和忽略额外字段都生效。
# 设计：不在工具中重复校验，直接记录收到的参数，暴露统一入口丢弃校验结果的问题。
@pytest.mark.parametrize("raw,expected", [({}, {"count": 2}), ({"count": "3", "extra": 1}, {"count": 3})])
async def test_approval_and_execution_share_validated_params(
    raw: dict[str, Any], expected: dict[str, object],
) -> None:
    tool = _RecordingTool()
    manager = PermissionManager()
    bus = EventBus()
    approved: list[dict[str, object]] = []

    async def approve(event: BaseModel) -> None:
        if getattr(event, "type", "") == "permission.requested":
            approved.append(getattr(event, "params"))
            manager.respond("call-1", "allow_once")

    bus.subscribe(approve)
    result = await invoke_tool(
        _registry(tool), ToolCallBlock(id="call-1", name=tool.name, input=raw), bus, "run-1",
        permission_manager=manager, session_id="session-1",
    )
    assert not result.is_error
    assert approved == tool.calls == [expected]


# 功能：无效参数在审批前返回 schema_error，不打扰用户，也不执行工具。
async def test_invalid_params_do_not_request_permission() -> None:
    tool = _RecordingTool()
    bus = EventBus()
    events: list[str] = []

    async def collect(event: BaseModel) -> None:
        events.append(str(getattr(event, "type")))

    bus.subscribe(collect)
    result = await invoke_tool(
        _registry(tool), ToolCallBlock(id="call-1", name=tool.name, input={"count": "bad"}),
        bus, "run-1", permission_manager=PermissionManager(timeout_s=0.01),
    )
    assert result.error_type == "schema_error"
    assert "permission.requested" not in events
    assert tool.calls == []


# 功能：审批超时保持 timeout 分类，发出结束审批的事件，工具执行次数为零。
async def test_approval_timeout_is_not_user_denial() -> None:
    tool = _RecordingTool()
    manager = PermissionManager(timeout_s=0.01)
    bus = EventBus()
    events: list[BaseModel] = []

    async def collect(event: BaseModel) -> None:
        events.append(event)

    bus.subscribe(collect)
    result = await invoke_tool(
        _registry(tool), ToolCallBlock(id="call-1", name=tool.name, input={}), bus, "run-1",
        permission_manager=manager,
    )
    assert result.error_type == "timeout"
    assert tool.calls == []
    assert manager._pending == {}
    denied = [event for event in events if getattr(event, "type") == "permission.denied"]
    assert len(denied) == 1 and getattr(denied[0], "decision") == "timeout"
    failures = [event for event in events if getattr(event, "type") == "tool.call_failed"]
    assert len(failures) == 1 and getattr(failures[0], "will_retry") is False


# 功能：同一 run 的同一调用 ID 只执行一次；新 run 即使复用该 ID 也能正常执行。
async def test_duplicate_call_reuses_result_but_new_run_does_not() -> None:
    tool = _RecordingTool()
    registry = _registry(tool)
    call = ToolCallBlock(id="call-1", name=tool.name, input={})
    first = await invoke_tool(registry, call, EventBus(), "run-1")
    second = await invoke_tool(registry, call, EventBus(), "run-1")
    assert second is first
    assert len(tool.calls) == 1
    await invoke_tool(registry, call, EventBus(), "run-2")
    assert len(tool.calls) == 2


# 功能：重复请求同时到达时也共用一次执行；同一个 ID 偷换参数时返回 schema_error。
async def test_concurrent_duplicates_and_conflicting_arguments() -> None:
    tool = _RecordingTool()
    registry = _registry(tool)
    call = ToolCallBlock(id="call-1", name=tool.name, input={"count": 1})
    first, second = await asyncio.gather(
        invoke_tool(registry, call, EventBus(), "run-1"),
        invoke_tool(registry, call, EventBus(), "run-1"),
    )
    assert first is second
    assert tool.calls == [{"count": 1}]
    conflict = await invoke_tool(
        registry, ToolCallBlock(id="call-1", name=tool.name, input={"count": 5}),
        EventBus(), "run-1",
    )
    assert conflict.error_type == "schema_error"
    assert tool.calls == [{"count": 1}]


# 功能：已成功执行的工具，不能因为发布完成事件失败而重复执行。
async def test_observer_failure_does_not_repeat_successful_tool() -> None:
    tool = _RecordingTool()
    registry = _registry(tool)
    bus = EventBus()

    async def broken_observer(event: BaseModel) -> None:
        if getattr(event, "type", "") == "tool.call_finished":
            raise RuntimeError("recorder failed")

    bus.subscribe(broken_observer)
    call = ToolCallBlock(id="call-1", name=tool.name, input={})
    for _ in range(2):
        with pytest.raises(RuntimeError, match="recorder failed"):
            await invoke_tool(registry, call, bus, "run-1")
    assert len(tool.calls) == 1


# 功能：发生部分副作用后再失败的工具，默认不自动重做；相同请求也不重复应用副作用。
async def test_side_effecting_tool_does_not_retry() -> None:
    class AppendTool(_RecordingTool):
        retry_safe = False

        async def invoke(self, params: dict[str, object]) -> ToolResult:
            self.calls.append(params)
            raise RuntimeError("failed after append")

    tool = AppendTool()
    registry = _registry(tool)
    call = ToolCallBlock(id="call-1", name=tool.name, input={})
    for _ in range(2):
        result = await invoke_tool(registry, call, EventBus(), "run-1")
        assert result.error_type == "runtime_error"
    assert len(tool.calls) == 1


# 功能：取消 run 时取消正在执行的工具；幂等缓存不能使工具脱离 run 在后台继续运行。
async def test_cancelled_invocation_cancels_tool() -> None:
    entered, cancelled = asyncio.Event(), asyncio.Event()

    class WaitingTool(_RecordingTool):
        async def invoke(self, params: dict[str, object]) -> ToolResult:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            return ToolResult(content="unreachable")

    task = asyncio.create_task(invoke_tool(
        _registry(WaitingTool()), ToolCallBlock(id="call-1", name="record", input={}),
        EventBus(), "run-1",
    ))
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
