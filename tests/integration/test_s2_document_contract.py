from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from kama_claude.core.bus.events import (
    LlmTokenEvent,
    RunStartedEvent,
    StepFinishedEvent,
    StepStartedEvent,
)
from kama_claude.core.config import KamaConfig
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.events.writer import EventWriter
from kama_claude.core.ipc.broadcaster import IpcEventBroadcaster
from kama_claude.core.ipc.client import SocketClient
from kama_claude.core.ipc.replay import EventReplay
from kama_claude.core.ipc.server import SocketServer
from kama_claude.core.llm.types import LlmResponse
from kama_claude.tui.app import ChatTextArea, KamaTuiApp, LLMStreamBlock


# 构造可以捕获完整通知帧的连接替身
def make_writer() -> asyncio.StreamWriter:
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.drain = AsyncMock()
    return cast(asyncio.StreamWriter, writer)


@pytest.mark.parametrize("interleave", ["before_snapshot", "during_replay"])
# 功能：历史回放与实时事件交接不会漏发或重复同一事件
# 设计：分别在文件快照前和读取过程中发布第三条事件，覆盖两侧边界并验证实际通知序号
async def test_replay_joins_live_without_gap_or_duplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interleave: str,
) -> None:
    path = tmp_path / "events.jsonl"
    bus, broadcaster = EventBus(), IpcEventBroadcaster()
    bus.subscribe(broadcaster.handle)
    writer = make_writer()
    try:
        async with EventWriter(path) as disk:
            disk.subscribe(bus)
            await bus.publish(RunStartedEvent(run_id="r1", goal="test", ts="now"))
            await bus.publish(StepStartedEvent(run_id="r1", step=1, ts="now"))
            sub = broadcaster.subscribe(writer, ["*"], paused=True)
            third = StepFinishedEvent(run_id="r1", step=1, ts="now")
            if interleave == "before_snapshot":
                await bus.publish(third)
            original = broadcaster.send_replay

            # 在第一条历史事件入队后发布新事件，固定制造回放中的实时写入
            async def send(
                connection: asyncio.StreamWriter, event: dict[str, Any],
                *, sub_id: str | None = None,
            ) -> None:
                await original(connection, event, sub_id=sub_id)
                if interleave == "during_replay" and event["seq"] == 1:
                    await bus.publish(third)

            monkeypatch.setattr(broadcaster, "send_replay", send)
            _, high = await EventReplay(path).send(
                writer, broadcaster, ["*"], subscription_id=sub,
            )
            broadcaster.activate(sub, "r1", high)
            await broadcaster.flush(writer)
        frames = [json.loads(call.args[0]) for call in writer.write.call_args_list]
        assert [frame["params"]["event"]["seq"] for frame in frames] == [1, 2, 3]
        assert all(frame["method"] == "event.push" and "id" not in frame for frame in frames)
    finally:
        await broadcaster.close()


# 功能：慢客户端不会阻塞健康客户端，队列满时只移除慢连接
# 设计：令一个 drain 永不完成，让另一连接持续收完事件，验证有界队列及独立发送任务
async def test_slow_subscriber_is_isolated_and_bounded() -> None:
    broadcaster = IpcEventBroadcaster(queue_size=2)
    slow, fast = make_writer(), make_writer()
    blocked = asyncio.Event()
    slow.drain = AsyncMock(side_effect=blocked.wait)
    broadcaster.subscribe(slow, ["run.*"])
    broadcaster.subscribe(fast, ["run.*"])
    try:
        for number in range(5):
            await asyncio.wait_for(
                broadcaster.handle(
                    RunStartedEvent(
                        run_id=f"r{number}",
                        goal="test",
                        ts="now",
                    )
                ),
                1,
            )
            await asyncio.wait_for(broadcaster.flush(fast), 1)
        assert fast.write.call_count == 5
        slow.close.assert_called_once()
        assert len(broadcaster._senders) == 1
    finally:
        blocked.set()
        await broadcaster.close()


# 功能：客户端按运行编号和序号跳过已交付事件，同时兼容旧信封
# 设计：直接交付真实 JSON 通知，分别覆盖重复序号、新序号和无游标旧格式
async def test_client_notification_cursor_and_legacy_compatibility() -> None:
    client = SocketClient("127.0.0.1", 1, last_sequences={"r1": 2})
    received: list[dict[str, Any]] = []

    # 收集成功分发给上层的事件
    async def collect(event: dict[str, Any]) -> None:
        received.append(event)

    client.on_event(collect)
    for seq in (2, 3, 3):
        await client._dispatch(
            {
                "jsonrpc": "2.0",
                "method": "event.push",
                "params": {
                    "event": {"type": "llm.token", "run_id": "r1", "seq": seq},
                },
            }
        )
    await client._dispatch({"kind": "event", "event": {"type": "legacy"}})
    assert [event.get("seq") for event in received] == [3, None]
    assert client.last_sequences == {"r1": 3}


