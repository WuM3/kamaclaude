"""Internal fault harness: real Core/TCP/SQLite/tools, deterministic provider, no API calls."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from kama_claude.core.bus.events import LlmTokenEvent
from kama_claude.core.config import McpServerConfig, get_config
from kama_claude.core.daemon import CoreApp
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.permissions.policy import PermissionDecision, ToolPolicy
from kama_claude.core.persistence.database import now
from kama_claude.core.persistence.journal import RunJournal
from kama_claude.core.runner import AgentRunner
from kama_claude.core.tools.builtin.read_file import ReadFileTool

POINT = os.environ.get("S8_FAULT_POINT", "")
MARKER = Path(os.environ["S8_MARKER"])


async def park(label: str) -> None:
    MARKER.write_text(label, "utf-8")
    await asyncio.Event().wait()


class ScenarioProvider:
    async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
        scenario = os.environ.get("S8_SCENARIO")
        if run_id == "compact":
            return LlmResponse("end_turn", text="SUMMARY")
        if messages and messages[0].get("content") == "CHILD":
            if POINT == "background_child":
                await park("background_child")
            return LlmResponse("end_turn", text="CHILD RESULT")
        if scenario in ("background", "foreground"):
            if step == 1:
                return LlmResponse(
                    "tool_use",
                    [
                        ToolCallBlock(
                            "spawn-1",
                            "spawn_agent",
                            {
                                "description": "child",
                                "prompt": "CHILD",
                                "run_in_background": scenario == "background",
                            },
                        )
                    ],
                )
            return LlmResponse("end_turn", text="PARENT RESULT")
        if scenario == "query_child" and step == 1:
            return LlmResponse(
                "tool_use",
                [ToolCallBlock("query-1", "agent_result", {"run_id": os.environ["S8_CHILD_ID"]})],
            )
        if step == 1:
            if POINT == "model_stream":
                await bus.publish(LlmTokenEvent(run_id=run_id, token="unfinished", ts=now()))
                await park("model_stream")
            calls = [
                ToolCallBlock("read-1", "read_file", {"path": "input.txt"}),
                ToolCallBlock(
                    "write-2", "write_file", {"path": "report.txt", "content": "confirmed"}
                ),
            ]
            if POINT in ("mcp_unknown", "mcp_replay") or os.environ.get("S8_SCENARIO") == "mcp":
                calls = [ToolCallBlock("mcp-1", "fixture__touch", {})]
            return LlmResponse(
                "tool_use",
                calls,
                usage=UsageStats(100, 10, context_pct=0.9) if scenario == "compact" else None,
            )
        await bus.publish(LlmTokenEvent(run_id=run_id, token="完成", ts=now()))
        return LlmResponse("end_turn", text="完成")


original_save = RunJournal.save


async def fault_save(self, context, phase, **kwargs):
    completed = kwargs.get("completed_tool")
    if POINT == "write_unknown" and completed and completed[0].id == "write-2":
        await park("write_unknown")  # file effect exists; transaction has not begun
    if POINT == "child_done" and completed and completed[0].id == "spawn-1":
        await park("child_done")
    await original_save(self, context, phase, **kwargs)
    if phase == "tools" and kwargs.get("tool_index", 0) == 0 and POINT == "response_committed":
        await park("response_committed")
    if phase == "tools" and kwargs.get("tool_index") == 1 and POINT == "between_tools":
        await park("between_tools")
    if completed and completed[0].id == "write-2" and POINT == "result_committed":
        await park("result_committed")
    if POINT == "compacted" and phase == "compacted":
        await park("compacted")
    if POINT == "pre_compact" and phase == "ready" and context.step == 1:
        await park("pre_compact")


RunJournal.save = fault_save
original_executing = RunJournal.executing


async def fault_executing(self, tc):
    if POINT == "approved_pre_execute" and tc.id == "write-2":
        await park("approved_pre_execute")
    await original_executing(self, tc)


RunJournal.executing = fault_executing
original_read = ReadFileTool.invoke


async def fault_read(self, params):
    if POINT == "read_executing":
        await park("read_executing")
    return await original_read(self, params)


ReadFileTool.invoke = fault_read


class HarnessCore(CoreApp):
    def _new_runner(self):
        assert self._config
        permission = self._permission_manager
        if os.environ.get("S8_ASK") != "1":
            permission = PermissionManager(
                {
                    name: ToolPolicy(PermissionDecision.ALLOW)
                    for name in (
                        "read_file",
                        "write_file",
                        "fixture__touch",
                        "spawn_agent",
                        "agent_result",
                    )
                }
            )
        return AgentRunner(
            self._config,
            bus=self._bus,
            provider=ScenarioProvider(),
            permission_manager=permission,
            mcp_manager=self._mcp_manager,
        )


if __name__ == "__main__":
    if POINT.startswith("mcp") or os.environ.get("S8_SCENARIO") == "mcp":
        import sys

        from kama_claude.core import daemon

        config = get_config()
        config.mcp.servers = [
            McpServerConfig(
                name="fixture",
                command=sys.executable,
                args=["-u", str(Path(__file__).with_name("mcp_probe.py"))],
            )
        ]
        daemon.get_config = lambda: config
    try:
        asyncio.run(HarnessCore().run())
    except KeyboardInterrupt:
        pass
