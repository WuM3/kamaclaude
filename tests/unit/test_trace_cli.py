from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kama_claude.cli import main as cli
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
