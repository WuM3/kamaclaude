from __future__ import annotations

from unittest.mock import ANY, AsyncMock, Mock

import pytest
from rich.text import Text

from kama_claude.tui.app import (
    ChatTextArea,
    KamaTuiApp,
    LLMStreamBlock,
    PermissionSelect,
    SlashCompleteWidget,
)


# 功能：键盘补全 Skill 名后保留参数输入，Enter 发送原始斜杠消息。
# 设计：实际挂载 Textual 并使用 Tab/Enter 按键，覆盖仅测试字符串解析看不到的焦点和消息路由。
async def test_slash_completion_and_send_use_real_keyboard(monkeypatch: pytest.MonkeyPatch) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    client = Mock()
    client.send_command = AsyncMock(return_value={"run_id": "root"})
    async with app.run_test(size=(100, 40)) as pilot:
        app._client = client
        app._session_id = "s7-session"
        app._refresh_prompt()
        prompt = app.query_one(ChatTextArea)
        prompt.focus()
        await pilot.press("/", "r", "e", "v")
        popup = app.query_one(SlashCompleteWidget)
        assert any(name == "review" for name, _ in popup._filtered)
        await pilot.press("down", "up", "tab")
        await pilot.pause()
        assert prompt.text == "/review " and not app.query(SlashCompleteWidget)
        prompt.insert("src/示例.py")
        await pilot.press("enter")
        await pilot.pause()
        client.send_command.assert_awaited_once_with(
            "session.send_message",
            {
                "session_id": "s7-session",
                "content": "/review src/示例.py",
                "request_id": ANY,
            },
        )


# 功能：父子 token 交错仍各自累积，嵌套工具正确缩进，子任务使用量不覆盖父上下文条。
# 设计：在真实组件树交错发送父、子、孙三层事件，验证显示文本和 CSS 间距而非只检查字典状态。
async def test_nested_progress_preserves_parent_stream_and_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    async with app.run_test(size=(100, 45)) as pilot:
        app._handle_event({"type": "llm.usage", "run_id": "parent", "context_pct": 0.25})
        app._handle_event({"type": "llm.token", "run_id": "parent", "token": "父消息"})
        parent = app._llm_streams["parent"]
        app._handle_event(
            {
                "type": "subagent.started",
                "run_id": "child",
                "parent_run_id": "parent",
                "description": "子任务 [red]原文[/red]",
            }
        )
        app._handle_event({"type": "llm.token", "run_id": "child", "token": "子消息"})
        child = app._llm_streams["child"]
        app._handle_event({"type": "llm.usage", "run_id": "child", "context_pct": 0.99})
        app._handle_event({"type": "llm.token", "run_id": "parent", "token": "继续"})
        app._handle_event(
            {
                "type": "subagent.started",
                "run_id": "grandchild",
                "parent_run_id": "child",
                "description": "孙任务",
            }
        )
        app._handle_event(
            {
                "type": "tool.call_started",
                "run_id": "grandchild",
                "tool_use_id": "t",
                "tool_name": "read_file",
                "params": {"path": "x"},
            }
        )
        tool = app._pending_tool_blocks[("grandchild", "t")]
        app._handle_event(
            {
                "type": "run.finished",
                "run_id": "grandchild",
                "status": "failed",
                "reason": "cancelled",
            }
        )
        app._handle_event({"type": "subagent.finished", "run_id": "grandchild", "status": "failed"})
        await pilot.pause()
        assert parent._text == "父消息继续" and not parent._finalized
        assert child._text == "子消息" and isinstance(child, LLMStreamBlock)
        assert child.styles.padding.left == 6 and tool.styles.padding.left == 10
        assert app._last_context_pct == 0.25
        assert tool._finished and tool._is_error and "cancelled" in tool._output
        assert "grandchild" not in app._subagent_run_ids
        # Rich 渲染后仍是原始括号文本，不会被解释为来自工具的样式标签。
        lines = [Text.from_markup(str(widget.content)).plain for widget in app.query(".log-line")]
        assert any("子任务 [red]原文[/red]" in line for line in lines)
        assert any("孙任务" in line and "failed" in line for line in lines)


# 功能：子 Agent 审批卡可通过键盘回复，使用同一个 permission.respond IPC 命令。
# 设计：挂载完整 TUI 并按 y，确认嵌套事件不会让审批卡失去焦点或误回复父工具。
async def test_child_permission_card_accepts_keyboard(monkeypatch: pytest.MonkeyPatch) -> None:
    app = KamaTuiApp("127.0.0.1", 9999)
    monkeypatch.setattr(app, "_socket_loop", AsyncMock())
    client = Mock()
    client.send_command = AsyncMock(return_value={"ok": True})
    async with app.run_test(size=(100, 40)) as pilot:
        app._client, app._session_id = client, "s7-session"
        app._handle_event(
            {
                "type": "subagent.started",
                "run_id": "child",
                "parent_run_id": "parent",
                "description": "执行者",
            }
        )
        app._handle_event(
            {
                "type": "permission.requested",
                "run_id": "child",
                "tool_use_id": "child-call",
                "tool_name": "write_file",
                "param_preview": "结果.txt",
            }
        )
        await pilot.pause()
        app.query_one(PermissionSelect).focus()
        await pilot.press("y")
        await pilot.pause()
        client.send_command.assert_awaited_once_with(
            "permission.respond",
            {
                "tool_use_id": "child-call",
                "decision": "allow_once",
                "session_id": "s7-session",
            },
        )
        assert not app.query(PermissionSelect)
