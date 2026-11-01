from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from kama_claude.cli.commands.run import _run_async
from kama_claude.core.config import KamaConfig
from kama_claude.core.transport.socket_client import SocketClient


@pytest.mark.parametrize("respond_to_run", [False, True])
# 功能：Core 在命令响应前或任务结束前断开时，CLI 返回失败而不永久等待
# 设计：真实 TCP 服务主动关闭连接，分别覆盖 pending RPC 和等待结束事件两种状态
async def test_cli_run_exits_when_core_disconnects(respond_to_run: bool) -> None:
    # 完成订阅后接收目标，再在指定阶段主动断开
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        subscribe = json.loads(await reader.readline())
        writer.write(json.dumps({"jsonrpc": "2.0", "id": subscribe["id"], "result": {}}).encode() + b"\n")
        await writer.drain()
        run = json.loads(await reader.readline())
        if respond_to_run:
            writer.write(json.dumps({"jsonrpc": "2.0", "id": run["id"], "result": {"run_id": "r1"}}).encode() + b"\n")
            await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        assert await asyncio.wait_for(_run_async("test", KamaConfig(port=port)), 2) == 1


# 功能：其他客户端的结束事件不能提前结束或污染本次 CLI 任务
# 设计：在返回本次 run_id 前先推送其他任务失败事件，再发送本次成功事件以覆盖缓冲与过滤
async def test_cli_run_filters_other_runs(capsys: pytest.CaptureFixture[str]) -> None:
    # 按顺序发送订阅响应、无关任务事件、本次响应和本次结束事件
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        subscribe = json.loads(await reader.readline())
        writer.write(json.dumps({"jsonrpc": "2.0", "id": subscribe["id"], "result": {}}).encode() + b"\n")
        writer.write(json.dumps({"kind": "event", "event": {"type": "run.finished", "run_id": "other", "status": "failed"}}).encode() + b"\n")
        await writer.drain()
        run = json.loads(await reader.readline())
        messages = [
            {"jsonrpc": "2.0", "id": run["id"], "result": {"run_id": "mine"}},
            {"kind": "event", "event": {"type": "run.started", "run_id": "mine"}},
            {"kind": "event", "event": {"type": "run.finished", "run_id": "mine", "status": "success", "steps": 1}},
        ]
        for message in messages:
            writer.write(json.dumps(message).encode() + b"\n")
        await writer.drain()
        await reader.read()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        assert await asyncio.wait_for(_run_async("test", KamaConfig(port=port)), 2) == 0
    output = capsys.readouterr().out
    assert "[run] mine" in output
    assert "[run] success" in output
    assert "failed" not in output


# 功能：SocketClient 的待响应命令在 EOF 后收到连接错误
# 设计：仅关闭服务端写流，确认调用者不会被误当成主动取消或一直挂起
async def test_pending_rpc_fails_on_eof() -> None:
    # 收到命令后立即关闭，不发送响应
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        client = SocketClient("127.0.0.1", server.sockets[0].getsockname()[1])
        await client.connect()
        loop_task = asyncio.create_task(client.run_event_loop())
        try:
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(client.send_command("core.ping", {"client": "test"}), 2)
        finally:
            await asyncio.gather(loop_task, return_exceptions=True)
            await client.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows process probing")
# 功能：Windows 查询 PID 状态不调用可能结束进程的 os.kill(pid, 0)
# 设计：查询当前测试进程并禁止发送信号，确认状态检查只读且保留 PID 文件
def test_windows_pid_probe_is_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kama_claude.cli.commands import core

    pid_file = tmp_path / "core.pid"
    pid_file.write_text(str(os.getpid()), encoding="utf-8")
    monkeypatch.setattr(core, "_PID_FILE", pid_file)
    kill = Mock(side_effect=AssertionError("PID probing must not send a signal"))
    monkeypatch.setattr(core.os, "kill", kill)
    assert core._running_pid() == os.getpid()
    assert pid_file.exists()
    kill.assert_not_called()
