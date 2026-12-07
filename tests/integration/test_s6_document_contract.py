from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from kama_claude.core import runner
from kama_claude.core.config import CompactionConfig, KamaConfig
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.client import IpcError
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from kama_claude.core.runner import AgentRunner
from kama_claude.core.session.manager import SessionManager
from kama_claude.core.session.store import SessionStore
from kama_claude.tui.app import ChatTextArea, KamaTuiApp
from tests.integration.test_s4_merge_contract import connected
from tests.integration.test_s4_merge_contract import session_core as session_core


@pytest.mark.parametrize("threshold", [0.0, 0.5])
# 功能：真实 Bash 输出按配置截断模型副本；自动摘要只改内存，原始输出及最终回复完整落盘
# 设计：S7 的 read_file 已分页，改用 cat 产生长输出，继续检验 S6 的通用截断与自动压缩
async def test_runner_layers_budget_and_auto_compaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    threshold: float,
) -> None:
    monkeypatch.chdir(tmp_path)
    global_file = tmp_path / "global-context.md"
    global_file.write_text("全局偏好", encoding="utf-8")
    monkeypatch.setenv("KAMA_GLOBAL_CONTEXT_FILE", str(global_file))
    (tmp_path / ".kama").mkdir()
    (tmp_path / ".kama/context.md").write_text("项目约定", encoding="utf-8")
    long_output = "关键结果 alpha\n" + "中文输出" * 1_000 + "END"
    (tmp_path / "large.txt").write_bytes(long_output.encode("utf-8"))
    store = SessionStore(tmp_path / "sessions")
    events = []
    compact_calls = []

    # 记录真实内部事件，随后比较工具完成与压缩的先后顺序
    async def collect(event):
        events.append(event)

    class Model:
        # 根据真实 Runner 的主请求或摘要请求分别检查输入并返回可控响应
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            if run_id == "compact":
                compact_calls.append(messages)
                assert "旧目标" in str(messages) and "关键结果 alpha" not in str(messages)
                assert tool_schemas == []
                return LlmResponse(
                    stop_reason="end_turn", text="旧任务已处理。"
                )
            assert "全局偏好" in system and "项目约定" in system and "会话笔记" not in system
            assert "全局偏好" not in str(messages)
            if step == 1:
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock("read", "bash", {"command": "cat large.txt"}),
                    ],
                    usage=UsageStats(input_tokens=180_000, output_tokens=10, context_pct=0.9),
                )
            if threshold:
                assert len(messages) == 5 and "关键结果 alpha" in str(messages)
                assert "请读取文件并继续" in messages[2]["content"]
            else:
                result = messages[-1]["content"][0]["content"]
                assert result.startswith(long_output[:40]) and "chars omitted" in result
                assert "END" not in result
            return LlmResponse(stop_reason="end_turn", text="最终答复")

    config = KamaConfig(
        compaction=CompactionConfig(
            auto_threshold=threshold,
            tool_result_limit=100,
            tool_result_keep=40,
        )
    )
    bus = EventBus()
    bus.subscribe(collect)
    manager = SessionManager(store, lambda: AgentRunner(config, bus=bus, provider=Model()), bus)
    session = await manager.create("chat")
    (store.session_dir(session.id) / "notes.md").write_text("会话笔记", "utf-8")
    store.append_message(session.id, "user", "旧目标" * 300)
    store.append_message(session.id, "assistant", "旧回复")
    await manager.send_message(session.id, "请读取文件并继续" + "背景" * 300)
    path = store.session_dir(session.id) / "thread.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 6 and rows[-1]["content"][0]["text"] == "最终答复"
    assert rows[-2]["content"][0]["content"] == long_output
    assert len(compact_calls) == bool(threshold)
    types = [event.type for event in events]
    if threshold:
        assert (
            types.index("tool.call_finished")
            < types.index("context.compacted")
            < types.index("step.finished")
        )
        assert list(path.parent.glob("summary_*.md"))
    assert not list(path.parent.glob("thread_*.jsonl.bak"))


