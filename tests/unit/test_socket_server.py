from __future__ import annotations

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock

import pytest

from kama_claude.core.bus.envelope import INVALID_REQUEST
from kama_claude.core.transport.socket_server import SocketServer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# 功能：验证客户端断开后 SocketServer 调用 broadcaster.unsubscribe(writer) 清理订阅
# 设计：用内联 MockBroadcaster 捕获 unsubscribe 调用并设置 asyncio.Event，避免 sleep 轮询；
#       等待 Event 而非断言调用次数，确保时序正确性而不依赖竞态假设
async def test_broadcaster_unsubscribe_called_on_disconnect() -> None:
    unsubscribed = asyncio.Event()

    class MockBroadcaster:
        def unsubscribe(self, writer: object) -> None:
            unsubscribed.set()

    port = _free_port()
    server = SocketServer("127.0.0.1", port, broadcaster=MockBroadcaster())  # type: ignore[arg-type]
    await server.start()

    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        await writer.wait_closed()

        await asyncio.wait_for(unsubscribed.wait(), timeout=2.0)
    finally:
        await server.stop()


# 功能：验证不传入 broadcaster 时 SocketServer 仍可正常启动和停止（backward-compatible 默认值）
# 设计：直接实例化 SocketServer(host, port)（无 broadcaster），start/stop 不抛异常即为通过；
#       回归测试确保新参数的默认值 None 不破坏现有调用方
async def test_no_broadcaster_server_starts_and_stops() -> None:
    port = _free_port()
    server = SocketServer("127.0.0.1", port)
    await server.start()
    await server.stop()


# readline 超出限制时返回协议错误，避免连接处理任务直接崩溃
async def test_oversized_line_returns_error(monkeypatch: pytest.MonkeyPatch) -> None:
    server = SocketServer("127.0.0.1", 0)
    reader = asyncio.StreamReader(limit=8)
    reader.feed_data(b"123456789\n")
    reader.feed_eof()
    writer = MagicMock(spec=asyncio.StreamWriter)
    send = AsyncMock()
    monkeypatch.setattr(server, "_send", send)

    await server._read_loop(reader, writer)

    send.assert_awaited_once()
    response = send.await_args.args[1]
    assert response.id is None
    assert response.error.code == INVALID_REQUEST
    assert response.error.message == "Request too large"
