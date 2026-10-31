from __future__ import annotations

import json
from pathlib import Path

import pytest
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


# 功能：run 必须显式提供目标，缺少参数时返回命令行用法错误
# 设计：不提供密钥也应在参数解析阶段拒绝执行，避免误启动 Agent
def test_run_requires_goal() -> None:
    result = CliRunner().invoke(app, ["run"])

    assert result.exit_code == 2
    assert "--goal" in result.output


# 功能：Typer 的 run 入口贯通模型决策、真实文件读取与事件落盘
# 设计：仅替换外部模型，保留 Runner、工具、上下文和打印逻辑以验证合并后的接线
def test_run_reads_file_and_persists_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kama_claude.cli import main as cli_module
    from kama_claude.core import runner as runner_module
    from kama_claude.core.config import KamaConfig
    from kama_claude.core.events.bus import EventBus
    from kama_claude.core.llm.types import LlmResponse, ToolCallBlock

    class ReadThenAnswerProvider:
        # 记录模型调用轮次以验证工具结果确实回流到下一轮
        def __init__(self) -> None:
            self.calls = 0

        # 第一轮要求读取文件，第二轮检查工具结果后结束任务
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
        ) -> LlmResponse:
            self.calls += 1
            if self.calls == 1:
                assert messages[0]["content"] == "Read sample.txt and report the magic number."
                assert any(schema["name"] == "read_file" for schema in tool_schemas)
                return LlmResponse(
                    stop_reason="tool_use",
                    tool_calls=[
                        ToolCallBlock(
                            id="read-1",
                            name="read_file",
                            input={"path": "sample.txt"},
                        )
                    ],
                )
            assert messages[-1]["content"] == [
                {
                    "type": "tool_result",
                    "tool_use_id": "read-1",
                    "content": "The magic number is 7391.",
                }
            ]
            return LlmResponse(stop_reason="end_turn", text="The magic number is 7391.")

    monkeypatch.chdir(tmp_path)
    (tmp_path / "sample.txt").write_text("The magic number is 7391.", encoding="utf-8")
    config = KamaConfig()
    config.logging.file = ""
    monkeypatch.setattr(cli_module, "get_config", lambda: config)
    monkeypatch.setattr(cli_module, "setup_logging", lambda config: None)
    provider = ReadThenAnswerProvider()
    monkeypatch.setattr(runner_module, "AnthropicProvider", lambda model: provider)

    result = CliRunner().invoke(
        app,
        [
            "run",
            "--goal",
            "Read sample.txt and report the magic number.",
        ],
    )

    assert result.exit_code == 0, result.output
    assert provider.calls == 2
    assert "[tool] read_file" in result.stdout
    assert "[run] success" in result.stdout
    files = list((tmp_path / "runs").glob("*/events.jsonl"))
    assert len(files) == 1
    events = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert events[0]["type"] == "run.started"
    assert any(event["type"] == "tool.call_finished" for event in events)
    assert events[-1]["type"] == "run.finished"
    assert events[-1]["status"] == "success"
    assert events[-1]["steps"] == 2


def test_failed_run_returns_nonzero_and_prints_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kama_claude.cli import main as cli_module
    from kama_claude.core import runner as runner_module
    from kama_claude.core.config import KamaConfig
    from kama_claude.core.events.bus import EventBus
    from kama_claude.core.llm.types import LlmResponse

    class BrokenProvider:
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
        ) -> LlmResponse:
            raise RuntimeError("model unavailable")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_module, "get_config", KamaConfig)
    monkeypatch.setattr(cli_module, "setup_logging", lambda config: None)
    monkeypatch.setattr(runner_module, "AnthropicProvider", lambda model: BrokenProvider())

    result = CliRunner().invoke(app, ["run", "--goal", "test goal"])

    assert result.exit_code == 1
    assert "llm_error" in result.stdout
    files = list((tmp_path / "runs").glob("*/events.jsonl"))
    events = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert [e["type"] for e in events] == [
        "run.started", "step.started", "step.finished", "run.finished",
    ]
