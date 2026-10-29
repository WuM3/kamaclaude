from __future__ import annotations

from typing import Annotated

import typer

from kama_claude.cli.commands.ping import cmd_ping
from kama_claude.cli.commands.version import cmd_version
from kama_claude.core.config import get_config
from kama_claude.core.logging_setup import setup_logging

app = typer.Typer(help="KamaClaude CLI", add_completion=False)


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
# 加载配置并在当前进程执行 Agent，仅在运行任务时加载模型依赖
def run(
    goal: Annotated[str, typer.Option("--goal", help="Goal for the agent to accomplish")],
) -> None:
    from kama_claude.cli.commands.run import cmd_run

    config = get_config()
    setup_logging(config)
    cmd_run(goal, config)


# CLI 主入口：由 Typer 解析参数并分发子命令
def main() -> None:
    app(prog_name="kama")
