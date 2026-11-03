from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import cast

from kama_claude.core.bus.events import (
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
)
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.tools.base import ToolResult
from kama_claude.core.tools.registry import ToolRegistry

_DEFAULT_TIMEOUT: float = 120.0


def _now() -> str:
    return datetime.now(UTC).isoformat()


# 发布 ToolCallFailedEvent 并返回对应 ToolResult
async def _fail(
    bus: EventBus,
    run_id: str,
    tool_call: ToolCallBlock,
    error_type: str,
    error_message: str,
    elapsed_ms: int,
) -> ToolResult:
    await bus.publish(
        ToolCallFailedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            error_type=error_type,
            error_message=error_message,
            elapsed_ms=elapsed_ms,
            ts=_now(),
        )
    )
    return ToolResult(content=error_message, is_error=True, error_type=error_type)


# 校验参数、限时调用工具并发布事件；普通工具错误转为结果，取消继续传播。
# 调用者是 Core 中的 AgentLoop.run；tool_call 保存模型要求的工具名、参数和调用编号。
# 以 task_create 为例：这里找 TaskCreateTool -> 它调用 TaskManager.create -> 结果回到 Loop。
async def invoke_tool(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    bus: EventBus,
    run_id: str,
    timeout: float = _DEFAULT_TIMEOUT,
) -> ToolResult:
    t0 = time.monotonic()

    await bus.publish(
        ToolCallStartedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            params=dict(tool_call.input),
            ts=_now(),
        )
    )

    def elapsed() -> int:
        return int((time.monotonic() - t0) * 1000)

    # 例如 tool_call.name="task_create"，input={"subject": "读取样例数字"}。
    # 进入 registry.py 的 get()，取回 Runner 预先登记的 TaskCreateTool 对象。
    # 它的 self._manager 已在构造时保存好；这里按名字找到工具，也就能用到那个管理器。
    tool = registry.get(tool_call.name)
    if tool is None:
        return await _fail(
            bus, run_id, tool_call,
            "runtime_error", f"unknown tool: {tool_call.name}", elapsed(),
        )

    # 先看这个工具的必填参数；task_create 要求 subject，缺少就返回错误给 Loop。
    required: list[str] = cast(list[str], tool.input_schema.get("required", []))
    missing = [p for p in required if p not in tool_call.input]
    if missing:
        return await _fail(
            bus, run_id, tool_call,
            "schema_error", f"missing required parameters: {', '.join(missing)}", elapsed(),
        )

    try:
        # tool 的实际类型决定进入哪个 invoke：本例进入 TaskCreateTool.invoke(params)。
        # dict(tool_call.input) 把模型参数复制成字典交给工具；本例 params 含 subject。
        # 在这里等工具完成或超时。工具返回 ToolResult 后，才继续执行下面的代码。
        result = await asyncio.wait_for(tool.invoke(dict(tool_call.input)), timeout=timeout)
        ms = elapsed()
        if result.is_error:
            return await _fail(
                bus, run_id, tool_call,
                result.error_type or "runtime_error", result.content, ms,
            )
        # 先把工具成功事件交给 Bus，供界面通知和运行记录使用。
        # 给模型的工具结果则由下面的 return 交回 Loop，再追加到 messages。
        await bus.publish(
            ToolCallFinishedEvent(
                run_id=run_id,
                tool_use_id=tool_call.id,
                tool_name=tool_call.name,
                elapsed_ms=ms,
                output=result.content,
                ts=_now(),
            )
        )
        # 返回到 loop.py 的 result = await invoke_tool(...)，本函数的一次调用结束。
        return result
    except TimeoutError:
        return await _fail(
            bus, run_id, tool_call,
            "timeout", f"tool timed out after {timeout}s", elapsed(),
        )
    except Exception as exc:
        return await _fail(
            bus, run_id, tool_call,
            "runtime_error", str(exc), elapsed(),
        )
