from __future__ import annotations

import asyncio
import fnmatch
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from kama_claude.core.ipc.protocol import EventPushEnvelope, EventPushParams
from kama_claude.core.trace.record import TraceRecord
from kama_claude.core.trace.writer import TraceWriter

logger = logging.getLogger(__name__)


@dataclass
class _Sender:
    writer: asyncio.StreamWriter
    queue: asyncio.Queue[tuple[bytes, dict[str, Any], str | None]]
    task: asyncio.Task[None] | None = None


@dataclass
class _Subscription:
    sub_id: str
    writer: asyncio.StreamWriter
    topics: list[str]
    scope: str
    paused: bool = False
    pending: list[dict[str, Any]] = field(default_factory=list)


class IpcEventBroadcaster:
    # 为每条连接维护有界队列，慢客户端不会阻塞事件发布或其他连接
    def __init__(
        self,
        queue_size: int = 1024,
        drain_timeout: float = 5.0,
        trace: TraceWriter | None = None,
    ) -> None:
        self._subscriptions: list[_Subscription] = []
        self._senders: dict[asyncio.StreamWriter, _Sender] = {}
        self._queue_size = queue_size
        self._drain_timeout = drain_timeout
        self._trace = trace

    # 注册订阅；回放期间暂存实时事件，避免历史读取和实时登记之间漏消息
    def subscribe(
        self,
        writer: asyncio.StreamWriter,
        topics: list[str],
        scope: str = "global",
        *,
        paused: bool = False,
    ) -> str:
        if writer not in self._senders:
            sender = _Sender(writer, asyncio.Queue(maxsize=self._queue_size))
            self._senders[writer] = sender
            sender.task = asyncio.create_task(self._send_loop(sender))
        sub_id = f"sub-{uuid.uuid4().hex[:8]}"
        self._subscriptions.append(_Subscription(sub_id, writer, topics, scope, paused))
        return sub_id

    # 移除连接的全部订阅，并取消其独立发送任务
    def unsubscribe(self, writer: asyncio.StreamWriter) -> None:
        self._subscriptions = [sub for sub in self._subscriptions if sub.writer is not writer]
        sender = self._senders.pop(writer, None)
        if sender is not None and sender.task is not None:
            if sender.task is not asyncio.current_task():
                sender.task.cancel()

    def unsubscribe_id(self, writer: asyncio.StreamWriter, subscription_id: str) -> bool:
        previous = len(self._subscriptions)
        self._subscriptions = [
            sub
            for sub in self._subscriptions
            if not (sub.writer is writer and sub.sub_id == subscription_id)
        ]
        return len(self._subscriptions) != previous

    def activate_session(self, sub_id: str, high_watermark: int) -> None:
        # 回放时先缓冲实时事件；历史发送完后，只补发其最大 event_id 之后的部分。
        # 这样回放和实时推送交界处既不漏发，也不把同一事件重复显示。
        for sub in self._subscriptions:
            if sub.sub_id == sub_id:
                sub.paused = False
                pending, sub.pending = sub.pending, []
                for event in pending:
                    if event.get("event_id", 0) > high_watermark:
                        self._enqueue(sub.writer, event, sub_id=sub_id)
                return

    # 发送队列逐条写出；异常与超时只关闭当前连接
    async def _send_loop(self, sender: _Sender) -> None:
        try:
            while True:
                payload, event, sub_id = await sender.queue.get()
                try:
                    sender.writer.write(payload)
                    await asyncio.wait_for(sender.writer.drain(), self._drain_timeout)
                    if self._trace is not None:
                        self._trace.emit(
                            TraceRecord(
                                ts=datetime.now(UTC).isoformat(),
                                direction="CORE→CLIENT",
                                layer="ipc",
                                kind="push",
                                run_id=event.get("run_id"),
                                client_id=str(
                                    sender.writer.get_extra_info("peername", "<unknown>")
                                ),
                                data={
                                    "sub_id": sub_id,
                                    "event_type": event.get("type"),
                                    "seq": event.get("seq"),
                                },
                            )
                        )
                finally:
                    sender.queue.task_done()
        except (OSError, TimeoutError):
            logger.debug("Closing slow or disconnected IPC client")
            sender.writer.close()
        finally:
            self.unsubscribe(sender.writer)
            while not sender.queue.empty():
                sender.queue.get_nowait()
                sender.queue.task_done()

    # 将事件包装为文档约定的 JSON-RPC event.push 通知
    @staticmethod
    def _encode(event: dict[str, Any]) -> bytes:
        envelope = EventPushEnvelope(params=EventPushParams(event=event))
        return envelope.model_dump_json().encode() + b"\n"

    # 实时发布只入队；队列满时断开慢客户端，保留其他订阅者的完整事件
    def _enqueue(
        self,
        writer: asyncio.StreamWriter,
        event: dict[str, Any],
        *,
        sub_id: str | None = None,
    ) -> None:
        sender = self._senders.get(writer)
        if sender is None:
            return
        try:
            sender.queue.put_nowait((self._encode(event), event, sub_id))
        except asyncio.QueueFull:
            logger.warning("IPC client queue is full; disconnecting slow client")
            self.unsubscribe(writer)
            writer.close()

    # 回放采用有界等待施加背压，不能无限占用内存
    async def send_replay(
        self,
        writer: asyncio.StreamWriter,
        event: dict[str, Any],
        *,
        sub_id: str | None = None,
    ) -> None:
        sender = self._senders.get(writer)
        if sender is None:
            raise ConnectionError("replay client disconnected")
        await asyncio.wait_for(
            sender.queue.put((self._encode(event), event, sub_id)),
            self._drain_timeout,
        )

    # 回放结束后按高水位过滤重复实时事件，再恢复实时推送
    def activate(self, sub_id: str, run_id: str, high_watermark: int) -> None:
        for sub in list(self._subscriptions):
            if sub.sub_id != sub_id:
                continue
            sub.paused = False
            pending, sub.pending = sub.pending, []
            for event in pending:
                if event.get("run_id") == run_id and event.get("seq", 0) <= high_watermark:
                    continue
                self._enqueue(sub.writer, event, sub_id=sub.sub_id)
            return

    # 将事件送入所有匹配订阅的发送队列，暂停中的订阅先缓冲
    async def handle(self, event: BaseModel) -> None:
        data = event.model_dump()
        for sub in list(self._subscriptions):
            if not self._matches_topic(data.get("type", ""), sub.topics):
                continue
            if not self._matches_scope(data.get("run_id"), sub.scope, data.get("session_id")):
                continue
            if sub.paused:
                if len(sub.pending) >= self._queue_size:
                    self.unsubscribe(sub.writer)
                    sub.writer.close()
                else:
                    sub.pending.append(data)
            else:
                self._enqueue(sub.writer, data, sub_id=sub.sub_id)

    # 等待已排队事件写出，供回放收尾、测试与服务关闭使用
    async def flush(self, writer: asyncio.StreamWriter | None = None) -> None:
        senders = [self._senders[writer]] if writer in self._senders else []
        if writer is None:
            senders = list(self._senders.values())
        await asyncio.gather(
            *(asyncio.wait_for(sender.queue.join(), self._drain_timeout) for sender in senders)
        )

    # 取消并回收所有发送任务
    async def close(self) -> None:
        tasks = [sender.task for sender in self._senders.values() if sender.task is not None]
        for writer in list(self._senders):
            self.unsubscribe(writer)
        await asyncio.gather(*tasks, return_exceptions=True)

    # 按 glob 模式筛选事件类型
    @staticmethod
    def _matches_topic(event_type: str, topics: list[str]) -> bool:
        return any(fnmatch.fnmatch(event_type, pattern) for pattern in topics)

    # 按全局或单次运行范围筛选实时事件
    @staticmethod
    def _matches_scope(run_id: str | None, scope: str, session_id: str | None = None) -> bool:
        return (
            scope == "global"
            or (scope.startswith("run:") and run_id == scope[4:])
            or (scope.startswith("session:") and session_id == scope[8:])
        )
