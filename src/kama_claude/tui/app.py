from __future__ import annotations

import asyncio
import json
from typing import Any

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Input, Label, Static

from kama_claude.core.config import KamaConfig
from kama_claude.core.ipc.client import IpcError, SocketClient


# 为折叠摘要截取指定长度的文字
def _preview(s: str, n: int) -> str:
    return s[:n] + "…" if len(s) > n else s


# 将工具参数格式化为保留中文的 JSON
def _params_str(params: dict[str, Any]) -> str:
    return json.dumps(params, ensure_ascii=False)


class LLMStreamBlock(Static):

    DEFAULT_CSS = "LLMStreamBlock { padding: 0 2; color: $text; }"

    # 初始化为空文本块
    def __init__(self) -> None:
        super().__init__("", markup=False)
        self._text = ""

    # 追加一个 token 并刷新显示
    def append_token(self, token: str) -> None:
        self._text += token
        self.update(self._text)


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

    # 创建工具摘要与可展开的详情区域
    def compose(self) -> ComposeResult:
        yield Static(self._summary(), classes="summary")
        yield Static("", classes="detail")

    # 生成摘要行文本
    def _summary(self) -> str:
        params_pre = escape(_preview(self._params_full, 60))
        icon = "[bold yellow]✎[/bold yellow]"
        line = f"  {icon} [bold]{escape(self._tool_name)}[/bold]  [dim]{params_pre}[/dim]"
        if self._finished:
            out_pre = escape(_preview(self._output, 50))
            color = "red" if self._is_error else "dim"
            hint = "  [dim]▸ click to expand[/dim]" if len(self._output) > 50 else ""
            line += (
                f"\n  [dim]↳[/dim] [{color}]{out_pre}[/{color}]"
                f"  [dim]{self._elapsed_ms}ms[/dim]{hint}"
            )
        return line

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


class KamaTuiApp(App[None]):

    TITLE = "KamaClaude"
    BINDINGS = [
        Binding("q", "quit", "quit"),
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
    #goal { dock: bottom; }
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
        self._pending_tool_blocks: dict[str, ToolCallBlock] = {}
        self._last_sequences: dict[str, int] = {}
        self._last_run_id = replay_run_id

    # 创建连接状态、终端滚动区和目标输入框
    def compose(self) -> ComposeResult:
        yield Label("[bold]KamaClaude[/bold]  [dim]connecting...[/dim]", id="header")
        yield VerticalScroll(id="log-view")
        yield Input(placeholder="输入目标后按 Enter，Ctrl+Q 退出", id="goal", disabled=True)

    # 挂载界面后启动后台连接任务
    def on_mount(self) -> None:
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")

    # 提交输入目标，服务端确认接收后清空输入框
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if await self.submit_goal(event.value) is not None:
            event.input.value = ""

    # 通过现有连接提交运行目标，错误直接显示在终端区域
    async def submit_goal(self, goal: str) -> str | None:
        goal = goal.strip()
        if not goal:
            return None
        if self._client is None:
            self._append(Static("[red]Core 尚未连接[/red]", classes="log-line"))
            return None
        try:
            result = await self._client.send_command("agent.run", {"goal": goal})
            return str(result["run_id"])
        except (IpcError, OSError, TimeoutError) as exc:
            self._append(Static(f"[red]任务提交失败：{escape(str(exc))}[/red]", classes="log-line"))
            return None

    # 向日志视图追加一个 widget 并滚动到底部
    def _append(self, widget: Widget) -> None:
        log_view = self.query_one("#log-view", VerticalScroll)
        log_view.mount(widget)
        log_view.scroll_end(animate=False)

    # 结束当前 LLM 流式块（下一个 token 将开启新块）
    def _break_llm(self) -> None:
        self._current_llm = None
        self._current_llm_run = None

    # 管理 SocketClient 生命周期：连接、订阅事件、断线重连
    async def _socket_loop(self) -> None:
        header = self.query_one("#header", Label)
        goal_input = self.query_one("#goal", Input)

        while True:
            client = SocketClient(self._host, self._port, last_sequences=self._last_sequences)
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
                if self._last_run_id is not None:
                    params["replay_from_run"] = self._last_run_id
                    params["after_seq"] = self._last_sequences.get(self._last_run_id, 0)
                await client.send_command("event.subscribe", params)
                self._client = client
                goal_input.disabled = False
                await loop_task
            except (IpcError, OSError, TimeoutError) as exc:
                header.update(
                    f"[bold]KamaClaude[/bold]  [red]subscribe error: {escape(str(exc))}[/red]"
                )
            finally:
                goal_input.disabled = True
                self._last_sequences.update(client.last_sequences)
                if not loop_task.done():
                    loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)
                self._client = None
                self._break_llm()
                await client.close()

            header.update("[bold]KamaClaude[/bold]  [dim]disconnected — retrying...[/dim]")
            await asyncio.sleep(self.RECONNECT_DELAY)

    # 根据事件 type 路由到对应渲染逻辑
    def _handle_event(self, event: dict[str, Any]) -> None:
        t = event.get("type", "")

        if t == "llm.token":
            token = event.get("token", "")
            if self._current_llm is None or self._current_llm_run != event.get("run_id"):
                llm_block = LLMStreamBlock()
                self._append(llm_block)
                self._current_llm = llm_block
                self._current_llm_run = event.get("run_id")
            self._current_llm.append_token(token)
            return

        self._break_llm()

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
            self._pending_tool_blocks[tool_use_id] = tc_block
            self._append(tc_block)

        elif t == "tool.call_finished":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            output = str(event.get("output") or "")
            if tool_use_id in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(tool_use_id)
                tc_done.set_result(output, elapsed_ms)

        elif t == "tool.call_failed":
            tool_use_id = str(event.get("tool_use_id", ""))
            elapsed_ms = int(event.get("elapsed_ms") or 0)
            error_msg = str(event.get("error_message") or "")
            if tool_use_id in self._pending_tool_blocks:
                tc_done = self._pending_tool_blocks.pop(tool_use_id)
                tc_done.set_result(error_msg, elapsed_ms, is_error=True)

        elif t == "run.finished":
            status = event.get("status", "")
            steps = event.get("steps", 0)
            reason = escape(str(event.get("reason") or ""))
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
