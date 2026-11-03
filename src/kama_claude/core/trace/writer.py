from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TextIO

from kama_claude.core.trace.record import TraceRecord

logger = logging.getLogger(__name__)


class TraceWriter:
    # 初始化 TraceWriter；写入目标文件路径在 start() 前不会创建
    def __init__(self, path: Path) -> None:
        self._path = path
        self._queue: asyncio.Queue[TraceRecord] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._file: TextIO | None = None
        self._error: BaseException | None = None
        self._stopped = False

    @property
    def error(self) -> BaseException | None:
        return self._error

    # 创建目录、启动后台 drain task
    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("TraceWriter already started")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self._path.open("a", encoding="utf-8")
        except OSError as exc:
            self._error = exc
            raise
        self._error = None
        self._stopped = False
        self._task = asyncio.create_task(self._drain())
        self._task.add_done_callback(self._on_drain_done)

    # Task 可能在第一次执行之前就被取消；此时协程的 finally 不会运行
    def _on_drain_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            if not self._stopped or not self._queue.empty():
                self._error = RuntimeError("Trace writer task was cancelled unexpectedly")
                logger.error("Trace writer task was cancelled unexpectedly: %s", self._path)
        elif error := task.exception():
            self._error = error
            logger.error("Trace writer task failed: %s", error)
        self._discard_pending()
        self._close_file()

    # 等待队列清空后取消 drain task
    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        if task is None:
            self._discard_pending()
            return
        try:
            await self._queue.join()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            self._close_file()
            self._task = None

    # 将事件快照非阻塞地放入队列，后续上下文修改不会篡改历史记录
    def emit(self, record: TraceRecord) -> None:
        if not self._stopped and self._error is None:
            self._queue.put_nowait(record.model_copy(deep=True))

    # 消费者失败后清理未处理项的计数，避免 stop() 永远等待 join()
    def _discard_pending(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()

    def _close_file(self) -> None:
        if self._file is not None:
            try:
                self._file.close()
            except OSError as exc:
                self._error = self._error or exc
                logger.exception("Trace close failed: %s", self._path)
            self._file = None

    # 持续从队列读取 record 并追加写入文件
    async def _drain(self) -> None:
        assert self._file is not None
        try:
            while True:
                record = await self._queue.get()
                try:
                    self._file.write(record.model_dump_json() + "\n")
                    self._file.flush()
                finally:
                    self._queue.task_done()
        except Exception as exc:
            self._error = exc
            logger.exception("Trace write failed (%s); disabling further trace records", self._path)
        finally:
            self._discard_pending()
            self._close_file()