class EndProvider:
    # 模拟一次流式回答，不访问任何外部 API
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
        await bus.publish(LlmTokenEvent(run_id=run_id, token="done [literal]", ts="now"))
        return LlmResponse(stop_reason="end_turn", text="done [literal]")


@pytest.fixture
# 启动真实 TCP Core，只有模型替换成本地替身
async def runtime(
    free_port: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[CoreApp, int], None]:
    from kama_claude.core import runner

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAMA_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: EndProvider())
    core = CoreApp()
    core._config = KamaConfig(port=free_port)
    server = SocketServer("127.0.0.1", free_port, core._broadcaster)
    server.register("core.ping", core._ping_handler)
    server.register("agent.run", core._agent_run_handler)
    server.register("event.subscribe", core._subscribe_handler)
    server.register("session.create", core._session_create_handler)
    server.register("session.send_message", core._session_send_handler)
    server.register("session.get_history", core._session_history_handler)
    server.register("session.close", core._session_close_handler)
    await server.start()
    try:
        yield core, free_port
    finally:
        if core._current_run_task is not None:
            if not core._current_run_task.done():
                core._current_run_task.cancel()
            await asyncio.gather(core._current_run_task, return_exceptions=True)
        await core._broadcaster.close()
        await server.stop()


# 功能：TUI 输入目标后通过 TCP 触发 Core，并显示收到的运行进度
# 设计：使用 Textual 无界面测试驱动 Enter 键，保留真实 Input、SocketClient 和 Core
async def test_tui_goal_input_submits_over_ipc(runtime: tuple[CoreApp, int]) -> None:
    core, port = runtime
    app = KamaTuiApp("127.0.0.1", port)
    async with app.run_test() as pilot:
        for _ in range(100):
            await pilot.pause(0.01)
            if app._client is not None:
                break
        assert app._client is not None
        goal = app.query_one("#prompt", ChatTextArea)
        goal.text = "Finish this task."
        goal.focus()
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause(0.01)
            if core._current_run_task is not None and core._current_run_task.done():
                if app._last_run_id in app._last_sequences:
                    break
        assert core._current_run_task is not None
        assert core._current_run_task.result() == app._last_run_id
        assert goal.text == ""
        assert app._last_run_id is not None
        assert app._last_sequences[app._last_run_id] >= 5


# 功能：TUI 断开重连后携带上次游标，重复事件不再显示
# 设计：服务端第一次连接发序号一、二后断开，第二次同时发重复和新事件，核对续传参数及交付次数
async def test_tui_reconnect_resumes_after_last_sequence() -> None:
    requests: list[dict[str, Any]] = []
    delivered: list[int] = []

    # 模拟断线与恢复后的历史续传服务
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = json.loads(await reader.readline())
        requests.append(request)
        writer.write(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {}}).encode() + b"\n"
        )
        numbers = (1, 2) if len(requests) == 1 else (2, 3)
        for seq in numbers:
            event = {"type": "llm.token", "run_id": "r1", "seq": seq, "token": "text"}
            writer.write(
                json.dumps(
                    {"jsonrpc": "2.0", "method": "event.push", "params": {"event": event}}
                ).encode()
                + b"\n"
            )
        await writer.drain()
        if len(requests) > 1:
            await reader.read()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        app = KamaTuiApp("127.0.0.1", server.sockets[0].getsockname()[1])
        app.RECONNECT_DELAY = 0.01
        original = app._handle_event

        # 同时记录事件交付次数和执行真实的界面更新
        def record(event: dict[str, Any]) -> None:
            delivered.append(event["seq"])
            original(event)

        app._handle_event = record
        async with app.run_test() as pilot:
            for _ in range(200):
                await pilot.pause(0.01)
                if app._last_sequences.get("r1") == 3:
                    break
            assert app._last_sequences.get("r1") == 3
            streams = list(app.query(LLMStreamBlock))
            assert len(streams) == 1
            assert streams[0]._text == "texttexttext"
        assert requests[1]["params"]["replay_from_run"] == "r1"
        assert requests[1]["params"]["after_seq"] == 2
        assert delivered == [1, 2, 3]