# 功能：TUI 只将精确的 /compact 当作命令，真实 RPC 锁住会话，成功后留下备份与两条摘要
# 设计：保留真实 Core、TCP、Textual 和 Store，只替换外部模型，并在摘要等待期间验证并发拒绝
async def test_tui_manual_compact_exact_match_backup_and_busy(
    session_core: tuple[CoreApp, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    entered, release = asyncio.Event(), asyncio.Event()
    normal_goals = []

    class NormalModel:
        # 带参数的 /compact 作为普通文本交给聊天模型
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            normal_goals.append(messages[-1]["content"])
            return LlmResponse(stop_reason="end_turn", text="普通聊天")

    class SummaryModel:
        # 暂停摘要生成，让测试确认界面仍可响应且后端持有会话锁
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            entered.set()
            await release.wait()
            return LlmResponse(stop_reason="end_turn", text="已总结：原始目标与后续步骤。")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: NormalModel())
    app = KamaTuiApp("127.0.0.1", port)
    try:
        async with app.run_test(size=(100, 35)) as pilot:
            await asyncio.wait_for(app._connected.wait(), 10)
            assert app._session_id is not None
            sid = app._session_id
            manager = core._session_manager()
            manager._provider = SummaryModel()
            store = manager._store
            store.append_message(sid, "user", "原始目标" * 500)
            store.append_message(sid, "assistant", "已完成的步骤" * 500)
            prompt = app.query_one("#prompt", ChatTextArea)
            prompt.text = "/compact extra"
            await pilot.press("enter")
            assert app._send_task is not None
            await asyncio.wait_for(app._send_task, 10)
            await pilot.pause(0.1)
            assert normal_goals == ["/compact extra"]
            original = store.read_messages(sid, truncate=False)
            prompt.text = "/compact"
            await pilot.press("enter")
            await asyncio.wait_for(entered.wait(), 3)
            assert app._compacting and prompt.disabled and prompt.read_only
            async with connected(port) as client:
                for method, params in (
                    ("session.send_message", {"session_id": sid, "content": "不能插队"}),
                    ("session.compact", {"session_id": sid}),
                ):
                    with pytest.raises(IpcError) as exc:
                        await client.send_command(method, params)
                    assert exc.value.code == -32012
            release.set()
            assert app._compact_task is not None
            await asyncio.wait_for(app._compact_task, 3)
            await pilot.pause()
            assert not app._compacting and not prompt.disabled and not prompt.read_only
            assert store.db is not None
            archived = store.db.call(
                lambda c: c.execute(
                    "SELECT role,content FROM messages WHERE channel=? AND active=0 ORDER BY seq",
                    (sid,),
                ).fetchall()
            )
            assert [{"role": r[0], "content": json.loads(r[1])} for r in archived] == original
            messages = store.read_messages(sid)
            assert len(messages) == 4 and "已总结" in messages[0]["content"]
            assert messages[-2:] == original[-2:]
            assert (
                store.db.call(lambda c: c.execute("SELECT COUNT(*) FROM summaries").fetchone()[0])
                == 1
            )
    finally:
        release.set()


# 功能：手动摘要等待期间退出 TUI，不会损坏 thread 或遗留占用会话的锁
# 设计：让真实 Core 的摘要模型挂起，按 Ctrl+Q 断开连接，检查取消清理和磁盘原文
async def test_quit_while_compacting_preserves_thread(
    session_core: tuple[CoreApp, int],
) -> None:
    core, port = session_core
    entered = asyncio.Event()

    class WaitingSummary:
        # 标记摘要已开始，然后等待取消，绝不返回可写入磁盘的结果
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            entered.set()
            await asyncio.Event().wait()

    app = KamaTuiApp("127.0.0.1", port)
    async with app.run_test(size=(100, 35)) as pilot:
        await asyncio.wait_for(app._connected.wait(), 10)
        assert app._session_id is not None
        sid = app._session_id
        manager = core._session_manager()
        manager._provider = WaitingSummary()
        manager._store.append_message(sid, "user", "需要保留的历史" * 500)
        manager._store.append_message(sid, "assistant", "上次的回答")
        manager._store.append_message(sid, "user", "这次的问题")
        original = manager._store.read_messages(sid, truncate=False)
        app.query_one("#prompt", ChatTextArea).text = "/compact"
        await pilot.press("enter")
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.wait_for(pilot.press("ctrl+q"), 3)
    for _ in range(100):
        if not manager._locks[sid].locked():
            break
        await asyncio.sleep(0.01)
    assert not manager._locks[sid].locked()
    assert app._compact_task is not None and app._compact_task.done()
    if not app._compact_task.cancelled():
        assert app._compact_task.exception() is None
    assert manager._store.read_messages(sid, truncate=False) == original
    assert manager._store.db is not None
    assert (
        manager._store.db.call(lambda c: c.execute("SELECT COUNT(*) FROM summaries").fetchone()[0])
        == 0
    )
