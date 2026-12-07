from __future__ import annotations

import asyncio
import json
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from kama_claude.cli.commands.ping import cmd_ping
from kama_claude.cli.commands.version import cmd_version
from kama_claude.core.config import get_config
from kama_claude.core.ipc.client import IpcError
from kama_claude.core.logging_setup import setup_logging

app = typer.Typer(help="KamaClaude CLI", add_completion=False)
core_app = typer.Typer(help="Manage the core daemon", no_args_is_help=True)
app.add_typer(core_app, name="core")
session_app = typer.Typer(help="List, create and close persistent Sessions", no_args_is_help=True)
app.add_typer(session_app, name="session")
memory_app = typer.Typer(help="Manage project memory through a Session", no_args_is_help=True)
app.add_typer(memory_app, name="memory")


class TraceLayer(StrEnum):
    ipc = "ipc"
    event = "event"
    llm = "llm"


@app.callback(invoke_without_command=True)
# 处理全局版本选项，没有子命令时显示帮助
def _callback(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", help="Print version and exit")] = False,
) -> None:
    if version:
        cmd_version()
        raise typer.Exit()

    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(code=1)


@app.command("ping", help="Ping the core daemon")
# 加载配置并执行 ping 子命令
def ping() -> None:
    config = get_config()
    setup_logging(config)
    cmd_ping(config)


@app.command("run", help="Run an agent task")
# 加载配置并通过 TCP 向 Core 提交目标，等待任务结束事件
def run(
    goal: Annotated[str, typer.Option("--goal", help="Goal for the agent to accomplish")],
) -> None:
    from kama_claude.cli.commands.run import cmd_run

    config = get_config()
    setup_logging(config)
    cmd_run(goal, config)


@app.command("chat", help="Start a multi-turn chat session")
# 创建多轮聊天会话，复用 Core 的事件订阅和消息历史
def chat(
    session: Annotated[
        str | None, typer.Option("--session", help="Open an existing Session")
    ] = None,
) -> None:
    from kama_claude.cli.commands.chat import cmd_chat

    config = get_config()
    setup_logging(config)
    cmd_chat(config, session)


def _core_request(method: str, params: dict[str, object]) -> None:
    from kama_claude.cli.commands.session import request

    try:
        result = asyncio.run(request(get_config(), method, params))
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    except (IpcError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


@session_app.command("list")
def session_list() -> None:
    _core_request("session.list", {})


@session_app.command("create")
def session_create(
    title: Annotated[str, typer.Option("--title")] = "",
    project_dir: Annotated[Path, typer.Option("--project-dir")] = Path("."),
) -> None:
    _core_request(
        "session.create",
        {"mode": "chat", "title": title, "project_dir": str(project_dir.resolve())},
    )


@session_app.command("close")
def session_close(session_id: str) -> None:
    _core_request("session.close", {"session_id": session_id})


@memory_app.command("set", help="Save or update a fact for the Session's project")
def memory_set(
    key: str,
    content: str,
    session_id: Annotated[str, typer.Option("--session", help="Source Session ID")],
) -> None:
    _core_request("memory.set", {"session_id": session_id, "key": key, "content": content})


@memory_app.command("list", help="List facts saved for the Session's project")
def memory_list(
    session_id: Annotated[str, typer.Option("--session", help="Session ID")],
    offset: Annotated[int, typer.Option("--offset", min=0, help="Start of the next page")] = 0,
) -> None:
    _core_request("memory.list", {"session_id": session_id, "offset": offset})


@memory_app.command("forget", help="Remove a fact from the Session's project")
def memory_forget(
    key: str,
    session_id: Annotated[str, typer.Option("--session", help="Session ID")],
) -> None:
    _core_request("memory.forget", {"session_id": session_id, "key": key})


class RecoveryDecision(StrEnum):
    resume = "resume"
    pause = "pause"
    abandon = "abandon"
    replay = "replay"


@app.command("resume", help="List interrupted Runs, or continue the specified Run")
def resume(
    run_id: Annotated[str | None, typer.Argument()] = None,
    decision: Annotated[RecoveryDecision, typer.Option("--decision")] = RecoveryDecision.resume,
    tool_use_id: Annotated[str | None, typer.Option("--tool-use-id")] = None,
) -> None:
    from kama_claude.cli.commands.session import resume as resume_async

    try:
        asyncio.run(resume_async(get_config(), run_id, decision.value, tool_use_id))
    except (IpcError, OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


@core_app.command("start", help="Start the daemon in the background")
# 加载配置并启动后台 Core
def core_start() -> None:
    from kama_claude.cli.commands.core import cmd_core_start

    config = get_config()
    setup_logging(config)
    cmd_core_start(config)


@core_app.command("stop", help="Stop the running daemon")
# 加载配置并停止后台 Core
def core_stop() -> None:
    from kama_claude.cli.commands.core import cmd_core_stop

    cmd_core_stop(get_config())


@core_app.command("status", help="Show daemon status")
# 加载配置并查询后台 Core 的连接状态
def core_status() -> None:
    from kama_claude.cli.commands.core import cmd_core_status

    cmd_core_status(get_config())


@app.command("trace", help="View system trace log")
# 加载配置并按运行编号、层级和方向查看或跟随 Trace 时间线
def trace(
    run_id: Annotated[str | None, typer.Argument(help="Filter by run ID")] = None,
    layer: Annotated[TraceLayer | None, typer.Option("--layer")] = None,
    direction: Annotated[str | None, typer.Option("--direction")] = None,
    raw: Annotated[bool, typer.Option("--raw", help="Output raw NDJSON")] = False,
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Follow new records")] = False,
) -> None:
    from kama_claude.cli.commands.trace import cmd_trace

    config = get_config()
    try:
        cmd_trace(
            run_id,
            config,
            layer=layer.value if layer is not None else None,
            direction=direction,
            raw=raw,
            follow=follow,
        )
    except KeyboardInterrupt:
        raise typer.Exit(code=130) from None


# CLI 主入口：由 Typer 解析参数并分发子命令
def main() -> None:
    app(prog_name="kama")
