from __future__ import annotations

import asyncio
import datetime
import logging
import os
import signal
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

import kama_claude
from kama_claude.core.bus.commands import (
    AgentRunCommand,
    AgentRunResult,
    EventSubscribeCommand,
    EventSubscribeResult,
    EventUnsubscribeCommand,
    EventUnsubscribeResult,
    MemoryForgetCommand,
    MemoryForgetResult,
    MemoryListCommand,
    MemoryListResult,
    MemorySetCommand,
    MemorySetResult,
    PermissionRespondCommand,
    PermissionRespondResult,
    PingCommand,
    PongResult,
    RunListCommand,
    RunListResult,
    RunResumeCommand,
    RunResumeResult,
    SessionCloseCommand,
    SessionCloseResult,
    SessionCompactCommand,
    SessionCompactResult,
    SessionCreateCommand,
    SessionCreateResult,
    SessionGetHistoryCommand,
    SessionGetHistoryResult,
    SessionListCommand,
    SessionListResult,
    SessionOpenCommand,
    SessionOpenResult,
    SessionSendMessageCommand,
    SessionSendMessageResult,
)
from kama_claude.core.bus.events import RunFinishedEvent
from kama_claude.core.config import KamaConfig, get_config
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.broadcaster import IpcEventBroadcaster
from kama_claude.core.ipc.protocol import INVALID_PARAMS, HandlerError
from kama_claude.core.ipc.replay import EventReplay
from kama_claude.core.ipc.server import SocketServer, get_connection_writer
from kama_claude.core.logging_setup import setup_logging
from kama_claude.core.mcp.server import McpServerManager
from kama_claude.core.memory.project import MEMORY_PAGE_SIZE, ProjectMemoryStore
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.persistence.database import StorageError
from kama_claude.core.persistence.migration import migrate_legacy
from kama_claude.core.runs import events_file, new_run_id
from kama_claude.core.session import SessionManager, SessionStore
from kama_claude.core.trace.record import TraceRecord
from kama_claude.core.trace.writer import TraceWriter

if TYPE_CHECKING:
    from kama_claude.core.llm.base import LLMProvider
    from kama_claude.core.runner import AgentRunner

logger = logging.getLogger(__name__)


