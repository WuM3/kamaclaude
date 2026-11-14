from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from kama_claude.core.ipc.broadcaster import IpcEventBroadcaster
from kama_claude.core.ipc.protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    HandlerError,
    IpcError,
    JsonRpcError,
    JsonRpcRequest,
    JsonRpcSuccess,
    make_error,
)
from kama_claude.core.persistence.database import StorageError
from kama_claude.core.trace.record import TraceRecord
from kama_claude.core.trace.writer import TraceWriter

logger = logging.getLogger(__name__)

CommandHandler = Callable[[dict[str, Any]], Awaitable[Any]]

# 每个连接处理协程中，当前正在处理的 writer（供 handler 读取连接上下文）
_writer_var: ContextVar[asyncio.StreamWriter] = ContextVar("_writer_var")


# 返回当前 handler 调用所属连接的 StreamWriter
def get_connection_writer() -> asyncio.StreamWriter:
    return _writer_var.get()


_MAX_LINE_BYTES = 64 * 1024 * 1024  # 兼容 MCP 大结果，仍保持单帧上限


class SocketServer:
    # 保存监听地址和方法注册表
    def __init__(
        self,
        host: str,
        port: int,
        broadcaster: IpcEventBroadcaster | None = None,
        trace: TraceWriter | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._handlers: dict[str, CommandHandler] = {}
        self._server: asyncio.AbstractServer | None = None
        self._broadcaster = broadcaster
        self._trace = trace
        self._connections: dict[asyncio.StreamWriter, asyncio.Task[None]] = {}
        self._closing = False

    # 注册一个方法名对应的命令处理函数
    def register(self, method: str, handler: CommandHandler) -> None:
        # CoreApp 传入名字和方法；这里只存下，例如 session.send_message → _session_send_handler。
        self._handlers[method] = handler

    # 启动 TCP 服务器；若端口已被占用则退出进程
    async def start(self) -> str:
        try:
            _r, w = await asyncio.open_connection(self._host, self._port)
            w.close()
            await w.wait_closed()
            raise SystemExit(f"core already running at {self._host}:{self._port}")
        except (ConnectionRefusedError, OSError):
            pass

        # 真正启动监听
        self._closing = False
        # 告诉 asyncio：TUI/CLI 连上这个端口后，调用 _handle_connection(reader, writer)。
        # reader/writer 由 asyncio 提供；发送端 write() 不会直接调用 Core 中的 Python 函数。
        self._server = await asyncio.start_server(
            self._handle_connection,
            host=self._host,
            port=self._port,
            limit=_MAX_LINE_BYTES,
        )
        return f"{self._host}:{self._port}"

    # 停止接收新连接和新命令，保留已有连接供退出事件发送
    def close(self) -> None:
        self._closing = True
        if self._server is not None:
            self._server.close()

    # 关闭全部客户端并回收连接任务，再等待监听服务完全停止
    async def stop(self) -> None:
        self.close()
        if self._server is None:
            return
        connections = list(self._connections.items())
        for writer, task in connections:
            writer.close()
            task.cancel()
        await asyncio.gather(*(task for _, task in connections), return_exceptions=True)
        await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)

    # 处理单个客户端连接，完成后关闭写流
    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections[writer] = task
        peer = writer.get_extra_info("peername", "<unknown>")
        logger.debug("client connected: %s", peer)
        try:
            if self._closing:
                return
            # 新连接已经建立；进入持续读请求的循环，没有数据时等在 reader.readline()。
            await self._read_loop(reader, writer)
        except OSError:
            logger.debug("client connection lost: %s", peer)
        finally:
            try:
                if self._broadcaster is not None:
                    self._broadcaster.unsubscribe(writer)
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
                except asyncio.CancelledError:
                    writer.transport.abort()
                    raise
                except (OSError, TimeoutError):
                    writer.transport.abort()
            finally:
                self._connections.pop(writer, None)
                logger.debug("client disconnected: %s", peer)

    # 持续读取换行分隔的 JSON 行并逐行分发处理
    async def _read_loop(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        pending: set[asyncio.Task[None]] = set()

        # 每条请求独立处理，长会话等待期间仍能在同一连接接收审批响应
        async def dispatch(line: bytes) -> None:
            try:
                await self._handle_line(line, writer)
            except OSError:
                logger.debug("client disconnected before RPC response")

        try:
            while True:
                try:
                    # 没收到完整一行就等在这里；TUI 的 _write 发来带换行的请求后，返回这一行字节。
                    # 这是实际接收请求的位置；一行不等于一个 TCP 包，后面才解析和检查内容。
                    line = await reader.readline()
                except ValueError:
                    await self._send(writer, make_error(None, INVALID_REQUEST, "Request too large"))
                    return

                if not line or self._closing:
                    return
                # 读取按行进行，处理交给独立 Task；本轮 Run 未结束也能继续读取审批等请求。
                task = asyncio.create_task(dispatch(line))
                pending.add(task)
                task.add_done_callback(pending.discard)
        finally:
            # 只回收连接侧等待任务；Core 用 shield 保护的 Run 会继续执行。
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    # 解析单行 JSON-RPC 请求并调用对应 handler，将结果或错误写回客户端
    async def _handle_line(self, line: bytes, writer: asyncio.StreamWriter) -> None:
        try:
            # line 已由 _read_loop 收到；此处只把收到的 JSON 字节转成字典。
            raw: Any = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            await self._send(writer, make_error(None, PARSE_ERROR, f"Parse error: {e}"))
            return

        try:
            # 数据早已收到；这里只检查 method、params 等字段，并构造 req，绝不负责等网络数据。
            req = JsonRpcRequest.model_validate(raw)
        except ValidationError as e:
            await self._send(writer, make_error(None, INVALID_REQUEST, "Invalid Request", str(e)))
            return

        if self._trace is not None:
            self._trace.emit(
                TraceRecord(
                    ts=datetime.now(UTC).isoformat(),
                    direction="CLIENT→CORE",
                    layer="ipc",
                    kind="command",
                    client_id=str(writer.get_extra_info("peername", "<unknown>")),
                    data={"method": req.method, "id": req.id, "params": req.params},
                )
            )

        # req.method 来自 TUI 的 send_command 第一个参数；按名字取回启动时登记的 CoreApp 方法。
        handler = self._handlers.get(req.method)
        if handler is None:
            await self._send(
                writer,
                make_error(req.id, METHOD_NOT_FOUND, f"Method not found: {req.method}"),
            )
            return

        _writer_var.set(writer)
        try:
            # 此时才调用：本例进入 CoreApp._session_send_handler，再到 SessionManager.send_message。
            result = await handler(req.params)
        except IpcError as exc:
            await self._send(writer, make_error(req.id, exc.code, exc.message))
            return
        except HandlerError as exc:
            await self._send(writer, make_error(req.id, exc.code, str(exc), exc.data))
            return
        except ValidationError as e:
            await self._send(
                writer,
                make_error(req.id, INVALID_PARAMS, "Invalid params", str(e)),
            )
            return
        except StorageError as exc:
            logger.error("durable storage unavailable: %s", exc)
            await self._send(writer, make_error(req.id, -32030, str(exc)))
            return
        except Exception as e:
            logger.exception("handler %s raised: %s", req.method, e)
            await self._send(writer, make_error(req.id, INTERNAL_ERROR, "Internal error"))
            return

        result_data: Any = result.model_dump() if isinstance(result, BaseModel) else result
        await self._send(writer, JsonRpcSuccess(id=req.id, result=result_data))

    # 将 pydantic 消息序列化为 JSON 行并写入流，随后刷新缓冲区
    async def _send(self, writer: asyncio.StreamWriter, msg: BaseModel) -> None:
        writer.write(msg.model_dump_json().encode() + b"\n")
        await writer.drain()
        if self._trace is not None:
            data = msg.model_dump()
            result = data.get("result")
            run_id = result.get("run_id") if isinstance(result, dict) else None
            self._trace.emit(
                TraceRecord(
                    ts=datetime.now(UTC).isoformat(),
                    direction="CORE→CLIENT",
                    layer="ipc",
                    kind="error" if isinstance(msg, JsonRpcError) else "response",
                    run_id=run_id if isinstance(run_id, str) else None,
                    client_id=str(writer.get_extra_info("peername", "<unknown>")),
                    data=data,
                )
            )
