from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from kama_claude.core import daemon, runner
from kama_claude.core.config import KamaConfig, TraceConfig
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.client import SocketClient
from kama_claude.core.ipc.server import SocketServer
from kama_claude.core.llm.types import LlmResponse


@pytest.mark.parametrize("active_runs", [0, 2])
# 功能：Windows 取消主任务时关闭所有客户端，有运行中的 Agent 时先落盘并发送取消结束事件
# 设计：保留真实 Core、TCP 与事件文件，仅替换模型，覆盖空闲和正在执行任务两种退出状态
async def test_core_cancellation_closes_clients_and_finishes_run(
    free_port: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    active_runs: int,
) -> None:
    ready, entered = asyncio.Event(), asyncio.Event()
    entered_runs: set[str] = set()
    config = KamaConfig(port=free_port, trace=TraceConfig(file=str(tmp_path / "trace.jsonl")))
    server: SocketServer | None = None

    class WaitingProvider:
        # 模拟正在等待模型响应，整个测试不会访问外部 API
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            entered_runs.add(run_id)
            if len(entered_runs) == active_runs:
                entered.set()
            await asyncio.Event().wait()
            raise AssertionError("Model call should have been cancelled")

    class ReadyServer(SocketServer):
        # 通知测试真实 TCP 监听已经建立
        async def start(self) -> str:
            address = await super().start()
            ready.set()
            return address

    # 保存实际服务对象，供退出后检查是否仍有连接任务
    def create_server(host: str, port: int, broadcaster: Any, trace: Any = None) -> SocketServer:
        nonlocal server
        server = ReadyServer(host, port, broadcaster, trace=trace)
        return server

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAMA_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(daemon, "SocketServer", create_server)
    monkeypatch.setattr(daemon, "get_config", lambda: config)
    monkeypatch.setattr(daemon, "setup_logging", lambda config: None)
    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "add_signal_handler",
        MagicMock(side_effect=NotImplementedError),
    )
    caplog.set_level(logging.INFO, logger=daemon.__name__)
    core = CoreApp()
    task = asyncio.create_task(core.run())
    clients = [SocketClient("127.0.0.1", free_port) for _ in range(2)]
    loops: list[asyncio.Task[None]] = []
    events: list[dict[str, Any]] = []

    # 记录订阅者在连接断开前真正收到的结束事件
    async def collect(event: dict[str, Any]) -> None:
        events.append(event)

    clients[0].on_event(collect)
    try:
        await asyncio.wait_for(ready.wait(), 5)
        for client in clients:
            await client.connect()
            loops.append(asyncio.create_task(client.run_event_loop()))
        await clients[0].send_command("event.subscribe", {"topics": ["*"]})
        await clients[1].send_command("core.ping", {"client": "idle-client"})
        run_ids = []
        for _ in range(active_runs):
            result = await clients[1].send_command("agent.run", {"goal": "Wait for cancellation"})
            run_ids.append(result["run_id"])
        if active_runs:
            await asyncio.wait_for(entered.wait(), 2)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        await asyncio.wait_for(asyncio.gather(*loops), 1)
        assert server is not None and not server._connections
        assert "shutting down" in caplog.messages
        assert "shutdown complete" in caplog.messages
        records = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
        assert any(record["kind"] == "command" for record in records)
        assert any(record["kind"] == "response" for record in records)
        assert not core._running_runs
        if active_runs:
            assert {record["layer"] for record in records} == {"ipc", "event", "llm"}
            assert any(record["kind"] == "push" for record in records)
            assert core._current_run_task is not None and core._current_run_task.cancelled()
            finished = {event["run_id"]: event for event in events if event["type"] == "run.finished"}
            assert set(finished) == set(run_ids)
            for run_id in run_ids:
                assert finished[run_id]["reason"] == "cancelled"
                persisted = [
                    json.loads(line)
                    for line in next((tmp_path / "sessions").glob(f"*/runs/{run_id}/events.jsonl"))
                    .read_text(encoding="utf-8")
                    .splitlines()
                ]
                assert persisted[-1]["type"] == "run.finished"
                assert persisted[-1]["reason"] == "cancelled"
    finally:
        await asyncio.gather(*(client.close() for client in clients))
        await asyncio.gather(*loops, return_exceptions=True)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# 功能：真实同步入口收到 SIGINT 后正常退出，已有客户端不会引发异常堆栈
# 设计：独立子进程在建立两条真实连接后向自身发送信号，覆盖 asyncio.run 的 Ctrl+C 转换
def test_core_entrypoint_sigint_exits_without_traceback() -> None:
    script = textwrap.dedent(
        """
        import asyncio
        import signal
        import tempfile
        from pathlib import Path
        from kama_claude.core import daemon
        from kama_claude.core.config import KamaConfig, LoggingConfig, TraceConfig
        from kama_claude.core.ipc.server import SocketServer

        original_start = SocketServer.start
        clients = []

        # 监听建立后保留两条连接，随后在主线程触发与 Ctrl+C 相同的信号处理
        async def start_with_clients(self):
            address = await original_start(self)
            port = self._server.sockets[0].getsockname()[1]
            for _ in range(2):
                reader, writer = await asyncio.open_connection('127.0.0.1', port)
                clients.append(writer)
                writer.write(b'{"jsonrpc":"2.0","id":"1","method":"core.ping","params":{}}\\n')
                await writer.drain()
                await reader.readline()
            asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGINT)
            return address

        SocketServer.start = start_with_clients
        with tempfile.TemporaryDirectory(prefix='kama-shutdown-') as trace_dir:
            daemon.get_config = lambda: KamaConfig(
                port=0, logging=LoggingConfig(file=''),
                trace=TraceConfig(file=str(Path(trace_dir) / 'trace.jsonl')),
            )
            daemon.run()
        print('CLEAN_EXIT')
        """
    )
    env = os.environ.copy()
    env["ANTHROPIC_API_KEY"] = ""
    env["ANTHROPIC_AUTH_TOKEN"] = ""
    env["PYTHONUTF8"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "CLEAN_EXIT" in result.stdout
    assert "shutdown complete" in result.stderr
    assert "Traceback" not in result.stderr
