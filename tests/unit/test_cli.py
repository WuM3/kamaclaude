from __future__ import annotations

from typer.testing import CliRunner

import kama_claude
from kama_claude.cli.main import app


# 查询版本不依赖 daemon，且 Typer 保留全局版本选项
def test_version_without_daemon() -> None:
    result = CliRunner().invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == kama_claude.__version__


# 未提供子命令时展示包含 ping 的使用说明
def test_no_command_shows_help() -> None:
    result = CliRunner().invoke(app, [])

    assert result.exit_code == 1
    assert "ping" in result.stdout
