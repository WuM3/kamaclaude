from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kama_claude.core.persistence.database import Database

from kama_claude.core.context import ExecutionContext


# 管理后台 subagent 任务的生命周期：注册、查询、批量取消
class BackgroundTaskRegistry:
    # 保存任务与业务上下文，结果在当前会话关闭前可查询。
    def __init__(self, *, database: Database | None = None, session_id: str = "") -> None:
        self._tasks: dict[str, tuple[asyncio.Task[None], ExecutionContext]] = {}
        self._closing = False
        self._active = 0
        self.database, self.session_id = database, session_id
        self.resumer: Callable[[str], Awaitable[None]] | None = None

    @contextmanager
    def child_slot(self, limit: int | None) -> Iterator[bool]:
        # 同一事件循环中检查和占位之间没有 await。嵌套调用不能排队等自己的父任务。
        if limit is not None and self._active >= limit:
            yield False
            return
        self._active += 1
        try:
            yield True
        finally:
            self._active -= 1

    def persisted(self, run_id: str) -> dict[str, Any] | None:
        # Core 重启后内存 Task 可能不存在，仍可查数据库中的后台子任务结果。
        # 同时核验 Session 归属，防止另一个会话只凭 Run ID 领取结果。
        row = self.database.get_run(run_id) if self.database else None
        if (
            row is None
            or row["session_id"] != self.session_id
            or not row["parent_run_id"]
            or not row["metadata"].get("background")
        ):
            return None
        return row

    # 注册一个后台任务及其执行上下文
    def register(
        self,
        run_id: str,
        task: asyncio.Task[None],
        context: ExecutionContext,
    ) -> None:
        self._tasks[run_id] = (task, context)
        # 回调读取异常可避免无人查询时出现“Task exception was never retrieved”。
        task.add_done_callback(self._consume_exception)
        if self._closing:
            task.cancel()

    # 收走 Task 异常；查询时仍可通过同一个 Task.exception() 获取它。
    @staticmethod
    def _consume_exception(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    # 查询后台任务及其上下文；不存在时返回 None
    def get(self, run_id: str) -> tuple[asyncio.Task[None], ExecutionContext] | None:
        return self._tasks.get(run_id)

    # 返回所有已注册的 (task, context) 对，用于 daemon 退出时批量清理
    def all(self) -> list[tuple[asyncio.Task[None], ExecutionContext]]:
        return list(self._tasks.values())

    # 关闭会话或 Core 时，取消并等待所有后台子任务完成日志和工具清理。
    async def cancel_all(self) -> None:
        self._closing = True
        try:
            while tasks := [task for task, _ in self._tasks.values() if not task.done()]:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._closing = False
