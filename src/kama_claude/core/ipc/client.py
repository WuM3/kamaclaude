from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from kama_claude.core.ipc.protocol import IpcError, JsonRpcRequest

__all__ = ["SocketClient", "IpcError"]

EventHandler = Callable[[dict[str, Any]], Awaitable[None]]
_MAX_LINE_BYTES = 1 * 1024 * 1024


class SocketClient:
    # 保存连接、待响应请求和每次运行已交付的事件序号
    def __init__(
        self,
        host: str,
        port: int,
        *,
        request_timeout: float = 30.0,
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

    # 建立一条同时承载命令响应与事件推送的 TCP 连接
    async def connect(self) -> None:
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
        self._writer.write(request.model_dump_json().encode() + b"\n")
        await self._writer.drain()

    # 创建取件 Future，发送请求，并限时等待相同 id 的响应
    async def send_command(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        req_id = self._next_id()
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = future
        try:
            await self._write(JsonRpcRequest(id=req_id, method=method, params=params))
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
                    line = await self._reader.readline()
                except (OSError, ValueError):
                    break
                if not line:
                    break
                await self._dispatch(line)
        finally:
            self._fail_pending()

    # 异步 IPC 消息分发函数。接收到一条消息后，判断它是事件通知还是请求响应，然后交给对应的处理逻辑。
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
            if isinstance(run_id, str) and isinstance(seq, int) and seq > 0:
                #去重与过滤旧事件，并不保证事件连续。比如从 3 直接跳到 6，也会处理。
                if seq <= self._last_sequences.get(run_id, 0):
                    return
            for handler in list(self._event_handlers):
                await handler(event)
            if isinstance(run_id, str) and isinstance(seq, int) and seq > 0:
                self._last_sequences[run_id] = seq
            return

        #处理请求响应：找到对应的 Future
        request_id = msg.get("id")
        future = self._pending.pop(request_id, None) if isinstance(request_id, str) else None
        if future is None or future.done():
            return
        if "error" in msg:
            future.set_exception(IpcError.from_response(msg["error"]))
        else:
            future.set_result(msg.get("result") or {})
    #总结：_dispatch() 的本质是一个消息路由器。
    #- 收到事件通知，就找到所有注册的 handler 并执行。
    #- 收到请求响应，就根据 id 找到对应的 Future，把结果或异常交还给等待它的协程。

    #事件通知：服务端主动向客户端推送某个事件，不需要客户端针对每条事件单独发起请求。
    #请求响应：客户端主动发起请求，服务端处理完成后返回结果。