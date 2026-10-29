from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from kama_claude.core.bus.envelope import INVALID_REQUEST
from kama_claude.core.transport.socket_server import SocketServer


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
