from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from kama_claude.core.ipc.protocol import IpcError, JsonRpcRequest

__all__ = ["SocketClient", "IpcError"]

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
_MAX_LINE_BYTES = 64 * 1024 * 1024


class SocketClient:
    # 保存连接、待响应请求和每次运行已交付的事件序号
    def __init__(
        self,
        host: str,
        port: int,
        *,
        request_timeout: float | None = 30.0,
        last_sequences: dict[str, int] | None = None,
    ) -> None:
        self._host, self._port = host, port
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._event_handlers: list[EventHandler] = []
        self._request_timeout = request_timeout
        self._last_sequences = dict(last_sequences or {})

    @property
    # 返回游标副本，供界面重连时保存续传位置
    def last_sequences(self) -> dict[str, int]:
        return dict(self._last_sequences)

    def seed_sequences(self, sequences: dict[str, int]) -> None:
        self._last_sequences.update(sequences)

    # 建立一条同时承载命令响应与事件推送的 TCP 连接
    async def connect(self) -> None:
        # TUI/CLI 在这里连接 Core；Core 的 asyncio 随后安排 _handle_connection 处理这个连接。
        self._reader, self._writer = await asyncio.open_connection(
            self._host,
            self._port,
            limit=_MAX_LINE_BYTES,
        )

    # 关闭连接并通知所有尚未收到响应的调用者
    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await asyncio.wait_for(self._writer.wait_closed(), 1.0)
            except (OSError, TimeoutError):
                pass
        self._fail_pending()

    # 给待响应请求设置连接异常，避免命令永久等待
    def _fail_pending(self) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(ConnectionError("core disconnected before RPC response"))
        self._pending.clear()

    # 登记收到事件后的轻量回调
    def on_event(self, handler: EventHandler) -> None:
        self._event_handlers.append(handler)

    # 为每个请求生成唯一编号
    @staticmethod
    def _next_id() -> str:
        return str(uuid.uuid4())

    # 以 NDJSON 格式写出一条完整请求
    async def _write(self, request: JsonRpcRequest) -> None:
        if self._writer is None:
            raise RuntimeError("not connected — call connect() first")
        # 加换行后交给连接发送；Core 的 reader.readline() 以这个换行判断一条请求已收齐。
        self._writer.write(request.model_dump_json().encode() + b"\n")
        # 这里只等发送缓冲可继续写；Core 处理完没有，要由下面 send_command 等响应判断。
        await self._writer.drain()

    # TUI/CLI 调用：把 method（如 session.send_message）和 params 发给 Core，再等它的响应。
    async def send_command(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._next_id()
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            await self._write(JsonRpcRequest(id=req_id, method=method, params=params))
            # run_event_loop 收到同 id 的响应后，_dispatch 会设置这个 future，本句才返回结果。
            return await asyncio.wait_for(future, self._request_timeout)
        finally:
            self._pending.pop(req_id, None)
            if not future.done():
                future.cancel()

    # 持续读取一行消息，连接异常或 EOF 后清理全部待响应请求
    async def run_event_loop(self) -> None:
        if self._reader is None:
            raise RuntimeError("not connected — call connect() first")
        try:
            while True:
                try:
                    # 这是客户端等 Core 的响应/事件；接用户请求的是服务端 SocketServer._read_loop。
                    line = await self._reader.readline()
                except (OSError, ValueError):
                    break
                if not line:
                    break
                await self._dispatch(line)
        finally:
            self._fail_pending()

    # 优先识别 event.push 通知，再按 id 配对命令响应；兼容旧事件信封
    async def _dispatch(self, message: bytes | dict[str, Any]) -> None:
        try:
            msg = json.loads(message) if isinstance(message, bytes) else message
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(msg, dict):
            return

        event = None
        if msg.get("method") == "event.push":
            params = msg.get("params", {})
            if isinstance(params, dict):
                event = params.get("event")
        elif msg.get("kind") == "event":
            event = msg.get("event")
        if isinstance(event, dict):
            run_id, seq = event.get("run_id"), event.get("seq")
            sequenced = not str(event.get("type", "")).startswith("session.")
            if sequenced and isinstance(run_id, str) and isinstance(seq, int) and seq > 0:
                if seq <= self._last_sequences.get(run_id, 0):
                    return
            for handler in list(self._event_handlers):
                await handler(event)
            if sequenced and isinstance(run_id, str) and isinstance(seq, int) and seq > 0:
                self._last_sequences[run_id] = seq
            return

        request_id = msg.get("id")
        future = self._pending.pop(request_id, None) if isinstance(request_id, str) else None
        if future is None or future.done():
            return
        if "error" in msg:
            future.set_exception(IpcError.from_response(msg["error"]))
        else:
            future.set_result(msg.get("result") or {})