# 功能：S3 同时托管多个运行，各自拥有独立事件文件和序号
# 设计：通过真实 TCP 提交两个目标，让模型同时等待后放行，检查生命周期及落盘隔离
async def test_concurrent_runs_have_isolated_events(
    runtime: tuple[CoreApp, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.core import runner

    core, port = runtime
    entered: asyncio.Queue[str] = asyncio.Queue()
    release = asyncio.Event()

    class WaitingProvider(EndProvider):
        # 等待两个运行均已进入模型调用，保证测试覆盖真正重叠的执行
        async def chat(
            self, messages: list[dict[str, object]], tool_schemas: list[dict[str, object]],
            bus: EventBus, run_id: str, *, step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            entered.put_nowait(run_id)
            await release.wait()
            return await super().chat(messages, tool_schemas, bus, run_id, step=step)

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    client = SocketClient("127.0.0.1", port)
    await client.connect()
    loop = asyncio.create_task(client.run_event_loop())
    try:
        first = await client.send_command("agent.run", {"goal": "first task"})
        second = await client.send_command("agent.run", {"goal": "second task"})
        run_ids = {first["run_id"], second["run_id"]}
        assert len(run_ids) == 2
        assert {await asyncio.wait_for(entered.get(), 2) for _ in range(2)} == run_ids
        tasks = list(core._running_runs)
        assert len(tasks) == 2
        release.set()
        completed = await asyncio.wait_for(asyncio.gather(*tasks), 2)
        assert set(completed) == run_ids
        for run_id in run_ids:
            events = [
                json.loads(line)
                for line in next(Path("sessions").glob(f"*/runs/{run_id}/events.jsonl"))
                .read_text(encoding="utf-8").splitlines()
            ]
            assert {event["run_id"] for event in events} == {run_id}
            assert [event["seq"] for event in events] == list(range(1, len(events) + 1))
            assert events[-1]["type"] == "run.finished"
    finally:
        release.set()
        await asyncio.gather(*core._running_runs, return_exceptions=True)
        await client.close()
        await asyncio.gather(loop, return_exceptions=True)


# 功能：发起任务的客户端断开后，Core 继续执行，其他客户端仍收到完成事件
# 设计：让模型等待一个控制事件，关闭发起连接后再释放模型，验证执行生命周期独立
async def test_run_outlives_submitting_client(
    runtime: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.core import runner

    core, port = runtime
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class WaitingProvider(EndProvider):
        # 先让测试关闭客户端，再完成一次正常模型响应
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
            return await super().chat(messages, tool_schemas, bus, run_id)

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: WaitingProvider())
    observer, submitter = SocketClient("127.0.0.1", port), SocketClient("127.0.0.1", port)
    await observer.connect()
    await submitter.connect()

    # 观察连接只关心运行结束，不参与发起或取消任务
    async def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "run.finished":
            finished.set()

    observer.on_event(on_event)
    loops = [asyncio.create_task(client.run_event_loop()) for client in (observer, submitter)]
    try:
        await observer.send_command("event.subscribe", {"topics": ["run.*"]})
        result = await submitter.send_command("agent.run", {"goal": "continue after disconnect"})
        await asyncio.wait_for(entered.wait(), 2)
        await submitter.close()
        assert core._current_run_task is not None and not core._current_run_task.done()
        assert (await observer.send_command("core.ping", {"client": "observer"}))["uptime_ms"] >= 0
        release.set()
        await asyncio.wait_for(finished.wait(), 2)
        assert core._current_run_task.result() == result["run_id"]
    finally:
        release.set()
        await observer.close()
        await submitter.close()
        await asyncio.gather(*loops, return_exceptions=True)


# 功能：后台任务出现 Runner 外层未捕获异常时，仍发布失败事件并读取异常
# 设计：在任务入口直接抛错，覆盖普通 AgentLoop 错误处理之外的 done callback 防线
async def test_background_task_crash_is_reported(
    runtime: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.core.runner import AgentRunner

    core, port = runtime
    monkeypatch.setattr(AgentRunner, "run", AsyncMock(side_effect=RuntimeError("outside loop")))
    client = SocketClient("127.0.0.1", port)
    await client.connect()
    received: list[dict[str, Any]] = []
    finished = asyncio.Event()

    # 捕获异常收尾产生的通知
    async def on_event(event: dict[str, Any]) -> None:
        received.append(event)
        if event.get("type") == "run.finished":
            finished.set()

    client.on_event(on_event)
    loop = asyncio.create_task(client.run_event_loop())
    try:
        await client.send_command("event.subscribe", {"topics": ["run.*"]})
        result = await client.send_command("agent.run", {"goal": "trigger crash"})
        await asyncio.wait_for(finished.wait(), 2)
        assert received[-1]["run_id"] == result["run_id"]
        assert received[-1]["status"] == "failed"
        assert received[-1]["reason"] == "runtime_error"
        assert core._current_run_task is not None and core._current_run_task.done()
    finally:
        await client.close()
        await asyncio.gather(loop, return_exceptions=True)
