from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel

from kama_claude.core.config import KamaConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.loop import AgentLoop
from kama_claude.core.runner import AgentRunner

# --- mock provider -----------------------------------------------------------


class _EndTurnProvider:
    """Immediately returns end_turn; no API calls made."""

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
        return LlmResponse(stop_reason="end_turn", text="done")


class _LoopingProvider:
    """Always returns tool_use with an unknown tool to exhaust max_steps."""

    def __init__(self) -> None:
        self._call = 0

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
        self._call += 1
        tc = ToolCallBlock(id=f"t{self._call}", name="unknown_tool", input={})
        return LlmResponse(stop_reason="tool_use", tool_calls=[tc])


class _CapturingProvider:
    # 初始化捕获型 provider，保存固定响应
    def __init__(self, response: LlmResponse) -> None:
        self.response = response
        self.messages: list[dict[str, object]] = []
        self.system: str | None = None

    # 捕获本次 LLM 调用的 messages 和 system prompt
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
        self.messages = [dict(m) for m in messages]
        self.system = system
        return self.response


# --- helpers -----------------------------------------------------------------


def _config(max_steps: int = 5) -> KamaConfig:
    cfg = KamaConfig()
    cfg.agent.max_steps = max_steps
    return cfg


async def _run(
    goal: str = "test goal",
    *,
    provider: object | None = None,
    config: KamaConfig | None = None,
    tmp_path: Path,
) -> list[BaseModel]:
    collected: list[BaseModel] = []

    async def _collect(e: BaseModel) -> None:
        collected.append(e)

    cfg = config or _config()
    runner = AgentRunner(
        cfg,
        provider=provider or _EndTurnProvider(),  # type: ignore[arg-type]
        extra_handlers=[_collect],
        runs_dir=tmp_path,
    )
    await runner.run(goal)
    return collected


# --- tests -------------------------------------------------------------------


# 功能：验证 run 开始时发布携带正确 goal 的 run.started 事件
# 设计：用 extra_handlers 收集事件，而非从 events.jsonl 读取，避免文件 I/O 耦合；聚焦 runner 层的事件发布职责
async def test_run_started_event_published(tmp_path: Path) -> None:
    events = await _run(goal="my goal", tmp_path=tmp_path)
    types = [e.type for e in events]  # type: ignore[attr-defined]
    assert "run.started" in types
    started = next(e for e in events if e.type == "run.started")  # type: ignore[attr-defined]
    assert started.goal == "my goal"  # type: ignore[attr-defined]


# 功能：验证成功完成时发布 status=success 的 run.finished 事件
# 设计：EndTurnProvider 触发最短成功路径，聚焦 runner 层对任何终止路径都能保证发布 finished 事件
async def test_run_finished_event_published_on_success(tmp_path: Path) -> None:
    events = await _run(tmp_path=tmp_path)
    finished = next(
        (e for e in events if e.type == "run.finished"),
        None,  # type: ignore[attr-defined]
    )
    assert finished is not None
    assert finished.status == "success"  # type: ignore[attr-defined]


# 功能：验证步数耗尽时 run.finished 携带 failed 状态和正确的失败原因
# 设计：LoopingProvider + max_steps=2 触发失败路径，确认 runner 在失败终止路径同样发布 finished 事件
async def test_run_finished_event_published_on_max_steps(tmp_path: Path) -> None:
    events = await _run(
        provider=_LoopingProvider(),
        config=_config(max_steps=2),
        tmp_path=tmp_path,
    )
    finished = next(e for e in events if e.type == "run.finished")  # type: ignore[attr-defined]
    assert finished.status == "failed"  # type: ignore[attr-defined]
    assert finished.reason == "exceeded_max_steps"  # type: ignore[attr-defined]


# 功能：验证 events.jsonl 第一行为 run.started、最后一行为 run.finished
# 设计：从 tmp_path 递归查找 events.jsonl 并按行解析，因为 events.jsonl 是 S1 的核心产物，首尾事件是完整性的最低要求
async def test_events_jsonl_created_with_started_and_finished(tmp_path: Path) -> None:
    await _run(tmp_path=tmp_path)
    jsonl_files = list(tmp_path.rglob("events.jsonl"))
    assert len(jsonl_files) == 1
    lines = [json.loads(ln) for ln in jsonl_files[0].read_text().splitlines() if ln]
    event_types = [e["type"] for e in lines]
    assert event_types[0] == "run.started"
    assert event_types[-1] == "run.finished"


