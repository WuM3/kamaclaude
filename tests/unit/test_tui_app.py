from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from rich.markdown import Markdown
from rich.text import Text
from textual.widget import Widget
from textual.widgets import Static

from kama_claude.tui.app import (
    KamaTuiApp,
    LLMStreamBlock,
    PermissionSelect,
    ToolCallBlock,
    _param_summary,
    _preview,
)


# 功能：验证 _preview 超出长度时截断并追加省略号
# 设计：不依赖任何 TUI 组件，纯函数测试
def test_preview_truncates() -> None:
    assert _preview("abcde", 3) == "abc…"
    assert _preview("ab", 5) == "ab"


# 功能：验证工具参数摘要优先展示工具最关键字段
# 设计：覆盖 read_file/bash/note_save 三类常见工具，避免工具块摘要退化成整段 JSON
def test_param_summary_prefers_key_fields() -> None:
    assert _param_summary("read_file", {"path": "README.md"}) == "path='README.md'"
    assert _param_summary("bash", {"command": "echo hi", "timeout": 1}) == "command='echo hi'"
    assert _param_summary("note_save", {"content": "Python 3.12"}) == "content='Python 3.12'"


# 功能：验证 llm.token 事件累积到 LLMStreamBlock，不连续 token 各自新开一块
# 设计：monkey-patch _append 收集追加的 widgets，断言 token 追加到同一块；
#       发送非 token 事件后新 block 被重置，下一个 token 开启新块
def test_llm_tokens_accumulate_in_block() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "llm.token", "token": "Hello", "run_id": "r", "ts": "t"})
    app._handle_event({"type": "llm.token", "token": " world", "run_id": "r", "ts": "t"})

    assert len(appended) == 1  # same block reused
    assert isinstance(appended[0], LLMStreamBlock)
    assert appended[0]._text == "Hello world"  # type: ignore[attr-defined]


# 功能：验证 LLMStreamBlock 结束时会把累积文本渲染为 Rich Markdown
# 设计：直接调用 finalize_markdown，断言 renderable 类型，覆盖 Markdown polish 的核心行为
def test_llm_block_finalize_renders_markdown() -> None:
    block = LLMStreamBlock()
    block.append_token("## Title\n\n- one\n\n```python\nprint('hi')\n```")
    block.finalize_markdown()
    assert isinstance(block.content, Markdown)


# 功能：验证非 token 事件后 _current_llm 被重置，下一个 token 开启新块
# 设计：插入 step.started 中断流，验证之前的 block 被 finalize，之后的 llm.token 创建新 LLMStreamBlock
def test_llm_block_resets_after_non_token_event() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "llm.token", "token": "A", "run_id": "r", "ts": "t"})
    app._handle_event({"type": "step.started", "run_id": "r", "step": 2, "ts": "t"})
    app._handle_event({"type": "llm.token", "token": "B", "run_id": "r", "ts": "t"})

    llm_blocks = [w for w in appended if isinstance(w, LLMStreamBlock)]
    assert len(llm_blocks) == 2
    assert llm_blocks[0]._finalized  # type: ignore[attr-defined]


# 功能：验证 run.started 事件追加 Static widget 且包含 run_id 和 goal
# 设计：monkey-patch _append，断言追加的 widget 的 renderable 包含关键字段
def test_run_started_appends_widget_with_content() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.started", "run_id": "run-abc", "goal": "do the thing", "ts": "t"
    })

    assert len(appended) == 1
    rendered = appended[0].content
    assert "run-abc" in rendered
    assert "do the thing" in rendered


# 功能：验证 run.finished success 追加包含 "completed" 的 widget
# 设计：monkey-patch _append，检查 rendered 内容包含 completed 和 green
def test_run_finished_success_shows_completed() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished", "run_id": "r", "status": "success", "steps": 3, "ts": "t"
    })

    rendered = appended[0].content
    assert "completed" in rendered
    assert "green" in rendered


