from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError

from kama_claude.core.bus.events import (
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
)
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.persistence.database import RecoveryRequired, StorageError
from kama_claude.core.runtime import invocation_id
from kama_claude.core.tools.base import RETIRED_NOTE_TOOL, ToolResult
from kama_claude.core.tools.errors import RateLimitedError
from kama_claude.core.tools.registry import ToolCallConflictError, ToolRegistry

if TYPE_CHECKING:
    from kama_claude.core.permissions.manager import PermissionManager

_DEFAULT_TIMEOUT: float = 120.0
_MAX_RETRIES: int = 2
_RETRY_BASE_S: float = 2.0  # backoff base; tests can monkeypatch to 0
_RETRYABLE: frozenset[str] = frozenset({"runtime_error", "rate_limited"})


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


# 发布 ToolCallFailedEvent 并返回对应 ToolResult
async def _fail(
    bus: EventBus,
    run_id: str,
    tool_call: ToolCallBlock,
    error_class: str,
    error_message: str,
    elapsed_ms: int,
    *,
    attempt: int = 1,
) -> ToolResult:
    await bus.publish(
        ToolCallFailedEvent(
            run_id=run_id,
            tool_use_id=tool_call.id,
            tool_name=tool_call.name,
            error_class=error_class,
            error_message=error_message,
            elapsed_ms=elapsed_ms,
            attempt=attempt,
            ts=_now(),
        )
    )
    return ToolResult(content=error_message, is_error=True, error_type=error_class)


# 校验参数、审批权限并限时执行工具；普通失败按类别重试，取消仍向上传播。
# 调用者是 Core 中的 AgentLoop.run，工具对象由 Runner 预先登记到 Registry。
async def invoke_tool(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    bus: EventBus,
    run_id: str,
    timeout: float | None = None,
    *,
    permission_manager: PermissionManager | None = None,
    session_id: str = "",
    permission_namespace: str = "",
) -> ToolResult:
    try:
        if registry.journal is not None:
            # Loop 传入的模型工具请求先与 SQLite 核对身份；有确认结果就直接交回 Loop。
            # 这层处理跨重启复用，下面 invoke_once 处理同一进程中的 Task/结果复用。
            tool = registry.get(tool_call.name)
            try:
                previous = await registry.journal.previous(
                    tool_call,
                    safe=bool(tool and tool.recovery_safe),
                )
            except ValueError as exc:
                raise ToolCallConflictError(str(exc)) from exc
            if previous is not None:
                return previous
        event_bus = _ResultEventBuffer(bus, registry, tool_call.id) if registry.journal else bus
        return await registry.invoke_once(
            run_id,
            tool_call,
            lambda: _invoke_tool(
                registry,
                tool_call,
                event_bus,
                run_id,
                timeout,
                permission_manager=permission_manager,
                session_id=session_id,
                permission_namespace=permission_namespace,
            ),
        )
    except ToolCallConflictError as exc:
        return await _fail(bus, run_id, tool_call, "schema_error", str(exc), 0)


class _ResultEventBuffer(EventBus):
    def __init__(self, bus: EventBus, registry: ToolRegistry, tool_id: str) -> None:
        self.bus, self.registry, self.tool_id = bus, registry, tool_id

    async def publish(self, event: Any) -> None:
        # 开始、审批和重试事件可直接通知；最终结果先留在 Registry，
        # 由 Loop 连同 ToolResult 和恢复点提交，避免界面先显示“完成”而数据库没记住。
        if isinstance(event, ToolCallFinishedEvent) or (
            isinstance(event, ToolCallFailedEvent) and not event.will_retry
        ):
            self.registry.result_events.setdefault(self.tool_id, []).append(event)
        else:
            await self.bus.publish(event)


