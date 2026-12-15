from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.loop import AgentLoop
from kama_claude.core.tools.base import BaseTool, ToolResult
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.registry import ToolRegistry

# --- stubs -------------------------------------------------------------------


class _MockProvider:
    """Returns canned responses in order; raises exc immediately if given."""

    def __init__(
        self,
        responses: list[LlmResponse],
        exc: BaseException | None = None,
    ) -> None:
        self._responses = iter(responses)
        self._exc = exc

    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        if self._exc is not None:
            raise self._exc
        return next(self._responses)


class _EchoTool(BaseTool):
    name = "echo"
    description = "Echoes msg"
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {"msg": {"type": "string"}},
        "required": ["msg"],
    }

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        return ToolResult(content=str(params["msg"]))


class _FailTool(BaseTool):
    name = "fail"
    description = "Always raises"
    input_schema: dict[str, object] = {"type": "object", "properties": {}, "required": []}

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        raise RuntimeError("tool error")


# --- helpers -----------------------------------------------------------------


def _ctx(max_steps: int = 5) -> ExecutionContext:
    return ExecutionContext(run_id="r1", goal="test goal", max_steps=max_steps)


def _tc(name: str = "echo", inp: dict[str, object] | None = None, uid: str = "t1") -> ToolCallBlock:
    return ToolCallBlock(id=uid, name=name, input=inp or {"msg": "hi"})


def _make_loop(
    provider: _MockProvider,
    registry: ToolRegistry | None = None,
    bus: EventBus | None = None,
) -> tuple[AgentLoop, EventBus]:
    b = bus or EventBus()
    return AgentLoop(provider, registry or ToolRegistry(), b), b  # type: ignore[arg-type]


async def _events(bus: EventBus) -> list[BaseModel]:
    collected: list[BaseModel] = []

    async def _h(e: BaseModel) -> None:
        collected.append(e)

    bus.subscribe(_h)
    return collected


# --- tests -------------------------------------------------------------------


# 功能：验证 LLM 返回 end_turn 时 loop 将 context 标记为 success
# 设计：单步 provider 直接返回 end_turn，最简正常路径，确认 loop 的基本终止逻辑
async def test_end_turn_marks_success() -> None:
    provider = _MockProvider([LlmResponse(stop_reason="end_turn", text="done")])
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "success"
    assert ctx.step == 1


# 功能：验证达到 max_steps 时 loop 以 exceeded_max_steps 原因将 context 标记为 failed
# 设计：设置 max_steps=2 + 无限 tool_use provider，同时验证 step 数量和失败原因，确认计数器与终止逻辑联动正确
async def test_max_steps_marks_failed() -> None:
    tc = _tc("unknown", {})
    provider = _MockProvider([LlmResponse(stop_reason="tool_use", tool_calls=[tc])] * 10)
    loop, _ = _make_loop(provider)
    ctx = _ctx(max_steps=2)
    await loop.run(ctx)
    assert ctx.status == "failed"
    assert ctx.reason == "exceeded_max_steps"
    assert ctx.step == 2


# 真实工具结果进入收尾请求；总结写入持久化回调，但业务失败状态不能被 end_turn 改写。
async def test_exhausted_budget_summarizes_existing_results_without_tools() -> None:
    provider = AsyncMock()
    provider.chat.side_effect = [
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc(inp={"msg": "已确认的证据"})]),
        LlmResponse(stop_reason="end_turn", text="已确认一项，另外两项尚未验证。"),
    ]
    tools = ToolRegistry()
    tools.register(_EchoTool())
    tools.register(ReadFileTool())
    persisted = []
    bus = EventBus()
    events = await _events(bus)
    context = _ctx(max_steps=1)
    await AgentLoop(provider, tools, bus, on_messages=persisted.extend).run(context)
    assert context.status == "failed" and context.reason == "exceeded_max_steps"
    assert context.step == 1 and provider.chat.await_count == 2
    final_call = provider.chat.call_args_list[-1].kwargs
    assert final_call["tool_schemas"] == []
    first_system = provider.chat.call_args_list[0].kwargs["system"]
    assert "next_offset" in first_system and "write_file" not in first_system
    assert "next_offset" not in final_call["system"]
    assert "已确认的证据" in final_call["messages"][0]["content"]
    assert len(final_call["messages"]) == 1
    assert "Budget is nearly exhausted" in provider.chat.call_args_list[0].kwargs["system"]
    assert "本次任务未完成" in context.result and "尚未验证" in context.result
    assert persisted[-1] == context.messages[-1]
    assert persisted[-1]["content"][0]["text"] == context.result
    assert [e.type for e in events].count("step.started") == 1
    assert [e.type for e in events].count("step.finished") == 1
    assert any(e.type == "llm.token" and "本次任务未完成" in e.token for e in events)