# 功能：验证 run.finished failed 追加包含 "failed" 和 red 的 widget
# 设计：与 success 对称，检查颜色标记差异
def test_run_finished_failed_shows_red() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "run.finished", "run_id": "r", "status": "failed",
        "steps": 1, "reason": "llm_error", "ts": "t"
    })

    rendered = appended[0].content
    assert "failed" in rendered
    assert "red" in rendered


# 功能：验证 tool.call_started 追加 ToolCallBlock，call_finished 更新其结果
# 设计：直接调用 _handle_event 两次，通过 _pending_tool_blocks 验证状态流转
def test_tool_call_started_and_finished() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({
        "type": "tool.call_started",
        "tool_use_id": "uid-1",
        "tool_name": "bash",
        "params": {"command": "echo hi"},
        "run_id": "r", "ts": "t",
    })
    assert ("r", "uid-1") in app._pending_tool_blocks

    app._handle_event({
        "type": "tool.call_finished",
        "tool_use_id": "uid-1",
        "tool_name": "bash",
        "elapsed_ms": 42,
        "output": "hi",
        "run_id": "r", "ts": "t",
    })
    assert ("r", "uid-1") not in app._pending_tool_blocks
    block = appended[0]
    assert isinstance(block, ToolCallBlock)
    assert block._finished  # type: ignore[attr-defined]
    assert block._output == "hi"  # type: ignore[attr-defined]


# 功能：验证 note_save 成功完成时工具块摘要显示 remembered
# 设计：直接操作 ToolCallBlock，覆盖 note_save 的特殊低噪声展示策略
def test_note_save_tool_block_shows_remembered() -> None:
    block = ToolCallBlock("note_save", {"content": "Python 3.12"})
    block.set_result("saved", 3)
    assert "remembered" in block._summary()  # type: ignore[attr-defined]


# 功能：验证提交用户输入时会追加 user turn，并进入 busy 状态
# 设计：用 fake client 替代 SocketClient，直接调用 on_chat_text_area_submitted，
#       覆盖 TextArea 清空内容 + 设置 busy 占位符的核心状态迁移
async def test_input_submit_appends_user_turn_and_disables_prompt() -> None:
    class _FakeArea:
        def __init__(self) -> None:
            self.disabled = False
            self.border_title = ""
            self.text = "hello"

    class _FakeEvent:
        def __init__(self, area: _FakeArea) -> None:
            self.value = area.text
            self.text_area = area

    class _FakeClient:
        async def send_command(self, method: str, params: dict) -> dict:
            return {"run_id": "run-1"}

    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]
    app._update_header = lambda state: None  # type: ignore[method-assign]
    app._client = _FakeClient()  # type: ignore[assignment]
    app._session_id = "sess-1"

    area = _FakeArea()
    event = _FakeEvent(area)
    await app.on_chat_text_area_submitted(event)  # type: ignore[arg-type]
    assert app._send_task is not None
    await app._send_task

    assert app._busy  # type: ignore[attr-defined]
    assert area.disabled
    assert area.text == ""
    assert "agent is working" in area.border_title.lower()
    assert appended[0].content == "[bold]>[/bold] hello"


# 功能：验证未知事件类型不抛异常也不追加任何 widget
# 设计：发送 type 为 unknown 的事件，断言 appended 为空
def test_unknown_event_silently_ignored() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    appended: list[Widget] = []
    app._append = lambda w: appended.append(w)  # type: ignore[method-assign]

    app._handle_event({"type": "some.unknown.type", "run_id": "r", "ts": "t"})
    assert appended == []


# 功能：其他会话进入等待状态时，不会解除当前会话的 busy 状态
# 设计：挂载真实输入框并交错两条 session 事件，验证忙碌状态和输入可用性均按 session_id 隔离
async def test_other_session_does_not_unlock_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    async with app.run_test():
        app._client = Mock()
        app._session_id = "mine"
        app._busy = True
        prompt = app._prompt()
        assert prompt is not None and prompt.disabled
        app._handle_event({"type": "session.waiting_for_input", "session_id": "another"})
        assert app._busy and prompt.disabled
        app._handle_event({"type": "session.waiting_for_input", "session_id": "mine"})
        assert not app._busy and not prompt.disabled


