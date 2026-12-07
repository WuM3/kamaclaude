from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from kama_claude.core import app as app_module
from kama_claude.core.app import CoreApp
from kama_claude.core.config import KamaConfig, TraceConfig
from kama_claude.core.transport.socket_server import SocketServer


# 主任务取消时仍关闭服务，并确认 ping 处理函数已注册
async def test_run_registers_ping_and_stops_on_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()

    # 通知测试服务已完成启动，让取消发生在等待退出信号期间
    async def start_server() -> str:
        started.set()
        return "127.0.0.1:7437"

    server = MagicMock(spec=SocketServer)
    server.start = AsyncMock(side_effect=start_server)
    server.stop = AsyncMock()
    monkeypatch.setattr(
        app_module, "SocketServer", lambda host, port, broadcaster=None, trace=None: server
    )
    monkeypatch.setattr(
        app_module, "get_config", lambda: KamaConfig(trace=TraceConfig(enabled=False))
    )
    monkeypatch.setattr(app_module, "setup_logging", lambda config: None)
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "add_signal_handler",
        MagicMock(side_effect=NotImplementedError),
    )

    app = CoreApp()
    task = asyncio.create_task(app.run())
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert server.register.call_count == 17
    server.register.assert_any_call("memory.set", app._memory_set_handler)
    server.register.assert_any_call("memory.list", app._memory_list_handler)
    server.register.assert_any_call("memory.forget", app._memory_forget_handler)
    server.register.assert_any_call("run.resume", app._run_resume_handler)
    server.register.assert_any_call("session.list", app._session_list_handler)
    server.register.assert_any_call("core.ping", app._ping_handler)
    server.register.assert_any_call("agent.run", app._agent_run_handler)
    server.register.assert_any_call("event.subscribe", app._subscribe_handler)
    server.register.assert_any_call("session.send_message", app._session_send_handler)
    server.register.assert_any_call("permission.respond", app._permission_respond_handler)
    server.stop.assert_awaited_once()
