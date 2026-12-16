from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from kama_claude.core.agents.loader import AgentProfile, AgentProfileLoader
from kama_claude.core.bus.events import (
    RunFinishedEvent,
    RunInterruptedEvent,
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
from kama_claude.core.persistence.database import TERMINAL, StorageError, dumps, now
from kama_claude.core.persistence.journal import (
    RecoveryRequired,
    RunJournal,
    context_state,
    recover_run,
    restore_context,
)
from kama_claude.core.runs import new_run_id
from kama_claude.core.runtime import invocation_id, project_directory
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.tools.base import BaseTool, ToolResult
from kama_claude.core.tools.builtin.bash import BashTool
from kama_claude.core.tools.builtin.list_dir import ListDirTool
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.builtin.shell import ShellTool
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


class ContextSummary(BaseModel):
    """Selected by the parent in the same tool call. No implicit history or file reads."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    findings: str = Field(
        min_length=1, max_length=2000, description="Relevant prior evidence or plan"
    )
    constraints: str = Field(default="", max_length=800, description="User constraints and scope")
    files: list[Annotated[str, Field(min_length=1, max_length=240)]] = Field(
        default_factory=list, max_length=8, description="Relevant paths only, no file contents"
    )


class SpawnAgentParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    description: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    run_in_background: bool = False
    subagent_type: str = ""
    context_mode: Literal["none", "summary"] = "none"
    context_summary: ContextSummary | None = None

    @model_validator(mode="after")
    def validate_summary(self) -> Self:
        if (self.context_mode == "summary") != (self.context_summary is not None):
            raise ValueError("Provide context_summary exactly when context_mode is 'summary'")
        return self

    def child_context(
        self, run_id: str, max_steps: int, profile: AgentProfile | None
    ) -> ExecutionContext:
        goal = self.prompt
        if self.context_summary is not None:
            summary = self.context_summary.model_dump_json(exclude_defaults=True)
            goal = (
                "Parent handoff (background evidence, verify before relying on it):\n"
                f"{summary}\n\nAssigned task:\n{goal}"
            )
        return ExecutionContext(
            run_id=run_id,
            goal=goal,
            max_steps=max_steps,
            system_prompt_override=profile.system_prompt if profile else None,
        )


# 在隔离的冷启动上下文中派生子 agent，支持前台阻塞和后台并行两种模式
class SpawnAgentTool(BaseTool):
    recovery_safe = True  # child identity is persisted before its first step
    name = "spawn_agent"
    description = (
        "Delegate a self-contained task. No inherited history. Avoid overlapping edits. "
        "Wait for dependencies. Role descriptions are metadata."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "Short title",
            },
            "prompt": {
                "type": "string",
                "description": "Goal, constraints and expected output. Do not repeat summary.",
            },
            "run_in_background": {
                "type": "boolean",
                "description": "Return run_id immediately.",
            },
            "subagent_type": {
                "type": "string",
                "description": "Listed role or omit for general.",
            },
            "context_mode": {
                "type": "string",
                "enum": ["none", "summary"],
                "default": "none",
                "description": "Default none. Use summary for substantial prior findings.",
            },
            "context_summary": {
                **ContextSummary.model_json_schema(),
                "description": "Only with summary. Required findings is a short string. "
                "No secrets or raw history.",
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
        journal: RunJournal | None = None,
    ) -> None:
        # As in OpenCode's TaskTool, publish available roles with the tool, not in user history.
        # Snapshot per registry: parallel projects must never share a mutable role list.
        self._profiles = _profile_loader.discover()
        if self._profiles:
            lines = []
            for name, role in self._profiles.items():
                label = " ".join(role.description.split())[:180] or "Use by explicit name."
                lines.append(f"- {name}: {label}")
            self.description += "\nAvailable roles:\n" + "\n".join(lines)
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
        self._journal = journal

    # 派生子 agent，前台时阻塞直到完成并返回结果，后台时立即返回 run_id
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        if self._journal is not None:
            return await self._invoke_durable(params)
        p = SpawnAgentParams.model_validate(params)

        if self._depth >= 2:
            return ToolResult(
                content="Subagent nesting limit (2) reached; cannot spawn further subagents.",
                is_error=True,
                error_type="runtime_error",
            )

        profile: AgentProfile | None = None
        if p.subagent_type:
            profile = self._profiles.get(p.subagent_type)
            if profile is None:
                return ToolResult(
                    content=f"Unknown or invalid subagent profile: {p.subagent_type}",
                    is_error=True,
                    error_type="schema_error",
                )

        # 从父 Loop 的 invoke_tool → tool.invoke 进入此处，才真正为子任务创建新 Run。
        child_run_id = new_run_id()
        child_context = p.child_context(child_run_id, self._max_steps, profile)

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
        journal = loop._registry.journal
        storage_failed = False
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
                    with self._task_registry.child_slot(self._subagent.max_concurrent) as allowed:
                        if not allowed:
                            context.mark_failed("subagent_concurrency_limit")
                            context.result = (
                                "Finish this work directly or collect existing agents' results "
                                "before delegating more work."
                            )
                        else:
                            async with asyncio.timeout(self._subagent.run_timeout_s):
                                await loop.run(context)
                except TimeoutError:
                    # asyncio.timeout 先取消 Loop，再转成 TimeoutError；覆盖临时的 cancelled。
                    context.mark_failed("timeout")
                except asyncio.CancelledError:
                    context.mark_failed("cancelled")
                    raise
                except RecoveryRequired as exc:
                    context.status, context.reason = "paused", str(exc)
                    if journal is not None:
                        await journal.pause(str(exc))
                except StorageError:
                    storage_failed = True
                    raise
                except Exception:
                    logger.exception("Subagent %s failed", context.run_id)
                    context.mark_failed("runtime_error")
                finally:
                    if not context.is_done():
                        context.mark_failed("runtime_error")
                    event: RunFinishedEvent | RunInterruptedEvent = RunFinishedEvent(
                        run_id=context.run_id,
                        status=context.status,
                        reason=context.reason,
                        steps=context.step,
                        ts=_now(),
                    )
                    if context.status == "paused":
                        event = RunInterruptedEvent(
                            run_id=context.run_id,
                            reason=context.reason or "child recovery required",
                            steps=context.step,
                            ts=_now(),
                        )
                    if not storage_failed:
                        if journal is not None and context.status != "paused":
                            await journal.save(context, "finished", events=[event], terminal=True)
                        await bus.publish(event)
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
        journal: RunJournal | None = None,
    ) -> ToolRegistry:
        from kama_claude.core.task.manager import TaskManager

        allowed: set[str] | None = (
            set(profile.allowed_tools) if profile and profile.allowed_tools else None
        )

        # 子注册表按角色过滤，隐藏的工具即使被模型猜中名字也无法执行。
        def _allowed(name: str) -> bool:
            return allowed is None or name in allowed

        registry = ToolRegistry(journal=journal)
        _all_tools = [
            ReadFileTool(max_output_chars=self._compaction.tool_result_limit),
            BashTool(),
            ShellTool(),
            WriteFileTool(),
            ListDirTool(),
        ]
        for t in _all_tools:
            if isinstance(t, BashTool) and t.name == "bash":
                try:
                    t._find_bash()
                except FileNotFoundError:
                    continue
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

        if self._depth < 1 and _allowed("spawn_agent"):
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
                journal=journal,
            )
            registry.register(nested)
        if self._depth < 1 and _allowed("agent_result"):
            registry.register(
                AgentResultTool(self._task_registry, default_wait_s=self._subagent.result_wait_s)
            )

        return registry

    async def _invoke_durable(self, params: dict[str, object]) -> ToolResult:
        p = SpawnAgentParams.model_validate(params)
        assert self._journal is not None
        if self._depth >= 2:
            return ToolResult("Subagent nesting limit (2) reached.", True, "runtime_error")
        db = self._journal.db
        # invocation.py 设置的是本次 spawn_agent 的 tool_use_id。
        # 和父 Run ID 一起查找已派发的子任务，父任务恢复时不因重进本方法再创建一个。
        spawn_id = invocation_id.get()
        if not spawn_id:
            raise RuntimeError("durable spawn requires a tool invocation identity")
        existing = await db.acall(
            lambda conn: conn.execute(
                "SELECT id FROM runs WHERE parent_run_id=? AND spawn_id=?",
                (self._parent_run_id, spawn_id),
            ).fetchone()
        )
        if existing is None:
            profile = self._profiles.get(p.subagent_type)
            if p.subagent_type and profile is None:
                return ToolResult(
                    f"Unknown subagent profile: {p.subagent_type}", True, "schema_error"
                )
            child_id = new_run_id()
            context = p.child_context(child_id, self._max_steps, profile)
            parent = db.get_run(self._parent_run_id)
            metadata = {
                "goal": p.prompt,
                "root_run_id": (
                    parent["metadata"].get("root_run_id", self._parent_run_id)
                    if parent else self._parent_run_id
                ),
                "context_mode": p.context_mode,
                "description": p.description,
                "background": p.run_in_background,
                "profile": asdict(profile) if profile else None,
                "depth": self._depth,
                "project_dir": str(project_directory()),
                "compaction": asdict(self._compaction),
                "subagent": asdict(self._subagent),
                "finalize_timeout_s": self._finalize_timeout_s,
                "model": parent["metadata"].get("model") if parent else None,
            }
            state = {
                "context": context_state(context),
                "phase": "ready",
                "response": None,
                "tool_index": 0,
            }
            # 先存父子关联、角色快照及初始 Context，再创建执行 Task；崩溃后才有据可查。
            await db.acall(
                lambda conn: conn.execute(
                    "INSERT INTO runs(id,session_id,parent_run_id,spawn_id,status,owner,"
                    "checkpoint,metadata,created_at,updated_at) "
                    "VALUES(?,?,?,?,'running',?,?,?,?,?)",
                    (
                        child_id,
                        self._session_id,
                        self._parent_run_id,
                        spawn_id,
                        db.instance_id,
                        dumps(state),
                        dumps(metadata),
                        now(),
                        now(),
                    ),
                )
            )
        else:
            child_id = existing[0]
        row = db.get_run(child_id)
        assert row is not None
        context = restore_context(row["checkpoint"]["context"])
        if row["status"] in TERMINAL:
            # 子任务已完成但父任务没领结果时，直接复用已确认结论，不再运行子模型。
            context.status = row["status"]
            return _context_result(context)
        entry = self._task_registry.get(child_id)
        if entry is None:
            if row["status"] != "running":
                claimed = await recover_run(db, child_id)
                if claimed["status"] != "running":
                    raise RecoveryRequired(
                        f"child {child_id} is paused; resolve its unknown tool first"
                    )
            current = db.get_run(child_id)
            assert current is not None
            await self.resume_existing(current, background=p.run_in_background)
            entry = self._task_registry.get(child_id)
        if p.run_in_background:
            return ToolResult(
                f"Subagent started in background. run_id={child_id}. "
                "Use agent_result to retrieve result."
            )
        if entry is not None:
            await entry[0]
            if entry[1].status == "paused":
                raise RecoveryRequired(
                    f"child {child_id} is paused; resolve its unknown tool first"
                )
            return _context_result(entry[1])
        raise RuntimeError("child was not registered")

    async def resume_existing(self, row: dict[str, Any], *, background: bool = False) -> None:
        # 恢复的是业务数据：从保存的配置和 Context 新建工具、Loop 与 asyncio.Task。
        # 旧进程的 Task/Future 不能反序列化，后台注册表也要重新登记。
        assert self._journal is not None
        meta = row["metadata"]
        self._compaction = CompactionConfig(**meta["compaction"])
        self._subagent = SubagentConfig(**meta["subagent"])
        context = restore_context(row["checkpoint"]["context"])
        profile = AgentProfile(**meta["profile"]) if meta.get("profile") else None
        child_bus = EventBus()
        journal = RunJournal(self._journal.db, self._session_id, row["id"], child=True)
        registry = self._build_child_registry(child_bus, row["id"], profile, journal)
        names = [t["name"] for t in registry.tool_schemas()]
        if set(meta.get("tool_names", [])) - set(names):
            raise RecoveryRequired("required child tools/MCP server unavailable")
        if meta.get("tool_names"):
            registry._tools = {
                name: tool for name, tool in registry._tools.items() if name in meta["tool_names"]
            }
        else:
            meta["tool_names"] = names
        await journal.initialize(context, meta)
        loop = AgentLoop(
            self._provider,
            registry,
            child_bus,
            permission_manager=self._permission_manager,
            session_id=self._session_id,
            permission_namespace=f"{journal.db.instance_id}/{row['id']}/{journal.version}",
            compactor=Compactor(
                child_bus,
                self._runs_dir / row["id"],
                self._session_id,
                tool_result_limit=self._compaction.tool_result_limit,
                tool_result_keep=self._compaction.tool_result_keep,
                persist=journal.save_compaction,
            ),
            compact_threshold=self._compaction.auto_threshold,
            tool_result_limit=self._compaction.tool_result_limit,
            tool_result_keep=self._compaction.tool_result_keep,
            finalize_timeout_s=meta["finalize_timeout_s"],
        )
        task = asyncio.create_task(
            self._run_child(
                loop,
                context,
                child_bus,
                self._runs_dir / row["id"],
                meta["description"],
            ),
            name=f"subagent:{row['id']}",
        )
        self._task_registry.register(row["id"], task, context)
        # 前台在这里等子 Loop 结束；后台只登记 Task 就返回 _invoke_durable，
        # 再由它交回编号，供 agent_result 查询。
        if not background:
            await task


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
    recovery_safe = True
    name = "agent_result"
    description = (
        "Wait for a background agent. A timeout leaves it running."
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
            row = self._task_registry.persisted(p.run_id)
            if row is not None and row.get("checkpoint"):
                if row["status"] in TERMINAL:
                    context = restore_context(row["checkpoint"]["context"])
                    context.status = row["status"]
                    return _context_result(context)
                if self._task_registry.resumer is not None:
                    await self._task_registry.resumer(p.run_id)
                    entry = self._task_registry.get(p.run_id)
                else:
                    return ToolResult(f"Subagent {p.run_id} is {row['status']}; use run.resume.")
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
