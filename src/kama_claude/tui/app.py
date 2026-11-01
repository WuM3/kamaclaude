from __future__ import annotations

import asyncio
import json
from typing import Any

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Input, Label, RichLog

from kama_claude.core.ipc.client import IpcError, SocketClient


class KamaTuiApp(App[None]):
    """KamaClaude 终端 UI：实时显示 daemon 事件流，支持断线自动重连。"""

    TITLE = "KamaClaude TUI"
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("ctrl+q", "quit", "Quit")]
    RECONNECT_DELAY = 2.0
    CSS = """
    Screen { layout: vertical; }
    #status {
        height: 1;
        background: $primary;
        color: $text;
        padding: 0 1;
    }
    #log { height: 1fr; }
    #goal { dock: bottom; }
    """

    # 初始化连接参数和 token 缓冲区
    def __init__(self, host: str, port: int, replay_run_id: str | None = None) -> None:
        super().__init__()
        self._host = host
        self._port = port
        self._replay_run_id = replay_run_id
        self._token_buf = ""
        self._client: SocketClient | None = None
        self._last_sequences: dict[str, int] = {}
        self._last_run_id: str | None = replay_run_id

    # 构建 UI：顶部状态栏 + 可滚动事件日志
    def compose(self) -> ComposeResult:
        yield Label("● connecting...", id="status")
        yield RichLog(id="log", highlight=True, markup=True)
        yield Input(placeholder="输入目标后按 Enter，Ctrl+Q 退出", id="goal", disabled=True)

    # 挂载后启动 socket 连接 worker
    def on_mount(self) -> None:
        self.run_worker(self._socket_loop(), exclusive=True, name="socket")

    # 输入目标后通过当前连接提交，界面只负责通信和展示
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        run_id = await self.submit_goal(event.value)
        if run_id is not None:
            event.input.value = ""

    # 提交一次目标并返回服务端的运行编号，失败时显示协议错误
    async def submit_goal(self, goal: str) -> str | None:
        goal = goal.strip()
        if not goal:
            return None
        log = self.query_one("#log", RichLog)
        if self._client is None:
            log.write("[red]Core 尚未连接[/red]")
            return None
        try:
            result = await self._client.send_command("agent.run", {"goal": goal})
            return str(result["run_id"])
        except (IpcError, OSError, TimeoutError) as exc:
            log.write(f"[red]任务提交失败：{escape(str(exc))}[/red]")
            return None

    # 管理 SocketClient 生命周期：连接、订阅、接收事件、断线重连
    async def _socket_loop(self) -> None:
        log = self.query_one("#log", RichLog)
        status = self.query_one("#status", Label)
        goal_input = self.query_one("#goal", Input)

        while True:
            client = SocketClient(
                self._host,
                self._port,
                last_sequences=self._last_sequences,
            )
            try:
                await client.connect()
            except (ConnectionRefusedError, OSError):
                status.update("● not connected — retrying in 2s")
                await asyncio.sleep(self.RECONNECT_DELAY)
                continue

            status.update(f"● connected  {self._host}:{self._port}")
            loop_task = asyncio.create_task(client.run_event_loop())

            async def on_event(event: dict[str, Any]) -> None:
                run_id, seq = event.get("run_id"), event.get("seq")
                if isinstance(run_id, str):
                    self._last_run_id = run_id
                    if isinstance(seq, int):
                        self._last_sequences[run_id] = max(
                            seq,
                            self._last_sequences.get(run_id, 0),
                        )
                self._handle_event(event, log)

            client.on_event(on_event)

            try:
                params: dict[str, Any] = {
                    "topics": [
                        "run.*",
                        "step.*",
                        "tool.*",
                        "llm.token",
                        "llm.usage",
                        "log.*",
                    ],
                    "scope": "global",
                }
                if self._last_run_id is not None:
                    params["replay_from_run"] = self._last_run_id
                    params["after_seq"] = self._last_sequences.get(self._last_run_id, 0)
                await client.send_command("event.subscribe", params)
                self._client = client
                goal_input.disabled = False
                await loop_task
            except (IpcError, OSError, TimeoutError) as e:
                status.update(f"● subscribe error — {e}")
            finally:
                self._client = None
                goal_input.disabled = True
                self._last_sequences.update(client.last_sequences)
                if not loop_task.done():
                    loop_task.cancel()
                await asyncio.gather(loop_task, return_exceptions=True)
                self._flush_tokens(log)
                await client.close()

            status.update("● disconnected — retrying in 2s")
            await asyncio.sleep(self.RECONNECT_DELAY)

    # 将 llm.token 累积缓冲区写入日志并清空
    def _flush_tokens(self, log: RichLog) -> None:
        if self._token_buf:
            log.write(escape(self._token_buf))
            self._token_buf = ""

    # 根据事件 type 字段格式化并写入 RichLog，llm.token 累积后整体写入
    def _handle_event(self, event: dict[str, Any], log: RichLog) -> None:
        t = event.get("type", "")

        if t == "llm.token":
            self._token_buf += event.get("token", "")
            return

        self._flush_tokens(log)

        if t == "run.started":
            log.write(
                f"[bold blue]▶ run[/bold blue]  {event.get('run_id', '')}  "
                f"{escape(str(event.get('goal', '')))}"
            )
        elif t == "step.started":
            log.write(f"[bold]  step {event.get('step')}[/bold]  planning...")
        elif t == "tool.call_started":
            params_str = json.dumps(event.get("params", {}), ensure_ascii=False)
            log.write(f"[green]  tool[/green]  {event.get('tool_name', '')}  {escape(params_str)}")
        elif t == "tool.call_finished":
            log.write(
                f"[green]  tool[/green]  {event.get('tool_name', '')} "
                f"✓  {event.get('elapsed_ms')}ms"
            )
        elif t == "tool.call_failed":
            log.write(
                f"[red]  tool[/red]  {event.get('tool_name', '')} "
                f"✗  {escape(str(event.get('error_message', '')))}"
            )
        elif t == "step.finished":
            log.write(f"  step {event.get('step')}  done")
        elif t == "run.finished":
            s = event.get("status", "")
            color = "green" if s == "success" else "red"
            log.write(f"[{color}]■ run[/{color}]  {s}  {event.get('steps')} steps")
        elif t == "llm.usage":
            log.write(
                f"[dim]  usage[/dim]  in={event.get('input_tokens')} "
                f"out={event.get('output_tokens')} "
                f"cache_read={event.get('cache_read_input_tokens')}"
            )
        elif t == "log.line":
            level = event.get("level", "INFO")
            log.write(f"[dim]{level}[/dim]  {event.get('source', '')}  {event.get('message', '')}")
