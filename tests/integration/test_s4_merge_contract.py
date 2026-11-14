from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from kama_claude.core import daemon, runner
from kama_claude.core.config import KamaConfig, TraceConfig
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.client import IpcError, SocketClient
from kama_claude.core.ipc.server import SocketServer
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.session.manager import SESSION_BUSY
from kama_claude.tui.app import ChatTextArea, KamaTuiApp


@pytest.fixture
# 启动完整 Core，只把配置、数据路径和系统信号改为测试范围
async def session_core(
    free_port: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[CoreApp, int], None]:
    ready = asyncio.Event()

    class ReadyServer(SocketServer):
        # 确认真实监听已建立，避免固定 sleep 引入启动竞态
        async def start(self) -> str:
            address = await super().start()
            ready.set()
            return address

    config = KamaConfig(port=free_port, trace=TraceConfig(enabled=False))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAMA_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(daemon, "SocketServer", ReadyServer)
    monkeypatch.setattr(daemon, "get_config", lambda: config)
    monkeypatch.setattr(daemon, "setup_logging", lambda config: None)
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "add_signal_handler",
        MagicMock(side_effect=NotImplementedError),
    )
    core = CoreApp()
    task = asyncio.create_task(core.run())
    try:
        await asyncio.wait_for(ready.wait(), 5)
        yield core, free_port
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@asynccontextmanager
# 在真实 TCP 连接上同时运行响应接收与事件分发，并保证连接被关闭
async def connected(port: int) -> AsyncGenerator[SocketClient, None]:
    client = SocketClient("127.0.0.1", port, request_timeout=None)
    await client.connect()
    loop = asyncio.create_task(client.run_event_loop())
    try:
        yield client
    finally:
        await client.close()
        await asyncio.gather(loop, return_exceptions=True)


# 功能：两轮会话通过真实 IPC 共享 thread 与 notes，并将每轮事件写入独立目录
# 设计：只替换外部模型，第一轮实际调用 note_save，第二轮检查完整历史和注入的 system prompt
async def test_chat_history_notes_and_session_run_files(
    session_core: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    seen: list[tuple[list[dict[str, Any]], str | None]] = []

    class NotesProvider:
        # 第一轮保存笔记并回答，第二轮根据真实历史继续回答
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
            seen.append((copy.deepcopy(messages), system))
            assert any(tool["name"] == "note_save" for tool in tool_schemas)
            if len(seen) == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock("note-1", "note_save", {"content": "本项目使用 Python 3.12"}),
                    ],
                )
            return LlmResponse(
                stop_reason="end_turn", text="已保存" if len(seen) == 2 else "继续说明"
            )

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: NotesProvider())
    async with connected(port) as client:
        created = await client.send_command("session.create", {"mode": "chat"})
        sid = created["session_id"]
        results = []
        for message in ("记住项目版本", "请继续说明"):
            result = await asyncio.wait_for(
                client.send_command(
                    "session.send_message",
                    {"session_id": sid, "content": message},
                ),
                5,
            )
            results.append(result["run_id"])
        history = await client.send_command("session.get_history", {"session_id": sid})
        assert history["status"] == "waiting_for_input"
        assert len(history["messages"]) == 6
        assert seen[-1][0][-1] == {"role": "user", "content": "请继续说明"}
        assert seen[-1][0][0] == {"role": "user", "content": "记住项目版本"}
        assert "本项目使用 Python 3.12" in (seen[-1][1] or "")
        manager = core._session_manager()
        assert manager._store.read_meta(sid).status == "waiting_for_input"
        assert manager._store.read_meta(sid).run_ids == results
        for run_id in results:
            path = manager._store.runs_dir(sid) / run_id / "events.jsonl"
            events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            assert events[-1]["type"] == "run.finished"
            assert {event["run_id"] for event in events} == {run_id}