# 功能：验证 runner 在 runs_dir 下创建以 run_id 命名的子目录并写入 events.jsonl
# 设计：检查 tmp_path 下只有一个子目录且该目录包含 events.jsonl，确认目录结构约定（runs/<run_id>/events.jsonl）
async def test_run_creates_run_subdirectory(tmp_path: Path) -> None:
    await _run(tmp_path=tmp_path)
    subdirs = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert len(subdirs) == 1
    assert (subdirs[0] / "events.jsonl").exists()


# 功能：验证通过 extra_handlers 注入的回调能收到所有事件
# 设计：注入第二个收集器，确认 extra_handlers 机制有效；这是测试代码注入 mock 观察器、生产代码接入 StdoutPrinter 的同一扩展点
async def test_extra_handlers_receive_events(tmp_path: Path) -> None:
    secondary: list[BaseModel] = []

    async def _second(e: BaseModel) -> None:
        secondary.append(e)

    cfg = _config()
    runner = AgentRunner(
        cfg,
        provider=_EndTurnProvider(),  # type: ignore[arg-type]
        extra_handlers=[_second],
        runs_dir=tmp_path,
    )
    await runner.run("goal")
    assert len(secondary) > 0


# 功能：max_steps 限制正常工作轮数，用尽后仅多一次不执行工具的收尾请求。
# 设计：循环 Provider 拒绝收尾仍要求工具，验证实际工作次数、最终状态与结束事件。
async def test_config_max_steps_passed_to_loop(tmp_path: Path) -> None:
    provider = _LoopingProvider()
    events = await _run(provider=provider, config=_config(max_steps=3), tmp_path=tmp_path)
    assert provider._call == 4
    assert len([e for e in events if e.type == "tool.call_started"]) == 3
    finished = events[-1]
    assert finished.type == "run.finished" and finished.steps == 3
    assert finished.status == "failed" and finished.reason == "exceeded_max_steps"


# 功能：验证 run.started 和 run.finished 事件使用相同且非空的 run_id
# 设计：同时检查两个事件的 run_id 字段，确认 runner 在整个 run 生命周期使用同一个 run_id
async def test_run_id_embedded_in_started_event(tmp_path: Path) -> None:
    events = await _run(tmp_path=tmp_path)
    started = next(e for e in events if e.type == "run.started")  # type: ignore[attr-defined]
    finished = next(e for e in events if e.type == "run.finished")  # type: ignore[attr-defined]
    assert started.run_id == finished.run_id  # type: ignore[attr-defined]
    assert len(started.run_id) > 0  # type: ignore[attr-defined]


async def test_unexpected_loop_error_still_finishes_run(tmp_path: Path) -> None:
    with patch.object(AgentLoop, "run", side_effect=RuntimeError("unexpected loop error")):
        events = await _run(tmp_path=tmp_path)

    finished = events[-1]
    assert finished.type == "run.finished"  # type: ignore[attr-defined]
    assert finished.status == "failed"  # type: ignore[attr-defined]
    assert finished.reason == "runtime_error"  # type: ignore[attr-defined]
    files = list(tmp_path.rglob("events.jsonl"))
    persisted = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert persisted[-1]["type"] == "run.finished"
    assert persisted[-1]["reason"] == "runtime_error"


