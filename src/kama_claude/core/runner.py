from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from kama_claude.core.bus.events import RunFinishedEvent, RunStartedEvent
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.config import KamaConfig
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus, EventHandler
from kama_claude.core.events.writer import EventWriter
from kama_claude.core.llm.base import LLMProvider
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.loop import AgentLoop
from kama_claude.core.mcp.server import McpServerManager
from kama_claude.core.memory.loader import load_context_file
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.runs import RUNS_DIR, new_run_id
from kama_claude.core.session.model import Session
from kama_claude.core.session.store import SessionStore
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import AgentResultTool, SpawnAgentTool
from kama_claude.core.task.manager import TaskManager
from kama_claude.core.tools.builtin import (
    BashTool,
    ListDirTool,
    NoteSaveTool,
    ReadFileTool,
    TaskCreateTool,
    TaskGetTool,
    TaskListTool,
    TaskUpdateTool,
    WriteFileTool,
)
from kama_claude.core.tools.registry import ToolRegistry
from kama_claude.core.trace.provider import TracingProvider
from kama_claude.core.trace.writer import TraceWriter

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class RunOutcome:
    status: str
    result: str
    reason: str | None


class AgentRunner:
    # 组装所有运行时依赖，准备执行一次完整的 agent run
    def __init__(
        self,
        config: KamaConfig,
        *,
        bus: EventBus | None = None,
        provider: LLMProvider | None = None,
        extra_handlers: list[EventHandler] | None = None,
        runs_dir: Path | None = None,
        trace: TraceWriter | None = None,
        permission_manager: PermissionManager | None = None,
        mcp_manager: McpServerManager | None = None,
    ) -> None:
        self._config = config
        self._bus = bus
        self._provider = provider
        self._extra_handlers: list[EventHandler] = extra_handlers or []
        self._runs_dir = runs_dir or RUNS_DIR
        self._trace = trace
        self._permission_manager = permission_manager
        self._mcp_manager = mcp_manager
        self._task_registry = BackgroundTaskRegistry()

    # 注册内置、子 Agent 和 MCP 工具，同一次运行共享任务卡管理器和白名单。
    def _build_registry(
        self,
        task_manager: TaskManager,
        *,
        session: Session | None = None,
        store: SessionStore | None = None,
        run_id: str | None = None,
        provider: LLMProvider | None = None,
        bus: EventBus | None = None,
        child_runs_dir: Path | None = None,
        session_id: str = "",
        tool_whitelist: list[str] | None = None,
    ) -> ToolRegistry:
        allowed: set[str] | None = set(tool_whitelist) if tool_whitelist else None

        def _ok(name: str) -> bool:
            return allowed is None or name in allowed

        registry = ToolRegistry()
        for t in [
            ReadFileTool(max_output_chars=self._config.compaction.tool_result_limit),
            BashTool(), WriteFileTool(), ListDirTool(),
        ]:
            if _ok(t.name):
                registry.register(t)
        for t in [
            TaskCreateTool(task_manager),
            TaskUpdateTool(task_manager),
            TaskListTool(task_manager),
            TaskGetTool(task_manager),
        ]:
            if _ok(t.name):
                registry.register(t)
        if (
            session is not None
            and session.mode == "chat"
            and store is not None
            and run_id is not None
        ):
            note_tool = NoteSaveTool(store, session.id, run_id)
            if _ok(note_tool.name):
                registry.register(note_tool)
        if provider is not None and bus is not None and run_id is not None:
            runs_dir = child_runs_dir or self._runs_dir
            if _ok("spawn_agent"):
                # 保存“创建子任务的工具”到 registry；此刻没有子 Run，模型调用它的 invoke 才创建。
                registry.register(
                    SpawnAgentTool(
                        provider=provider,
                        parent_bus=bus,
                        parent_run_id=run_id,
                        permission_manager=self._permission_manager,
                        max_steps=self._config.agent.max_steps,
                        task_registry=self._task_registry,
                        runs_dir=runs_dir,
                        session_id=session_id,
                        depth=0,
                        compaction_config=self._config.compaction,
                        subagent_config=self._config.subagent,
                        finalize_timeout_s=self._config.agent.finalize_timeout_s,
                        mcp_tools=list(self._mcp_manager.get_tools())
                        if self._mcp_manager is not None
                        else None,
                    )
                )
            if _ok("agent_result"):
                registry.register(AgentResultTool(
                    self._task_registry, default_wait_s=self._config.subagent.result_wait_s
                ))
        if self._mcp_manager is not None:
            for mcp_tool in self._mcp_manager.get_tools():
                if _ok(mcp_tool.name):
                    registry.register(mcp_tool)
        return registry

    # 返回 S3 的最终文字摘要，同时保留 run 返回完整上下文的既有接口
    async def run_and_capture(
        self,
        goal: str,
        *,
        run_id: str | None = None,
        session: Session | None = None,
        store: SessionStore | None = None,
        system_prompt_override: str | None = None,
        tool_whitelist: list[str] | None = None,
        background_tasks: BackgroundTaskRegistry | None = None,
        skill_name: str | None = None,
        skill_arguments: str = "",
    ) -> RunOutcome:
        # 本方法负责把完整上下文整理成运行结果；读历史、准备工具都在下面的 run() 中。
        context = await self.run(
            goal,
            run_id=run_id,
            session=session,
            store=store,
            system_prompt_override=system_prompt_override,
            tool_whitelist=tool_whitelist,
            background_tasks=background_tasks,
            skill_name=skill_name,
            skill_arguments=skill_arguments,
        )
        return RunOutcome(status=context.status, result=context.result, reason=context.reason)

    # 执行一次 Agent 任务，复用可选的事件总线和运行编号，并保证结束事件落盘
    async def run(
        self,
        goal: str,
        *,
        run_id: str | None = None,
        session: Session | None = None,
        store: SessionStore | None = None,
        system_prompt_override: str | None = None,
        tool_whitelist: list[str] | None = None,
        background_tasks: BackgroundTaskRegistry | None = None,
        skill_name: str | None = None,
        skill_arguments: str = "",
    ) -> ExecutionContext:
        if (session is None) != (store is None):
            raise ValueError("session and store must be supplied together")
        self._task_registry = background_tasks or BackgroundTaskRegistry()
        run_id = run_id or new_run_id()
        if session is not None and store is not None:
            run_path = store.runs_dir(session.id) / run_id
            # Manager 已先写入本轮 user 消息，所以 history 含“旧记录 + 当前这条问题”。
            # 这里不要再把 goal 追加一次。notes 是本轮开始时的快照，下一轮才重新读文件。
            history = store.read_messages(
                session.id,
                limit=self._config.compaction.tool_result_limit,
                keep=self._config.compaction.tool_result_keep,
                truncate=False,
            )
            notes = store.read_notes(session.id)
        else:
            run_path = self._runs_dir / run_id
            history, notes = [], ""
        run_path.mkdir(parents=True, exist_ok=True)

        bus = self._bus if self._bus is not None else EventBus()
        for h in self._extra_handlers:
            bus.subscribe(h)

        # 本例是父 Context：messages 来自会话历史，system 的协调者说明来自展开后的 Skill。
        # 子 Context 会稍后在 SpawnAgentTool.invoke 内另建，不会把这个父对象改成子对象。
        context = ExecutionContext(
            run_id=run_id,
            goal=goal,
            max_steps=self._config.agent.max_steps,
            prefill_messages=history,
            session_notes=notes,
            system_prompt_override=system_prompt_override,
            global_context=load_context_file(
                Path(os.environ.get("KAMA_GLOBAL_CONTEXT_FILE", "~/.kama/context.md")).expanduser()
            ),
            project_context=load_context_file(Path(".kama/context.md")),
        )
        on_messages = (
            # partial 先填好会话 ID 和 Run ID，返回一个待调用的函数，此刻还没写入消息。
            # Loop 之后调用 on_messages(new_messages)，才会进入同一个 Store 的 append_messages。
            partial(store.append_messages, session.id, run_id=run_id)
            if session is not None and store is not None
            else None
        )

        async with EventWriter(run_path / "events.jsonl", run_id=run_id) as writer:
            writer.subscribe(bus)
            await bus.publish(RunStartedEvent(run_id=run_id, goal=goal, ts=_now()))
            if skill_name is not None:
                from kama_claude.core.bus.events import SkillInvokedEvent

                # 通知 Writer/Broadcaster 等“本轮用了哪个 Skill”；模板早已展开，此事件不启动子任务。
                await bus.publish(
                    SkillInvokedEvent(
                        skill_name=skill_name,
                        arguments=skill_arguments,
                        run_id=run_id,
                        ts=_now(),
                    )
                )

            cancelled = False
            try:
                provider: LLMProvider = self._provider or AnthropicProvider(
                    self._config.llm.default_model
                )
                if self._trace is not None:
                    provider = TracingProvider(
                        provider,
                        self._trace,
                        include_payload=self._config.trace.include_llm_payload,
                    )
                # 创建本次 Run 的任务管理器，再交给 _build_registry 中的任务工具。
                # 例如 run_path=runs/r1，则任务卡由它保存到 runs/r1/.tasks/。
                # 接着把登记好工具的 registry 交给 Loop，后面才能按名字取回工具对象。
                # /orchestrate 的五个工具名在这里过滤候选对象，成为父模型可见的工具清单。
                registry = self._build_registry(
                    # 任务卡仍按 Run 保存，每轮新建管理器；跨轮共享的是消息和 notes。
                    TaskManager(run_path / ".tasks"),
                    session=session,
                    store=store,
                    run_id=run_id,
                    provider=provider,
                    bus=bus,
                    child_runs_dir=store.runs_dir(session.id)
                    if session is not None and store is not None
                    else self._runs_dir,
                    session_id=session.id if session is not None else "",
                    tool_whitelist=tool_whitelist,
                )
                loop = AgentLoop(
                    provider,
                    registry,
                    bus,
                    on_messages=on_messages,
                    permission_manager=self._permission_manager,
                    session_id=session.id if session is not None else "",
                    compactor=Compactor(
                        bus,
                        store.session_dir(session.id)
                        if session is not None and store is not None
                        else run_path,
                        session.id if session is not None else "",
                        tool_result_limit=self._config.compaction.tool_result_limit,
                        tool_result_keep=self._config.compaction.tool_result_keep,
                    ),
                    compact_threshold=self._config.compaction.auto_threshold,
                    tool_result_limit=self._config.compaction.tool_result_limit,
                    tool_result_keep=self._config.compaction.tool_result_keep,
                    finalize_timeout_s=self._config.agent.finalize_timeout_s,
                )
                # 把注册表交给 AgentLoop，后续每轮按工具名称取出已有对象调用。

                # 这是父 Loop 接收父 Context；中途子任务结束只会回到父 Loop 的 invoke_tool 等待点。
                # 要等父模型最终答复、父 Loop 结束，Runner 才从本行继续执行收尾。
                await loop.run(context)

            except asyncio.CancelledError:
                cancelled = True
                await self._task_registry.cancel_all()
                if not context.is_done():
                    context.mark_failed("cancelled")
            except SystemExit as exc:
                logger.error("Agent configuration failed: %s", exc)
                context.mark_failed("config_error")
            except Exception:
                logger.exception("Agent loop failed")
                context.mark_failed("runtime_error")
            finally:
                await bus.publish(
                    RunFinishedEvent(
                        run_id=run_id,
                        status=context.status,
                        reason=context.reason,
                        steps=context.step,
                        ts=_now(),
                    )
                )
                if background_tasks is None:
                    # 独立 Runner 没有会话托管后台任务，退出前必须收走它们。
                    await self._task_registry.cancel_all()

        if cancelled:
            raise asyncio.CancelledError()
        return context
