from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from kama_claude.cli.commands import chat
from kama_claude.core import runner
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.client import IpcError
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.tui.app import ChatTextArea, KamaTuiApp, PermissionSelect
from kama_claude.tui.app import ToolCallBlock as ToolWidget
from tests.integration.test_s4_merge_contract import connected
from tests.integration.test_s4_merge_contract import session_core as session_core


# 功能：长会话 RPC 等待审批时，同一 TCP 连接仍能 ping、校验并提交审批，实际写盘后完成本轮
# 设计：只替换外部模型，真实 Core、客户端、权限管理器与 write_file 共同复现串行读循环的死锁
async def test_approval_responds_on_the_running_session_connection(
    session_core: tuple[CoreApp, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    requested = asyncio.Event()
    received: list[dict[str, Any]] = []

    class WriteProvider:
        # 第一轮申请实际写文件，第二轮确认工具结果已经回到模型上下文
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            if step == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock(
                            "write-1", "write_file", {"path": "approved.txt", "content": "已批准"}
                        ),
                    ],
                )
            assert "wrote" in str(messages[-1]["content"])
            return LlmResponse(stop_reason="end_turn", text="done")

    # 记录真正通过 TCP 收到的事件，在审批请求抵达后允许测试继续
    async def collect(event: dict[str, Any]) -> None:
        received.append(event)
        if event["type"] == "permission.requested":
            requested.set()

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WriteProvider())
    async with connected(port) as client:
        client.on_event(collect)
        await client.send_command("event.subscribe", {"topics": ["*"], "scope": "global"})
        created = await client.send_command("session.create", {"mode": "chat"})
        send = asyncio.create_task(
            client.send_command(
                "session.send_message",
                {"session_id": created["session_id"], "content": "写文件"},
            )
        )
        try:
            await asyncio.wait_for(requested.wait(), 3)
            assert not send.done() and not (tmp_path / "approved.txt").exists()
            pong = await asyncio.wait_for(
                client.send_command("core.ping", {"client": "s5-test"}), 2
            )
            assert pong["server_version"]
            with pytest.raises(IpcError) as exc:
                await asyncio.wait_for(
                    client.send_command(
                        "permission.respond",
                        {"tool_use_id": "write-1", "decision": "invalid"},
                    ),
                    2,
                )
            assert exc.value.code == -32602
            assert core._permission_manager is not None
            approval_id = next(
                e["tool_use_id"] for e in received if e["type"] == "permission.requested"
            )
            assert approval_id in core._permission_manager._pending
            await asyncio.wait_for(
                client.send_command(
                    "permission.respond",
                    {"tool_use_id": approval_id, "decision": "allow_once"},
                ),
                2,
            )
            result = await asyncio.wait_for(send, 3)
            assert (tmp_path / "approved.txt").read_text(encoding="utf-8") == "已批准"
            path = core._session_manager()._store.runs_dir(created["session_id"]) / result["run_id"]
            rows = [
                json.loads(line)
                for line in (path / "events.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
            types = [row["type"] for row in rows]
            assert (
                types.index("permission.requested")
                < types.index("permission.granted")
                < types.index("tool.call_finished")
            )
            assert rows[-1]["type"] == "run.finished"
            assert not core._permission_manager._pending
        finally:
            send.cancel()
            await asyncio.gather(send, return_exceptions=True)


@pytest.mark.parametrize(("key", "allowed"), [("y", True), ("n", False)])
# 功能：真实 TUI 支持键盘批准或拒绝工具，审批结束后仍等会话收尾才开放下一条输入
# 设计：模型在工具结果返回后暂停，验证文件副作用、审批焦点、工具摘要和 busy 状态的完整顺序
async def test_tui_permission_key_and_session_busy_state(
    session_core: tuple[CoreApp, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    allowed: bool,
) -> None:
    _, port = session_core
    after_tool, release = asyncio.Event(), asyncio.Event()

    class WaitingProvider:
        # 第一轮申请写文件，取得真实工具结果后等待测试检查界面状态
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            if step == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock(
                            "tui-write", "write_file", {"path": "[literal].txt", "content": "hello"}
                        ),
                    ],
                )
            after_tool.set()
            await release.wait()
            return LlmResponse(stop_reason="end_turn", text="done")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    app = KamaTuiApp("127.0.0.1", port)
    try:
        async with app.run_test(size=(100, 40)) as pilot:
            await asyncio.wait_for(app._connected.wait(), 10)
            assert app._client is not None
            prompt = app.query_one("#prompt", ChatTextArea)
            prompt.text = "请写文件"
            await pilot.press("enter")
            async with asyncio.timeout(10):
                while not app.query(PermissionSelect):
                    await asyncio.sleep(0.01)
            await pilot.pause()
            select = app.query_one(PermissionSelect)
            assert select.has_focus and prompt.disabled and prompt.read_only
            await pilot.press(key)
            await asyncio.wait_for(after_tool.wait(), 3)
            await pilot.pause()
            assert (tmp_path / "[literal].txt").exists() is allowed
            assert not app.query(PermissionSelect)
            assert app._busy and prompt.disabled and prompt.read_only
            tool = app.query_one(ToolWidget)
            assert tool._finished and tool._is_error is not allowed
            release.set()
            assert app._send_task is not None
            await asyncio.wait_for(app._send_task, 10)
            await pilot.pause(0.1)
            assert not app._busy and not prompt.disabled and not prompt.read_only
    finally:
        release.set()


# 功能：CLI 在同一轮中连续处理两次审批，两个真实写文件工具均能执行
# 设计：通过真实 IPC 发送两个工具请求，只替换键盘输入，避免清理旧审批时覆盖后续新请求
async def test_cli_handles_consecutive_permission_requests(
    session_core: tuple[CoreApp, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, port = session_core

    class TwoWrites:
        # 同一次模型响应提出两次写入，工具依次完成后再返回最终答案
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            if step == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock(
                            f"write-{index}",
                            "write_file",
                            {"path": f"{index}.txt", "content": "hello"},
                        )
                        for index in (1, 2)
                    ],
                )
            return LlmResponse(stop_reason="end_turn", text="done")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: TwoWrites())
    read_input = AsyncMock(return_value="y")
    monkeypatch.setattr(chat, "_readline", read_input)
    async with connected(port) as client:
        printer = chat.ChatPrinter()
        client.on_event(printer.handle)
        await client.send_command("event.subscribe", {"topics": ["*"], "scope": "global"})
        created = await client.send_command("session.create", {"mode": "chat"})
        printer.session_id = created["session_id"]
        await asyncio.wait_for(
            chat._send_turn(client, printer.session_id, "写两个文件", printer), 5
        )
        assert read_input.await_count == 2
        assert all(
            (tmp_path / f"{index}.txt").read_text(encoding="utf-8") == "hello" for index in (1, 2)
        )
