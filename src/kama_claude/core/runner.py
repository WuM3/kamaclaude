from __future__ import annotations

import asyncio
import logging
import os
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from kama_claude.core.bus.events import (
    LlmTokenEvent,
    RunFinishedEvent,
    RunInterruptedEvent,
    RunStartedEvent,
)
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.config import KamaConfig
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus, EventHandler
from kama_claude.core.events.writer import EventWriter
from kama_claude.core.llm.base import LLMProvider
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.loop import AgentLoop
from kama_claude.core.mcp.server import McpServerManager
from kama_claude.core.memory.intent import explicit_fact
from kama_claude.core.memory.loader import load_context_file
from kama_claude.core.memory.project import ProjectMemoryStore
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.persistence.database import StorageError
from kama_claude.core.persistence.journal import (
    RecoveryRequired,
    RunJournal,
    recover_run,
    restore_context,
)
from kama_claude.core.runs import RUNS_DIR, new_run_id
from kama_claude.core.runtime import execution_directory, project_path
from kama_claude.core.session.model import Session
from kama_claude.core.session.store import SessionStore
from kama_claude.core.skills.loader import SkillLoader
from kama_claude.core.subagent.budget import BudgetedProvider
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import AgentResultTool, SpawnAgentTool
from kama_claude.core.task.manager import TaskManager
from kama_claude.core.tools.base import RETIRED_NOTE_TOOL
from kama_claude.core.tools.builtin import (
    BashTool,
    ListDirTool,
    ReadFileTool,
    ShellTool,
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
        self._config = deepcopy(config)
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
        journal: RunJournal | None = None,
    ) -> ToolRegistry:
        allowed: set[str] | None = set(tool_whitelist) if tool_whitelist is not None else None

        def _ok(name: str) -> bool:
            return allowed is None or name in allowed

        # 把 Runner 已创建的 Journal 交给工具表，供 Loop 和 invoke_tool 共用；这里没有让模型选择。
        registry = ToolRegistry(journal=journal)
        if journal is not None and session is not None and store is not None:

            async def resume_background(child_id: str) -> None:
                row = journal.db.get_run(child_id)
                if row is None or row["session_id"] != session.id:
                    raise RecoveryRequired("child does not belong to this Session")
                claimed = await recover_run(journal.db, child_id)
                if claimed["status"] != "running":
                    raise RecoveryRequired(
                        f"child {child_id} is paused; resolve its unknown tool first"
                    )
                await self.resume_child(row, session, store, self._task_registry, background=True)

            self._task_registry.resumer = resume_background
        for t in [
            ReadFileTool(max_output_chars=self._config.compaction.tool_result_limit),
            BashTool(),
            ShellTool(),
            WriteFileTool(),
            ListDirTool(),
        ]:
            if isinstance(t, BashTool) and t.name == "bash":
                try:
                    t._find_bash()
                except FileNotFoundError:
                    continue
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
            provider is not None and bus is not None and run_id is not None
            and self._config.subagent.max_concurrent != 0
        ):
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
                        journal=journal,
                    )
                )
            if _ok("agent_result"):
                registry.register(
                    AgentResultTool(
                        self._task_registry, default_wait_s=self._config.subagent.result_wait_s
                    )
                )
        if self._mcp_manager is not None:
            for mcp_tool in self._mcp_manager.get_tools():
                if _ok(mcp_tool.name):
                    registry.register(mcp_tool)
        return registry

    async def resume_child(
        self,
        row: dict[str, object],
        session: Session,
        store: SessionStore,
        tasks: BackgroundTaskRegistry,
        *,
        background: bool = False,
    ) -> None:
        assert store.db is not None
        saved = store.db.get_run(str(row["id"]))
        assert saved is not None
        meta = saved["metadata"]
        provider: LLMProvider = self._provider or AnthropicProvider(
            meta.get("model") or self._config.llm.default_model
        )
        if (limit := meta["subagent"].get("max_total_tokens")) is not None:
            provider = BudgetedProvider(provider, meta["root_run_id"], limit, store.db)
        parent = RunJournal(store.db, session.id, str(saved["parent_run_id"]))
        tool = SpawnAgentTool(
            provider,
            self._bus or EventBus(),
            str(saved["parent_run_id"]),
            self._permission_manager,
            saved["checkpoint"]["context"]["max_steps"],
            tasks,
            store.runs_dir(session.id),
            session.id,
            depth=meta["depth"],
            journal=parent,
            mcp_tools=list(self._mcp_manager.get_tools()) if self._mcp_manager else [],
        )
        token = execution_directory.set(Path(session.project_dir))
        try:
            await tool.resume_existing(saved, background=background)
        finally:
            execution_directory.reset(token)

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
        resume: bool = False,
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
            resume=resume,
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
        resume: bool = False,
    ) -> ExecutionContext:
        directory = Path(session.project_dir) if session is not None else Path.cwd()
        if not directory.is_dir():
            raise RecoveryRequired("the Session project directory no longer exists")
        directory_token = execution_directory.set(directory)
        try:
            return await self._run_in_directory(
                goal,
                run_id=run_id,
                session=session,
                store=store,
                system_prompt_override=system_prompt_override,
                tool_whitelist=tool_whitelist,
                background_tasks=background_tasks,
                skill_name=skill_name,
                skill_arguments=skill_arguments,
                resume=resume,
            )
        finally:
            execution_directory.reset(directory_token)

    async def _run_in_directory(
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
        resume: bool = False,
    ) -> ExecutionContext:
        if (session is None) != (store is None):
            raise ValueError("session and store must be supplied together")
        self._task_registry = background_tasks or BackgroundTaskRegistry()
        run_id = run_id or new_run_id()
        # 正常 Core 传入带 SQLite 的 Store，自动为本 Run 建 Journal；用户不需要手动开启它。
        journal = (
            RunJournal(store.db, session.id, run_id)
            if store is not None and store.db is not None and session is not None
            else None
        )
        saved_run = (
            store.db.get_run(run_id)
            if journal is not None and store is not None and store.db
            else None
        )
        metadata = saved_run["metadata"] if resume and saved_run else {}
        if resume:
            # 恢复沿用原 Run 保存的工具范围和压缩配置，不能被当前配置悄悄改变。
            tool_whitelist = metadata.get("tool_names", metadata.get("tool_whitelist"))
            from kama_claude.core.config import CompactionConfig, SubagentConfig

            self._config.compaction = CompactionConfig(**metadata.get("compaction", {}))
            self._config.subagent = SubagentConfig(**metadata.get("subagent", {}))
        explicit = None
        if (
            session is not None and session.mode == "chat" and journal is not None
            and skill_name is None and (not resume or metadata.get("explicit_project_memory"))
        ):
            explicit = explicit_fact(goal)
        if session is not None and store is not None:
            run_path = store.runs_dir(session.id) / run_id
            # Manager 已先写入本轮 user 消息，所以 history 含“旧记录 + 当前这条问题”。
            # 这里不要再把 goal 追加一次。
            # 数据库只读 active=1 的消息，可能包含摘要；下面再放进本次 context.messages。
            history = await store.async_call(
                "read_messages",
                session.id,
                limit=self._config.compaction.tool_result_limit,
                keep=self._config.compaction.tool_result_keep,
                truncate=False,
            )
        else:
            run_path = self._runs_dir / run_id
            history = []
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
            system_prompt_override=system_prompt_override,
            global_context=load_context_file(
                Path(os.environ.get("KAMA_GLOBAL_CONTEXT_FILE", "~/.kama/context.md")).expanduser()
            ),
            project_context=load_context_file(project_path(".kama/context.md")),
        )
        if resume:
            if journal is None or not journal.state:
                raise RecoveryRequired("run has no checkpoint")
            # 继续原任务要用保存的完整 Context，包括 step、thinking 和工具结果；
            # 不能只拿最后一句用户输入重新初始化，否则会丢进度或重置预算。
            context = restore_context(journal.state["context"])
            if (
                metadata.get("skill_name") == "summarize"
                and RETIRED_NOTE_TOOL in (metadata.get("tool_names") or [])
            ):
                skills = SkillLoader()
                summary_skill = skills.resolve("summarize")
                if summary_skill is not None:
                    context.system_prompt_override = skills.render_prompt(
                        summary_skill, metadata.get("skill_arguments", ""),
                    )
        on_messages = (
            # partial 先填好会话 ID 和 Run ID，返回一个待调用的函数，此刻还没写入消息。
            # Loop 之后调用 on_messages(new_messages)，才会进入同一个 Store 的 append_messages。
            partial(store.append_messages, session.id, run_id=run_id)
            if session is not None and store is not None and journal is None
            else None
        )

        # events.jsonl 继续记录运行过程；下一轮聊天读的历史和恢复进度则以 SQLite 为准。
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
            storage_failed = False
            try:
                if explicit is not None and journal is not None and session is not None:
                    await journal.initialize(context, metadata or {
                        "goal": goal, "tool_names": [], "explicit_project_memory": True,
                    })
                    saved = await ProjectMemoryStore(journal.db).remember_explicit(
                        Path(session.project_dir), explicit, session.id, run_id,
                    )
                    action = "项目记忆已处理"
                    if saved and saved.status == "saved":
                        action = "已保存项目记忆"
                    context.result = f"{action} `{explicit[0]}`。"
                    context.add_assistant_message([{"type": "text", "text": context.result}])
                    context.mark_success()
                    await bus.publish(LlmTokenEvent(run_id=run_id, token=context.result, ts=_now()))
                    return context

                provider: LLMProvider = self._provider or AnthropicProvider(
                    metadata.get("model", self._config.llm.default_model)
                )
                if self._trace is not None:
                    provider = TracingProvider(
                        provider,
                        self._trace,
                        include_payload=self._config.trace.include_llm_payload,
                    )
                budget = None
                if (limit := self._config.subagent.max_total_tokens) is not None:
                    budget = BudgetedProvider(provider, run_id, limit)
                    provider = budget
                if journal is not None and session is not None and not resume:
                    use_fallback = (
                        self._config.llm.memory_intent_fallback
                        and session.mode == "chat" and skill_name is None
                    )
                    context.project_memory = await ProjectMemoryStore(journal.db).reference(
                        Path(session.project_dir), goal,
                        provider=provider if use_fallback else None, run_id=run_id,
                    )
                # 创建本次 Run 的任务管理器，再交给 _build_registry 中的任务工具。
                # 例如 run_path=runs/r1，则任务卡由它保存到 runs/r1/.tasks/。
                # 接着把登记好工具的 registry 交给 Loop，后面才能按名字取回工具对象。
                # /orchestrate 的五个工具名在这里过滤候选对象，成为父模型可见的工具清单。
                registry = self._build_registry(
                    # 任务卡按 Run 保存，跨轮从会话历史继续。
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
                    journal=journal,
                )
                if journal is not None:
                    # 本次新建的 Registry 持有实际工具对象；先核验原 Run 所需工具是否仍可用，
                    # 再把可序列化的配置交给 Journal，不保存 Provider、socket 或 API 密钥。
                    required = set(metadata.get("tool_names") or []) - {RETIRED_NOTE_TOOL}
                    if resume and required - {str(t["name"]) for t in registry.tool_schemas()}:
                        raise RecoveryRequired(
                            "required tools/MCP server unavailable; reconnect before resume"
                        )
                    await journal.initialize(
                        context,
                        metadata
                        or {
                            "goal": goal,
                            "model": self._config.llm.default_model,
                            "tool_whitelist": tool_whitelist,
                            "tool_names": [t["name"] for t in registry.tool_schemas()],
                            "compaction": asdict(self._config.compaction),
                            "subagent": asdict(self._config.subagent),
                            **({"budget_tokens": budget.local_tokens} if budget else {}),
                            "finalize_timeout_s": self._config.agent.finalize_timeout_s,
                            "skill_name": skill_name,
                            "skill_arguments": skill_arguments,
                        },
                    )
                    if budget is not None:
                        budget.db = journal.db
                # 本轮用户问题到这里才创建 Loop；同一 Session 的下一条新问题会另建一个。
                loop = AgentLoop(
                    provider,
                    registry,
                    bus,
                    on_messages=on_messages,
                    # 实例和恢复版本进入审批令牌，旧窗口的批准不能放行重启后的执行。
                    permission_namespace=f"{journal.db.instance_id}/{run_id}/{journal.version}"
                    if journal
                    else "",
                    # 传递权限管理器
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
                        persist=journal.save_compaction if journal else None,
                    ),
                    compact_threshold=self._config.compaction.auto_threshold,
                    tool_result_limit=self._config.compaction.tool_result_limit,
                    tool_result_keep=self._config.compaction.tool_result_keep,
                    finalize_timeout_s=metadata.get(
                        "finalize_timeout_s", self._config.agent.finalize_timeout_s
                    ),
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
            except RecoveryRequired as exc:
                context.status, context.reason = "paused", str(exc)
                if journal is not None:
                    await journal.pause(str(exc))
            except StorageError:
                # 可靠存储失败就停止推进；finally 也不能伪造一个已确认的结束事件。
                storage_failed = True
                raise
            except SystemExit as exc:
                logger.error("Agent configuration failed: %s", exc)
                context.mark_failed("config_error")
            except Exception:
                logger.exception("Agent loop failed")
                context.mark_failed("runtime_error")
            finally:
                event: RunFinishedEvent | RunInterruptedEvent = RunFinishedEvent(
                    run_id=run_id,
                    status=context.status,
                    reason=context.reason,
                    steps=context.step,
                    ts=_now(),
                )
                if context.status == "paused":
                    event = RunInterruptedEvent(
                        run_id=run_id,
                        reason=context.reason or "recovery required",
                        steps=context.step,
                        ts=_now(),
                    )
                if not storage_failed:
                    if journal is not None and context.status != "paused":
                        # Run 终态和结束事件先一起提交，再让 Bus 通知日志及客户端。
                        await journal.save(context, "finished", events=[event], terminal=True)
                    await bus.publish(event)
                if background_tasks is None:
                    # 独立 Runner 没有会话托管后台任务，退出前必须收走它们。
                    await self._task_registry.cancel_all()

        if cancelled:
            raise asyncio.CancelledError()
        return context