# 同一逻辑调用只进入一次；内部的重试仍使用原来的调用 ID 和已经批准的参数。
async def _invoke_tool(
    registry: ToolRegistry,
    tool_call: ToolCallBlock,
    bus: EventBus,
    run_id: str,
    timeout: float | None,
    *,
    permission_manager: PermissionManager | None,
    session_id: str,
    permission_namespace: str,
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

    # 计算从工具请求进入到当前时刻的总耗时
    def elapsed() -> int:
        return int((time.monotonic() - t0) * 1000)

    # 从注册表取回实际工具对象，例如 TaskCreateTool 内部持有本轮 TaskManager。
    # S7 例：tool_call.name="spawn_agent"，这里得到 Runner 保存的 SpawnAgentTool，还没创建子任务。
    tool = registry.get(tool_call.name)
    if tool_call.name == RETIRED_NOTE_TOOL:
        return await _fail(
            bus, run_id, tool_call, "runtime_error",
            "note_save 已退役。请在聊天回复中保留本轮需要继续使用的信息。",
            elapsed(),
        )
    if tool is None:
        return await _fail(
            bus,
            run_id,
            tool_call,
            "runtime_error",
            f"unknown tool: {tool_call.name}",
            elapsed(),
        )

    # 显式传入的 timeout 优先；否则采用工具声明或普通工具的 120 秒。
    # spawn_agent 内部另有限制整个子 Loop 的时限，外层留出记录结束事件的时间。
    execution_timeout = timeout if timeout is not None else tool.execution_timeout_s
    if execution_timeout is None:
        execution_timeout = _DEFAULT_TIMEOUT

    # 先看这个工具的必填参数；task_create 要求 subject，缺少就返回错误给 Loop。
    # spawn_agent 要求 description、prompt；这一关只看键是否存在，空文本等留给下一关检查。
    required: list[str] = cast(list[str], tool.input_schema.get("required", []))
    missing = [p for p in required if p not in tool_call.input]
    if missing:
        return await _fail(
            bus,
            run_id,
            tool_call,
            "schema_error",
            f"missing required parameters: {', '.join(missing)}",
            elapsed(),
        )

    params = dict(tool_call.input)
    if tool.params_model is not None:
        try:
            # model_validate 返回校验后的模型：补默认值、转换合法类型、忽略多余字段。
            # 审批和执行都用它导出的同一份参数，避免“用户批准的”和“工具执行的”不一致。
            # spawn_agent 使用 SpawnAgentParams；若没传 run_in_background，这里会补 False。
            params = tool.params_model.model_validate(params).model_dump()
        except ValidationError as exc:
            return await _fail(
                bus,
                run_id,
                tool_call,
                "schema_error",
                str(exc),
                elapsed(),
            )

    if permission_manager is not None:
        # 子 Agent 的模型可能复用 tool_use_id；审批令牌按子 Run 隔离，历史中的模型 ID 保持原样。
        approval_id = (
            f"{permission_namespace}/{tool_call.id}" if permission_namespace else tool_call.id
        )

        # 将审批请求发布到总线，交给真实 IPC、界面和事件记录器
        async def _emit_permission(raw: dict[str, Any]) -> None:
            await bus.publish(PermissionRequestedEvent(**raw, run_id=run_id))

        # 上面只是定义回调；check_and_wait 需要询问用户时才调用它，并等待 TUI 返回审批决定。
        # 本次审批通过前，不会进入下方 tool.invoke；自动允许时则无需显示卡片。
        allowed, decision = await permission_manager.check_and_wait(
            tool_use_id=approval_id,
            tool_name=tool_call.name,
            params=params,
            session_id=session_id,
            event_emitter=_emit_permission,
        )
        if allowed:
            # 允许：需要时发布批准通知，然后继续向下执行；事件只是记录/展示这次决定。
            if decision not in ("auto_allow",):
                await bus.publish(
                    PermissionGrantedEvent(
                        run_id=run_id,
                        tool_use_id=approval_id,
                        decision=decision,
                        ts=_now(),
                    )
                )
        else:
            # 拒绝或审批超时：生成失败 ToolResult 返回父 Loop，直接跳过工具执行。
            if decision != "auto_deny":
                await bus.publish(
                    PermissionDeniedEvent(
                        run_id=run_id,
                        tool_use_id=approval_id,
                        decision=decision,
                        ts=_now(),
                    )
                )
            if decision == "timeout":
                return await _fail(
                    bus,
                    run_id,
                    tool_call,
                    "timeout",
                    "Permission approval timed out; the tool was not executed.",
                    elapsed(),
                )
            return await _fail(
                bus,
                run_id,
                tool_call,
                "permission_denied",
                "Permission denied by user. You may not execute this command. "
                "Try an alternative approach or ask the user what to do.",
                elapsed(),
            )

    if registry.journal is not None:
        # 必须先确认 executing 落库，再进入真实工具；崩溃后据此判断是否可能已有副作用。
        await registry.journal.executing(tool_call)

    for attempt in range(1, _MAX_RETRIES + 2):
        error_class: str | None = None
        error_message: str | None = None

        try:
            # 到这里才实际执行已批准的工具；等待的是该工具 invoke 的返回值，并限制执行时间。
            # 本例实际进入 SpawnAgentTool.invoke；前台返回子任务结果，后台返回启动信息和编号。
            # shell 对应 ShellTool，沿用 BashTool.invoke，再转到 ShellTool._start_process。
            token = invocation_id.set(tool_call.id)
            try:
                result = await asyncio.wait_for(
                    tool.invoke(dict(params)), timeout=execution_timeout
                )
            finally:
                invocation_id.reset(token)
        except (StorageError, RecoveryRequired):
            raise
        except RateLimitedError as exc:
            error_class = "rate_limited"
            error_message = str(exc)
        except TimeoutError:
            return await _fail(
                bus,
                run_id,
                tool_call,
                "timeout",
                f"tool timed out after {execution_timeout}s",
                elapsed(),
                attempt=attempt,
            )
        except Exception as exc:
            error_class = "runtime_error"
            error_message = str(exc)
        else:
            if result.outcome_unknown and registry.journal is not None:
                # 如 MCP 请求已发出但连接断开，不能把“没收到结果”当作“没执行”。
                # 交给 Runner 暂停 Run，等待 Pause / Abandon / Replay 决策。
                await registry.journal.unknown(tool_call)
                raise RecoveryRequired(
                    f"unknown result: {tool_call.name} ({tool_call.id}); transport lost"
                )
            if result.is_error:
                error_class = result.error_type or "runtime_error"
                error_message = result.content
            else:
                # 发布事件不是执行工具的一部分。记录器或界面发送失败时，不能重做已成功的操作。
                await bus.publish(
                    ToolCallFinishedEvent(
                        run_id=run_id,
                        tool_use_id=tool_call.id,
                        tool_name=tool_call.name,
                        elapsed_ms=elapsed(),
                        output=result.content,
                        ts=_now(),
                    )
                )
                return result

        assert error_class is not None and error_message is not None
        ms = elapsed()

        if tool.retry_safe and error_class in _RETRYABLE and attempt <= _MAX_RETRIES:
            await bus.publish(
                ToolCallFailedEvent(
                    run_id=run_id,
                    tool_use_id=tool_call.id,
                    tool_name=tool_call.name,
                    error_class=error_class,
                    error_message=error_message,
                    elapsed_ms=ms,
                    attempt=attempt,
                    will_retry=True,
                    ts=_now(),
                )
            )
            await asyncio.sleep(_RETRY_BASE_S * (2 ** (attempt - 1)))
            continue

        return await _fail(
            bus,
            run_id,
            tool_call,
            error_class,
            error_message,
            ms,
            attempt=attempt,
        )

    # unreachable, but keeps mypy happy
    return ToolResult(content="internal error", is_error=True, error_type="runtime_error")
