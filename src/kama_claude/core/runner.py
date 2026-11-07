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
from kama_claude.core.memory.loader import load_context_file
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.runs import RUNS_DIR, new_run_id
from kama_claude.core.session.model import Session
from kama_claude.core.session.store import SessionStore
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
    ) -> None:
        self._config = config
        self._bus = bus
        self._provider = provider
        self._extra_handlers: list[EventHandler] = extra_handlers or []
        self._runs_dir = runs_dir or RUNS_DIR
        self._trace = trace
        self._permission_manager = permission_manager

    # 注册八种内置工具；同一次运行的任务工具共享 TaskManager
    def _build_registry(
        self, task_manager: TaskManager, *, session: Session | None = None,
        store: SessionStore | None = None, run_id: str | None = None,
    ) -> ToolRegistry:
        # 这里发生在 Loop 开始之前：先创建工具对象，再登记“工具名 -> 对象”。
        # task_manager 来自下面 run() 创建的本次运行目录，四个任务工具共享它。
        registry = ToolRegistry()
        registry.register(ReadFileTool())
        registry.register(BashTool())
        registry.register(WriteFileTool())
        registry.register(ListDirTool())
        # TaskCreateTool(task_manager) 会执行它的 __init__，把管理器存入 self._manager。
        # register 只保存这个工具对象；此时还没有执行它的 invoke()、没有创建任务卡。
        registry.register(TaskCreateTool(task_manager))
        registry.register(TaskUpdateTool(task_manager))
        registry.register(TaskListTool(task_manager))
        registry.register(TaskGetTool(task_manager))
        # kama run 也有 Session，但 mode 是 one_shot；只有可继续聊天的会话提供笔记工具。
        if (
            session is not None and session.mode == "chat"
            and store is not None and run_id is not None
        ):
            registry.register(NoteSaveTool(store, session.id, run_id))
        return registry

    # 返回 S3 的最终文字摘要，同时保留 run 返回完整上下文的既有接口
    async def run_and_capture(
        self, goal: str, *, run_id: str | None = None,
        session: Session | None = None, store: SessionStore | None = None,
    ) -> RunOutcome:
        # 本方法负责把完整上下文整理成运行结果；读历史、准备工具都在下面的 run() 中。
        context = await self.run(goal, run_id=run_id, session=session, store=store)
        return RunOutcome(status=context.status, result=context.result, reason=context.reason)

    # 执行一次 Agent 任务，复用可选的事件总线和运行编号，并保证结束事件落盘
    async def run(
        self, goal: str, *, run_id: str | None = None,
        session: Session | None = None, store: SessionStore | None = None,
    ) -> ExecutionContext:
        if (session is None) != (store is None):
            raise ValueError("session and store must be supplied together")
        run_id = run_id or new_run_id()
        if session is not None and store is not None:
            run_path = store.runs_dir(session.id) / run_id
            # Manager 已先写入本轮 user 消息，所以 history 含“旧记录 + 当前这条问题”。
            # 这里不要再把 goal 追加一次。notes 是本轮开始时的快照，下一轮才重新读文件。
            history = store.read_messages(
                session.id, limit=self._config.compaction.tool_result_limit,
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

        context = ExecutionContext(
            run_id=run_id,
            goal=goal,
            max_steps=self._config.agent.max_steps,
            prefill_messages=history,
            session_notes=notes,
            global_context=load_context_file(Path(
                os.environ.get("KAMA_GLOBAL_CONTEXT_FILE", "~/.kama/context.md")
            ).expanduser()),
            project_context=load_context_file(Path(".kama/context.md")),
        )
        on_messages = (
            # partial 先填好会话 ID 和 Run ID，返回一个待调用的函数，此刻还没写入消息。
            # Loop 之后调用 on_messages(new_messages)，才会进入同一个 Store 的 append_messages。
            partial(store.append_messages, session.id, run_id=run_id)
            if session is not None and store is not None else None
        )

        async with EventWriter(run_path / "events.jsonl", run_id=run_id) as writer:
            writer.subscribe(bus)
            await bus.publish(RunStartedEvent(run_id=run_id, goal=goal, ts=_now()))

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
                registry = self._build_registry(
                    # 任务卡仍按 Run 保存，每轮新建管理器；跨轮共享的是消息和 notes。
                    TaskManager(run_path / ".tasks"),
                    session=session, store=store, run_id=run_id,
                )
                loop = AgentLoop(
                    provider, registry, bus, on_messages=on_messages,
                    permission_manager=self._permission_manager,
                    session_id=session.id if session is not None else "",
                    compactor=Compactor(
                        bus, store.session_dir(session.id)
                        if session is not None and store is not None else run_path,
                        session.id if session is not None else "",
                        tool_result_limit=self._config.compaction.tool_result_limit,
                        tool_result_keep=self._config.compaction.tool_result_keep,
                    ),
                    compact_threshold=self._config.compaction.auto_threshold,
                    tool_result_limit=self._config.compaction.tool_result_limit,
                    tool_result_keep=self._config.compaction.tool_result_keep,
                )
                # 把注册表交给 AgentLoop，后续每轮按工具名称取出已有对象调用。

                await loop.run(context)

            except asyncio.CancelledError:
                cancelled = True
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

        if cancelled:
            raise asyncio.CancelledError()
        return context
