from __future__ import annotations

import asyncio
import json
import sys
import time
from typing import Any

from kama_claude.core.config import KamaConfig
from kama_claude.core.ipc.client import IpcError, SocketClient


class StdoutPrinter:
    # 接收 dict 格式的事件并将运行进度格式化打印到终端
    def __init__(self) -> None:
        self._inline = False  # True while LLM tokens are mid-line
        self._run_start: float = 0.0

    # 若当前行有未换行的 token，补一个换行符
    def _ensure_newline(self) -> None:
        if self._inline:
            print()
            self._inline = False

    # 根据事件 type 字段分发并格式化打印到 stdout/stderr
    async def handle(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")

        if t == "run.started":
            self._run_start = time.monotonic()
            print(f"[run] {event.get('run_id', '')}")

        elif t == "step.started":
            self._ensure_newline()
            print(f"[step {event.get('step')}] planning...")

        elif t == "llm.token":
            print(event.get("token", ""), end="", flush=True)
            self._inline = True

        elif t == "llm.stream_reset":
            self._ensure_newline()
            print(f"[stream] restarting response (attempt {event.get('attempt')})")

        elif t == "tool.call_started":
            self._ensure_newline()
            params_str = json.dumps(event.get("params", {}), ensure_ascii=False)
            print(f"[tool] {event.get('tool_name', '')} {params_str}")

        elif t == "tool.call_finished":
            print(f"[tool] {event.get('tool_name', '')} ✓  {event.get('elapsed_ms')}ms")

        elif t == "tool.call_failed":
            print(
                f"[tool] {event.get('tool_name', '')} ✗  {event.get('error_message', '')}",
                file=sys.stderr,
            )

        elif t == "step.finished":
            self._ensure_newline()
            print(f"[step {event.get('step')}] done")

        elif t == "run.finished":
            self._ensure_newline()
            elapsed = time.monotonic() - self._run_start
            reason = f"  reason={event['reason']}" if event.get("reason") else ""
            print(
                f"[run] {event.get('status', '')}  {event.get('steps')} steps  "
                f"{elapsed:.1f}s{reason}"
            )


# 订阅事件并提交目标，仅展示本次运行；连接断开时退出，始终清理连接和读取任务
async def _run_async(goal: str, config: KamaConfig) -> int:
    client = SocketClient(config.host, config.port)
    printer = StdoutPrinter()
    finished = asyncio.Event()
    exit_code = 0
    run_id: str | None = None
    buffered: list[dict[str, Any]] = []

    # 在取得本次 run_id 前暂存事件，之后过滤其他客户端发起的任务
    async def on_event(event: dict[str, Any]) -> None:
        nonlocal exit_code
        if run_id is None:
            buffered.append(event)
            return
        if event.get("run_id") != run_id:
            return
        await printer.handle(event)
        if event.get("type") == "run.finished":
            exit_code = 0 if event.get("status") == "success" else 1
            finished.set()

    client.on_event(on_event)
    loop_task: asyncio.Task[None] | None = None
    finish_task: asyncio.Task[bool] | None = None
    try:
        await client.connect()
        loop_task = asyncio.create_task(client.run_event_loop())
        await client.send_command(
            "event.subscribe",
            {"topics": ["run.*", "step.*", "tool.*", "llm.token", "llm.usage", "llm.stream_reset"],
             "scope": "global"},
        )
        result = await client.send_command("agent.run", {"goal": goal})
        run_id = result["run_id"]
        for event in buffered:
            await on_event(event)
        buffered.clear()

        finish_task = asyncio.create_task(finished.wait())
        await asyncio.wait({finish_task, loop_task}, return_when=asyncio.FIRST_COMPLETED)
        if not finished.is_set():
            print("error: core disconnected before run.finished", file=sys.stderr)
            return 1
        return exit_code
    except (IpcError, OSError) as exc:
        print(f"error: core request failed ({config.host}:{config.port}): {exc}", file=sys.stderr)
        return 1
    finally:
        tasks = [task for task in (finish_task, loop_task) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await client.close()


# 执行 kama run --goal "..." 命令
def cmd_run(goal: str, config: KamaConfig) -> None:
    try:
        exit_code = asyncio.run(_run_async(goal, config))
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)
