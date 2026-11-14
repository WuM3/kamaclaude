from __future__ import annotations

import asyncio
import sys
import uuid
from typing import Any

from kama_claude.core.config import KamaConfig
from kama_claude.core.ipc.client import IpcError, SocketClient

_DECISION_MAP = {
    "y": "allow_once",
    "a": "always_allow",
    "n": "deny_once",
    "d": "always_deny",
}


class ChatPrinter:
    # 初始化 chat 模式的流式输出状态
    def __init__(self) -> None:
        self._inline = False
        self.session_id: str | None = None
        self._run_ids: set[str] = set()
        self.pending_permission_id: str | None = None
        self.permission_requested = asyncio.Event()
        self.turn_finished = asyncio.Event()

    # 若当前 LLM token 尚未换行，则补一个换行
    def _ensure_newline(self) -> None:
        if self._inline:
            print()
            self._inline = False

    # 按事件类型打印 chat 输出和等待提示
    async def handle(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")
        if event.get("session_id") and event["session_id"] != self.session_id:
            return
        if t.startswith("session."):
            if event.get("session_id") != self.session_id:
                return
            if t == "session.message_received" and isinstance(event.get("run_id"), str):
                self._run_ids.add(event["run_id"])
        elif (
            event.get("run_id") not in self._run_ids and event.get("session_id") != self.session_id
        ):
            return
        if t == "llm.token":
            print(event.get("token", ""), end="", flush=True)
            self._inline = True
        elif t == "llm.stream_reset":
            self._ensure_newline()
            print(f"[stream] restarting response (attempt {event.get('attempt')})")
        elif t == "tool.call_started":
            self._ensure_newline()
            print(f"[tool] {event.get('tool_name', '')}")
        elif t == "permission.requested":
            self._ensure_newline()
            print(f"[permission] {event.get('tool_name', '')}  {event.get('param_preview', '')}")
            print("  y=allow once  a=always allow  n=deny once  d=always deny")
            self.pending_permission_id = str(event["tool_use_id"])
            self.permission_requested.set()
        elif t in ("permission.granted", "permission.denied"):
            if event.get("tool_use_id") == self.pending_permission_id:
                self.pending_permission_id = None
                self.permission_requested.clear()
        elif t == "session.waiting_for_input":
            self._ensure_newline()
            self.pending_permission_id = None
            self.permission_requested.clear()
            print("[waiting for input]")
            self.turn_finished.set()
        elif t == "run.interrupted":
            self._ensure_newline()
            print(f"[paused] {event.get('run_id')}: {event.get('reason')}; use kama resume")
            self.turn_finished.set()
        elif t == "session.closed":
            self._ensure_newline()
            print("session closed.")


# 在线程池中读取 stdin，避免阻塞 socket event loop
async def _readline(prompt: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, input, prompt)


# 等待本轮 RPC 完成，同时允许用户在工具执行前输入权限审批决定
async def _send_turn(
    client: SocketClient,
    session_id: str,
    content: str,
    printer: ChatPrinter,
) -> None:
    task = asyncio.create_task(
        client.send_command(
            "session.send_message",
            {"session_id": session_id, "content": content, "request_id": uuid.uuid4().hex},
        )
    )
    await _await_with_permissions(client, task, printer)


async def _await_with_permissions(
    client: SocketClient,
    task: asyncio.Task[dict[str, Any]],
    printer: ChatPrinter,
) -> None:
    try:
        while not task.done():
            requested = asyncio.create_task(printer.permission_requested.wait())
            try:
                done, _ = await asyncio.wait({task, requested}, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    break
            finally:
                requested.cancel()
                await asyncio.gather(requested, return_exceptions=True)
            tool_use_id = printer.pending_permission_id
            if tool_use_id is None:
                continue
            choice = (await _readline("permission> ")).strip().lower()
            decision = _DECISION_MAP.get(choice)
            if decision is None:
                print("enter y, a, n or d")
                continue
            if printer.pending_permission_id == tool_use_id:
                printer.pending_permission_id = None
                printer.permission_requested.clear()
                await client.send_command(
                    "permission.respond",
                    {
                        "tool_use_id": tool_use_id,
                        "decision": decision,
                        "session_id": printer.session_id,
                    },
                )
        await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# 异步核心：创建 chat session，循环读取用户输入并发送到 daemon
async def _chat_async(config: KamaConfig, session_id: str | None = None) -> int:
    client = SocketClient(config.host, config.port, request_timeout=None)
    try:
        await client.connect()
    except (ConnectionRefusedError, OSError):
        print(f"error: core not running ({config.host}:{config.port})", file=sys.stderr)
        return 1

    printer = ChatPrinter()
    client.on_event(printer.handle)
    # send_command 只负责发请求并等对应 id；必须有这个循环持续收取响应和事件，等待才会结束。
    loop_task = asyncio.create_task(client.run_event_loop())

    try:
        if session_id:
            await client.send_command("session.open", {"session_id": session_id})
            history = await client.send_command("session.get_history", {"session_id": session_id})
            for message in history["messages"]:
                content = message["content"]
                text = (
                    content
                    if isinstance(content, str)
                    else "\n".join(
                        str(block.get("text", block.get("content", "")))
                        for block in content
                        if block.get("type") in ("text", "tool_result")
                    )
                )
                if text:
                    print(f"[{message['role']}] {text}")
        else:
            created = await client.send_command("session.create", {"mode": "chat"})
            session_id = str(created["session_id"])
            history = {}
        printer.session_id = session_id
        await client.send_command(
            "event.subscribe",
            {
                "topics": [
                    "session.*",
                    "run.*",
                    "tool.*",
                    "llm.token",
                    "llm.stream_reset",
                    "permission.*",
                ],
                "scope": f"session:{session_id}",
                "after_event_id": history.get("event_cursor", 0),
            },
        )
        # 此后反复输入都复用这个 ID，不会每条问题新建 Session。
        printer.session_id = session_id
        print(f"[session: {session_id}]")
        for event in history.get("pending_events", []):
            await printer.handle(event)
        if history.get("status") in ("paused", "interrupted"):
            print("This Session has an interrupted Run. Use kama resume, then reopen it.")
            return 0
        if history.get("status") == "running":

            async def wait_for_turn() -> dict[str, Any]:
                await printer.turn_finished.wait()
                return {}

            await _await_with_permissions(client, asyncio.create_task(wait_for_turn()), printer)

        while True:
            try:
                line = await _readline("> ")
            except (EOFError, KeyboardInterrupt):
                break
            content = line.strip()
            if not content:
                continue
            # 等本轮完成再读下一条聊天输入；工具审批输入由 _send_turn 单独处理。
            await _send_turn(client, session_id, content, printer)

    except (IpcError, OSError, TimeoutError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        loop_task.cancel()
        try:
            await loop_task
        except asyncio.CancelledError:
            pass
        await client.close()
    return 0


# 执行 kama chat 命令
def cmd_chat(config: KamaConfig, session_id: str | None = None) -> None:
    try:
        exit_code = asyncio.run(_chat_async(config, session_id))
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(exit_code)