async def test_prompt_waits_for_session_event_and_stays_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    async with app.run_test():
        app._client = Mock()
        app._session_id = "mine"
        app._handle_event({
            "type": "session.message_received", "session_id": "mine", "run_id": "r1",
        })
        prompt = app._prompt()
        assert prompt is not None and prompt.disabled and prompt.read_only
        app._handle_event({"type": "run.finished", "run_id": "r1", "status": "success"})
        assert app._busy and prompt.disabled and prompt.read_only
        app._handle_event({
            "type": "session.waiting_for_input", "session_id": "mine", "last_run_id": "old",
        })
        assert app._busy and prompt.disabled
        app._handle_event({
            "type": "session.waiting_for_input", "session_id": "mine", "last_run_id": "r1",
        })
        assert not app._busy and not prompt.disabled and not prompt.read_only
        app._handle_event({"type": "session.closed", "session_id": "mine"})
        assert prompt.disabled and prompt.read_only
        app._refresh_prompt()
        assert prompt.disabled and prompt.read_only


# 功能：流式阶段保留原始 Markdown 文本，完成后只渲染一次 Markdown
# 设计：分段传入标题和粗体语法，分别检查流中与流末的真实渲染对象，并验证重复结束不重绘
def test_stream_defers_markdown_until_finished() -> None:
    block = LLMStreamBlock()
    block.append_token("# 总结\n\n**")
    block.append_token("完成**")
    assert block.content == "# 总结\n\n**完成**"
    assert not isinstance(block.content, Markdown)

    block.finish()
    assert isinstance(block.content, Markdown)
    assert block.content.markup == "# 总结\n\n**完成**"
    update = Mock(wraps=block.update)
    block.update = update
    block.finish()
    update.assert_not_called()


# 功能：多个 Run 交错输出时各自复用流式块，其他运行和日志不会截断当前回复
# 设计：交错发送两个运行的 token、日志和结束事件，检查组件数量及各块的独立 Markdown 收尾
def test_interleaved_runs_keep_separate_stream_blocks() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    blocks: list[Widget] = []
    app._append = blocks.append
    app._handle_event({"type": "llm.token", "run_id": "r1", "token": "# 一"})
    app._handle_event({"type": "llm.token", "run_id": "r2", "token": "**二"})
    app._handle_event({"type": "log.line", "run_id": "r1", "message": "仍在输出"})
    app._handle_event({"type": "llm.token", "run_id": "r1", "token": "完成"})
    app._handle_event({"type": "llm.token", "run_id": "r2", "token": "完成**"})
    streams = [block for block in blocks if isinstance(block, LLMStreamBlock)]
    assert len(streams) == 2
    assert streams[0].content == "# 一完成"
    assert streams[1].content == "**二完成**"
    app._handle_event({"type": "step.finished", "run_id": "r1", "step": 1})
    assert isinstance(streams[0].content, Markdown)
    assert streams[1].content == "**二完成**"
    app._handle_event({"type": "run.finished", "run_id": "r2", "status": "success"})
    assert isinstance(streams[1].content, Markdown)


# 功能：工具默认折叠参数和完整结果，点击后展开，再次点击收起
# 设计：使用真实 Textual 挂载和鼠标事件，输出包含括号与中文，验证布局和转义均可实际工作
async def test_tool_details_expand_on_click(monkeypatch: pytest.MonkeyPatch) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    block = ToolCallBlock("read_file", {"path": "隐藏参数.md"})
    async with app.run_test(size=(100, 35)) as pilot:
        app._append(block)
        await pilot.pause()
        summary = block.query_one(".summary", Static)
        assert "running" in str(summary.content)
        block.set_result("完整输出 [literal] **内容**", 12)
        await pilot.pause()
        assert "12ms" in str(summary.content)
        assert "隐藏参数" not in str(summary.content)
        assert "完整输出" not in str(summary.content)
        detail = block.query_one(".detail", Static)
        assert not detail.display
        await pilot.click(block.query_one(".summary", Static))
        assert detail.display
        assert "隐藏参数.md" in Text.from_markup(str(detail.content)).plain
        assert "完整输出 [literal] **内容**" in Text.from_markup(str(detail.content)).plain
        await pilot.click(block.query_one(".summary", Static))
        assert not detail.display


