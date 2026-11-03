from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kama_claude.cli import main as cli
from kama_claude.cli.commands import trace as trace_command
from kama_claude.core.config import KamaConfig, TraceConfig
from kama_claude.core.trace.record import TraceRecord


# 功能：Typer 的 trace 命令按运行、层级和方向筛选，并保留中文原始 JSON
# 设计：读取真实临时 Trace 文件，验证 argparse 迁入 Typer 后的参数和输出接线
def test_trace_filters_run_layer_and_direction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "trace.jsonl"
    records = [
        TraceRecord(ts="now", direction="CORE→LLM", layer="llm", kind="api_call",
                    run_id="r1", data={"goal": "读取中文文件"}),
        TraceRecord(ts="now", direction="LLM→CORE", layer="llm", kind="api_response",
                    run_id="r1", data={}),
        TraceRecord(ts="now", direction="CORE→LLM", layer="llm", kind="api_call",
                    run_id="r2", data={}),
    ]
    path.write_text("\n".join(record.model_dump_json() for record in records), encoding="utf-8")
    config = KamaConfig(trace=TraceConfig(file=str(path)))
    monkeypatch.setattr(cli, "get_config", lambda: config)

    result = CliRunner().invoke(cli.app, [
        "trace", "r1", "--layer", "llm", "--direction", "CORE→LLM", "--raw",
    ])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == records[0].model_dump()


# 功能：trace 的无效层级在解析参数时被拒绝
# 设计：不读取配置或文件，确认保留原版 CLI 对 layer 取值的约束
def test_trace_rejects_invalid_layer() -> None:
    result = CliRunner().invoke(cli.app, ["trace", "--layer", "unknown"])
    assert result.exit_code == 2


def test_follow_waits_for_complete_appended_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "trace.jsonl"
    first = TraceRecord(ts="now", direction="CORE", layer="event", kind="event", data={})
    second = first.model_copy(update={"run_id": "later-run", "data": {"text": "中文"}})
    path.write_text(first.model_dump_json() + "\n", encoding="utf-8")
    new_line = (second.model_dump_json() + "\n").encode("utf-8")
    polls = 0

    def append_in_parts(delay: float) -> None:
        nonlocal polls
        polls += 1
        if polls > 2:
            raise KeyboardInterrupt()
        half = new_line.index("中文".encode()) + 1
        with path.open("ab") as stream:
            stream.write(new_line[:half] if polls == 1 else new_line[half:])

    monkeypatch.setattr(trace_command.time, "sleep", append_in_parts)
    with pytest.raises(KeyboardInterrupt):
        trace_command.cmd_trace(
            None, KamaConfig(trace=TraceConfig(file=str(path))), raw=True, follow=True,
        )
    saved = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["run_id"] for record in saved] == [None, "later-run"]
    assert saved[-1]["data"]["text"] == "中文"
