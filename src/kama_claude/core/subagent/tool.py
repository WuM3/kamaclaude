from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from kama_claude.core.agents.loader import AgentProfile, AgentProfileLoader
from kama_claude.core.bus.events import (
    RunFinishedEvent,
    RunStartedEvent,
    SubagentFinishedEvent,
    SubagentStartedEvent,
)
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.config import CompactionConfig, SubagentConfig
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.events.writer import EventWriter
from kama_claude.core.loop import AgentLoop
from kama_claude.core.runs import new_run_id
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.tools.base import BaseTool, ToolResult
from kama_claude.core.tools.builtin.bash import BashTool
from kama_claude.core.tools.builtin.list_dir import ListDirTool
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.builtin.task_create import TaskCreateTool
from kama_claude.core.tools.builtin.task_get import TaskGetTool
from kama_claude.core.tools.builtin.task_list import TaskListTool
from kama_claude.core.tools.builtin.task_update import TaskUpdateTool
from kama_claude.core.tools.builtin.write_file import WriteFileTool
from kama_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from kama_claude.core.llm.base import LLMProvider
    from kama_claude.core.permissions.manager import PermissionManager

_profile_loader = AgentProfileLoader()
logger = logging.getLogger(__name__)


# 返回当前 UTC 时间，供父子事件与日志使用。
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SpawnAgentParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    description: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    run_in_background: bool = False
    subagent_type: str = ""


