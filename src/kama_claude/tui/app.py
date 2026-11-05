from __future__ import annotations

import asyncio
import json
from typing import Any

from rich.markdown import Markdown
from rich.markup import escape
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Label, Static, TextArea

from kama_claude.core.config import KamaConfig
from kama_claude.core.ipc.client import IpcError, SocketClient
from kama_claude.core.session.manager import SESSION_BUSY, SESSION_NOT_FOUND


# 为折叠摘要截取指定长度的文字
def _preview(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s


# 将工具参数格式化为保留中文的 JSON
def _params_str(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False, indent=2)


# 从工具参数中提取适合悬浮提示的关键字段
def _param_summary(tool_name: str, params: dict[str, Any], max_len: int = 72) -> str:
    keys_by_tool = {
        "read_file": ("path",), "write_file": ("path",),
        "list_dir": ("path", "max_depth"), "bash": ("command",), "note_save": ("content",),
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
        return f"  [yellow]✎[/yellow] [bold]{name}[/bold]  [yellow]running[/yellow]"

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

    # Enter 提交，Shift/Alt+Enter 或 Ctrl+J 换行，其他按键沿用 TextArea 行为
    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            if self.text.strip() and not self.read_only and not self.disabled:
                self.post_message(self.Submitted(self))
            return
        if event.key in ("alt+enter", "shift+enter", "ctrl+j", "super+enter"):
            event.stop()
            event.prevent_default()
            if not self.read_only and not self.disabled:
                self.insert("\n")
            return
        await super()._on_key(event)


class KamaTuiApp(App[None]):

    TITLE = "KamaClaude"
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
        self._last_sequences: dict[str, int] = {}
        self._last_run_id = replay_run_id
        self._session_id: str | None = None
        self._session_closed = False
        self._active_run_id: str | None = None
        self._busy = False
        self._send_task: asyncio.Task[None] | None = None

    # 创建连接状态、终端滚动区和目标输入框
    def compose(self) -> ComposeResult:
        yield Label("[bold]KamaClaude[/bold]  [dim]connecting...[/dim]", id="header")
        yield VerticalScroll(id="log-view")
        yield ChatTextArea(id="prompt", show_line_numbers=False, disabled=True, read_only=True)

    # 挂载界面后启动后台连接任务
    def on_mount(self) -> None:
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")
        prompt = self._prompt()
        if prompt is not None:
            prompt.border_title = "connecting..."

    # 安全获取多行输入框，未挂载的组件测试可以跳过界面操作
    def _prompt(self) -> ChatTextArea | None:
        try:
            return self.query_one("#prompt", ChatTextArea)
        except NoMatches:
            return None

    # 按当前连接、会话和运行状态刷新标题
    def _update_header(self, state: str) -> None:
        try:
            header = self.query_one("#header", Label)
        except NoMatches:
            return
        session = escape(self._session_id or "")
        header.update(
            f"[bold]KamaClaude[/bold]  {self._host}:{self._port}  [dim]{session}[/dim]  {state}"
        )

    # 刷新输入状态；后台运行期间保留 Ctrl+Q 的界面响应
    def _refresh_prompt(self) -> None:
        prompt = self._prompt()
        if prompt is not None and prompt.is_attached:
            prompt.disabled = self._client is None or self._busy or self._session_closed
            prompt.read_only = prompt.disabled
            prompt.border_title = (
                "session closed" if self._session_closed
                else "disconnected, retrying..." if self._client is None
                else "agent is working..." if self._busy
                else "输入消息 — Enter 发送，Shift/Alt+Enter 换行，Ctrl+Q 退出"
            )
            if not prompt.disabled:
                prompt.focus()
        self._update_header(
            "closed" if self._session_closed else "disconnected" if self._client is None
            else "running" if self._busy else "ready"
        )

    # 提交一轮聊天并立即返回消息循环，模型运行期间仍可处理键盘事件
    async def on_chat_text_area_submitted(self, event: ChatTextArea.Submitted) -> None:
        content = event.value.strip()
        if not content:
            return
        if self._client is None or self._session_id is None or self._busy or self._session_closed:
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
                "session.send_message", {"session_id": session_id, "content": content},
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
        if self._client is not None and self._session_id is not None and not self._busy:
            try:
                await asyncio.wait_for(
                    self._client.send_command("session.close", {"session_id": self._session_id}), 1,
                )
            except (IpcError, OSError, TimeoutError, RuntimeError):
                pass
        self.exit()

    # 向日志视图追加一个 widget 并滚动到底部
    def _append(self, widget: Widget) -> None:
        try:
            log_view = self.query_one("#log-view", VerticalScroll)
        except NoMatches:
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

    # 管理 SocketClient 生命周期：连接、订阅事件、断线重连
    async def _socket_loop(self) -> None:
        header = self.query_one("#header", Label)

        while True:
            client = SocketClient(
                self._host, self._port, last_sequences=self._last_sequences, request_timeout=None,
            )
            self._client = None
            try:
                await client.connect()
            except (ConnectionRefusedError, OSError):
                header.update("[bold]KamaClaude[/bold]  [red]not connected — retrying...[/red]")
                await asyncio.sleep(self.RECONNECT_DELAY)
                continue

            header.update(
                f"[bold]KamaClaude[/bold]  [dim]{self._host}:{self._port}[/dim]"
            )
            loop_task = asyncio.create_task(client.run_event_loop())

            # 保存已渲染的运行游标，重连时只补发缺失事件
            async def on_event(event: dict[str, Any]) -> None:
                run_id, seq = event.get("run_id"), event.get("seq")
                if isinstance(run_id, str):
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
                params["topics"].append("session.*")
                if self._last_run_id is not None:
                    params["replay_from_run"] = self._last_run_id
                    params["after_seq"] = self._last_sequences.get(self._last_run_id, 0)
                await client.send_command("event.subscribe", params)
                if self._session_id is not None:
                    try:
                        # 这里主要用返回的 status 同步输入状态，不是把返回的旧消息重新画到界面。
                        history = await client.send_command(
                            "session.get_history", {"session_id": self._session_id},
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
                    self._active_run_id is not None and event.get("last_run_id") is not None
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

        if t == "llm.token":
            token = event.get("token", "")
            block = self._llm_streams.get(run_id)
            if block is None:
                block = LLMStreamBlock()
                self._llm_streams[run_id] = block
                self._append(block)
            self._current_llm = block
            self._current_llm_run = run_id
            block.append_token(token)
            return

        if t in {
            "run.started", "step.started", "tool.call_started", "tool.call_finished",
            "tool.call_failed", "llm.usage", "step.finished", "run.finished",
        }:
            self._break_llm(run_id)

        if t == "run.started":
            run_id = escape(str(event.get("run_id", "")))
            goal = escape(str(event.get("goal", "")))
            self._append(Static(
                f"[bold cyan]▶ run[/bold cyan]  [dim]{run_id}[/dim]\n"
                f"  [dim]goal:[/dim] {goal}",
                classes="run-header",
            ))

        elif t == "step.started":
            step = event.get("step", "")
            self._append(Static(
                f"[dim]── step {step} {'─' * 48}[/dim]",
                classes="step-divider",
            ))

        elif t == "tool.call_started":
            tool_use_id = str(event.get("tool_use_id", ""))
            tool_name = str(event.get("tool_name", ""))
            params = event.get("params") or {}
            tc_block = ToolCallBlock(tool_name, params)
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
                tc_done = self._pending_tool_blocks.pop(key)
                tc_done.set_result(error_msg, elapsed_ms, is_error=True)

        elif t == "run.finished":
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
            if status == "success":
                self._append(Static(
                    f"[bold green]✓ completed[/bold green]  [dim]{steps} steps[/dim]",
                    classes="run-ok",
                ))
            else:
                detail = f"  [dim]{reason}[/dim]" if reason else ""
                self._append(Static(
                    f"[bold red]✗ failed[/bold red]{detail}  [dim]{steps} steps[/dim]",
                    classes="run-err",
                ))

        elif t == "llm.usage":
            self._append(Static(
                f"[dim]  tokens  "
                f"in={event.get('input_tokens')} "
                f"out={event.get('output_tokens')} "
                f"cache={event.get('cache_read_input_tokens')}[/dim]",
                classes="usage",
            ))

        elif t == "log.line":
            level = escape(str(event.get("level", "INFO")))
            color = "bold red" if level == "ERROR" else ("yellow" if level == "WARNING" else "dim")
            self._append(Static(
                f"[{color}]{level}[/{color}]  "
                f"[dim]{escape(str(event.get('source', '')))}[/dim]  "
                f"{escape(str(event.get('message', '')))}",
                classes="log-line",
            ))


# TUI 入口：读取配置并启动 KamaTuiApp
def run(config: KamaConfig, replay_run_id: str | None = None) -> None:
    app = KamaTuiApp(config.host, config.port, replay_run_id=replay_run_id)
    app.run()
