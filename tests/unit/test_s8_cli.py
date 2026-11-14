from __future__ import annotations

from unittest.mock import AsyncMock, Mock

from typer.testing import CliRunner

from kama_claude.cli import main
from kama_claude.cli.commands import chat, session
from kama_claude.core.config import KamaConfig
from kama_claude.core.runner import AgentRunner
from kama_claude.core.task.manager import TaskManager
from kama_claude.core.tools.builtin.bash import BashTool


def test_session_cli_list_create_close_and_attach(monkeypatch, tmp_path):
    request = AsyncMock(return_value={"sessions": []})
    monkeypatch.setattr(session, "request", request)
    monkeypatch.setattr(main, "get_config", KamaConfig)
    monkeypatch.setattr(main, "setup_logging", lambda config: None)
    runner = CliRunner()
    assert runner.invoke(main.app, ["session", "list"]).exit_code == 0
    assert request.await_args.args[1:] == ("session.list", {})
    assert (
        runner.invoke(
            main.app, ["session", "create", "--project-dir", str(tmp_path), "--title", "中文"]
        ).exit_code
        == 0
    )
    assert request.await_args.args[2]["project_dir"] == str(tmp_path.resolve())
    assert runner.invoke(main.app, ["session", "close", "sess-a"]).exit_code == 0
    assert request.await_args.args[2] == {"session_id": "sess-a"}
    attach = Mock()
    monkeypatch.setattr(chat, "cmd_chat", attach)
    assert runner.invoke(main.app, ["chat", "--session", "sess-a"]).exit_code == 0
    assert attach.call_args.args[1] == "sess-a"


def test_resume_cli_exact_replay_and_pause(monkeypatch):
    resume = AsyncMock()
    monkeypatch.setattr(session, "resume", resume)
    monkeypatch.setattr(main, "get_config", KamaConfig)
    runner = CliRunner()
    assert runner.invoke(main.app, ["resume"]).exit_code == 0
    assert resume.await_args.args[1:] == (None, "resume", None)
    assert (
        runner.invoke(
            main.app, ["resume", "r1", "--decision", "replay", "--tool-use-id", "t1"]
        ).exit_code
        == 0
    )
    assert resume.await_args.args[1:] == ("r1", "replay", "t1")
    assert runner.invoke(main.app, ["resume", "r1", "--decision", "invalid"]).exit_code != 0


def test_native_shell_registered_without_git_bash(monkeypatch, tmp_path):
    def missing(self):
        raise FileNotFoundError("no Git Bash")

    monkeypatch.setattr(BashTool, "_find_bash", missing)
    tools = AgentRunner(KamaConfig())._build_registry(TaskManager(tmp_path))
    assert tools.get("shell") is not None and tools.get("bash") is None
