from __future__ import annotations

import asyncio
import json
from typing import Any

from kama_claude.cli.commands.chat import ChatPrinter, _await_with_permissions
from kama_claude.core.config import KamaConfig
from kama_claude.core.ipc.client import SocketClient


async def request(config: KamaConfig, method: str, params: dict[str, Any]) -> dict[str, Any]:
    client = SocketClient(config.host, config.port, request_timeout=None)
    await client.connect()
    receiver = asyncio.create_task(client.run_event_loop())
    try:
        return await client.send_command(method, params)
    finally:
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
        await client.close()


async def resume(
    config: KamaConfig, run_id: str | None, decision: str, tool_id: str | None
) -> None:
    client = SocketClient(config.host, config.port, request_timeout=None)
    await client.connect()
    receiver = asyncio.create_task(client.run_event_loop())
    try:
        rows = (await client.send_command("run.list", {}))["runs"]
        if not run_id:
            print(
                json.dumps(
                    [r for r in rows if r["status"] in ("paused", "interrupted")],
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return
        selected = next((r for r in rows if r["run_id"] == run_id), None)
        if selected is None:
            raise ValueError("Run not found")
        printer = ChatPrinter()
        printer.session_id = selected["session_id"]
        client.on_event(printer.handle)
        # 先取当前 Session 游标，再接收后续事件，避免把旧审批历史当成本次待批准请求。
        snapshot = await client.send_command(
            "session.get_history", {"session_id": printer.session_id}
        )
        await client.send_command(
            "event.subscribe",
            {
                "topics": ["*"],
                "scope": f"session:{printer.session_id}",
                "after_event_id": snapshot["event_cursor"],
            },
        )
        task = asyncio.create_task(
            client.send_command(
                "run.resume",
                {
                    "run_id": run_id,
                    "decision": decision,
                    "tool_use_id": tool_id,
                    "session_id": printer.session_id,
                },
            )
        )
        # RPC 等待恢复结束的同时，事件接收 Task 继续打印进度并处理新的审批。
        await _await_with_permissions(client, task, printer)
        print(json.dumps(task.result(), ensure_ascii=False))
    finally:
        receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
        await client.close()
