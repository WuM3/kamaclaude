from __future__ import annotations

import asyncio
import datetime
import logging
import signal
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel

import kama_claude
from kama_claude.core.bus.commands import (
    AgentRunCommand,
    AgentRunResult,
    EventSubscribeCommand,
    EventSubscribeResult,
    PingCommand,
    PongResult,
)
from kama_claude.core.bus.events import RunFinishedEvent
from kama_claude.core.config import KamaConfig, get_config
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.broadcaster import IpcEventBroadcaster
from kama_claude.core.ipc.replay import EventReplay
from kama_claude.core.ipc.server import SocketServer, get_connection_writer
from kama_claude.core.logging_setup import setup_logging
from kama_claude.core.runs import events_file, new_run_id
from kama_claude.core.trace.record import TraceRecord
from kama_claude.core.trace.writer import TraceWriter

logger = logging.getLogger(__name__)


class CoreApp:
    # 记录服务创建时间，供 ping 计算运行时长
    def __init__(self) -> None:
        self._start_time = time.monotonic()
        self._bus = EventBus()
        self._broadcaster = IpcEventBroadcaster()
        self._bus.subscribe(self._broadcaster.handle)
        self._current_run_task: asyncio.Task[ExecutionContext] | None = None
        self._running_runs: set[asyncio.Task[ExecutionContext]] = set()
        self._config: KamaConfig | None = None
        self._trace: TraceWriter | None = None
        self._maintenance_tasks: set[asyncio.Task[None]] = set()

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
        from kama_claude.core.runner import AgentRunner

        assert self._config is not None
        cmd = AgentRunCommand.model_validate(params)

        run_id = new_run_id()
        runner = AgentRunner(self._config, bus=self._bus, trace=self._trace)
        self._current_run_task = asyncio.create_task(runner.run(cmd.goal, run_id=run_id))
        self._running_runs.add(self._current_run_task)
        self._current_run_task.add_done_callback(lambda task: self._report_run_result(run_id, task))
        return AgentRunResult(run_id=run_id)

    # 读取后台任务结果；初始化等未预期异常也广播失败，避免客户端等待失联任务
    def _report_run_result(self, run_id: str, task: asyncio.Task[ExecutionContext]) -> None:
        self._running_runs.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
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
        sub_id = self._broadcaster.subscribe(
            writer,
            cmd.topics,
            cmd.scope,
            paused=cmd.replay_from_run is not None,
        )
        if cmd.replay_from_run is not None:
            try:
                replayed_count, high_watermark = await EventReplay(
                    events_file(cmd.replay_from_run)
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
        count, _ = await EventReplay(events_file(run_id)).send(
            writer,
            self._broadcaster,
            topics,
        )
        return count

    # 启动守护进程：加载配置、初始化日志、启动 TCP 服务器，并等待退出信号
    async def run(self) -> None:
        self._start_time = time.monotonic()
        self._config = get_config()
        setup_logging(self._config)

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
        server.register("core.ping", self._ping_handler)
        server.register("agent.run", self._agent_run_handler)
        server.register("event.subscribe", self._subscribe_handler)

        try:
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
            server.close()
            try:
                tasks = set(self._running_runs)
                if self._current_run_task is not None and not self._current_run_task.done():
                    tasks.add(self._current_run_task)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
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
            logger.info("shutdown complete")


# 同步入口：启动 CoreApp 事件循环
def run() -> None:
    try:
        asyncio.run(CoreApp().run())
    except KeyboardInterrupt:
        pass
