from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import BaseModel

from kama_claude.core.bus.events import SequencedEvent

EventHandler = Callable[[BaseModel], Awaitable[None]]


class EventBus:
    def __init__(self) -> None:
        self._subscribers: list[EventHandler] = []
        self._sequences: dict[str, int] = {}

    # 注册一个事件处理函数
    def subscribe(self, handler: EventHandler) -> None:
        self._subscribers.append(handler)

    # 移除一次运行的订阅，防止 daemon 长期持有已经关闭的事件文件
    def unsubscribe(self, handler: EventHandler) -> None:
        self._subscribers = [item for item in self._subscribers if item != handler]

    # 按注册顺序依次调用所有订阅者
    async def publish(self, event: BaseModel) -> None:
        if isinstance(event, SequencedEvent):
            run_id = str(getattr(event, "run_id", "core"))
            seq = self._sequences.get(run_id, 0) + 1
            event.seq = seq
            self._sequences[run_id] = seq

        #   Broadcaster 调用。这里的 handler 会取到提前登记好的 Broadcaster.handle。
        #   同一行 await handler(event)，既是 Broadcaster 的调用位置，也是 EventWriter 的调用位置。
        for handler in list(self._subscribers):
            await handler(event)
