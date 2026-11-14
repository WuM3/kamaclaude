from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kama_claude.core.bus.envelope import HandlerError
from kama_claude.core.bus.events import (
    ContextCompactedEvent,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
)
from kama_claude.core.config import CompactionConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.persistence.database import (
    dumps,
    now,
    put_session,
    read_thread,
    replace_thread,
)
from kama_claude.core.persistence.journal import RecoveryRequired, recover_run
from kama_claude.core.runs import new_run_id
from kama_claude.core.runtime import execution_directory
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
SESSION_RECOVERY_REQUIRED = -32013


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionManager:
    # 初始化会话管理器，接入会话存储、runner 工厂和事件总线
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
        # 内存索引和锁在启动时重建；会话及 Run 的可靠状态保存在存储层。
        self._skill_loader = SkillLoader()
        self._sessions: dict[str, Session] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        # 后台子任务属于 Session；新一轮 Runner 仍能查询前一轮启动的任务。
        self._background_tasks: dict[str, BackgroundTaskRegistry] = {}
        # Core 重启时从数据库读回会话；这里只重建索引，尚未恢复执行任何旧 Loop。
        for session in store.list_sessions():
            self._sessions[session.id] = session
            self._locks[session.id] = asyncio.Lock()
            self._background_tasks[session.id] = BackgroundTaskRegistry(
                database=store.db,
                session_id=session.id,
            )

    # 创建新 session 并写入存储层
    async def create(
        self,
        mode: SessionMode,
        title: str = "",
        project_dir: str | None = None,
    ) -> Session:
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
            project_dir=str(Path(project_dir or Path.cwd()).resolve()),
        )
        if not Path(session.project_dir).is_dir():
            raise HandlerError(-32602, "project directory does not exist")
        # 会话本身先存入数据库；现在还没有用户问题，也不需要先创建 RunJournal。
        await self._store.async_call("write_meta", session)
        self._sessions[sid] = session
        # 每个 Session 各有一把锁。不同会话互不占用这把锁；创建会话还没有执行 Run。
        self._locks[sid] = asyncio.Lock()
        self._background_tasks[sid] = BackgroundTaskRegistry(
            database=self._store.db, session_id=sid
        )
        await self._bus.publish(SessionCreatedEvent(session_id=sid, mode=mode, ts=ts))
        return session

    # Core 收到聊天输入后调用：把这句话存到对应 Session，再创建 Runner 处理本轮。
    async def send_message(
        self,
        sid: str,
        content: str,
        *,
        run_id: str | None = None,
        request_id: str | None = None,
    ) -> str:
        session = self._get_session(sid)
        if self._store.db is not None and request_id:
            # request_id 标识用户的一次发送，Run ID 标识其任务；断线重发同一请求时，
            # 交回原 Run，而不是再追加一条 user 消息或再启动一次工具链。
            previous = await self._store.db.acall(
                lambda conn: conn.execute(
                    "SELECT content,run_id FROM requests WHERE session_id=? AND request_id=?",
                    (sid, request_id),
                ).fetchone()
            )
            if previous is not None:
                if previous[0] != content:
                    raise HandlerError(-32602, "request_id already used with different content")
                return str(previous[1])
        lock = self._locks[sid]
        if lock.locked():
            # 这里直接拒绝已进入 Manager 的并发调用，不把消息放入等待队列。
            raise HandlerError(SESSION_BUSY, "session busy")

        async with lock:
            # 锁要一直持有到下面 finally 完成，不能只包住写文件的几行。
            # 否则第二轮可能在第一轮结果写回前就读历史，拿不到“刚才那个版本”。
            if session.status == "closed":
                raise HandlerError(SESSION_CLOSED, "session already closed")
            if session.status in ("interrupted", "paused"):
                raise HandlerError(
                    SESSION_RECOVERY_REQUIRED, "resume or abandon the interrupted Run first"
                )
            if not Path(session.project_dir).is_dir():
                raise HandlerError(
                    SESSION_RECOVERY_REQUIRED, "Session project directory does not exist"
                )

            resumed = session.status == "waiting_for_input"
            previous_session = session.model_copy(deep=True)
            session.status = "running"
            run_id = run_id or new_run_id()
            directory_token = execution_directory.set(Path(session.project_dir))
            try:
                # 当前 user 消息只由 Manager 写一次；Runner 随后读取它作为 history。
                if not session.title:
                    session.title = content[:40]
                session.run_ids.append(run_id)
                session.updated_at = _now()
                if self._store.db is not None:
                    database = self._store.db

                    def start(conn: Any) -> None:
                        # 会话状态、Run、请求去重记录和 user 消息一次提交，
                        # 避免只写下“请求已接收”却没有对应任务或消息。
                        put_session(conn, session.to_dict())
                        conn.execute(
                            "INSERT INTO runs"
                            "(id,session_id,status,owner,metadata,created_at,updated_at) "
                            "VALUES(?,?,'running',?,?,?,?)",
                            (
                                run_id,
                                sid,
                                database.instance_id,
                                dumps({"goal": content}),
                                now(),
                                now(),
                            ),
                        )
                        if request_id:
                            conn.execute(
                                "INSERT INTO requests VALUES(?,?,?,?)",
                                (sid, request_id, content, run_id),
                            )
                        replace_thread(
                            conn,
                            sid,
                            sid,
                            read_thread(conn, sid)
                            + [
                                {"role": "user", "content": content},
                            ],
                            run_id,
                        )

                    await database.acall(start)
                else:
                    await self._store.async_call(
                        "append_message", sid, "user", content, run_id=run_id
                    )
                    await self._store.async_call("write_meta", session)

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
                    # /orchestrate 分析 runner.py：拆成 Skill 名称和参数原文。
                    skill = self._skill_loader.resolve(name)
                    if skill is not None:
                        # 将模板的 $ARGUMENTS 换成任务原文；子 Agent 留给工具调用时创建。
                        goal = self._skill_loader.render_prompt(skill, arguments)
                        system_prompt_override = goal
                        tool_whitelist = skill.allowed_tools or None
                        skill_name = name

                # 同一 Session 的下一条新输入也会新建 Runner，随后新建 Loop；历史从 Store 读回。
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
                execution_directory.reset(directory_token)
                # 成功、失败、取消都会到这里。恢复可输入，只表示能开始下一轮，
                # 不表示目标已经成功；成功与否在 run.finished.status 中说明。
                session.updated_at = _now()
                row = self._store.db.get_run(run_id) if self._store.db else None
                if self._store.db is not None and row is None:
                    self._sessions[sid] = previous_session
                elif row is not None and row["status"] in ("paused", "interrupted", "running"):
                    session.status = "paused" if row["status"] == "paused" else "interrupted"
                    await self._store.async_call("write_meta", session)
                elif session.mode == "one_shot":
                    await self._background_tasks[sid].cancel_all()
                    session.status = "closed"
                    await self._store.async_call("write_meta", session)
                    await self._bus.publish(
                        SessionClosedEvent(session_id=sid, ts=session.updated_at)
                    )
                else:
                    session.status = "waiting_for_input"
                    await self._store.async_call("write_meta", session)
                    # publish 把事件交给 Bus 的订阅者，再由 IPC 发送；不是直接操作 TUI。
                    await self._bus.publish(
                        SessionWaitingForInputEvent(
                            session_id=sid,
                            last_run_id=run_id,
                            ts=session.updated_at,
                        )
                    )
            return run_id

    # 关闭指定 session 并保存状态
    async def close(self, sid: str) -> None:
        session = self._get_session(sid)
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        async with lock:
            await self._background_tasks[sid].cancel_all()
            session.status = "closed"
            session.updated_at = _now()
            if self._store.db:
                await self._store.db.acall(
                    lambda conn: conn.execute(
                        "UPDATE runs SET status='abandoned' WHERE session_id=? "
                        "AND status IN ('interrupted','paused')",
                        (sid,),
                    )
                )
            await self._store.async_call("write_meta", session)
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
            messages = await self._store.async_call(
                "read_messages",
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
            # 手动 /compact：另请模型把当前历史写成摘要，result.summary_text 就是返回的短文字。
            result = await compactor.compact_messages(messages, provider, focus=focus)
            if result is None:
                raise HandlerError(-32021, "compaction failed or not beneficial")
            # 把摘要设为数据库中下次要读取的消息；旧消息留作归档，不把旧历史再接到摘要后面。
            await self._store.async_call(
                "write_compacted",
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
            await self._store.async_call("write_meta", session)
            await self._bus.publish(
                ContextCompactedEvent(
                    session_id=sid,
                    run_id=f"session-{sid}-compact",
                    original_tokens=result.original_token_estimate,
                    summary_tokens=result.summary_tokens,
                    ts=_now(),
                )
            )
            return SessionCompactResult(
                summary_tokens=result.summary_tokens,
                saved_tokens=max(0, result.original_token_estimate - result.summary_tokens),
            )

    # 读取指定 session 的完整 thread 历史
    async def get_history(self, sid: str) -> list[dict[str, Any]]:
        self._get_session(sid)
        messages: list[dict[str, Any]] = await self._store.async_call("read_messages", sid)
        return messages

    async def list_sessions(self) -> list[dict[str, Any]]:
        return [session.to_dict() for session in await self._store.async_call("list_sessions")]

    async def snapshot(self, sid: str) -> dict[str, Any]:
        session = self._get_session(sid)
        db = self._store.db
        if db is None:
            return {"messages": await self.get_history(sid), "status": session.status}

        def read(conn: Any) -> dict[str, Any]:
            # 历史与事件游标读取同一个数据库快照；TUI 先展示这份历史，
            # 再订阅游标之后的事件，避免历史和实时进度的交界处丢失消息。
            conn.execute("BEGIN")
            metadata = json.loads(
                conn.execute("SELECT data FROM sessions WHERE id=?", (sid,)).fetchone()[0]
            )
            sequences = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT run_id,MAX(seq) FROM events WHERE session_id=? "
                    "AND run_id=sequence_key GROUP BY run_id",
                    (sid,),
                )
            }
            pending: list[dict[str, Any]] = []
            subagents = []
            for row in conn.execute(
                "SELECT id,parent_run_id,status,metadata FROM runs WHERE session_id=? "
                "AND parent_run_id IS NOT NULL ORDER BY created_at",
                (sid,),
            ):
                child_meta = json.loads(row[3])
                subagents.append(
                    {
                        "run_id": row[0],
                        "parent_run_id": row[1],
                        "status": row[2],
                        "description": child_meta.get("description", ""),
                    }
                )
            context_pct = 0.0
            for row in conn.execute(
                "SELECT data FROM events WHERE session_id=? ORDER BY id DESC", (sid,)
            ):
                event = json.loads(row[0])
                if (
                    event.get("run_id") not in metadata["run_ids"]
                    and event.get("run_id") != f"session-{sid}-compact"
                ):
                    continue
                if event["type"] == "context.compacted":
                    break
                if event["type"] == "llm.usage":
                    context_pct = event.get("context_pct", 0.0)
                    break
            for row in conn.execute(
                "SELECT id,checkpoint FROM runs WHERE session_id=? AND status='running'", (sid,)
            ):
                state = json.loads(row[1]) if row[1] else {}
                if state.get("phase") == "model":
                    events = [
                        json.loads(r[0])
                        for r in conn.execute(
                            "SELECT data FROM events WHERE run_id=? ORDER BY id",
                            (row[0],),
                        )
                    ]
                    last_step = max(
                        (i for i, e in enumerate(events) if e["type"] == "step.started"), default=0
                    )
                    pending.extend(
                        e
                        for e in events[last_step:]
                        if e["type"] in ("llm.token", "llm.stream_reset")
                    )
            return {
                "messages": read_thread(conn, sid),
                "status": metadata["status"],
                "context_pct": context_pct,
                "subagents": subagents,
                "message_runs": [
                    r[0] or ""
                    for r in conn.execute(
                        "SELECT run_id FROM messages WHERE channel=? AND active=1 ORDER BY seq",
                        (sid,),
                    )
                ],
                "event_cursor": conn.execute(
                    "SELECT COALESCE(MAX(id),0) FROM events WHERE session_id=?", (sid,)
                ).fetchone()[0],
                "run_ids": metadata["run_ids"],
                "run_sequences": sequences,
                "pending_events": pending,
            }

        return await db.acall(read)

    async def open(self, sid: str) -> Session:
        session = self._get_session(sid)
        if session.mode == "chat" and session.status == "closed":
            session.status = "waiting_for_input"
            session.updated_at = _now()
            await self._store.async_call("write_meta", session)
        return session

    async def list_runs(self, sid: str | None = None) -> list[dict[str, Any]]:
        if sid:
            self._get_session(sid)
        if self._store.db is None:
            return []

        def read(conn: Any) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT * FROM runs WHERE (? IS NULL OR session_id=?) ORDER BY created_at",
                (sid, sid),
            ).fetchall()
            result = []
            for row in rows:
                state = json.loads(row["checkpoint"]) if row["checkpoint"] else {}
                calls = [
                    dict(tc)
                    for tc in conn.execute(
                        "SELECT tool_use_id,name,params,status FROM tool_calls WHERE run_id=? "
                        "AND status IN ('unknown','executing')",
                        (row["id"],),
                    )
                ]
                for tc in calls:
                    tc["params"] = json.loads(tc["params"])
                result.append(
                    {
                        "run_id": row["id"],
                        "session_id": row["session_id"],
                        "parent_run_id": row["parent_run_id"],
                        "status": row["status"],
                        "step": state.get("context", {}).get("step", 0),
                        "phase": state.get("phase"),
                        "unknown_tools": calls,
                        "reason": json.loads(row["metadata"]).get("pause_reason")
                        or state.get("context", {}).get("reason"),
                    }
                )
            return result

        return await self._store.db.acall(read)

    async def resume(
        self,
        run_id: str,
        decision: str = "resume",
        tool_use_id: str | None = None,
    ) -> dict[str, Any]:
        db = self._store.db
        row = db.get_run(run_id) if db else None
        if db is None or row is None:
            raise HandlerError(-32014, "Run not found")
        sid = row["session_id"]
        session = self._get_session(sid)
        if session.status == "closed":
            raise HandlerError(SESSION_CLOSED, "open the Session before resuming")
        lock = self._locks[sid]
        if lock.locked():
            raise HandlerError(SESSION_BUSY, "session busy")
        if not Path(session.project_dir).is_dir():
            raise HandlerError(
                SESSION_RECOVERY_REQUIRED, "Session project directory does not exist"
            )
        async with lock:
            try:
                # decision 包含继续、暂停、放弃或重放；recover_run 先把该决定写入数据库。
                claimed = await recover_run(db, run_id, decision, tool_use_id)
            except RecoveryRequired as exc:
                raise HandlerError(SESSION_RECOVERY_REQUIRED, str(exc)) from exc
            # 只有允许继续的决定才重建 Loop；pause/abandon 在保存状态后直接进入收尾。
            if claimed["status"] == "running":
                session.status = "running"
                await self._store.async_call("write_meta", session)
                try:
                    if row["parent_run_id"]:
                        # 子 Run 恢复交给 Runner 重建子 Loop；父 Run 则沿普通 Runner 入口续行。
                        await self._runner_factory().resume_child(
                            row,
                            session,
                            self._store,
                            self._background_tasks[sid],
                        )
                    else:
                        await self._runner_factory().run_and_capture(
                            row["metadata"]["goal"],
                            run_id=run_id,
                            session=session,
                            store=self._store,
                            background_tasks=self._background_tasks[sid],
                            resume=True,
                        )
                finally:
                    # 子任务结束不代表父任务也结束；父任务若仍暂停，会话继续提示恢复。
                    current = db.get_run(run_id)
                    status = current["status"] if current else "interrupted"
                    if row["parent_run_id"]:
                        pending_parent = await db.acall(
                            lambda conn: conn.execute(
                                "SELECT status FROM runs WHERE session_id=? "
                                "AND parent_run_id IS NULL "
                                "AND status IN ('paused','interrupted') LIMIT 1",
                                (sid,),
                            ).fetchone()
                        )
                        if pending_parent:
                            status = pending_parent[0]
                    await self._finish_recovery(session, run_id, status, row["parent_run_id"])
            elif row["parent_run_id"] is None:
                await self._finish_recovery(session, run_id, claimed["status"], None)
            final = db.get_run(run_id)
            assert final is not None
            return {"run_id": run_id, "status": final["status"]}

    async def _finish_recovery(
        self, session: Session, run_id: str, status: str, parent_run_id: str | None
    ) -> None:
        # Run 的业务结果与 Session 是否可输入分别管理：chat 结束后可继续下一轮，
        # one_shot 的父 Run 终结则关闭会话；暂停/中断都保留恢复入口。
        session.status = (
            "paused"
            if status == "paused"
            else "interrupted"
            if status in ("running", "interrupted")
            else "closed"
            if session.mode == "one_shot" and parent_run_id is None
            else "waiting_for_input"
        )
        session.updated_at = _now()
        if session.status == "closed":
            await self._background_tasks[session.id].cancel_all()
        await self._store.async_call("write_meta", session)
        if session.status == "closed":
            await self._bus.publish(
                SessionClosedEvent(session_id=session.id, ts=session.updated_at)
            )
        elif session.status == "waiting_for_input":
            await self._bus.publish(
                SessionWaitingForInputEvent(
                    session_id=session.id, last_run_id=run_id, ts=session.updated_at
                )
            )

    # 供已连接的界面在重连后同步输入状态。
    def get_status(self, sid: str) -> SessionStatus:
        return self._get_session(sid).status

    # 从内存索引取 session，不存在时抛 JSON-RPC 结构化错误
    def _get_session(self, sid: str) -> Session:
        session = self._sessions.get(sid)
        if session is None:
            raise HandlerError(SESSION_NOT_FOUND, "session not found")
        return session
