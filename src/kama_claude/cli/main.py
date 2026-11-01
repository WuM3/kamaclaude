from __future__ import annotations

from typing import Annotated

import typer

from kama_claude.cli.commands.ping import cmd_ping
from kama_claude.cli.commands.version import cmd_version
from kama_claude.core.config import get_config
from kama_claude.core.logging_setup import setup_logging

app = typer.Typer(help="KamaClaude CLI", add_completion=False)
core_app = typer.Typer(help="Manage the core daemon", no_args_is_help=True)
app.add_typer(core_app, name="core")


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


# CLI 主入口：由 Typer 解析参数并分发子命令
def main() -> None:
    app(prog_name="kama")
