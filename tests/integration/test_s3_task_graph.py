from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from kama_claude.core.config import KamaConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.runner import AgentRunner
from kama_claude.core.trace.writer import TraceWriter


class PlannedProvider:
    # 用固定模型响应驱动真实的工具执行，不访问外部 API
    def __init__(self, calls: list[ToolCallBlock], *, allow_errors: bool = False) -> None:
        self.calls = calls
        self.index = 0
        self.results: list[dict[str, Any]] = []
        self.allow_errors = allow_errors

    # 每轮确认上一次工具结果已经回流，随后请求下一个工具或返回最终答案
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        assert {schema["name"] for schema in tool_schemas} == {
            "read_file",
            "bash",
            "shell",
            "write_file",
            "list_dir",
            "task_create",
            "task_update",
            "task_list",
            "task_get",
            "spawn_agent",
            "agent_result",
        }
        assert step == self.index + 1
        if self.index:
            content = messages[-1]["content"]
            assert isinstance(content, list)
            result = content[0]
            assert result["tool_use_id"] == self.calls[self.index - 1].id
            if not self.allow_errors:
                assert not result.get("is_error"), result
            self.results.append(result)
        if self.index == len(self.calls):
            return LlmResponse(stop_reason="end_turn", text="任务完成，结果已写入文件。")
        call = self.calls[self.index]
        self.index += 1
        return LlmResponse(stop_reason="tool_use", tool_calls=[call])


# 功能：S3 的八种工具通过真实 AgentLoop 执行，任务依赖与最终结果都能持久化
# 设计：用固定模型响应代替旧版 task.* IPC 假设，覆盖任务内化、工具结果回流和 Trace 接线
async def test_agent_task_graph_and_all_eight_tools(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    calls = [
        ToolCallBlock("create-1", "task_create", {"subject": "准备数据"}),
        ToolCallBlock("create-2", "task_create", {"subject": "输出报告", "blocked_by": [1]}),
        ToolCallBlock("get-2", "task_get", {"task_id": 2}),
        ToolCallBlock("done-1", "task_update", {"task_id": 1, "status": "completed"}),
        ToolCallBlock("start-2", "task_update", {"task_id": 2, "status": "in_progress"}),
        ToolCallBlock("list", "task_list", {}),
        ToolCallBlock("write", "write_file", {"path": "结果.txt", "content": "你好，S3"}),
        ToolCallBlock("dir", "list_dir", {"path": ".", "max_depth": 1}),
        ToolCallBlock("read", "read_file", {"path": "结果.txt"}),
        ToolCallBlock("shell", "bash", {"command": "echo s3-ok"}),
        ToolCallBlock("done-2", "task_update", {"task_id": 2, "status": "completed"}),
    ]
    provider = PlannedProvider(calls)
    received: list[BaseModel] = []

    # 收集真实总线事件，验证工具输出可供 TUI 使用
    async def collect(event: BaseModel) -> None:
        received.append(event)

    trace_path = tmp_path / "trace.jsonl"
    trace = TraceWriter(trace_path)
    await trace.start()
    try:
        runner = AgentRunner(
            KamaConfig(),
            provider=provider,
            runs_dir=tmp_path / "runs",
            extra_handlers=[collect],
            trace=trace,
        )
        outcome = await runner.run_and_capture("完成两项有依赖的任务", run_id="s3-graph")
    finally:
        await trace.stop()

    assert outcome.status == "success"
    assert outcome.result == "任务完成，结果已写入文件。"
    assert len(provider.results) == len(calls)
    assert json.loads(provider.results[2]["content"])["blocked_by"] == [1]
    assert "[x] #1: 准备数据" in provider.results[5]["content"]
    assert provider.results[8]["content"] == "你好，S3"
    assert (tmp_path / "结果.txt").read_text(encoding="utf-8") == "你好，S3"
    run_path = tmp_path / "runs" / "s3-graph"
    for task_id in (1, 2):
        task = json.loads(
            (run_path / ".tasks" / f"task_{task_id}.json").read_text(encoding="utf-8")
        )
        assert task["status"] == "completed"
        assert task["blocked_by"] == []
    events = [
        json.loads(line)
        for line in (run_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert events[-1]["type"] == "run.finished"
    assert events[-1]["steps"] == len(calls) + 1
    assert {event["tool_name"] for event in events if event["type"] == "tool.call_finished"} == {
        call.name for call in calls
    }
    assert all(event["output"] for event in events if event["type"] == "tool.call_finished")
    records = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 2 * (len(calls) + 1)
    assert records[0]["step"] == 1
    assert records[-1]["step"] == len(calls) + 1
    assert {record["run_id"] for record in records} == {"s3-graph"}


# 功能：任务工具的无效依赖错误会返回模型，Agent 仍可继续正常结束
# 设计：请求不存在的前置任务，检查工具错误事件、模型看到的 is_error 和最终运行状态
async def test_task_dependency_error_returns_to_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = PlannedProvider(
        [ToolCallBlock("invalid", "task_create", {"subject": "子任务", "blocked_by": [999]})],
        allow_errors=True,
    )
    context = await AgentRunner(KamaConfig(), provider=provider, runs_dir=tmp_path / "runs").run(
        "检查无效依赖",
        run_id="invalid-dependency",
    )
    assert context.status == "success"
    assert provider.results[0]["is_error"] is True
    assert "999" in provider.results[0]["content"]
    events = [
        json.loads(line)
        for line in (tmp_path / "runs" / "invalid-dependency" / "events.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert any(event["type"] == "tool.call_failed" for event in events)
    assert events[-1]["type"] == "run.finished"
    assert events[-1]["status"] == "success"


async def test_blocked_status_error_returns_to_model_and_can_be_corrected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = PlannedProvider(
        [
            ToolCallBlock("a", "task_create", {"subject": "准备数据"}),
            ToolCallBlock("b", "task_create", {"subject": "写报告", "blocked_by": [1]}),
            ToolCallBlock("blocked", "task_update", {"task_id": 2, "status": "in_progress"}),
            ToolCallBlock("ready", "task_update", {"task_id": 1, "status": "completed"}),
            ToolCallBlock("retry", "task_update", {"task_id": 2, "status": "in_progress"}),
            ToolCallBlock("done", "task_update", {"task_id": 2, "status": "completed"}),
        ],
        allow_errors=True,
    )
    result = await AgentRunner(
        KamaConfig(),
        provider=provider,
        runs_dir=tmp_path / "runs",
    ).run("先准备数据，再写报告", run_id="repaired-plan")
    assert result.status == "success"
    assert provider.results[2]["is_error"] is True
    assert "blocked by" in provider.results[2]["content"]
    assert not provider.results[4].get("is_error")
    task = json.loads(
        (tmp_path / "runs/repaired-plan/.tasks/task_2.json").read_text(encoding="utf-8")
    )
    assert task["status"] == "completed"