# 在隔离的冷启动上下文中派生子 agent，支持前台阻塞和后台并行两种模式
class SpawnAgentTool(BaseTool):
    name = "spawn_agent"
    description = (
        "Spawn an isolated sub-agent to handle a self-contained sub-task. "
        "The sub-agent starts with a clean context containing only the provided prompt — "
        "it does not inherit the current conversation history. "
        "Use foreground mode when the next step needs the result. "
        "Use run_in_background=true for independent parallel work; retrieve it with agent_result."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "3-5 word task description shown in progress display",
            },
            "prompt": {
                "type": "string",
                "description": (
                    "Complete task description including all context the sub-agent needs. "
                    "The sub-agent cannot see the parent conversation, so be explicit."
                ),
            },
            "run_in_background": {
                "type": "boolean",
                "description": "When true, returns a run_id immediately; agent_result can wait for it.",  # noqa: E501
            },
            "subagent_type": {
                "type": "string",
                "description": "Agent role profile (planner/executor/reviewer). Leave empty for default.",  # noqa: E501
            },
        },
        "required": ["description", "prompt"],
    }
    params_model = SpawnAgentParams

    # 构造 SpawnAgentTool；depth=0 表示根 agent，最大允许嵌套深度为 2
    def __init__(
        self,
        provider: LLMProvider,
        parent_bus: EventBus,
        parent_run_id: str,
        permission_manager: PermissionManager | None,
        max_steps: int,
        task_registry: BackgroundTaskRegistry,
        runs_dir: Path,
        session_id: str,
        depth: int = 0,
        *,
        compaction_config: CompactionConfig | None = None,
        subagent_config: SubagentConfig | None = None,
        finalize_timeout_s: float = 60.0,
        mcp_tools: list[BaseTool] | None = None,
    ) -> None:
        self._provider = provider
        self._parent_bus = parent_bus
        self._parent_run_id = parent_run_id
        self._permission_manager = permission_manager
        self._max_steps = max_steps
        self._task_registry = task_registry
        self._runs_dir = runs_dir
        self._session_id = session_id
        self._depth = depth
        self._compaction = compaction_config or CompactionConfig()
        self._subagent = subagent_config or SubagentConfig()
        self._finalize_timeout_s = finalize_timeout_s
        # 子 Loop 自己计时并写结束事件；外层工具超时多留 10 秒收尾，避免仍被 120 秒切断。
        self.execution_timeout_s = self._subagent.run_timeout_s + 10.0
        self._mcp_tools = mcp_tools or []

    # 派生子 agent，前台时阻塞直到完成并返回结果，后台时立即返回 run_id
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = SpawnAgentParams.model_validate(params)

        if self._depth >= 2:
            return ToolResult(
                content="Subagent nesting limit (2) reached; cannot spawn further subagents.",
                is_error=True,
                error_type="runtime_error",
            )

        profile: AgentProfile | None = None
        if p.subagent_type:
            profile = _profile_loader.load(p.subagent_type)
            if profile is None:
                return ToolResult(
                    content=f"Unknown or invalid subagent profile: {p.subagent_type}",
                    is_error=True,
                    error_type="schema_error",
                )

        # 从父 Loop 的 invoke_tool → tool.invoke 进入此处，才真正为子任务创建新 Run。
        child_run_id = new_run_id()
        # 子 messages 初始只有 p.prompt，角色 system 来自 profile；父历史没有自动复制过来。
        child_context = ExecutionContext(
            run_id=child_run_id,
            goal=p.prompt,
            max_steps=self._max_steps,
            system_prompt_override=profile.system_prompt if profile else None,
        )

        child_bus = EventBus()

        child_run_path = self._runs_dir / child_run_id
        child_registry = self._build_child_registry(child_bus, child_run_id, profile)
        # 另建 Loop 管自己的 Context 和工具表；复用 Provider 不等于复用父 messages。
        child_loop = AgentLoop(
            self._provider,
            child_registry,
            child_bus,
            permission_manager=self._permission_manager,
            session_id=self._session_id,
            permission_namespace=child_run_id,
            compactor=Compactor(
                child_bus,
                child_run_path,
                self._session_id,
                tool_result_limit=self._compaction.tool_result_limit,
                tool_result_keep=self._compaction.tool_result_keep,
            ),
            compact_threshold=self._compaction.auto_threshold,
            tool_result_limit=self._compaction.tool_result_limit,
            tool_result_keep=self._compaction.tool_result_keep,
            finalize_timeout_s=self._finalize_timeout_s,
        )

        if p.run_in_background:
            # 后台：把 _run_child 安排为独立 Task，先保存 Task/Context，再把启动编号交回父 Loop。
            # 不等子任务最终文字，所以父模型可继续安排其他工作；之后需用 agent_result 取结果。
            task: asyncio.Task[None] = asyncio.create_task(
                self._run_child(
                    child_loop, child_context, child_bus, child_run_path, p.description
                ),
                name=f"subagent:{child_run_id}",
            )
            self._task_registry.register(child_run_id, task, child_context)
            return ToolResult(
                content=(
                    f"Subagent started in background. run_id={child_run_id}. "
                    f"Use agent_result(run_id='{child_run_id}') to retrieve result."
                )
            )

        # 前台：这次 spawn_agent 必须等子任务完成，才能给父 Loop 的 result 返回最终文字。
        # 等待只挂起当前调用；事件循环仍可处理子进度、网络响应和 TUI 审批。
        await self._run_child(
            child_loop,
            child_context,
            child_bus,
            child_run_path,
            p.description,
        )
        # 取子 Context 的业务结果并包装成 ToolResult，沿 invoke_tool 返回到父 Loop 的 result 变量。
        return _context_result(child_context)

    # 为前台和后台子任务统一写日志、桥接事件，并在失败或取消时发布结束事件。
    async def _run_child(
        self,
        loop: AgentLoop,
        context: ExecutionContext,
        bus: EventBus,
        run_path: Path,
        description: str,
    ) -> None:
        # 先桥接再落盘，日志与 IPC 使用最外层总线分配的同一序号。
        async def bridge(event: BaseModel) -> None:
            await self._parent_bus.publish(event)

        bus.subscribe(bridge)
        try:
            async with EventWriter(run_path / "events.jsonl", run_id=context.run_id) as writer:
                writer.subscribe(bus)
                await bus.publish(
                    SubagentStartedEvent(
                        run_id=context.run_id,
                        parent_run_id=self._parent_run_id,
                        description=description,
                        ts=_now(),
                    )
                )
                await bus.publish(
                    RunStartedEvent(
                        run_id=context.run_id,
                        goal=context.goal,
                        ts=_now(),
                    )
                )
                try:
                    # 参数名在这里变成 loop/context，但实参仍是上面传入的 child_loop/child_context。
                    # 子循环结束后先在此收尾，再回 invoke；不会直接回到父 Runner。
                    # 前台和后台都走这里。时限包含模型等待、工具执行、权限审批和最终总结。
                    async with asyncio.timeout(self._subagent.run_timeout_s):
                        await loop.run(context)
                except TimeoutError:
                    # asyncio.timeout 先取消 Loop，再转成 TimeoutError；覆盖临时的 cancelled。
                    context.mark_failed("timeout")
                except asyncio.CancelledError:
                    context.mark_failed("cancelled")
                    raise
                except Exception:
                    logger.exception("Subagent %s failed", context.run_id)
                    context.mark_failed("runtime_error")
                finally:
                    if not context.is_done():
                        context.mark_failed("runtime_error")
                    await bus.publish(
                        RunFinishedEvent(
                            run_id=context.run_id,
                            status=context.status,
                            reason=context.reason,
                            steps=context.step,
                            ts=_now(),
                        )
                    )
                    await bus.publish(
                        SubagentFinishedEvent(
                            run_id=context.run_id,
                            parent_run_id=self._parent_run_id,
                            status=context.status,
                            ts=_now(),
                        )
                    )
        finally:
            bus.unsubscribe(bridge)

    # 构造子 registry；基于角色配置过滤工具，深度允许时注册嵌套 SpawnAgentTool
    def _build_child_registry(
        self,
        child_bus: EventBus,
        child_run_id: str,
        profile: AgentProfile | None,
    ) -> ToolRegistry:
        from kama_claude.core.task.manager import TaskManager

        allowed: set[str] | None = (
            set(profile.allowed_tools) if profile and profile.allowed_tools else None
        )

        # 子注册表按角色过滤，隐藏的工具即使被模型猜中名字也无法执行。
        def _allowed(name: str) -> bool:
            return allowed is None or name in allowed

        registry = ToolRegistry()
        _all_tools = [
            ReadFileTool(max_output_chars=self._compaction.tool_result_limit),
            BashTool(),
            WriteFileTool(),
            ListDirTool(),
        ]
        for t in _all_tools:
            if _allowed(t.name):
                registry.register(t)
        for mcp_tool in self._mcp_tools:
            if _allowed(mcp_tool.name):
                registry.register(mcp_tool)

        child_task_manager = TaskManager(self._runs_dir / child_run_id / ".tasks")
        for t in [
            TaskCreateTool(child_task_manager),
            TaskUpdateTool(child_task_manager),
            TaskListTool(child_task_manager),
            TaskGetTool(child_task_manager),
        ]:
            if _allowed(t.name):
                registry.register(t)

        if self._depth < 1:
            nested = SpawnAgentTool(
                provider=self._provider,
                parent_bus=child_bus,
                parent_run_id=child_run_id,
                permission_manager=self._permission_manager,
                max_steps=self._max_steps,
                task_registry=self._task_registry,
                runs_dir=self._runs_dir,
                session_id=self._session_id,
                depth=self._depth + 1,
                compaction_config=self._compaction,
                subagent_config=self._subagent,
                finalize_timeout_s=self._finalize_timeout_s,
                mcp_tools=self._mcp_tools,
            )
            if _allowed("spawn_agent"):
                registry.register(nested)
            if _allowed("agent_result"):
                registry.register(AgentResultTool(
                    self._task_registry, default_wait_s=self._subagent.result_wait_s
                ))

        return registry


