"""固定模型回复的 S3 演示：真实执行任务工具、文件工具、事件记录和 Trace。

在项目根目录激活 .venv 后运行：python -X utf8 examples/s3/demo_planning.py
不访问模型 API；每次运行的输出都写入新的 runs/<run_id>/ 目录。
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from kama_claude.cli.commands.run import StdoutPrinter
from kama_claude.core.bus.events import LlmTokenEvent
from kama_claude.core.config import KamaConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.runner import AgentRunner
from kama_claude.core.runs import new_run_id
from kama_claude.core.trace.record import TraceRecord
from kama_claude.core.trace.writer import TraceWriter


class DemoProvider:
    """用可重复的回复代替外部模型，其余执行流程使用项目真实代码。"""

    def __init__(self, report_path: Path) -> None:
        self._index = 0
        self._number = ""
        self._calls = [
            ToolCallBlock("call-1", "task_create", {"subject": "读取样例数字"}),
            ToolCallBlock("call-2", "task_create", {"subject": "生成报告", "blocked_by": [1]}),
            ToolCallBlock("call-3", "task_update", {"task_id": 1, "status": "in_progress"}),
            ToolCallBlock("call-4", "read_file", {"path": "examples/s1/sample.txt"}),
            ToolCallBlock("call-5", "task_update", {"task_id": 1, "status": "completed"}),
            ToolCallBlock("call-6", "task_get", {"task_id": 2}),
            ToolCallBlock("call-7", "task_update", {"task_id": 2, "status": "in_progress"}),
            ToolCallBlock("call-8", "write_file", {"path": report_path.as_posix()}),
            ToolCallBlock("call-9", "task_update", {"task_id": 2, "status": "completed"}),
            ToolCallBlock("call-10", "task_list", {}),
        ]

    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
    ) -> LlmResponse:
        # 读取上一轮的真实工具结果，报告中的数字来自文件，而不是预填答案。
        if self._index:
            blocks = cast(list[dict[str, Any]], messages[-1]["content"])
            result = blocks[0]
            if result.get("is_error"):
                raise RuntimeError(f"演示工具失败：{result['content']}")
            if self._calls[self._index - 1].name == "read_file":
                match = re.search(r"\d+", str(result["content"]))
                if match is None:
                    raise ValueError("样例文件中没有数字")
                self._number = match.group()

        if self._index == len(self._calls):
            text = f"两项任务已完成。样例中的数字是 {self._number}，报告已写入。"
            await bus.publish(LlmTokenEvent(
                run_id=run_id, token=text, ts=datetime.now(UTC).isoformat(),
            ))
            return LlmResponse(stop_reason="end_turn", text=text)

        call = self._calls[self._index]
        if call.name == "write_file":
            call.input["content"] = f"# S3 演示报告\n\n样例中的数字是 **{self._number}**。\n"
        self._index += 1
        return LlmResponse(stop_reason="tool_use", tool_calls=[call])


async def main() -> int:
    run_id = new_run_id()
    run_path = Path("runs") / run_id
    trace = TraceWriter(run_path / "demo-trace.jsonl")
    await trace.start()
    bus = EventBus()

    # 对应 daemon 中的内部事件记录；此演示不启动 TCP 服务。
    async def record_event(event: BaseModel) -> None:
        data = event.model_dump()
        trace.emit(TraceRecord(
            ts=datetime.now(UTC).isoformat(), direction="CORE", layer="event",
            kind="event", run_id=data.get("run_id"), data=data,
        ))

    bus.subscribe(record_event)
    printer = StdoutPrinter()

    async def print_event(event: BaseModel) -> None:
        await printer.handle(event.model_dump())

    print("离线 S3 演示：固定模型回复，真实执行工具，不调用外部 API。", flush=True)
    try:
        runner = AgentRunner(
            KamaConfig(), bus=bus, provider=DemoProvider(run_path / "report.md"),
            extra_handlers=[print_event], trace=trace,
        )
        context = await runner.run(
            "拆成两项有依赖的任务：先读取样例数字，再生成报告，并更新任务状态。",
            run_id=run_id,
        )
    finally:
        await trace.stop()

    print(f"\n运行目录：{run_path.resolve()}")
    print("计划：.tasks/task_1.json、.tasks/task_2.json")
    print("结果：report.md；过程：events.jsonl；观察记录：demo-trace.jsonl")
    return 0 if context.status == "success" and trace.error is None else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