async def test_cancelled_run_persists_closing_events_and_reraises(tmp_path: Path) -> None:
    entered = asyncio.Event()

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
            await asyncio.Event().wait()
            raise AssertionError("The waiting model call should have been cancelled")

    runner = AgentRunner(_config(), provider=WaitingProvider(), runs_dir=tmp_path)
    task = asyncio.create_task(runner.run("test goal"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    files = list(tmp_path.rglob("events.jsonl"))
    events = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert [e["type"] for e in events] == [
        "run.started",
        "step.started",
        "step.finished",
        "run.finished",
    ]
    assert events[-1]["reason"] == "cancelled"
    assert events[-1]["status"] == "failed"


# 功能：验证注入外部 EventBus 时，runner 使用该 bus 而不自建，外部订阅者能收到所有事件
# 设计：显式传入 EventBus 实例并订阅收集器，确认 runner 不再内部新建 bus（否则外部订阅者收不到事件）；
#       这是 CoreApp 注入全局 bus 的核心行为，单元测试级别验证可避免集成测试的守护进程依赖
async def test_injected_bus_receives_events(tmp_path: Path) -> None:
    from kama_claude.core.events.bus import EventBus

    external_bus = EventBus()
    collected: list[object] = []

    async def collect(e: object) -> None:
        collected.append(e)

    external_bus.subscribe(collect)

    runner = AgentRunner(
        _config(),
        bus=external_bus,
        provider=_EndTurnProvider(),  # type: ignore[arg-type]
        runs_dir=tmp_path,
    )
    await runner.run("goal")

    types = [e.type for e in collected]  # type: ignore[attr-defined]
    assert "run.started" in types
    assert "run.finished" in types


# 功能：验证 session run 会从 thread.jsonl 预填 messages，并把 notes 注入 system prompt
# 设计：用 CapturingProvider 截获 LLM 入参，不触发真实 API；同时断言 run 目录写到 session/runs 下
async def test_session_history_and_notes_injected(tmp_path: Path) -> None:
    from kama_claude.core.session.model import Session
    from kama_claude.core.session.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    session = Session(
        id="sess-1",
        mode="chat",
        status="active",
        title="",
        created_at="t",
        updated_at="t",
    )
    store.write_meta(session)
    store.append_message("sess-1", "user", "remember python")
    store.append_note("sess-1", "Python 3.12", "run-old")

    provider = _CapturingProvider(LlmResponse(stop_reason="end_turn", text="done"))
    runner = AgentRunner(_config(), provider=provider, runs_dir=tmp_path / "runs")

    await runner.run_and_capture("remember python", run_id="run-new", session=session, store=store)

    assert provider.messages == [{"role": "user", "content": "remember python"}]
    assert provider.system is not None
    assert "Python 3.12" in provider.system
    assert "task_create" in provider.system
    assert "blocked_by" in provider.system
    assert (store.runs_dir("sess-1") / "run-new" / "events.jsonl").exists()
    assert not (tmp_path / "runs" / "run-new").exists()


# 功能：验证 session run 中注册了 note_save，工具调用会写入 notes.md
# 设计：mock provider 第一步请求 note_save、第二步 end_turn，覆盖 runner→registry→tool invocation 的完整路径
async def test_session_registers_note_save_tool(tmp_path: Path) -> None:
    from kama_claude.core.session.model import Session
    from kama_claude.core.session.store import SessionStore

    class _NoteProvider:
        # 初始化调用计数器，用于返回两步响应
        def __init__(self) -> None:
            self.calls = 0

        # 第一步请求 note_save，第二步返回 end_turn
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
            self.calls += 1
            if self.calls == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock(
                            id="note-1",
                            name="note_save",
                            input={"content": "Use Python 3.12"},
                        )
                    ],
                )
            return LlmResponse(stop_reason="end_turn", text="noted")

    store = SessionStore(tmp_path / "sessions")
    session = Session(
        id="sess-1",
        mode="chat",
        status="active",
        title="",
        created_at="t",
        updated_at="t",
    )
    store.append_message("sess-1", "user", "remember")

    runner = AgentRunner(_config(max_steps=3), provider=_NoteProvider(), runs_dir=tmp_path)
    await runner.run_and_capture("remember", run_id="run-1", session=session, store=store)

    assert "Use Python 3.12" in store.read_notes("sess-1")


# 在第二次模型请求仍挂起时检查磁盘，避免仅在 Run 结束后落盘也能通过。
async def test_session_messages_persist_before_next_model_request(tmp_path: Path) -> None:
    from kama_claude.core.session.manager import SessionManager
    from kama_claude.core.session.store import SessionStore

    entered, release = asyncio.Event(), asyncio.Event()
    store = SessionStore(tmp_path)
    bus = EventBus()
    tool_starts: list[list[dict]] = []
    finished_threads: list[list[dict]] = []

    async def inspect(event: BaseModel) -> None:
        if event.type == "tool.call_started":  # type: ignore[attr-defined]
            # tool_use 在工具开始前已经落盘；此刻尚不配对，直接检查原始文件。
            path = store.session_dir(session.id) / "thread.jsonl"
            tool_starts.append([json.loads(line) for line in path.read_text("utf-8").splitlines()])
        elif event.type == "run.finished":  # type: ignore[attr-defined]
            finished_threads.append(store.read_messages(session.id))

    class IncrementalProvider:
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
                        ToolCallBlock("n1", "note_save", {"content": "使用 Python 3.12"}),
                        ToolCallBlock("n2", "note_save", {"content": "使用 PowerShell"}),
                    ],
                )
            entered.set()
            await release.wait()
            return LlmResponse(stop_reason="end_turn", text="已记录")

    bus.subscribe(inspect)
    runner = AgentRunner(_config(), provider=IncrementalProvider(), bus=bus)
    manager = SessionManager(store, lambda: runner, bus)
    session = await manager.create("chat")
    task = asyncio.create_task(manager.send_message(session.id, "记住环境", run_id="r1"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not task.done()
        messages = store.read_messages(session.id)
        assert [m["role"] for m in messages] == ["user", "assistant", "user"]
        assert len(messages[-1]["content"]) == 2
        assert len(tool_starts) == 2
        assert all(rows[-1]["content"][0]["type"] == "tool_use" for rows in tool_starts)
        assert "Python 3.12" in store.read_notes(session.id)
    finally:
        release.set()
        await task
    messages = store.read_messages(session.id)
    assert finished_threads == [messages]
    assert len(messages) == 4  # 当前 user 和模型/工具消息均只写入一次。
    assert messages[-1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "已记录"}],
    }
    rows = [
        json.loads(line)
        for line in (store.session_dir(session.id) / "thread.jsonl").read_text("utf-8").splitlines()
    ]
    assert {row["run_id"] for row in rows} == {"r1"}


