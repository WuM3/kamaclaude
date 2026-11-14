from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from pydantic import BaseModel

from kama_claude.core.bus.events import SequencedEvent

if TYPE_CHECKING:
    from kama_claude.core.persistence.database import Database

EventHandler = Callable[[BaseModel], Awaitable[None]]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[EventHandler] = []
        self._sequences: dict[str, int] = {}
        self.database: Database | None = None

    # 注册一个事件处理函数
    def subscribe(self, handler: EventHandler) -> None:
        self._subscribers.append(handler)

    # 移除一次运行的订阅，防止 daemon 长期持有已经关闭的事件文件
    def unsubscribe(self, handler: EventHandler) -> None:
        self._subscribers = [item for item in self._subscribers if item != handler]

    # 按注册顺序依次调用所有订阅者
    async def publish(self, event: BaseModel) -> None:
        # event 是“发生了什么”的数据，不是 SocketServer 按 method 分发的 RPC 请求。
        # 订阅者属于当前这个 Bus：父 Bus 可跨多轮复用，也可能登记了多个 Run 的 Writer。
        if isinstance(event, SequencedEvent) and self.database is not None:
            # 普通事件先落库再通知订阅者；Journal 已随结果提交的事件带 event_id，
            # 直接沿用原序号，不能再次插入或重新编号。
            if not event.event_id:
                data = await self.database.persist_event(event.model_dump())
                for key in ("seq", "event_id", "session_id"):
                    setattr(event, key, data.get(key))
        elif isinstance(event, SequencedEvent) and not event.event_id:
            run_id = (
                f"session:{event.session_id}"
                if getattr(event, "type", "").startswith("session.")
                else str(getattr(event, "run_id", "core"))
            )
            seq = self._sequences.get(run_id, 0) + 1
            event.seq = seq
            self._sequences[run_id] = seq
        for handler in list(self._subscribers):
            # 每个订阅者都收到同一事件，再自行过滤；例如 Writer 按 run_id，Broadcaster 按订阅筛选。
            # publish 本身不按事件类型挑选工具执行，也不保证客户端此时已经画出事件。
            # 例如进入 Writer.handle 写 events.jsonl，或 Broadcaster.handle 向 TUI 推 event.push。
            await handler(event)