class CoreApp:
    # 记录服务创建时间，供 ping 计算运行时长
    def __init__(self) -> None:
        self._start_time = time.monotonic()
        self._bus = EventBus()
        self._broadcaster = IpcEventBroadcaster()
        self._bus.subscribe(self._broadcaster.handle)
        self._current_run_task: asyncio.Task[Any] | None = None
        self._running_runs: set[asyncio.Task[Any]] = set()
        self._config: KamaConfig | None = None
        self._trace: TraceWriter | None = None
        self._maintenance_tasks: set[asyncio.Task[None]] = set()
        self._sessions: SessionManager | None = None
        self._sessions_root = Path(
            os.environ.get("KAMA_SESSIONS_DIR", "~/.kama/sessions")
        ).expanduser()
        self._permission_manager: PermissionManager | None = None
        self._mcp_manager: McpServerManager | None = None
        self._store: SessionStore | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None

    def _get_store(self) -> SessionStore:
        if self._store is None:
            database = self._config.storage.database if self._config else ""
            database = os.environ.get("KAMA_DATABASE", database)
            # 正常 Core 在这里启用 SQLite；会话历史以它为准，不再实时追加 thread.jsonl。
            self._store = SessionStore(
                self._sessions_root,
                database=Path(database) if database else self._sessions_root / "state.sqlite3",
            )
            self._bus.database = self._store.db
        return self._store

    # 为每轮消息创建 Runner，继续使用同一个总线和 Trace
    def _new_runner(self) -> AgentRunner:
        from kama_claude.core.runner import AgentRunner

        assert self._config is not None
        return AgentRunner(
            self._config,
            bus=self._bus,
            trace=self._trace,
            permission_manager=self._permission_manager,
            mcp_manager=self._mcp_manager,
        )

    # 延迟创建会话管理器，兼容直接装配 Core 的现有测试和运行入口
    def _session_manager(self) -> SessionManager:
        if self._sessions is None:
            # Store 持有同一个 SQLite 数据库，Manager 会把它交给每轮 Runner。
            # self._new_runner 没有括号：这里只保存“创建 Runner 的方法”，还没启动模型。
            self._sessions = SessionManager(
                self._get_store(),
                runner_factory=self._new_runner,
                bus=self._bus,
                provider_factory=self._new_compact_provider,
                compaction_config=self._config.compaction if self._config is not None else None,
            )
        return self._sessions

    # 到手动压缩时才创建模型客户端，保持无密钥时 daemon 仍可启动和 ping
    def _new_compact_provider(self) -> LLMProvider:
        from kama_claude.core.llm.provider import AnthropicProvider

        assert self._config is not None
        try:
            return AnthropicProvider(self._config.llm.default_model)
        except SystemExit as exc:
            raise HandlerError(-32020, "provider not available for compaction") from exc

    # 接收手动压缩请求，返回摘要大小与节省估计
    async def _session_compact_handler(self, params: dict[str, Any]) -> SessionCompactResult:
        cmd = SessionCompactCommand.model_validate(params)
        return await self._session_manager().compact(cmd.session_id, cmd.focus)

    # 托管会话运行并记录后台结果，客户端断线不会取消 Core 中的任务
    def _start_session_run(
        self,
        sid: str,
        content: str,
        request_id: str | None = None,
    ) -> tuple[str, asyncio.Task[str]]:
        # 生成本轮任务的唯一 ID
        run_id = new_run_id()
        # 这里的 Task 属于 Core 的事件循环，不是 TUI 中等待响应的那个 Task。
        # 把同一个 run_id 交给 Manager，用户消息、meta、工具事件才能对应到同一轮。
        task = asyncio.create_task(
            self._session_manager().send_message(sid, content, run_id=run_id, request_id=request_id)
        )
        self._current_run_task = task
        # Core 保留这些 Task 的引用，客户端退出后继续管理，服务关闭时统一取消。
        self._running_runs.add(task)
        task.add_done_callback(lambda done: self._report_run_result(run_id, done))
        return run_id, task

    # 处理 core.ping 请求，返回服务版本、运行时长和接收时间
    async def _ping_handler(self, params: dict[str, Any]) -> PongResult:
        command = PingCommand.model_validate(params)
        logger.debug("ping from %s", command.client)
        return PongResult(
            server_version=kama_claude.__version__,
            uptime_ms=int((time.monotonic() - self._start_time) * 1000),
            received_at=datetime.datetime.now(datetime.UTC).isoformat(),
        )

    # 启动一次 agent run：立即返回 run_id，后台 task 执行 runner.run()
    async def _agent_run_handler(self, params: dict[str, Any]) -> AgentRunResult:
        assert self._config is not None
        cmd = AgentRunCommand.model_validate(params)

        session = await self._session_manager().create(mode="one_shot", title=cmd.goal[:40])
        run_id, _ = self._start_session_run(session.id, cmd.goal)
        return AgentRunResult(run_id=run_id)

    # 创建聊天或单次运行会话，并返回会话标识
    async def _session_create_handler(self, params: dict[str, Any]) -> SessionCreateResult:
        cmd = SessionCreateCommand.model_validate(params)
        # TUI 的 session.create 到这里；只建会话，等用户发送问题后才创建 Runner 和 Loop。
        session = await self._session_manager().create(
            mode=cmd.mode, title=cmd.title, project_dir=cmd.project_dir
        )
        return SessionCreateResult(session_id=session.id, status=session.status)

    # 托管一轮会话消息，等待运行完成后返回本轮编号
    async def _session_send_handler(self, params: dict[str, Any]) -> SessionSendMessageResult:
        # SocketServer 按 method="session.send_message" 查表后调用这里；请求此时已收到。
        cmd = SessionSendMessageCommand.model_validate(params)
        # SocketServer 传来的是用户原文，例如 "/orchestrate 分析 runner.py，不修改文件"。
        # _start_session_run 创建独立 Task；Manager 随后保存原文、解析 Skill。
        run_id, task = self._start_session_run(cmd.session_id, cmd.content, cmd.request_id)
        # shield 保护 Core 中的执行 Task：连接侧的等待被取消，不会顺带取消这个 Run。
        # 当前 handler 仍等整轮处理结束才返回；过程中的文字另走 event.push 通知。
        run_id = await asyncio.shield(task)
        return SessionSendMessageResult(run_id=run_id)

    # 返回会话中可直接发送给模型的消息历史
    async def _session_history_handler(self, params: dict[str, Any]) -> SessionGetHistoryResult:
        cmd = SessionGetHistoryCommand.model_validate(params)
        manager = self._session_manager()
        snapshot = await manager.snapshot(cmd.session_id)
        # 重连时可能错过 session.waiting_for_input；TUI 用 status 判断现在能否输入。
        database = self._get_store().db
        if self._permission_manager is not None and database is not None:
            # 历史里会留下旧审批事件，只补回本实例仍在等待的令牌，避免显示失效审批。
            live = set(self._permission_manager.pending(cmd.session_id))
            events = await database.events(session_id=cmd.session_id)
            snapshot.setdefault("pending_events", []).extend(
                e
                for e in events
                if e["type"] == "permission.requested" and e["tool_use_id"] in live
            )
        return SessionGetHistoryResult(**snapshot)

    async def _session_list_handler(self, params: dict[str, Any]) -> SessionListResult:
        SessionListCommand.model_validate(params)
        return SessionListResult(sessions=await self._session_manager().list_sessions())

    async def _session_open_handler(self, params: dict[str, Any]) -> SessionOpenResult:
        cmd = SessionOpenCommand.model_validate(params)
        return SessionOpenResult(
            session=(await self._session_manager().open(cmd.session_id)).to_dict()
        )

    async def _memory_scope(self, session_id: str) -> tuple[ProjectMemoryStore, Path]:
        store = self._get_store()
        if store.db is None:
            raise StorageError("project memory requires SQLite")
        try:
            session = await store.async_call("read_meta", session_id)
        except FileNotFoundError as exc:
            raise HandlerError(INVALID_PARAMS, "session not found") from exc
        directory = Path(session.project_dir)
        if not directory.is_dir():
            raise HandlerError(INVALID_PARAMS, "session project directory does not exist")
        return ProjectMemoryStore(store.db), directory

    async def _memory_set_handler(self, params: dict[str, Any]) -> MemorySetResult:
        cmd = MemorySetCommand.model_validate(params)
        store, directory = await self._memory_scope(cmd.session_id)
        try:
            entry = await store.save(directory, cmd.key, cmd.content, cmd.session_id)
        except ValueError as exc:
            raise HandlerError(INVALID_PARAMS, str(exc)) from exc
        return MemorySetResult(memory=entry)

    async def _memory_list_handler(self, params: dict[str, Any]) -> MemoryListResult:
        cmd = MemoryListCommand.model_validate(params)
        store, directory = await self._memory_scope(cmd.session_id)
        entries = await store.entries(directory, limit=MEMORY_PAGE_SIZE + 1, offset=cmd.offset)
        has_more = len(entries) > MEMORY_PAGE_SIZE
        return MemoryListResult(
            memories=entries[:MEMORY_PAGE_SIZE],
            next_offset=cmd.offset + MEMORY_PAGE_SIZE if has_more else None,
        )

    async def _memory_forget_handler(self, params: dict[str, Any]) -> MemoryForgetResult:
        cmd = MemoryForgetCommand.model_validate(params)
        store, directory = await self._memory_scope(cmd.session_id)
        try:
            deleted = await store.forget(directory, cmd.key)
        except ValueError as exc:
            raise HandlerError(INVALID_PARAMS, str(exc)) from exc
        return MemoryForgetResult(deleted=deleted)

    async def _run_list_handler(self, params: dict[str, Any]) -> RunListResult:
        cmd = RunListCommand.model_validate(params)
        return RunListResult(runs=await self._session_manager().list_runs(cmd.session_id))

    async def _run_resume_handler(self, params: dict[str, Any]) -> RunResumeResult:
        # /resume、/pause、/abandon、/replay 都发 run.resume，用 decision 区分具体决定。
        cmd = RunResumeCommand.model_validate(params)
        if cmd.session_id and not any(
            row["run_id"] == cmd.run_id
            for row in await self._session_manager().list_runs(cmd.session_id)
        ):
            raise HandlerError(-32014, "Run does not belong to this Session")
        # 恢复任务由 Core 托管；客户端断开只结束等待，不顺带取消刚接管的 Run。
        task = asyncio.create_task(
            self._session_manager().resume(cmd.run_id, cmd.decision, cmd.tool_use_id)
        )
        self._running_runs.add(task)
        task.add_done_callback(lambda done: self._report_run_result(cmd.run_id, done))
        return RunResumeResult(**await asyncio.shield(task))

    async def _unsubscribe_handler(self, params: dict[str, Any]) -> EventUnsubscribeResult:
        cmd = EventUnsubscribeCommand.model_validate(params)
        return EventUnsubscribeResult(
            removed=self._broadcaster.unsubscribe_id(
                get_connection_writer(),
                cmd.subscription_id,
            )
        )

    # 关闭空闲会话；正在运行的会话保留结构化 busy 错误
    async def _session_close_handler(self, params: dict[str, Any]) -> SessionCloseResult:
        cmd = SessionCloseCommand.model_validate(params)
        await self._session_manager().close(cmd.session_id)
        return SessionCloseResult(status="closed")

    # 接收权限审批结果，唤醒工具调用中等待用户决定的协程
    async def _permission_respond_handler(self, params: dict[str, Any]) -> PermissionRespondResult:
        cmd = PermissionRespondCommand.model_validate(params)
        if self._permission_manager is None:
            raise HandlerError(-32603, "permission manager not initialized")
        if cmd.session_id is not None and cmd.tool_use_id not in self._permission_manager.pending(
            cmd.session_id
        ):
            raise HandlerError(-32602, "approval does not belong to this Session or is stale")
        self._permission_manager.respond(cmd.tool_use_id, cmd.decision)
        return PermissionRespondResult()

    # 读取后台任务结果；初始化等未预期异常也广播失败，避免客户端等待失联任务
    def _report_run_result(self, run_id: str, task: asyncio.Task[Any]) -> None:
        self._running_runs.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except HandlerError:
            pass
        except StorageError:
            logger.error("Run %s stopped because durable storage is unavailable", run_id)
        except Exception:
            logger.exception("Background agent run failed")
            notification = asyncio.create_task(
                self._bus.publish(
                    RunFinishedEvent(
                        run_id=run_id,
                        status="failed",
                        reason="runtime_error",
                        steps=0,
                        ts=datetime.datetime.now(datetime.UTC).isoformat(),
                    )
                )
            )
            self._maintenance_tasks.add(notification)
            notification.add_done_callback(self._maintenance_tasks.discard)

    # 将总线事件写入系统时间线，保留运行编号供 trace 命令筛选
    async def _trace_event_handler(self, event: BaseModel) -> None:
        assert self._trace is not None
        data = event.model_dump()
        self._trace.emit(
            TraceRecord(
                ts=datetime.datetime.now(datetime.UTC).isoformat(),
                direction="CORE",
                layer="event",
                kind="event",
                run_id=data.get("run_id"),
                step=data.get("step"),
                data=data,
            )
        )

    # 注册客户端事件订阅，可选先回放 events.jsonl 历史再接收实时流
    async def _subscribe_handler(self, params: dict[str, Any]) -> EventSubscribeResult:
        cmd = EventSubscribeCommand.model_validate(params)
        writer = get_connection_writer()

        replayed_count = 0
        store = self._get_store()
        if store.db is not None and (cmd.scope.startswith("session:") or cmd.replay_from_run):
            sid = cmd.scope[8:] if cmd.scope.startswith("session:") else None
            if sid:
                self._session_manager().get_status(sid)
            sub_id = self._broadcaster.subscribe(writer, cmd.topics, cmd.scope, paused=True)
            try:
                events = await store.db.events(
                    session_id=sid,
                    run_id=cmd.replay_from_run,
                    after_id=cmd.after_event_id,
                    after_seq=cmd.after_seq,
                )
                high_watermark = cmd.after_event_id
                high_seq = cmd.after_seq
                for event in events:
                    high_watermark = max(high_watermark, event["event_id"])
                    high_seq = max(high_seq, event["seq"])
                    if self._broadcaster._matches_topic(
                        event["type"], cmd.topics
                    ) and self._broadcaster._matches_scope(
                        event.get("run_id"),
                        cmd.scope,
                        event.get("session_id"),
                    ):
                        await self._broadcaster.send_replay(writer, event, sub_id=sub_id)
                        replayed_count += 1
                if sid:
                    self._broadcaster.activate_session(sub_id, high_watermark)
                else:
                    self._broadcaster.activate(sub_id, cmd.replay_from_run or "", high_seq)
            except BaseException:
                self._broadcaster.unsubscribe_id(writer, sub_id)
                raise
            return EventSubscribeResult(subscription_id=sub_id, replayed_count=replayed_count)
        sub_id = self._broadcaster.subscribe(
            writer,
            cmd.topics,
            cmd.scope,
            paused=cmd.replay_from_run is not None,
        )
        if cmd.replay_from_run is not None:
            try:
                replayed_count, high_watermark = await EventReplay(
                    self._events_path(cmd.replay_from_run)
                ).send(
                    writer,
                    self._broadcaster,
                    cmd.topics,
                    after_seq=cmd.after_seq,
                    scope=cmd.scope,
                    subscription_id=sub_id,
                )
                self._broadcaster.activate(sub_id, cmd.replay_from_run, high_watermark)
            except BaseException:
                self._broadcaster.unsubscribe(writer)
                raise
        return EventSubscribeResult(subscription_id=sub_id, replayed_count=replayed_count)

    # 从 events.jsonl 向 writer 回放匹配 topic 的历史事件，返回已回放条数
    async def _replay_events(
        self,
        run_id: str,
        writer: asyncio.StreamWriter,
        topics: list[str],
    ) -> int:
        count, _ = await EventReplay(self._events_path(run_id)).send(
            writer,
            self._broadcaster,
            topics,
        )
        return count

    # 同时支持旧 runs 目录和 S4 会话目录中的事件回放
    def _events_path(self, run_id: str) -> Path:
        path = events_file(run_id)
        if path.exists():
            return path
        return next(self._sessions_root.glob(f"*/runs/{run_id}/events.jsonl"), path)

    # 把客户端发送的 method 名称与本对象的处理方法对应起来，此处还没有调用这些方法。
    def _register_handlers(self, server: SocketServer) -> None:
        for method, handler in {
            "core.ping": self._ping_handler,
            "agent.run": self._agent_run_handler,
            "event.subscribe": self._subscribe_handler,
            "event.unsubscribe": self._unsubscribe_handler,
            "session.create": self._session_create_handler,
            "session.send_message": self._session_send_handler,
            "session.get_history": self._session_history_handler,
            "session.close": self._session_close_handler,
            "session.compact": self._session_compact_handler,
            "session.list": self._session_list_handler,
            "session.open": self._session_open_handler,
            "memory.set": self._memory_set_handler,
            "memory.list": self._memory_list_handler,
            "memory.forget": self._memory_forget_handler,
            "permission.respond": self._permission_respond_handler,
            "run.list": self._run_list_handler,
            "run.resume": self._run_resume_handler,
        }.items():
            server.register(method, handler)

    async def run(self) -> None:
        self._start_time = time.monotonic()
        self._config = get_config()
        setup_logging(self._config)
        # Core 启动时创建权限管理器
        self._permission_manager = PermissionManager(
            policy_file=Path(
                os.environ.get("KAMA_POLICY_FILE", "~/.kama/policy.toml")
            ).expanduser(),
            timeout_s=self._config.permission.timeout_s,
        )

        if self._config.trace.enabled:
            self._trace = TraceWriter(Path(self._config.trace.file).expanduser())
            await self._trace.start()
            self._bus.subscribe(self._trace_event_handler)
        self._bus.unsubscribe(self._broadcaster.handle)
        self._broadcaster = IpcEventBroadcaster(trace=self._trace)
        self._bus.subscribe(self._broadcaster.handle)

        server = SocketServer(
            self._config.host,
            self._config.port,
            self._broadcaster,
            trace=self._trace,
        )
        # 先存好 method → handler；SocketServer 收到请求后才按这个名字取出并调用。
        self._register_handlers(server)

        try:
            store = self._get_store()
            assert store.db is not None
            database = store.db
            # 先取得数据库所有权、迁移旧资料并重建会话索引，再开放服务入口。
            # start_instance 只标记旧任务中断，不会自动把有副作用的工具重新执行。
            await database.start_instance()
            await asyncio.to_thread(migrate_legacy, database, self._sessions_root)
            self._session_manager()

            async def heartbeat() -> None:
                while True:
                    await database.heartbeat()
                    await asyncio.sleep(5)

            self._heartbeat_task = asyncio.create_task(heartbeat())
            self._mcp_manager = McpServerManager()
            if self._config.mcp.servers:
                await self._mcp_manager.start_all(self._config.mcp.servers)
            # 工具目录准备好后再接受客户端消息，首轮 Run 才不会漏掉仍在发现中的 MCP 工具。
            # start 内部用 asyncio.start_server 登记新连接回调，连接建立后进入 _read_loop 等数据。
            addr = await server.start()
            logger.info("kama-core %s listening addr=%s", kama_claude.__version__, addr)
            logger.info("config: %s", self._config)

            loop = asyncio.get_running_loop()
            shutdown = asyncio.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, shutdown.set)
                except NotImplementedError:
                    # Windows 的 Ctrl+C 由 asyncio.run() 取消主任务，随后执行 finally。
                    pass
            await shutdown.wait()
        finally:
            logger.info("shutting down")
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                await asyncio.gather(self._heartbeat_task, return_exceptions=True)
            server.close()
            try:
                tasks = set(self._running_runs)
                if self._current_run_task is not None and not self._current_run_task.done():
                    tasks.add(self._current_run_task)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                if self._sessions is not None:
                    await self._sessions.shutdown()
                if self._mcp_manager is not None:
                    await self._mcp_manager.stop_all()
                await asyncio.gather(*self._maintenance_tasks, return_exceptions=True)
                try:
                    await self._broadcaster.flush()
                except TimeoutError:
                    logger.warning("IPC event delivery timed out during shutdown")
            finally:
                try:
                    await self._broadcaster.close()
                finally:
                    try:
                        await server.stop()
                    finally:
                        if self._trace is not None:
                            self._bus.unsubscribe(self._trace_event_handler)
                            await self._trace.stop()
                        if self._store is not None and self._store.db is not None:
                            self._bus.database = None
                            self._store.db.close()
            logger.info("shutdown complete")


# 同步入口：启动 CoreApp 事件循环
def run() -> None:
    try:
        asyncio.run(CoreApp().run())
    except KeyboardInterrupt:
        pass