class AgentResultParams(BaseModel):
    run_id: str = Field(min_length=1)
    wait_seconds: float | None = Field(default=None, ge=0, le=90, allow_inf_nan=False)


# 前台返回与后台查询共用业务状态判断，避免协程正常退出掩盖模型失败。
def _context_result(context: ExecutionContext) -> ToolResult:
    if context.status == "success":
        return ToolResult(content=context.result or "Subagent completed with no text result.")
    return ToolResult(
        content=(
            f"Subagent failed (status={context.status}, reason={context.reason})"
            + (f"\nPartial result:\n{context.result}" if context.result else "")
        ),
        is_error=True,
        error_type="timeout" if context.reason == "timeout" else "runtime_error",
    )


# 查询后台 subagent 的执行状态和最终结果
class AgentResultTool(BaseTool):
    name = "agent_result"
    description = (
        "Retrieve the result of a background sub-agent previously started with spawn_agent. "
        "Waits inside Core for up to the configured default (60s by default), without extra model "
        "calls. Returns 'still running' if pending. Use wait_seconds=0 for a quick poll. "
        "A query timeout does not cancel the sub-agent."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "run_id": {
                "type": "string",
                "description": "The run_id returned by spawn_agent(run_in_background=true)",
            },
            "wait_seconds": {
                "type": "number",
                "minimum": 0,
                "maximum": 90,
                "description": "Seconds to wait (0 polls immediately; omitted uses config).",
            },
        },
        "required": ["run_id"],
    }
    params_model = AgentResultParams

    # 初始化，持有共享的后台任务注册表
    def __init__(
        self, task_registry: BackgroundTaskRegistry, *, default_wait_s: float = 60.0
    ) -> None:
        self._task_registry = task_registry
        self._default_wait_s = default_wait_s

    # 查询指定 run_id 的后台任务状态，返回结果或错误
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        p = AgentResultParams.model_validate(params)
        entry = self._task_registry.get(p.run_id)
        if entry is None:
            return ToolResult(
                content=f"Unknown run_id: {p.run_id}. Only background subagents can be queried.",
                is_error=True,
                error_type="runtime_error",
            )
        task, context = entry
        # 此处 context 是注册表保存的子 Context。等候发生在 Core，不会反复消耗父模型步数。
        wait_seconds = self._default_wait_s if p.wait_seconds is None else p.wait_seconds
        if not task.done() and wait_seconds > 0:
            # asyncio.wait 不会在等待超时或查询被取消时连带取消子任务；不要 wait_for(task)。
            await asyncio.wait({task}, timeout=wait_seconds)
        if not task.done():
            return ToolResult(content="still running")
        if task.cancelled():
            return ToolResult(
                content="Subagent was cancelled.", is_error=True, error_type="runtime_error"
            )
        exc = task.exception()
        if exc is not None:
            return ToolResult(
                content=f"Subagent raised an exception: {exc}",
                is_error=True,
                error_type="runtime_error",
            )
        return _context_result(context)
