from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from kama_claude.core.bus.events import RunStartedEvent, StepStartedEvent
from kama_claude.core.daemon import CoreApp
from kama_claude.core.ipc.broadcaster import IpcEventBroadcaster
from kama_claude.core.ipc.replay import EventReplay
from kama_claude.core.ipc.server import SocketServer
from kama_claude.core.trace.writer import TraceWriter


def _writer() -> asyncio.StreamWriter:
    writer = MagicMock(spec=asyncio.StreamWriter)
    writer.drain = AsyncMock()
    writer.get_extra_info.return_value = ("127.0.0.1", 12345)
    return cast(asyncio.StreamWriter, writer)


@pytest.mark.parametrize("replay", [False, True])
async def test_push_trace_identifies_the_actual_subscription(
    tmp_path: Path, replay: bool,
) -> None:
    trace = TraceWriter(tmp_path / "trace.jsonl")
    await trace.start()
    broadcaster = IpcEventBroadcaster(trace=trace)
    writer = _writer()
    broadcaster.subscribe(writer, ["tool.*"])
    actual_sub = broadcaster.subscribe(writer, ["run.*"], paused=replay)
    event = RunStartedEvent(run_id="r1", goal="demo", ts="now", seq=1)
    try:
        if replay:
            history = tmp_path / "events.jsonl"
            history.write_text(event.model_dump_json() + "\n", encoding="utf-8")
            await EventReplay(history).send(
                writer, broadcaster, ["run.*"], subscription_id=actual_sub,
            )
        else:
            await broadcaster.handle(event)
        await broadcaster.flush()
    finally:
        await broadcaster.close()
        await trace.stop()

    records = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["data"] == {
        "sub_id": actual_sub, "event_type": "run.started", "seq": 1,
    }


async def test_run_response_trace_can_be_filtered_by_run_id(tmp_path: Path) -> None:
    trace = TraceWriter(tmp_path / "trace.jsonl")
    await trace.start()
    server = SocketServer("127.0.0.1", 0, trace=trace)

    async def accept_goal(params: dict[str, Any]) -> dict[str, str]:
        return {"run_id": "accepted-run"}

    server.register("agent.run", accept_goal)
    request = {
        "jsonrpc": "2.0", "id": "req-1", "method": "agent.run", "params": {"goal": "demo"},
    }
    try:
        await server._handle_line(json.dumps(request).encode(), _writer())
    finally:
        await trace.stop()
    records = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [record["kind"] for record in records] == ["command", "response"]
    assert records[0]["run_id"] is None
    assert records[1]["run_id"] == "accepted-run"
    assert records[0]["data"]["id"] == records[1]["data"]["id"] == "req-1"


async def test_internal_step_event_keeps_step_in_trace(tmp_path: Path) -> None:
    trace = TraceWriter(tmp_path / "trace.jsonl")
    await trace.start()
    app = CoreApp()
    app._trace = trace
    app._bus.subscribe(app._trace_event_handler)
    try:
        await app._bus.publish(StepStartedEvent(run_id="r1", step=2, ts="now"))
    finally:
        await trace.stop()
    saved = json.loads((tmp_path / "trace.jsonl").read_text(encoding="utf-8"))
    assert saved["run_id"] == "r1"
    assert saved["step"] == 2