# 功能：多行聊天输入不会阻塞 TUI，运行中 Ctrl+Q 退出后 Core 仍完成本轮会话
# 设计：让真实 Runner 等待可控模型结果，通过 Textual 按键提交并退出，随后放行模型验证独立生命周期
async def test_tui_chat_submission_and_quit_keep_core_run_alive(
    session_core: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingProvider:
        # 确认多行内容已到模型边界，再等待测试退出界面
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
            assert messages[-1]["content"] == "第一行\n第二行"
            entered.set()
            await release.wait()
            return LlmResponse(stop_reason="end_turn", text="done")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    app = KamaTuiApp("127.0.0.1", port)
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            await asyncio.wait_for(app._connected.wait(), 10)
            assert app._client is not None and app._session_id is not None
            sid = app._session_id
            prompt = app.query_one("#prompt", ChatTextArea)
            prompt.text = "第一行"
            prompt.move_cursor((0, len(prompt.text)))
            prompt.focus()
            await pilot.press("shift+enter")
            assert prompt.text == "第一行\n"
            assert not app._busy
            prompt.text = "第一行\n第二行"
            await asyncio.wait_for(pilot.press("enter"), 3)
            await asyncio.wait_for(entered.wait(), 2)
            assert app._busy and prompt.disabled and prompt.read_only
            await asyncio.wait_for(pilot.press("ctrl+q"), 3)
        tasks = list(core._running_runs)
        if app._send_task is not None:
            await asyncio.gather(app._send_task, return_exceptions=True)
            if not app._send_task.cancelled():
                assert app._send_task.exception() is None
        assert len(tasks) == 1 and not tasks[0].done()
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 3)
        assert core._session_manager()._store.read_meta(sid).status == "waiting_for_input"
    finally:
        release.set()


# 通过两个真实连接并发请求，确认繁忙消息不排队、不写入历史，也不产生第二个 Run。
async def test_session_busy_is_structured_over_ipc(
    session_core: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingProvider:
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
            entered.set()
            await release.wait()
            return LlmResponse(stop_reason="end_turn", text="done")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    async with connected(port) as first, connected(port) as second:
        created = await first.send_command("session.create", {"mode": "chat"})
        sid = created["session_id"]
        task = asyncio.create_task(
            first.send_command(
                "session.send_message",
                {"session_id": sid, "content": "第一轮"},
            )
        )
        try:
            await asyncio.wait_for(entered.wait(), 2)
            history = await second.send_command("session.get_history", {"session_id": sid})
            assert history["status"] == "running"
            for method, params in (
                ("session.send_message", {"session_id": sid, "content": "拒绝这一轮"}),
                ("session.close", {"session_id": sid}),
            ):
                with pytest.raises(IpcError) as exc:
                    await asyncio.wait_for(second.send_command(method, params), 2)
                assert exc.value.code == SESSION_BUSY
            manager = core._session_manager()
            assert len(manager._store.read_meta(sid).run_ids) == 1
            assert manager._store.read_messages(sid) == [{"role": "user", "content": "第一轮"}]
        finally:
            release.set()
            await asyncio.wait_for(task, 3)


async def test_agent_run_creates_and_closes_one_shot_session(
    session_core: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    closed = asyncio.Event()

    async def on_event(event: Any) -> None:
        if event.type == "session.closed":
            closed.set()

    class OneShotProvider:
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
            assert messages == [{"role": "user", "content": "单次目标"}]
            assert len(tool_schemas) == 11
            return LlmResponse(stop_reason="end_turn", text="完成")

    core._bus.subscribe(on_event)
    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: OneShotProvider())
    async with connected(port) as client:
        result = await client.send_command("agent.run", {"goal": "单次目标"})
        await asyncio.wait_for(closed.wait(), 2)
        manager = core._session_manager()
        sessions = list(manager._sessions.values())
        assert len(sessions) == 1
        session = sessions[0]
        assert session.mode == "one_shot" and session.status == "closed"
        assert session.run_ids == [result["run_id"]]
        assert manager._store.read_messages(session.id)[-1] == {
            "role": "assistant",
            "content": [{"type": "text", "text": "完成"}],
        }
        assert core._events_path(result["run_id"]).exists()


# 会话在断线期间完成时，waiting 事件无法回放；界面必须查询当前状态再开放输入。
async def test_tui_reconnect_syncs_session_finished_while_offline(
    session_core: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    entered, release = asyncio.Event(), asyncio.Event()

    class WaitingProvider:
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
            entered.set()
            await release.wait()
            return LlmResponse(stop_reason="end_turn", text="done")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    app = KamaTuiApp("127.0.0.1", port)
    app.RECONNECT_DELAY = 0.3
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            async with asyncio.timeout(5):
                while app._client is None:
                    await asyncio.sleep(0.01)
            first = app._client
            assert first is not None and app._session_id is not None
            sid = app._session_id
            prompt = app.query_one("#prompt", ChatTextArea)
            prompt.text = "第一轮"
            prompt.focus()
            await pilot.press("enter")
            await asyncio.wait_for(entered.wait(), 2)
            tasks = list(core._running_runs)
            await first.close()
            async with asyncio.timeout(5):
                while app._client is not None:
                    await asyncio.sleep(0.01)
            assert app._client is None
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
            async with asyncio.timeout(5):
                while app._client is None or app._client is first or app._busy:
                    await asyncio.sleep(0.01)
            assert app._client is not None and app._client is not first
            assert app._session_id == sid
            assert not app._busy and not prompt.disabled and not prompt.read_only
    finally:
        release.set()
