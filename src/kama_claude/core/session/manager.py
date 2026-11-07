from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kama_claude.core.bus.envelope import HandlerError
from kama_claude.core.bus.events import (
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
)
from kama_claude.core.config import CompactionConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.runs import new_run_id
from kama_claude.core.session.model import Session, SessionMode, SessionStatus
from kama_claude.core.session.store import SessionStore
from kama_claude.core.skills.loader import SkillLoader
from kama_claude.core.subagent.registry import BackgroundTaskRegistry

if TYPE_CHECKING:
    from kama_claude.core.bus.commands import SessionCompactResult
    from kama_claude.core.llm.base import LLMProvider
    from kama_claude.core.runner import AgentRunner

SESSION_NOT_FOUND = -32010
SESSION_CLOSED = -32011
SESSION_BUSY = -32012


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionManager:
    # 初始化会话管理器，接入文件存储、runner 工厂和事件总线
    def __init__(
        self,
        store: SessionStore,
        runner_factory: Callable[[], AgentRunner],
        bus: EventBus,
        provider: LLMProvider | None = None,
        *,
        provider_factory: Callable[[], LLMProvider] | None = None,
        compaction_config: CompactionConfig | None = None,
    ) -> None:
        self._store = store
        self._runner_factory = runner_factory
        self._bus = bus
        self._provider = provider
        self._provider_factory = provider_factory
        self._compaction_config = compaction_config or CompactionConfig()
        # 两张表都只存在于当前 Core 的内存；S4 启动时不会从 meta.json 重建旧会话。
        self._skill_loader = SkillLoader()
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # 后台子任务属于 Session；新一轮 Runner 仍能查询前一轮启动的任务。
        self._background_tasks: dict[str, BackgroundTaskRegistry] = {}

    # 创建新 session 并写入 meta.json
    async def create(self, mode: SessionMode, title: str = "") -> Session:
        sid = f"sess-{uuid.uuid4().hex[:12]}"
        ts = _now()
        session = Session(
            id=sid,
            mode=mode,
            status="active",
            title=title,
            created_at=ts,
            updated_at=ts,
            run_ids=[],
        )
        self._sessions[sid] = session
        # 每个 Session 各有一把锁。不同会话互不占用这把锁；创建会话还没有执行 Run。
        self._locks[sid] = asyncio.Lock()
        self._background_tasks[sid] = BackgroundTaskRegistry()
        self._store.write_meta(session)
        await self._bus.publish(SessionCreatedEvent(session_id=sid, mode=mode, ts=ts))
        return session

    # 处理用户消息，追加 thread 并启动一次 agent run
    async def send_message(self, sid: str, content: str, *, run_id: str | None = None) -> str:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            # 这里直接拒绝已进入 Manager 的并发调用，不把消息放入等待队列。
            raise HandlerError(SESSION_BUSY, "session busy")

        async with lock:
            # 锁要一直持有到下面 finally 完成，不能只包住写文件的几行。
            # 否则第二轮可能在第一轮结果写回前就读历史，拿不到“刚才那个版本”。
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")

            resumed = session.status == "waiting_for_input"
            session.status = "running"
            run_id = run_id or new_run_id()
            try:
                # 当前 user 消息只由 Manager 写一次；Runner 随后读取它作为 history。
                self._store.append_message(sid, "user", content, run_id=run_id)
                if not session.title:
                    session.title = content[:40]
                session.run_ids.append(run_id)
                session.updated_at = _now()
                self._store.write_meta(session)

                # 先写好当前问题和 run_ids，再通知外部本轮已开始，随后 Runner 才能读到它们。
                if resumed:
                    await self._bus.publish(SessionResumedEvent(session_id=sid, ts=_now()))
                await self._bus.publish(
                    SessionMessageReceivedEvent(
                        session_id=sid,
                        content=content,
                        run_id=run_id,
                        ts=_now(),
                    )
                )
                # _runner_factory 保存的是 CoreApp._new_runner；此处加括号才创建本轮 Runner。
                # store 仍是 Manager 持有的那个对象，Runner 和 note_save 将读写同一会话目录。
                # Skill 解析：检测 "/" 前缀，展开为系统提示覆盖和工具白名单
                goal = content
                system_prompt_override: str | None = None
                tool_whitelist: list[str] | None = None
                skill_name: str | None = None
                arguments = ""
                if content.startswith("/"):
                    parts = content[1:].split(None, 1)
                    name = parts[0] if parts else ""
                    arguments = parts[1] if len(parts) > 1 else ""
                    # 例：/orchestrate 分析 runner.py → name="orchestrate"，arguments="分析 runner.py"。
                    skill = self._skill_loader.resolve(name)
                    if skill is not None:
                        # 读到的是模板和工具名列表；这里只把 $ARGUMENTS 换成任务原文，不创建子 Agent。
                        goal = self._skill_loader.render_prompt(skill, arguments)
                        system_prompt_override = goal
                        tool_whitelist = skill.allowed_tools or None
                        skill_name = name

                runner = self._runner_factory()
                # override 交给父 Context，白名单交给父工具表；skill_name/arguments 供事件展示。
                # run_and_capture → Runner.run → 父 Loop.run；整个父 Run 结束后才从此 await 返回。
                await runner.run_and_capture(
                    goal,
                    run_id=run_id,
                    session=session,
                    store=self._store,
                    system_prompt_override=system_prompt_override,
                    tool_whitelist=tool_whitelist,
                    background_tasks=self._background_tasks[sid],
                    skill_name=skill_name,
                    skill_arguments=arguments,
                )
            finally:
                # 成功、失败、取消都会到这里。恢复可输入，只表示能开始下一轮，
                # 不表示目标已经成功；成功与否在 run.finished.status 中说明。
                session.updated_at = _now()
                if session.mode == "one_shot":
                    await self._background_tasks[sid].cancel_all()
                    session.status = "closed"
                    self._store.write_meta(session)
                    await self._bus.publish(
                        SessionClosedEvent(session_id=sid, ts=session.updated_at)
                    )
                else:
                    session.status = "waiting_for_input"
                    self._store.write_meta(session)
                    # publish 把事件交给 Bus 的订阅者，再由 IPC 发送；不是直接操作 TUI。
                    await self._bus.publish(
                        SessionWaitingForInputEvent(
                            session_id=sid,
                            last_run_id=run_id,
                            ts=session.updated_at,
                        )
                    )
            return run_id

    # 关闭指定 session 并更新 meta.json
    async def close(self, sid: str) -> None:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            await self._background_tasks[sid].cancel_all()
            session.status = "closed"
            session.updated_at = _now()
            self._store.write_meta(session)
            await self._bus.publish(SessionClosedEvent(session_id=sid, ts=session.updated_at))

    # Core 关闭时收走各会话的后台任务，先于关闭 MCP、广播器和 Trace。
    async def shutdown(self) -> None:
        await asyncio.gather(
            *(registry.cancel_all() for registry in self._background_tasks.values())
        )

    # 在会话锁保护下手动摘要并替换磁盘历史
    async def compact(self, sid: str, focus: str = "") -> SessionCompactResult:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")
            from kama_claude.core.bus.commands import SessionCompactResult
            from kama_claude.core.compact.compactor import Compactor

            provider = self._provider
            if provider is None and self._provider_factory is not None:
                provider = self._provider_factory()
            if provider is None:
                raise HandlerError(-32020, "provider not available for compaction")
            messages = self._store.read_messages(
                sid,
                limit=self._compaction_config.tool_result_limit,
                keep=self._compaction_config.tool_result_keep,
                truncate=False,
            )
            session_dir = self._store.session_dir(sid)
            compactor = Compactor(
                self._bus,
                session_dir,
                sid,
                tool_result_limit=self._compaction_config.tool_result_limit,
                tool_result_keep=self._compaction_config.tool_result_keep,
            )
            result = await compactor.compact_messages(messages, provider, focus=focus)
            if result is None:
                raise HandlerError(-32021, "compaction failed or not beneficial")
            self._store.write_compacted(
                sid,
                [
                    {"role": "user", "content": result.summary_text},
                    {
                        "role": "assistant",
                        "content": "Understood, I'll continue from this summary.",
                    },
                ],
            )
            session.updated_at = _now()
            self._store.write_meta(session)
            return SessionCompactResult(
                summary_tokens=result.summary_tokens,
                saved_tokens=max(0, result.original_token_estimate - result.summary_tokens),
            )

    # 读取指定 session 的完整 thread 历史
    async def get_history(self, sid: str) -> list[dict[str, Any]]:
        self._get_session(sid)
        return self._store.read_messages(sid)

    # 供已连接的界面在重连后同步输入状态，不从磁盘恢复跨重启会话。
    def get_status(self, sid: str) -> SessionStatus:
        return self._get_session(sid).status

    # 从内存索引取 session，不存在时抛 JSON-RPC 结构化错误
    def _get_session(self, sid: str) -> Session:
        session = self._sessions.get(sid)
        if session is None:
            raise HandlerError(SESSION_NOT_FOUND, "session not found")
        return session
