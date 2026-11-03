import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from kama_claude.core.trace.record import TraceRecord
from kama_claude.core.trace.writer import TraceWriter


def _record(direction: str = "CORE", kind: str = "event") -> TraceRecord:
    return TraceRecord(
        ts="2026-01-01T00:00:00.000Z",
        direction=direction,  # type: ignore[arg-type]
        layer="event",
        kind=kind,
        data={"type": "run.started", "run_id": "r1"},
    )


# 功能：验证 emit 后 stop 能将 record 写入文件
# 设计：用临时目录避免污染；await stop() 保证 drain 完成后再读文件
@pytest.mark.asyncio
async def test_emit_writes_record_to_file(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()

    writer.emit(_record())
    await writer.stop()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed["direction"] == "CORE"
    assert parsed["kind"] == "event"


# 功能：验证多条 record 按 emit 顺序写入文件
# 设计：emit 三条方向各异的 record，断言顺序与方向均保持一致
@pytest.mark.asyncio
async def test_emit_multiple_records_in_order(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()

    writer.emit(_record("CLIENT→CORE", "command"))
    writer.emit(_record("CORE", "event"))
    writer.emit(_record("LLM→CORE", "api_response"))
    await writer.stop()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["direction"] == "CLIENT→CORE"
    assert json.loads(lines[1])["direction"] == "CORE"
    assert json.loads(lines[2])["direction"] == "LLM→CORE"


# 功能：验证 emit 是同步非阻塞的（不需要 await）
# 设计：在 start() 之前调用 emit 会放入队列而不抛异常，start 后正常 drain
@pytest.mark.asyncio
async def test_emit_is_nonblocking(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()

    # emit 是同步调用，不应阻塞事件循环
    for _ in range(10):
        writer.emit(_record())
    await writer.stop()

    assert len(path.read_text(encoding="utf-8").splitlines()) == 10


# 功能：验证 TraceWriter 自动创建不存在的父目录
# 设计：指定一个深层嵌套路径，start() 后 emit 能正常写入
@pytest.mark.asyncio
async def test_start_creates_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "a" / "b" / "c" / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()
    writer.emit(_record())
    await writer.stop()

    assert path.exists()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


# 功能：验证 stop 后再次 start 可以追加写入（文件已存在时）
# 设计：两次 start/stop 循环，断言文件行数累加而非覆盖
@pytest.mark.asyncio
async def test_append_mode_on_restart(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"

    writer = TraceWriter(path)
    await writer.start()
    writer.emit(_record())
    await writer.stop()

    writer2 = TraceWriter(path)
    await writer2.start()
    writer2.emit(_record())
    await writer2.stop()

    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


# 功能：Trace 保存 emit 时的完整快照，后续追加消息或修改嵌套数据不会改变已记录请求
# 设计：在后台写入任务获准执行之前修改原始 payload，覆盖异步队列持有可变引用的风险
async def test_emit_snapshots_mutable_payload(tmp_path: Path) -> None:
    path = tmp_path / "trace.jsonl"
    writer = TraceWriter(path)
    await writer.start()
    record = _record()
    record.data = {"messages": [{"role": "user", "content": "原始目标"}]}
    writer.emit(record)
    record.data["messages"][0]["content"] = "后来改过的目标"
    record.data["messages"].append({"role": "assistant", "content": "后续回复"})
    await writer.stop()

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["data"]["messages"] == [{"role": "user", "content": "原始目标"}]


async def test_write_failure_does_not_hang_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    writer = TraceWriter(tmp_path / "trace.jsonl")
    await writer.start()
    failing_file = MagicMock(wraps=writer._file)
    failing_file.write.side_effect = OSError("simulated disk full")
    monkeypatch.setattr(writer, "_file", failing_file)
    for _ in range(3):
        writer.emit(_record())

    await asyncio.wait_for(writer.stop(), timeout=1)
    assert isinstance(writer.error, OSError)
    assert "Trace write failed" in caplog.text
    writer.emit(_record())
    assert writer._queue.empty()
    assert failing_file.close.call_count == 1


async def test_invalid_trace_path_fails_during_start(tmp_path: Path) -> None:
    writer = TraceWriter(tmp_path)  # 路径是目录，不能当作文件打开
    with pytest.raises(OSError):
        await writer.start()
    assert writer.error is not None
    await asyncio.wait_for(writer.stop(), timeout=1)


async def test_emit_after_stop_is_ignored(tmp_path: Path) -> None:
    writer = TraceWriter(tmp_path / "trace.jsonl")
    await writer.start()
    writer.emit(_record())
    await writer.stop()
    writer.emit(_record())
    await asyncio.wait_for(writer.stop(), timeout=1)
    assert len((tmp_path / "trace.jsonl").read_text(encoding="utf-8").splitlines()) == 1


async def test_stop_without_records_closes_open_file(tmp_path: Path) -> None:
    writer = TraceWriter(tmp_path / "trace.jsonl")
    await writer.start()
    stream = writer._file
    await asyncio.wait_for(writer.stop(), timeout=1)
    assert stream is not None and stream.closed
    assert writer.error is None


async def test_unexpected_consumer_cancellation_does_not_hang_stop(tmp_path: Path) -> None:
    writer = TraceWriter(tmp_path / "trace.jsonl")
    await writer.start()
    stream = writer._file
    writer.emit(_record())
    writer.emit(_record())
    assert writer._task is not None
    writer._task.cancel()
    await asyncio.gather(writer._task, return_exceptions=True)
    assert writer.error is not None
    writer.emit(_record())
    await asyncio.wait_for(writer.stop(), timeout=1)
    assert stream is not None and stream.closed