# 功能：并发 Run 使用相同工具调用编号时分别更新，运行取消后工具不再显示执行中
# 设计：交错两个 Run 的同编号工具事件，先完成一个再取消另一个，验证界面状态与运行归属
def test_tool_results_and_cancellation_are_scoped_to_run() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    blocks: list[Widget] = []
    app._append = blocks.append
    for run_id in ("r1", "r2"):
        app._handle_event({
            "type": "tool.call_started", "run_id": run_id,
            "tool_use_id": "same", "tool_name": "bash", "params": {},
        })
    app._handle_event({
        "type": "tool.call_finished", "run_id": "r1", "tool_use_id": "same",
        "output": "只属于 r1", "elapsed_ms": 3,
    })
    first, second = blocks
    assert isinstance(first, ToolCallBlock) and isinstance(second, ToolCallBlock)
    assert first._output == "只属于 r1"
    assert not second._finished
    app._handle_event({"type": "run.finished", "run_id": "r2", "reason": "cancelled"})
    assert second._finished and second._is_error
    assert second._output == "cancelled"
    assert not app._pending_tool_blocks


# 功能：工具重试期间保留同一个展示块，后续成功覆盖中间失败并显示最终结果
# 设计：交错发送 started、可重试 failed、finished，复现 S3 工具块遇到 S5 重试事件后的回退
def test_retry_keeps_tool_block_until_final_result() -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    blocks: list[Widget] = []
    app._append = blocks.append
    app._handle_event({
        "type": "tool.call_started", "run_id": "r", "tool_use_id": "t", "tool_name": "bash",
    })
    app._handle_event({
        "type": "tool.call_failed", "run_id": "r", "tool_use_id": "t", "error_class": "runtime_error",
        "error_message": "temporary", "attempt": 1, "will_retry": True,
    })
    block = blocks[0]
    assert isinstance(block, ToolCallBlock)
    assert not block._finished
    assert "retrying" in block._summary()
    app._handle_event({
        "type": "tool.call_finished", "run_id": "r", "tool_use_id": "t", "output": "success",
    })
    assert len(blocks) == 1 and block._finished and not block._is_error
    assert block._output == "success"
    assert not app._pending_tool_blocks


# 功能：审批 RPC 尚未返回时，界面仍能处理第二张卡片的按键，两个 worker 互不取消。
# 设计：实际运行 Textual 消息循环，把网络回复暂停，连续用 y/n 回复两张审批卡。
async def test_slow_approval_rpc_keeps_ui_responsive(monkeypatch: pytest.MonkeyPatch) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    responses: list[dict[str, str]] = []

    async def slow_response(method: str, params: dict[str, str]) -> dict[str, bool]:
        responses.append(params)
        entered[len(responses) - 1].set()
        await release.wait()
        return {"ok": True}

    client = Mock()
    client.send_command = slow_response
    try:
        async with app.run_test(size=(100, 45)) as pilot:
            app._client = client
            for tool_id in ("first", "second"):
                app._handle_event({
                    "type": "permission.requested", "run_id": "r", "tool_use_id": tool_id,
                    "tool_name": "bash", "param_preview": "echo test",
                })
            await pilot.pause()
            app._permission_selects["first"].focus()
            await pilot.press("y")
            await asyncio.wait_for(entered[0].wait(), 1)
            app._permission_selects["second"].focus()
            await pilot.press("n")
            await asyncio.wait_for(entered[1].wait(), 1)
            assert [response["decision"] for response in responses] == ["allow_once", "deny_once"]
            assert len(app.query(PermissionSelect)) == 2
            release.set()
            await pilot.pause()
            assert not app.query(PermissionSelect)
    finally:
        release.set()
