from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from rich.markdown import Markdown
from rich.markup import escape
from textual import events
from textual.app import App, ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Label, Static, TextArea

from kama_claude.core.config import KamaConfig
from kama_claude.core.ipc.client import IpcError, SocketClient
from kama_claude.core.session.manager import SESSION_BUSY, SESSION_NOT_FOUND
from kama_claude.core.skills.loader import SkillLoader

log = logging.getLogger(__name__)


# 为折叠摘要截取指定长度的文字
def _preview(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s


# 将工具参数格式化为保留中文的 JSON
def _params_str(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False, indent=2)


# 从工具参数中提取适合悬浮提示的关键字段
def _param_summary(tool_name: str, params: dict[str, Any], max_len: int = 72) -> str:
    keys_by_tool = {
        "read_file": ("path",),
        "write_file": ("path",),
        "list_dir": ("path", "max_depth"),
        "bash": ("command",),
        "note_save": ("content",),
    }
    parts = [f"{key}={params[key]!r}" for key in keys_by_tool.get(tool_name, ()) if key in params]
    if not parts:
        parts = [f"{key}={value!r}" for key, value in list(params.items())[:2]]
    return _preview(", ".join(parts), max_len)


class LLMStreamBlock(Static):
    DEFAULT_CSS = "LLMStreamBlock { padding: 0 2; color: $text; }"

    # 初始化为空文本块
    def __init__(self) -> None:
        super().__init__("", markup=False)
        self._text = ""
        self._finished = False

    # 追加一个 token 并刷新显示
    def append_token(self, token: str) -> None:
        self._text += token
        self.update(self._text)

    # 断流后原地清空本次回复，让重试结果完整显示且不与失败片段拼接
    def reset_stream(self) -> None:
        self._text = ""
        self._finished = False
        self.update("")

    # 回复完成后统一解析 Markdown，多次结束事件不会重复渲染
    def finish(self) -> None:
        if not self._finished:
            self._finished = True
            self.update(Markdown(self._text))

    @property
    # 返回兼容 S4 命名的流式渲染完成状态
    def _finalized(self) -> bool:
        return self._finished

    # 复用现有的单次 Markdown 收尾，兼容 S4 的界面调用名称
    def finalize_markdown(self) -> None:
        self.finish()


class ToolCallBlock(Widget):
    DEFAULT_CSS = """
    ToolCallBlock { height: auto; padding: 0 0; }
    ToolCallBlock > .detail { display: none; padding: 0 4; color: $text-muted; }
    ToolCallBlock.expanded > .detail { display: block; }
    """

    # 初始化工具调用信息
    def __init__(self, tool_name: str, params: dict[str, Any]) -> None:
        super().__init__()
        self._tool_name = tool_name
        self._params = params
        self._params_full = _params_str(params)
        self._output = ""
        self._elapsed_ms = 0
        self._is_error = False
        self._finished = False
        self.tooltip = escape(_param_summary(tool_name, params))
        self._attempt = 1

    # 创建工具摘要与可展开的详情区域
    def compose(self) -> ComposeResult:
        yield Static(self._summary(), classes="summary")
        yield Static("", classes="detail")

    # 生成摘要行文本
    def _summary(self) -> str:
        name = escape(self._tool_name)
        if self._finished:
            color, icon, status = (
                ("red", "✗", "failed") if self._is_error else ("green", "✓", "done")
            )
            if self._tool_name == "note_save" and not self._is_error:
                status = "remembered"
            return (
                f"  [{color}]{icon}[/{color}] [bold]{name}[/bold]  "
                f"[{color}]{status}[/{color}]  [dim]{self._elapsed_ms}ms  ▸ click to expand[/dim]"
            )
        status = "running" if self._attempt == 1 else f"retrying (attempt {self._attempt})"
        return f"  [yellow]✎[/yellow] [bold]{name}[/bold]  [yellow]{status}[/yellow]"

    # 可重试失败保留同一个工具块，等待后续成功或最终失败事件
    def set_retry(self, output: str, elapsed_ms: int, attempt: int) -> None:
        self._output = output
        self._elapsed_ms = elapsed_ms
        self._attempt = attempt + 1
        if self.children:
            self.query_one(".summary", Static).update(self._summary())

    # 工具调用完成时更新结果并刷新摘要（widget 未挂载时跳过 DOM 更新）
    def set_result(self, output: str, elapsed_ms: int, *, is_error: bool = False) -> None:
        self._output = output
        self._elapsed_ms = elapsed_ms
        self._is_error = is_error
        self._finished = True
        if self.children:
            self.query_one(".summary", Static).update(self._summary())

    # 点击时切换展开/折叠状态
    def on_click(self) -> None:
        if not self._finished:
            return
        if "expanded" in self.classes:
            self.remove_class("expanded")
        else:
            detail = self.query_one(".detail", Static)
            detail.update(
                f"[dim]params:[/dim]\n    {escape(self._params_full)}\n"
                f"[dim]output:[/dim]\n    {escape(self._output)}\n"
                f"[dim]elapsed:[/dim] {self._elapsed_ms}ms"
            )
            self.add_class("expanded")


class PermissionSelect(Static):
    can_focus = True

    DEFAULT_CSS = """
    PermissionSelect {
        height: auto;
        padding: 0 2;
        margin-bottom: 1;
    }
    """

    _CHOICES: tuple[tuple[str, str, str], ...] = (
        ("allow_once", "Allow once", "y / 1"),
        ("always_allow", "Always allow", "a / 2"),
        ("deny_once", "Deny", "n / 3"),
        ("always_deny", "Always deny", "d / 4"),
    )
    _KEY_MAP: dict[str, str] = {
        "y": "allow_once",
        "1": "allow_once",
        "a": "always_allow",
        "2": "always_allow",
        "n": "deny_once",
        "3": "deny_once",
        "d": "always_deny",
        "4": "always_deny",
    }

    # 用户作出权限决策时发布，携带工具 ID 和决策字符串
    class Decided(Message):
        # 初始化决策消息，存储控件引用、工具 ID 和决策
        def __init__(self, widget: PermissionSelect, tool_use_id: str, decision: str) -> None:
            self.widget = widget
            self.tool_use_id = tool_use_id
            self.decision = decision
            super().__init__()

    # 初始化控件，存储工具 ID（用于 IPC 回复）
    def __init__(self, tool_use_id: str) -> None:
        super().__init__("")
        self._tool_use_id = tool_use_id
        self._cursor = 0
        self._decided = False

    # 挂载后绘制选项并接管键盘焦点
    def on_mount(self) -> None:
        self.update(self._render_ui())
        self.focus()
        log.debug(
            "PermissionSelect.on_mount  can_focus=%s  focused_after=%r",
            self.can_focus,
            self.app.focused,
        )
        self.app.call_after_refresh(self._log_deferred_focus)

    # 在下一帧记录焦点是否真正转移到本控件
    def _log_deferred_focus(self) -> None:
        log.debug(
            "PermissionSelect.deferred_focus  app.focused=%r  has_focus=%s  focusable=%s",
            self.app.focused,
            self.has_focus,
            self.focusable,
        )

    # 焦点到达时记录，用于确认 focus() 是否真正生效
    def on_focus(self, event: events.Focus) -> None:
        log.debug(
            "PermissionSelect.on_focus  has_focus=%s  app.focused=%r",
            self.has_focus,
            self.app.focused,
        )

    # 焦点离开时记录，用于追踪是否被其他控件抢走焦点
    def on_blur(self, event: events.Blur) -> None:
        log.debug("PermissionSelect.on_blur  app.focused=%r", self.app.focused)

    # 生成带光标高亮的选项列表文本
    def _render_ui(self) -> str:
        lines: list[str] = []
        for i, (_, label, key_hint) in enumerate(self._CHOICES):
            if i == self._cursor:
                lines.append(f"  [bold cyan]❯ {label}[/bold cyan]  [dim]{key_hint}[/dim]")
            else:
                lines.append(f"    {label}  [dim]{key_hint}[/dim]")
        lines.append("[dim]  ↑↓ navigate   enter confirm[/dim]")
        return "\n".join(lines)

    # 方向键导航；快捷键直接选择；enter 确认光标位置
    def on_key(self, event: events.Key) -> None:
        log.debug("PermissionSelect.on_key  key=%r  char=%r", event.key, event.character)
        key = event.key
        if key in ("up", "k"):
            event.stop()
            self._cursor = (self._cursor - 1) % len(self._CHOICES)
            self.update(self._render_ui())
        elif key in ("down", "j"):
            event.stop()
            self._cursor = (self._cursor + 1) % len(self._CHOICES)
            self.update(self._render_ui())
        elif key == "enter":
            event.stop()
            self._pick(self._CHOICES[self._cursor][0])
        else:
            decision = self._KEY_MAP.get(key)
            if decision is not None:
                event.stop()
                self._pick(decision)

    # 发布决策消息，由宿主 App 负责 IPC 回复和控件清理
    def _pick(self, decision: str) -> None:
        log.debug("PermissionSelect._pick  decision=%s", decision)
        if not self._decided:
            self._decided = True
            self.post_message(self.Decided(self, self._tool_use_id, decision))


class PermissionBlock(Static):
    _LABEL_MAP: dict[str, str] = {
        "allow_once": "allowed (once)",
        "always_allow": "always allowed",
        "deny_once": "denied",
        "always_deny": "always denied",
        "timeout": "⏱ timed out",
    }
    LABEL_MAP = _LABEL_MAP

    # 子类提交消息：用户作出权限决策时发布
    class Resolved(Message):
        # 记录审批摘要及其最终决策
        def __init__(self, block: PermissionBlock, decision: str) -> None:
            self.block = block
            self.decision = decision
            super().__init__()

    # 初始化审批块，记录工具 ID、名称和参数预览
    def __init__(self, tool_use_id: str, tool_name: str, param_preview: str) -> None:
        self._tool_use_id = tool_use_id
        self._tool_name = tool_name
        self._param_preview = param_preview
        self._resolved = False
        super().__init__(self._pending_text(), classes="log-line")

    # 对工具名称和参数转义后生成待审批摘要
    def _pending_text(self) -> str:
        preview = f"  [dim]{escape(self._param_preview)}[/dim]" if self._param_preview else ""
        return f"[bold red]? permission[/bold red]  [bold]{escape(self._tool_name)}[/bold]{preview}"

    # 将块收缩为单行摘要并发布 Resolved 消息
    def _resolve(self, decision: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        allowed = decision in ("allow_once", "always_allow")
        icon = "[bold green]✓[/bold green]" if allowed else "[bold red]✗[/bold red]"
        label = self._LABEL_MAP.get(decision, decision)
        preview = f"  [dim]{escape(self._param_preview)}[/dim]" if self._param_preview else ""
        self.update(
            f"{icon} permission  [bold]{escape(self._tool_name)}[/bold]{preview}  "
            f"[dim]{escape(label)}[/dim]"
        )
        self.post_message(self.Resolved(self, decision))


class SlashCompleteWidget(Static):
    """斜杠命令自动补全弹出框：输入 / 时显示可用 skill 列表并支持键盘筛选与选择。"""

    can_focus = False

    DEFAULT_CSS = """
    SlashCompleteWidget {
        height: auto;
        padding: 0 1;
        margin: 0 2;
        background: $surface;
        border: round $surface-lighten-2;
    }
    """

    # 用户选中某条命令时发布
    class Selected(Message):
        # 初始化，携带被选中的 skill 名称
        def __init__(self, skill_name: str) -> None:
            self.skill_name = skill_name
            super().__init__()

    # 初始化，接收全量 (name, description) 列表
    def __init__(self, items: list[tuple[str, str]]) -> None:
        super().__init__("")
        self._all_items = items
        self._filtered: list[tuple[str, str]] = list(items)
        self._cursor = 0

    # 根据查询字符串筛选列表，重置光标并重新渲染
    def set_query(self, query: str) -> None:
        q = query.lower()
        self._filtered = [(n, d) for n, d in self._all_items if not q or q in n.lower()]
        self._cursor = min(self._cursor, max(0, len(self._filtered) - 1))
        if self.is_attached:
            self._redraw()

    # 向上移动光标并重新渲染
    def move_up(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor - 1) % len(self._filtered)
            self._redraw()

    # 向下移动光标并重新渲染
    def move_down(self) -> None:
        if self._filtered:
            self._cursor = (self._cursor + 1) % len(self._filtered)
            self._redraw()

    # 选中当前光标项并发布 Selected 消息
    def select_current(self) -> None:
        if self._filtered:
            self.post_message(self.Selected(self._filtered[self._cursor][0]))

    # 返回当前是否有可选项
    def has_selection(self) -> bool:
        return len(self._filtered) > 0

    # 挂载后绘制当前候选命令
    def on_mount(self) -> None:
        self._redraw()

    # 渲染筛选后的命令列表，高亮当前光标项
    def _redraw(self) -> None:
        if not self._filtered:
            self.update("[dim]  no matching commands[/dim]")
            return
        lines: list[str] = []
        for i, (name, desc) in enumerate(self._filtered):
            desc_part = f"  [dim]{escape(desc)}[/dim]" if desc else ""
            if i == self._cursor:
                lines.append(f"  [bold cyan]❯ /{escape(name)}[/bold cyan]{desc_part}")
            else:
                lines.append(f"    [cyan]/{escape(name)}[/cyan]{desc_part}")
        lines.append("[dim]  ↑↓ navigate   tab/enter select   esc dismiss[/dim]")
        self.update("\n".join(lines))


class ChatTextArea(TextArea):
    DEFAULT_CSS = """
    ChatTextArea {
        height: auto; min-height: 3; max-height: 12;
        border: round $surface-lighten-2; padding: 0 1; margin: 1 2;
    }
    ChatTextArea:focus { border: round $accent; }
    """

    class Submitted(Message):
        # 保存提交文本和输入框，供 App 清空内容并控制忙碌状态
        def __init__(self, area: ChatTextArea) -> None:
            self.text_area = area
            # 提交时保存文本值，之后 App 清空输入框也不会丢掉本次发送内容。
            self.value = area.text
            super().__init__()

    class SlashChanged(Message):
        # 保存新的命令筛选前缀或收起通知
        def __init__(self, query: str | None) -> None:
            self.query = query
            super().__init__()

    # 文本变化时显示或收起本地 Skill 候选
    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        text = self.text
        if text.startswith("/") and not any(c.isspace() for c in text):
            self.post_message(ChatTextArea.SlashChanged(query=text[1:]))
        else:
            self.post_message(ChatTextArea.SlashChanged(query=None))

    # Enter 提交，Shift/Alt+Enter 或 Ctrl+J 换行，其他按键沿用 TextArea 行为
    async def _on_key(self, event: events.Key) -> None:
        key = event.key

        popup: SlashCompleteWidget | None = None
        try:
            popup = self.app.query_one(SlashCompleteWidget)
        except NoMatches:
            popup = None

        if key == "enter":
            event.stop()
            event.prevent_default()
            if (
                popup is not None
                and popup.has_selection()
                and self.text[1:] not in {name for name, _ in popup._filtered}
            ):
                popup.select_current()
                return
            if self.text.strip() and not self.read_only and not self.disabled:
                self.post_message(self.Submitted(self))
            return
        if key in ("alt+enter", "shift+enter", "ctrl+j", "super+enter"):
            event.stop()
            event.prevent_default()
            if not self.read_only and not self.disabled:
                self.insert("\n")
            return
        if popup is not None:
            if key == "up":
                event.stop()
                event.prevent_default()
                popup.move_up()
                return
            elif key == "down":
                event.stop()
                event.prevent_default()
                popup.move_down()
                return
            elif key == "tab":
                event.stop()
                event.prevent_default()
                popup.select_current()
                return
            elif key == "escape":
                event.stop()
                event.prevent_default()
                self.post_message(ChatTextArea.SlashChanged(query=None))
                return
        await super()._on_key(event)


class KamaTuiApp(App[None]):
    TITLE = "KamaClaude"
    _BANNER = "\n".join(
        (
            "██╗  ██╗ █████╗ ███╗   ███╗ █████╗  ██████╗██╗      █████╗ ██╗   ██╗██████╗ ███████╗",
            "██║ ██╔╝██╔══██╗████╗ ████║██╔══██╗██╔════╝██║     ██╔══██╗██║   ██║██╔══██╗██╔════╝",
            "█████╔╝ ███████║██╔████╔██║███████║██║     ██║     ███████║██║   ██║██║  ██║█████╗  ",
            "██╔═██╗ ██╔══██║██║╚██╔╝██║██╔══██║██║     ██║     ██╔══██║██║   ██║██║  ██║██╔══╝  ",
            "██║  ██╗██║  ██║██║ ╚═╝ ██║██║  ██║╚██████╗███████╗██║  ██║╚██████╔╝██████╔╝███████╗",
            "╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝╚═╝  ╚═╝ ╚═════╝╚══════╝╚═╝  ╚═╝ ╚═════╝ ╚═════╝ ╚══════╝",
            "  输入消息开始对话  ·  键入 / 触发 skill  ·  Ctrl+Q 退出",
        )
    )
    BINDINGS = [
        Binding("ctrl+q", "quit", "quit"),
    ]
    RECONNECT_DELAY = 2.0
    CSS = """
    Screen { background: $background; }
    #header {
        height: 1;
        background: $primary;
        color: $text;
        padding: 0 1;
    }
    #log-view {
        height: 1fr;
    }
    Static.user-turn { padding: 1 2 0 2; }
    Static.run-header { color: cyan; padding: 1 2 0 2; }
    Static.step-divider { color: $text-muted; padding: 0 2; }
    Static.run-ok { color: green; padding: 0 2 1 2; }
    Static.run-err { color: red; padding: 0 2 1 2; }
    Static.usage { padding: 0 2; }
    Static.log-line { padding: 0 2; }
    """

    # 初始化连接参数和 TUI 内部状态
    def __init__(self, host: str, port: int, replay_run_id: str | None = None) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._replay_run_id = replay_run_id
        self._client: SocketClient | None = None
        self._current_llm: LLMStreamBlock | None = None
        self._current_llm_run: str | None = None
        self._llm_streams: dict[str, LLMStreamBlock] = {}
        self._pending_tool_blocks: dict[tuple[str, str], ToolCallBlock] = {}
        self._pending_permission_blocks: dict[str, PermissionBlock] = {}
        self._permission_runs: dict[str, str] = {}
        self._permission_selects: dict[str, PermissionSelect] = {}
        self._last_sequences: dict[str, int] = {}
        self._last_run_id = replay_run_id
        self._session_id: str | None = None
        self._session_closed = False
        self._active_run_id: str | None = None
        self._busy = False
        self._slash_items: list[tuple[str, str]] = []
        self._subagent_run_ids: dict[str, str] = {}
        self._subagent_start_times: dict[str, float] = {}
        self._subagent_parents: dict[str, str] = {}
        self._last_context_pct = 0.0
        self._compacting = False
        self._compact_task: asyncio.Task[None] | None = None
        self._send_task: asyncio.Task[None] | None = None

    # 创建连接状态、终端滚动区和目标输入框
    def compose(self) -> ComposeResult:
        yield Label("[bold]KamaClaude[/bold]  [dim]connecting...[/dim]", id="header")
        yield VerticalScroll(id="log-view")
        yield ChatTextArea(id="prompt", show_line_numbers=False, disabled=True, read_only=True)

    # 挂载界面后启动后台连接任务
    def on_mount(self) -> None:
        self._slash_items = self._build_slash_items()
        self._append(Static(self._BANNER, id="banner"))
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")
        prompt = self._prompt()
        if prompt is not None:
            prompt.border_title = "connecting..."

    # 维护本地斜杠命令候选与输入选择
    def _build_slash_items(self) -> list[tuple[str, str]]:
        items: list[tuple[str, str]] = [("compact", "compress context window")]
        try:
            loader = SkillLoader()
            for skill in loader.list_all_skills():
                desc = skill.description.splitlines()[0] if skill.description else ""
                if len(desc) > 60:
                    desc = desc[:57] + "..."
                if skill.name != "compact":
                    items.append((skill.name, desc))
        except Exception:
            pass
        return items

    # 维护本地斜杠命令候选与输入选择
    def on_chat_text_area_slash_changed(self, event: ChatTextArea.SlashChanged) -> None:
        query = event.query
        prompt = self._prompt()
        if prompt is None or prompt.read_only or prompt.disabled:
            query = None
        if query is None:
            try:
                self.query_one(SlashCompleteWidget).remove()
            except NoMatches:
                pass
            return
        try:
            popup = self.query_one(SlashCompleteWidget)
            popup.set_query(query)
        except NoMatches:
            self._slash_items = self._build_slash_items()
            popup = SlashCompleteWidget(self._slash_items)
            self.mount(popup, before="#prompt")
            popup.set_query(query)

    # 维护本地斜杠命令候选与输入选择
    def on_slash_complete_widget_selected(self, event: SlashCompleteWidget.Selected) -> None:
        prompt = self._prompt()
        if prompt is not None and not prompt.read_only and not prompt.disabled:
            prompt.text = f"/{event.skill_name} "
            prompt.move_cursor(prompt.document.end)
        try:
            self.query_one(SlashCompleteWidget).remove()
        except NoMatches:
            pass

    # 安全获取多行输入框，未挂载的组件测试可以跳过界面操作
    def _prompt(self) -> ChatTextArea | None:
        try:
            return self.query_one("#prompt", ChatTextArea)
        except (NoMatches, ScreenStackError):
            return None

    # 按当前连接、会话和运行状态刷新标题
    def _update_header(self, state: str) -> None:
        try:
            header = self.query_one("#header", Label)
        except (NoMatches, ScreenStackError):
            return
        session = escape(self._session_id or "")
        header.update(
            f"[bold]KamaClaude[/bold]  {self._host}:{self._port}  [dim]{session}[/dim]  {state}"
        )

    # 刷新输入状态；后台运行期间保留 Ctrl+Q 的界面响应
    def _refresh_prompt(self) -> None:
        prompt = self._prompt()
        if prompt is not None and prompt.is_attached:
            prompt.disabled = (
                self._client is None
                or self._busy
                or self._session_closed
                or self._compacting
                or bool(self._pending_permission_blocks)
            )
            prompt.read_only = prompt.disabled
            prompt.border_title = (
                "session closed"
                if self._session_closed
                else "disconnected, retrying..."
                if self._client is None
                else "permission required"
                if self._pending_permission_blocks
                else "compacting context..."
                if self._compacting
                else "agent is working..."
                if self._busy
                else "输入消息 — Enter 发送，Shift/Alt+Enter 换行，Ctrl+Q 退出"
            )
            if not prompt.disabled:
                prompt.focus()
        self._update_header(
            "closed"
            if self._session_closed
            else "disconnected"
            if self._client is None
            else "compacting"
            if self._compacting
            else "running"
            if self._busy
            else "ready"
        )

    # 审批控件失去焦点时仍支持快捷键，其他按键继续交给原界面处理
    def on_key(self, event: events.Key) -> None:
        select = next(iter(self._permission_selects.values()), None)
        if select is not None and select.is_attached and not select.has_focus:
            select.on_key(event)

    # 将审批选项挂载到输入框前，避免滚动日志容器抢走焦点
    def _mount_permission_select(self, select: PermissionSelect) -> None:
        self.mount(select, before="#prompt")

    # 根据服务器最终结果收起指定审批，并保留当前会话的 busy 状态
    def _resolve_permission(self, tool_use_id: str, decision: str) -> None:
        block = self._pending_permission_blocks.pop(tool_use_id, None)
        self._permission_runs.pop(tool_use_id, None)
        if block is not None:
            block._resolve(decision)
        select = self._permission_selects.pop(tool_use_id, None)
        if select is not None:
            select.remove()
        self._refresh_prompt()
        next_select = next(iter(self._permission_selects.values()), None)
        if next_select is not None:
            next_select.focus()

    # 消息处理器只启动 worker 就返回；网络响应慢时，Textual 仍能处理下一张审批卡的按键。
    def on_permission_select_decided(self, msg: PermissionSelect.Decided) -> None:
        if msg.tool_use_id not in self._pending_permission_blocks:
            return
        if self._client is None:
            msg.widget._decided = False
            return
        self.run_worker(
            self._send_permission_decision(msg),
            exclusive=False,
            group="permission",
        )

    # 审批 worker 和后台 Run 共用 IPC 连接；审批回复不能取消 socket 或聊天 worker。
    async def _send_permission_decision(self, msg: PermissionSelect.Decided) -> None:
        client = self._client
        if client is None:
            msg.widget._decided = False
            return
        try:
            await client.send_command(
                "permission.respond",
                {"tool_use_id": msg.tool_use_id, "decision": msg.decision},
            )
        except (IpcError, OSError, TimeoutError, RuntimeError) as exc:
            msg.widget._decided = False
            self._append(Static(f"[red]approval error: {escape(str(exc))}[/red]"))
            return
        if self._permission_selects.get(msg.tool_use_id) is msg.widget:
            self._resolve_permission(msg.tool_use_id, msg.decision)

    # 生成窗口水位显示条
    def _render_ctx_bar(self, pct: float) -> str:
        pct = min(1.0, max(0.0, pct))
        filled = int(pct * 20)
        bar = "█" * filled + "░" * (20 - filled)
        label = f"ctx:{pct * 100:.1f}%"
        if pct >= 0.85:
            color = "bold red"
        elif pct >= 0.70:
            color = "yellow"
        else:
            color = "dim"
        return f"[{color}]{label} {bar}[/{color}]"

    # 手动压缩当前会话并显示结果
    async def _do_compact(self, client: SocketClient, session_id: str) -> None:
        self._append(Static("[dim]⚡ compacting context...[/dim]", classes="log-line"))
        try:
            result = await client.send_command(
                "session.compact",
                {"session_id": session_id, "focus": ""},
            )
            summary_tokens = result.get("summary_tokens", 0)
            saved_tokens = result.get("saved_tokens", 0)
            self._last_context_pct = 0.0
            self._append(
                Static(
                    f"[bold cyan]⚡ Context compacted[/bold cyan]"
                    f"  [dim]summary={summary_tokens} tokens  saved≈{saved_tokens} tokens[/dim]",
                    classes="log-line",
                )
            )
        except (IpcError, RuntimeError, OSError, TimeoutError) as e:
            self._append(Static(f"[red]compact error: {escape(str(e))}[/red]", classes="log-line"))
        finally:
            self._compacting = False
            self._refresh_prompt()

    # 提交一轮聊天并立即返回消息循环，模型运行期间仍可处理键盘事件
    async def on_chat_text_area_submitted(self, event: ChatTextArea.Submitted) -> None:
        content = event.value.strip()
        if not content:
            return
        if content == "/compact":
            if (
                self._client is not None
                and self._session_id is not None
                and not self._busy
                and not self._session_closed
                and not self._compacting
                and not self._pending_permission_blocks
            ):
                event.text_area.text = ""
                self._compacting = True
                self._refresh_prompt()
                self._compact_task = asyncio.create_task(
                    self._do_compact(self._client, self._session_id)
                )
            return
        if (
            self._client is None
            or self._session_id is None
            or self._busy
            or self._session_closed
            or self._pending_permission_blocks
            or self._compacting
        ):
            self._append(Static("[yellow]agent busy or disconnected[/yellow]", classes="log-line"))
            return
        self._busy = True
        event.text_area.text = ""
        event.text_area.disabled = True
        event.text_area.read_only = True
        event.text_area.border_title = "agent is working..."
        self._append(Static(f"[bold]>[/bold] {escape(content)}", classes="user-turn"))
        self._update_header("running")
        # 单独安排一个等待 RPC 的协程，让当前界面处理函数尽快返回，继续响应按键。
        # 它与 Core 中实际处理 Run 的 Task 分属两个 Python 进程。
        self._send_task = asyncio.create_task(
            self._send_message(content, self._client, self._session_id)
        )

    # 等待同步会话 RPC 的结果，断线或协议错误时解除当前请求的忙碌状态
    async def _send_message(self, content: str, client: SocketClient, session_id: str) -> None:
        try:
            # RPC 会等整轮 Run 结束；同一条连接上的 run_event_loop 仍接收 event.push 进度。
            await client.send_command(
                "session.send_message",
                {"session_id": session_id, "content": content},
            )
        except (IpcError, OSError, TimeoutError, RuntimeError) as exc:
            if asyncio.current_task() is self._send_task:
                # busy 表示后端仍在执行；继续等该会话的 waiting_for_input 事件。
                self._busy = isinstance(exc, IpcError) and exc.code == SESSION_BUSY
                self._refresh_prompt()
                if self._prompt() is not None:
                    self._append(Static(f"[red]send error: {escape(str(exc))}[/red]"))

    # 空闲时尽力关闭会话，运行中退出界面时让任务继续由 Core 托管
    async def action_quit(self) -> None:
        if (
            self._client is not None
            and self._session_id is not None
            and not self._busy
            and not self._compacting
        ):
            try:
                await asyncio.wait_for(
                    self._client.send_command("session.close", {"session_id": self._session_id}),
                    1,
                )
            except (IpcError, OSError, TimeoutError, RuntimeError):
                pass
        self.exit()

    # 向日志视图追加一个 widget 并滚动到底部
    def _append(self, widget: Widget) -> None:
        try:
            log_view = self.query_one("#log-view", VerticalScroll)
        except (NoMatches, ScreenStackError):
            return
        if not log_view.is_attached:
            return
        log_view.mount(widget)
        log_view.scroll_end(animate=False)

    # 仅结束指定 Run 的流式块，其他运行和断线续传可以继续原地累积
    def _break_llm(self, run_id: str) -> None:
        block = self._llm_streams.pop(run_id, None)
        if block is not None:
            block.finish()
        if self._current_llm_run == run_id:
            self._current_llm = None
            self._current_llm_run = None

    # 沿父 Run 链计算缩进，后台子任务不会改写主对话的运行游标或上下文条。
    def _subagent_indent(self, run_id: str) -> int:
        depth = 0
        seen: set[str] = set()
        while run_id in self._subagent_parents and run_id not in seen:
            seen.add(run_id)
            depth += 1
            run_id = self._subagent_parents[run_id]
        return 2 + 4 * depth

    # 管理 SocketClient 生命周期：连接、订阅事件、断线重连
    async def _socket_loop(self) -> None:
        header = self.query_one("#header", Label)

        while True:
            client = SocketClient(
                self._host,
                self._port,
                last_sequences=self._last_sequences,
                request_timeout=None,
            )
            self._client = None
            try:
                await client.connect()
            except (ConnectionRefusedError, OSError):
                header.update("[bold]KamaClaude[/bold]  [red]not connected — retrying...[/red]")
                await asyncio.sleep(self.RECONNECT_DELAY)
                continue

            header.update(f"[bold]KamaClaude[/bold]  [dim]{self._host}:{self._port}[/dim]")
            loop_task = asyncio.create_task(client.run_event_loop())

            # 保存已渲染的运行游标，重连时只补发缺失事件
            async def on_event(event: dict[str, Any]) -> None:
                run_id, seq = event.get("run_id"), event.get("seq")
                if isinstance(run_id, str):
                    if run_id not in self._subagent_parents and event.get("type") not in {
                        "subagent.started",
                        "subagent.finished",
                    }:
                        self._last_run_id = run_id
                    if isinstance(seq, int):
                        self._last_sequences[run_id] = max(seq, self._last_sequences.get(run_id, 0))
                self._handle_event(event)

            client.on_event(on_event)

            try:
                params: dict[str, Any] = {
                    "topics": ["run.*", "step.*", "tool.*", "llm.token", "llm.usage", "log.*"],
                    "scope": "global",
                }
                params["topics"].extend(
                    [
                        "session.*",
                        "permission.*",
                        "context.*",
                        "llm.stream_reset",
                        "subagent.*",
                        "skill.*",
                    ]
                )
                if self._last_run_id is not None:
                    params["replay_from_run"] = self._last_run_id
                    params["after_seq"] = self._last_sequences.get(self._last_run_id, 0)
                await client.send_command("event.subscribe", params)
                if self._session_id is not None:
                    try:
                        # 这里主要用返回的 status 同步输入状态，不是把返回的旧消息重新画到界面。
                        history = await client.send_command(
                            "session.get_history",
                            {"session_id": self._session_id},
                        )
                        # session 事件不会写入单轮回放文件，重连后读取当前状态补齐。
                        self._busy = history["status"] == "running"
                        self._session_closed = history["status"] == "closed"
                        if not self._busy:
                            self._active_run_id = None
                    except IpcError as exc:
                        if exc.code != SESSION_NOT_FOUND:
                            raise
                        self._session_id = None
                        self._session_closed = False
                        self._busy = False
                        self._active_run_id = None
                if self._session_id is None:
                    created = await client.send_command("session.create", {"mode": "chat"})
                    self._session_id = str(created["session_id"])
                    self._session_closed = False
                self._client = client
                self._refresh_prompt()
                await loop_task
            except (IpcError, OSError, TimeoutError) as exc:
                header.update(
                    f"[bold]KamaClaude[/bold]  [red]subscribe error: {escape(str(exc))}[/red]"
                )
            finally:
                if self._compact_task is not None and not self._compact_task.done():
                    self._compact_task.cancel()
                    await asyncio.gather(self._compact_task, return_exceptions=True)
                prompt = self._prompt()
                if prompt is not None:
                    prompt.disabled = True
                    prompt.read_only = True
                    prompt.border_title = "disconnected, retrying..."
                if self._send_task is not None and not self._send_task.done():
                    self._send_task.cancel()
                    await asyncio.gather(self._send_task, return_exceptions=True)
                self._last_sequences.update(client.last_sequences)
                if not loop_task.done():
                    loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)
                self._client = None
                await client.close()

            header.update("[bold]KamaClaude[/bold]  [dim]disconnected — retrying...[/dim]")
            await asyncio.sleep(self.RECONNECT_DELAY)

    # 根据事件 type 路由到对应渲染逻辑
    def _handle_event(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")
        run_id = str(event.get("run_id", ""))

        if t.startswith("session."):
            if event.get("session_id") != self._session_id:
                return
            if t == "session.message_received" and isinstance(event.get("run_id"), str):
                self._active_run_id = event["run_id"]
                self._busy = True
                self._refresh_prompt()
            elif t == "session.waiting_for_input":
                if (
                    self._active_run_id is not None
                    and event.get("last_run_id") is not None
                    and event["last_run_id"] != self._active_run_id
                ):
                    return
                self._busy = False
                self._active_run_id = None
                # 只有当前会话结束收尾，才开放下一条输入；run.finished 分支只展示结果。
                self._refresh_prompt()
            elif t == "session.closed":
                self._busy = False
                self._active_run_id = None
                self._session_closed = True
                self._refresh_prompt()
            return

        if t == "permission.requested":
            tool_use_id = str(event.get("tool_use_id", ""))
            if tool_use_id not in self._pending_permission_blocks:
                permission_block = PermissionBlock(
                    tool_use_id,
                    str(event.get("tool_name", "")),
                    str(event.get("param_preview", "")),
                )
                self._pending_permission_blocks[tool_use_id] = permission_block
                self._permission_runs[tool_use_id] = run_id
                self._append(permission_block)
                select = PermissionSelect(tool_use_id)
                self._permission_selects[tool_use_id] = select
                self._mount_permission_select(select)
                self._refresh_prompt()
            return
        if t in {"permission.granted", "permission.denied"}:
            tool_use_id = str(event.get("tool_use_id", ""))
            if tool_use_id in self._pending_permission_blocks:
                self._resolve_permission(tool_use_id, str(event.get("decision", "denied")))
            return

        if t == "skill.invoked":
            self._append(
                Static(
                    f"[cyan]/{escape(str(event.get('skill_name', '')))}[/cyan] "
                    f"{escape(_preview(str(event.get('arguments', '')), 80))}",
                    classes="log-line",
                )
            )
            return
        if t == "subagent.started":
            description = str(event.get("description", ""))
            self._subagent_parents[run_id] = str(event.get("parent_run_id", ""))
            self._subagent_run_ids[run_id] = description
            self._subagent_start_times[run_id] = time.monotonic()
            prefix = " " * max(2, self._subagent_indent(run_id) - 4)
            self._append(
                Static(
                    f"{prefix}┌─ [cyan]{escape(description)}[/cyan]",
                    classes="log-line",
                )
            )
            return
        if t == "subagent.finished":
            description = self._subagent_run_ids.pop(run_id, run_id)
            started = self._subagent_start_times.pop(run_id, time.monotonic())
            status = escape(str(event.get("status", "")))
            prefix = " " * max(2, self._subagent_indent(run_id) - 4)
            self._append(
                Static(
                    f"{prefix}└─ {escape(description)}  {status}  "
                    f"{time.monotonic() - started:.1f}s",
                    classes="log-line",
                )
            )
            self._break_llm(run_id)
            return

        if t == "llm.stream_reset":
            block = self._llm_streams.get(run_id)
            if block is not None:
                block.reset_stream()
            return

        if t == "llm.token":
            token = event.get("token", "")
            block = self._llm_streams.get(run_id)
            if block is None:
                block = LLMStreamBlock()
                self._llm_streams[run_id] = block
                self._append(block)
            self._current_llm = block
            self._current_llm_run = run_id
            if run_id in self._subagent_parents:
                block.styles.padding = (0, 2, 0, self._subagent_indent(run_id))
            block.append_token(token)
            return

        if t in {
            "run.started",
            "step.started",
            "tool.call_started",
            "tool.call_finished",
            "tool.call_failed",
            "llm.usage",
            "step.finished",
            "run.finished",
        }:
            self._break_llm(run_id)

        if t == "run.started":
            if run_id in self._subagent_parents:
                return
            run_id = escape(str(event.get("run_id", "")))
            goal = escape(str(event.get("goal", "")))
            self._append(
                Static(
                    f"[bold cyan]▶ run[/bold cyan]  [dim]{run_id}[/dim]\n  [dim]goal:[/dim] {goal}",
                    classes="run-header",
                )
            )

        elif t == "step.started":
            if run_id in self._subagent_parents:
                return
            step = event.get("step", "")
            self._append(
                Static(
                    f"[dim]── step {step} {'─' * 48}[/dim]",
                    classes="step-divider",
                )
            )

        elif t == "tool.call_started":
            tool_use_id = str(event.get("tool_use_id", ""))
            tool_name = str(event.get("tool_name", ""))
            params = event.get("params") or {}
            tc_block = ToolCallBlock(tool_name, params)
            if run_id in self._subagent_parents:
                tc_block.styles.padding = (0, 2, 0, self._subagent_indent(run_id))
            self._pending_tool_blocks[(run_id, tool_use_id)] = tc_block
            self._append(tc_block)

        elif t == "tool.call_finished":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            output = str(event.get("output") or "")
            key = (run_id, tool_use_id)
            if key in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(key)
                tc_done.set_result(output, elapsed_ms)

        elif t == "tool.call_failed":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            error_msg = str(event.get("error_message") or "")
            key = (run_id, tool_use_id)
            if key in self._pending_tool_blocks:
                if event.get("will_retry", False):
                    self._pending_tool_blocks[key].set_retry(
                        error_msg,
                        elapsed_ms,
                        int(event.get("attempt") or 1),
                    )
                else:
                    tc_done = self._pending_tool_blocks.pop(key)
                    tc_done.set_result(error_msg, elapsed_ms, is_error=True)

        elif t == "run.finished":
            for tool_use_id, pending_run in list(self._permission_runs.items()):
                if pending_run == run_id:
                    self._resolve_permission(tool_use_id, str(event.get("reason") or "cancelled"))
            status = event.get("status", "")
            steps = event.get("steps", 0)
            reason = escape(str(event.get("reason") or ""))
            for key in list(self._pending_tool_blocks):
                if key[0] == run_id:
                    pending = self._pending_tool_blocks.pop(key)
                    pending.set_result(
                        str(event.get("reason") or "Run finished before the tool returned"),
                        0,
                        is_error=True,
                    )
            if run_id in self._subagent_parents:
                return
            if status == "success":
                self._append(
                    Static(
                        f"[bold green]✓ completed[/bold green]  [dim]{steps} steps[/dim]",
                        classes="run-ok",
                    )
                )
            else:
                detail = f"  [dim]{reason}[/dim]" if reason else ""
                self._append(
                    Static(
                        f"[bold red]✗ failed[/bold red]{detail}  [dim]{steps} steps[/dim]",
                        classes="run-err",
                    )
                )

        elif t == "llm.usage":
            if run_id in self._subagent_parents:
                self._append(
                    Static(
                        f"{' ' * self._subagent_indent(run_id)}[dim]tokens "
                        f"in={event.get('input_tokens')} out={event.get('output_tokens')}[/dim]",
                        classes="usage",
                    )
                )
                return
            self._last_context_pct = float(event.get("context_pct") or 0)
            self._append(
                Static(
                    f"[dim]  tokens  "
                    f"in={event.get('input_tokens')} "
                    f"out={event.get('output_tokens')} "
                    f"cache={event.get('cache_read_input_tokens')}[/dim]  "
                    f"{self._render_ctx_bar(self._last_context_pct)}",
                    classes="usage",
                )
            )

        elif t == "context.compacted":
            if run_id not in self._subagent_parents:
                self._last_context_pct = 0.0
            self._append(
                Static(
                    f"[bold cyan]Context compacted[/bold cyan]  "
                    f"original≈{event.get('original_tokens')} "
                    f"tokens → summary={event.get('summary_tokens')} tokens",
                    classes="log-line",
                )
            )

        elif t == "log.line":
            level = escape(str(event.get("level", "INFO")))
            color = "bold red" if level == "ERROR" else ("yellow" if level == "WARNING" else "dim")
            self._append(
                Static(
                    f"[{color}]{level}[/{color}]  "
                    f"[dim]{escape(str(event.get('source', '')))}[/dim]  "
                    f"{escape(str(event.get('message', '')))}",
                    classes="log-line",
                )
            )


# TUI 入口：读取配置并启动 KamaTuiApp
def run(config: KamaConfig, replay_run_id: str | None = None) -> None:
    app = KamaTuiApp(config.host, config.port, replay_run_id=replay_run_id)
    app.run()