async def test_natural_answer_at_last_step_succeeds_without_extra_summary() -> None:
    provider = AsyncMock()
    provider.chat.return_value = LlmResponse(stop_reason="end_turn", text="完整回答")
    context = _ctx(max_steps=1)
    await AgentLoop(provider, ToolRegistry(), EventBus()).run(context)
    assert context.status == "success" and context.result == "完整回答"
    assert provider.chat.await_count == 1


@pytest.mark.parametrize("failure", ["timeout", "exception", "tool_call", "empty"])
# 收尾模型仍要调用工具、超时或异常时不能继续工作，也不能破坏原失败原因和历史配对。
async def test_budget_summary_failure_is_bounded_and_does_not_execute_tools(failure: str) -> None:
    provider = AsyncMock()
    calls = 0

    async def chat(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return LlmResponse(stop_reason="tool_use", tool_calls=[_tc()])
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "exception":
            raise RuntimeError("summary failed")
        if failure == "tool_call":
            return LlmResponse(stop_reason="tool_use", tool_calls=[_tc(uid="must-not-run")])
        return LlmResponse(stop_reason="end_turn", text="  \n")

    provider.chat.side_effect = chat
    tools = ToolRegistry()
    tool = _EchoTool()
    tool.invoke = AsyncMock(wraps=tool.invoke)
    tools.register(tool)
    context = _ctx(max_steps=1)
    await asyncio.wait_for(AgentLoop(
        provider, tools, EventBus(), finalize_timeout_s=0.01,
    ).run(context), 2)
    assert calls == 2 and tool.invoke.await_count == 1
    assert context.reason == "exceeded_max_steps" and context.status == "failed"
    assert "未能生成阶段总结" in context.result
    assert "must-not-run" not in str(context.messages)


# 功能：验证"调工具 → end_turn"的两步路径最终标记为 success
# 设计：provider 返回 [tool_use, end_turn] 序列，注册真实 EchoTool，覆盖最常见的正常工作路径
async def test_tool_use_then_end_turn_marks_success() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc()]),
        LlmResponse(stop_reason="end_turn", text="summary"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "success"
    assert ctx.step == 2


# 功能：验证工具结果按 Anthropic 格式（tool_result user 消息）追加到消息历史
# 设计：检查 messages[2]（tool_result 所在位置），断言 tool_use_id 和 content，确认 loop 正确调用了 context.add_tool_result
async def test_tool_result_appended_to_context() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc(inp={"msg": "hello"})]),
        LlmResponse(stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    # messages: [goal, assistant(tool_use), user(tool_result), assistant(end_turn)]
    tool_result_msg = ctx.messages[2]
    assert tool_result_msg["role"] == "user"
    block = tool_result_msg["content"][0]  # type: ignore[index]
    assert block["tool_use_id"] == "t1"
    assert block["content"] == "hello"


# 功能：验证工具失败时 loop 不终止，而是将错误追加上下文让 LLM 重新决策
# 设计：工具始终 raise + provider 第二步返回 end_turn，确认 loop 最终到达 success；这是 agent 区别于普通脚本的核心特性
async def test_tool_failure_loop_continues_to_success() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc("fail", {})]),
        LlmResponse(stop_reason="end_turn", text="handled error"),
    ])
    registry = ToolRegistry()
    registry.register(_FailTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "success"
    assert ctx.step == 2


# 功能：验证工具失败的错误信息以 is_error=True 追加进上下文，让 LLM 能感知工具调用失败
# 设计：检查 tool_result block 中的 is_error 标记，与 test_tool_failure_loop_continues_to_success 互补
async def test_tool_failure_result_is_error_in_context() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc("fail", {})]),
        LlmResponse(stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(_FailTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx()
    await loop.run(ctx)
    tool_result_msg = ctx.messages[2]
    block = tool_result_msg["content"][0]  # type: ignore[index]
    assert block.get("is_error") is True


# 功能：验证收到 CancelledError 时 loop 将 context 标记为 cancelled 后继续上抛 CancelledError
# 设计：用 pytest.raises 捕获 CancelledError，同时检查 context.status，确认优雅退出行为：先记录状态，再传播取消信号
async def test_cancelled_error_marks_failed_and_reraises() -> None:
    provider = _MockProvider([], exc=asyncio.CancelledError())
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    with pytest.raises(asyncio.CancelledError):
        await loop.run(ctx)
    assert ctx.status == "failed"
    assert ctx.reason == "cancelled"


# 功能：验证 LLM 调用异常被捕获并标记为 llm_error，不向上传播
# 设计：provider 抛 RuntimeError，确认 loop 不崩溃、context 状态为 failed/llm_error，异常被正确吸收
async def test_llm_api_error_marks_failed() -> None:
    provider = _MockProvider([], exc=RuntimeError("api error"))
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    await loop.run(ctx)
    assert ctx.status == "failed"
    assert ctx.reason == "llm_error"


@pytest.mark.parametrize("oversized", ["goal", "system", "tools"])
async def test_preflight_rejects_irreducible_request_before_model_call(
    oversized: str,
) -> None:
    provider = _MockProvider([])
    provider.input_token_limit = 1_000
    chat = AsyncMock()
    provider.chat = chat
    material = "超长内容" * 500
    context = ExecutionContext(
        "r1", material if oversized == "goal" else "本轮问题", 5,
        global_context=material if oversized == "system" else "",
    )
    registry = ToolRegistry()
    if oversized == "tools":
        tool = _EchoTool()
        tool.description = material
        registry.register(tool)

    await AgentLoop(provider, registry, EventBus()).run(context)

    chat.assert_not_called()
    assert context.reason == "context_budget_exceeded"
    assert context.messages == [{"role": "user", "content": context.goal}]


@pytest.mark.parametrize("cancelled", [False, True])
async def test_failed_step_still_publishes_finished(cancelled: bool) -> None:
    error = asyncio.CancelledError() if cancelled else RuntimeError("api error")
    provider = _MockProvider([], exc=error)
    loop, bus = _make_loop(provider)
    events = await _events(bus)
    ctx = _ctx()

    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await loop.run(ctx)
    else:
        await loop.run(ctx)

    assert [e.type for e in events] == ["step.started", "step.finished"]  # type: ignore[attr-defined]


async def test_step_started_and_finished_events_published() -> None:
    bus = EventBus()
    events = await _events(bus)
    provider = _MockProvider([LlmResponse(stop_reason="end_turn")])
    loop, _ = _make_loop(provider, bus=bus)
    ctx = _ctx()
    await loop.run(ctx)
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "step.started" in types
    assert "step.finished" in types


# 功能：验证多步执行后 step 计数器正确累积到步数总量
# 设计：三步序列 [tool_use, tool_use, end_turn]，确认 step==3，排除计数器初始化错误或某步未递增的情况
async def test_step_counter_increments_across_steps() -> None:
    provider = _MockProvider([
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc()]),
        LlmResponse(stop_reason="tool_use", tool_calls=[_tc()]),
        LlmResponse(stop_reason="end_turn"),
    ])
    registry = ToolRegistry()
    registry.register(_EchoTool())
    loop, _ = _make_loop(provider, registry)
    ctx = _ctx(max_steps=10)
    await loop.run(ctx)
    assert ctx.step == 3
    assert ctx.status == "success"


# 功能：验证 LLM 文本响应以正确的 content block 格式追加到消息历史
# 设计：检查 messages[1] 的 role 和 content block 结构，确认 loop 构造的 assistant 消息符合 Anthropic 格式
async def test_assistant_message_blocks_added_to_context() -> None:
    provider = _MockProvider([LlmResponse(stop_reason="end_turn", text="answer")])
    loop, _ = _make_loop(provider)
    ctx = _ctx()
    await loop.run(ctx)
    assistant_msg = ctx.messages[1]
    assert assistant_msg["role"] == "assistant"
    blocks = assistant_msg["content"]
    assert blocks[0]["type"] == "text"  # type: ignore[index]
    assert blocks[0]["text"] == "answer"  # type: ignore[index]
