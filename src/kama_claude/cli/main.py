from __future__ import annotations

from enum import StrEnum
from typing import Annotated

import typer

from kama_claude.cli.commands.ping import cmd_ping
from kama_claude.cli.commands.version import cmd_version
from kama_claude.core.config import get_config
from kama_claude.core.logging_setup import setup_logging

app = typer.Typer(help="KamaClaude CLI", add_completion=False)
core_app = typer.Typer(help="Manage the core daemon", no_args_is_help=True)
app.add_typer(core_app, name="core")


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
def chat() -> None:
    from kama_claude.cli.commands.chat import cmd_chat

    config = get_config()
    setup_logging(config)
    cmd_chat(config)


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
