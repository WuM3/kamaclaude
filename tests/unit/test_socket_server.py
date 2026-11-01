from __future__ import annotations

import asyncio
import json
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


# 功能：服务停止时主动断开全部已有客户端，并完成连接任务的清理
# 设计：保留三条真实 TCP 连接直到 stop 返回，复现 Python 3.12 等待活动连接导致的超时
async def test_stop_closes_connected_clients() -> None:
    server = SocketServer("127.0.0.1", _free_port())

    # 用一次响应确认连接处理任务已启动，随后让客户端保持空闲
    async def echo(params: dict[str, object]) -> dict[str, object]:
        return params

    server.register("echo", echo)
    await server.start()
    clients: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
    try:
        for index in range(3):
            reader, writer = await asyncio.open_connection(server._host, server._port)
            clients.append((reader, writer))
            writer.write(
                json.dumps(
                    {"jsonrpc": "2.0", "id": str(index), "method": "echo", "params": {}}
                ).encode()
                + b"\n"
            )
            await writer.drain()
            await asyncio.wait_for(reader.readline(), 1)

        await asyncio.wait_for(server.stop(), 3)
        for reader, _ in clients:
            assert await asyncio.wait_for(reader.read(), 1) == b""
        assert not server._connections
        with pytest.raises(OSError):
            await asyncio.open_connection(server._host, server._port)
        await server.stop()
    finally:
        for _, writer in clients:
            writer.close()
        await asyncio.gather(*(writer.wait_closed() for _, writer in clients))
        await server.stop()


# 功能：服务停止时取消仍在等待的请求处理函数，客户端及时收到断开
# 设计：用事件固定请求停在 handler 内，覆盖仅关闭 socket 无法结束的连接处理任务
async def test_stop_cancels_in_progress_connection_handler() -> None:
    entered, cancelled = asyncio.Event(), asyncio.Event()
    server = SocketServer("127.0.0.1", _free_port())

    # 模拟正在等待外部结果的命令，取消时记录清理已执行
    async def blocked(params: dict[str, object]) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    server.register("blocked", blocked)
    await server.start()
    reader, writer = await asyncio.open_connection(server._host, server._port)
    try:
        writer.write(b'{"jsonrpc":"2.0","id":"1","method":"blocked","params":{}}\n')
        await writer.drain()
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(server.stop(), 3)
        assert cancelled.is_set()
        assert await asyncio.wait_for(reader.read(), 1) == b""
        assert not server._connections
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


# 功能：开始关闭后，已有连接也不能提交新的命令
# 设计：先完成握手再关闭监听，通过同一连接发送请求，检查 handler 不再执行
async def test_close_prevents_new_commands_on_existing_connection() -> None:
    server = SocketServer("127.0.0.1", _free_port())
    handler = AsyncMock(return_value={})
    server.register("probe", handler)
    await server.start()
    reader, writer = await asyncio.open_connection(server._host, server._port)
    request = b'{"jsonrpc":"2.0","id":"1","method":"probe","params":{}}\n'
    try:
        writer.write(request)
        await writer.drain()
        await asyncio.wait_for(reader.readline(), 1)
        server.close()
        writer.write(request)
        await writer.drain()
        assert await asyncio.wait_for(reader.readline(), 1) == b""
        handler.assert_awaited_once()
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


# 功能：连接正常关闭超时时，强制释放底层传输并移除连接登记
# 设计：直接模拟 wait_closed 超时，验证兜底动作而不依赖操作系统缓冲区大小
async def test_connection_close_timeout_aborts_transport() -> None:
    server = SocketServer("127.0.0.1", 0)
    reader = asyncio.StreamReader()
    reader.feed_eof()
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.wait_closed = AsyncMock(side_effect=TimeoutError)

    await server._handle_connection(reader, writer)

    writer.transport.abort.assert_called_once()
    assert not server._connections


# 功能：连接已经进入关闭阶段时，再收到取消也会释放底层传输
# 设计：将连接固定在 wait_closed 中再取消任务，覆盖服务 stop 与连接自行清理重叠的情况
async def test_cancellation_during_connection_close_aborts_transport() -> None:
    server = SocketServer("127.0.0.1", 0)
    reader = asyncio.StreamReader()
    reader.feed_eof()
    writer = MagicMock(spec=asyncio.StreamWriter)
    closing = asyncio.Event()

    # 保持连接关闭尚未完成，等待测试明确发出取消
    async def wait_closed() -> None:
        closing.set()
        await asyncio.Event().wait()

    writer.wait_closed = wait_closed
    task = asyncio.create_task(server._handle_connection(reader, writer))
    await asyncio.wait_for(closing.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    writer.transport.abort.assert_called_once()
    assert not server._connections
