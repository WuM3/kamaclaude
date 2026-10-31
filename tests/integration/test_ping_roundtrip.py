from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys

import pytest


# 功能：验证真实 daemon 响应 core.ping 命令并返回包含版本、uptime、时间戳的 PongResult
# 设计：通过原始 TCP 连接发送 JSON-RPC 帧（不经过任何 SDK 客户端层），直接验证 wire 协议的端到端正确性
async def test_ping_returns_pong(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
    req = {
        "jsonrpc": "2.0",
        "id": "test-1",
        "method": "core.ping",
        "params": {"client": "test/0.0.1"},
    }
    writer.write((json.dumps(req) + "\n").encode())
    await writer.drain()

    line = await asyncio.wait_for(reader.readline(), timeout=5.0)
    writer.close()
    await writer.wait_closed()

    resp = json.loads(line)
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == "test-1"
    assert "result" in resp
    assert resp["result"]["server_version"] == "0.0.1"
    assert resp["result"]["uptime_ms"] >= 0
    assert "received_at" in resp["result"]


# 功能：验证调用未注册方法时 daemon 返回 METHOD_NOT_FOUND 错误码（-32601）
# 设计：检查精确的 JSON-RPC 错误码，确认 SocketServer 的路由失败路径符合 JSON-RPC 2.0 规范
async def test_unknown_method_returns_error(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
    req = {
        "jsonrpc": "2.0",
        "id": "test-2",
        "method": "core.nonexistent",
        "params": {},
    }
    writer.write((json.dumps(req) + "\n").encode())
    await writer.drain()

    line = await asyncio.wait_for(reader.readline(), timeout=5.0)
    writer.close()
    await writer.wait_closed()

    resp = json.loads(line)
    assert "error" in resp
    assert resp["error"]["code"] == -32601  # METHOD_NOT_FOUND


@pytest.mark.parametrize("payload", [b"not valid json\n", b"\xff\n"])
# 无效 JSON 和无效文本编码都返回解析错误
async def test_invalid_json_returns_error(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
    payload: bytes,
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
    writer.write(payload)
    await writer.drain()

    line = await asyncio.wait_for(reader.readline(), timeout=5.0)
    writer.close()
    await writer.wait_closed()

    resp = json.loads(line)
    assert "error" in resp
    assert resp["error"]["code"] == -32700  # PARSE_ERROR


@pytest.mark.parametrize("params", [{}, {"client": 123}, {"client": "test", "extra": True}])
# 缺少参数、参数类型错误或未知参数都使用 -32602，并保留请求编号
async def test_invalid_ping_params_returns_error(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
    params: dict[str, object],
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
    try:
        request = {"jsonrpc": "2.0", "id": "bad-params", "method": "core.ping", "params": params}
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        response = json.loads(await asyncio.wait_for(reader.readline(), timeout=5.0))
    finally:
        writer.close()
        await writer.wait_closed()

    assert response["id"] == "bad-params"
    assert response["error"]["code"] == -32602


# 同一连接中的多条消息以换行分隔，并分别返回对应编号的响应
async def test_multiple_requests_on_one_connection(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", free_port)
    request = {"jsonrpc": "2.0", "method": "core.ping", "params": {"client": "test"}}
    try:
        for request_id in ("first", "second"):
            writer.write(json.dumps({**request, "id": request_id}).encode() + b"\n")
        await writer.drain()
        responses = [
            json.loads(await asyncio.wait_for(reader.readline(), timeout=5.0)) for _ in range(2)
        ]
    finally:
        writer.close()
        await writer.wait_closed()

    assert [response["id"] for response in responses] == ["first", "second"]
    assert all("result" in response for response in responses)


# 使用真正的 CLI 子进程验证 Typer 到 TCP 服务的完整调用链
async def test_cli_ping_roundtrip(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    env = os.environ.copy()
    env.update(KAMA_HOST="127.0.0.1", KAMA_PORT=str(free_port), KAMA_LOG_FILE="")
    # 在线程中等待同步子进程，避免阻塞测试事件循环及依赖 Windows 异步命名管道。
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "kama_claude.cli", "ping"],
        env=env,
        capture_output=True,
        timeout=5.0,
        check=False,
    )

    assert result.returncode == 0, result.stderr.decode()
    assert "pong server=0.0.1" in result.stdout.decode()
    assert "latency=" in result.stdout.decode()