@pytest.mark.parametrize("mode", [None, "one_shot"])
# 功能：验证单次运行包含 S7 子 Agent 工具，但不会暴露聊天会话的笔记工具。
# 设计：在提供者边界检查真实 Runner 的工具集合，覆盖无会话和 one_shot 两种入口。
async def test_one_shot_and_plain_run_include_subagent_tools(
    tmp_path: Path, mode: str | None
) -> None:
    from kama_claude.core.session.model import Session
    from kama_claude.core.session.store import SessionStore

    class ToolProvider(_EndTurnProvider):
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
            assert {schema["name"] for schema in tool_schemas} == {
                "read_file",
                "list_dir",
                "write_file",
                "bash",
                "shell",
                "task_create",
                "task_update",
                "task_list",
                "task_get",
                "spawn_agent",
                "agent_result",
            }
            return LlmResponse(stop_reason="end_turn", text="done")

    store = SessionStore(tmp_path / "sessions") if mode else None
    session = (
        Session(
            id="sess-1",
            mode="one_shot",
            status="running",
            title="",
            created_at="t",
            updated_at="t",
        )
        if mode
        else None
    )
    if store is not None and session is not None:
        store.append_message(session.id, "user", "hello")
    runner = AgentRunner(_config(), provider=ToolProvider(), runs_dir=tmp_path / "runs")
    outcome = await runner.run_and_capture("hello", session=session, store=store)
    assert outcome.status == "success"


async def test_cancelled_tool_batch_is_persisted_and_next_turn_can_continue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.core.session.manager import SessionManager
    from kama_claude.core.session.store import SessionStore
    from kama_claude.core.tools.base import ToolResult
    from kama_claude.core.tools.builtin import BashTool

    entered = asyncio.Event()

    async def wait_tool(self: BashTool, params: dict[str, object]) -> ToolResult:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("工具应被取消")

    class InterruptedProvider:
        calls = 0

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
            self.calls += 1
            if self.calls == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock("saved", "note_save", {"content": "保留已保存的事实"}),
                        ToolCallBlock("waiting", "bash", {"command": "test-wait"}),
                    ],
                )
            assert messages == [
                {"role": "user", "content": "第一轮"},
                {"role": "user", "content": "继续"},
            ]
            assert "保留已保存的事实" in (system or "")
            return LlmResponse(stop_reason="end_turn", text="继续完成")

    monkeypatch.setattr(BashTool, "invoke", wait_tool)
    store = SessionStore(tmp_path)
    runner = AgentRunner(_config(), provider=InterruptedProvider())
    manager = SessionManager(store, lambda: runner, EventBus())
    session = await manager.create("chat")
    task = asyncio.create_task(manager.send_message(session.id, "第一轮", run_id="r1"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert session.status == "waiting_for_input"
    rows = [
        json.loads(line)
        for line in (store.session_dir(session.id) / "thread.jsonl").read_text("utf-8").splitlines()
    ]
    assert rows[-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "saved", "content": "saved"},
    ]
    await manager.send_message(session.id, "继续", run_id="r2")
    assert len(store.read_messages(session.id)) == 3
    assert store.read_meta(session.id).run_ids == ["r1", "r2"]
