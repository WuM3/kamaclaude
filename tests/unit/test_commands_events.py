from __future__ import annotations

import pytest
from pydantic import ValidationError

from kama_claude.core.bus.commands import PingCommand, PongResult
from kama_claude.core.bus.events import CoreStartedEvent, RunStartedEvent


def test_ping_command_roundtrip() -> None:
    cmd = PingCommand(client="cli/0.0.1")
    cmd2 = PingCommand.model_validate_json(cmd.model_dump_json())
    assert cmd2.client == "cli/0.0.1"
    assert cmd2.type == "core.ping"


def test_ping_command_default_type() -> None:
    cmd = PingCommand(client="x")
    assert cmd.type == "core.ping"


def test_ping_command_missing_client_raises() -> None:
    with pytest.raises(ValidationError):
        PingCommand.model_validate({})


@pytest.mark.parametrize("uptime_ms", ["42", 42.0, True])
# 严格模式拒绝将字符串、浮点数或布尔值隐式转换为运行毫秒数
def test_pong_rejects_coerced_uptime(uptime_ms: object) -> None:
    with pytest.raises(ValidationError):
        PongResult.model_validate(
            {"server_version": "0.0.1", "uptime_ms": uptime_ms, "received_at": "now"}
        )


def test_pong_result_roundtrip() -> None:
    pong = PongResult(server_version="0.0.1", uptime_ms=42, received_at="2026-05-11T00:00:00Z")
    pong2 = PongResult.model_validate(pong.model_dump())
    assert pong2.server_version == "0.0.1"
    assert pong2.uptime_ms == 42


def test_core_started_event_roundtrip() -> None:
    evt = CoreStartedEvent(listen_addr="127.0.0.1:7437", version="0.0.1")
    evt2 = CoreStartedEvent.model_validate_json(evt.model_dump_json())
    assert evt2.listen_addr == "127.0.0.1:7437"
    assert evt2.type == "core.started"


@pytest.mark.parametrize("extra", [{"goal": 123}, {"unknown": True}])
# 功能：新增的 S1 事件保持 S0 的严格类型校验及未知字段拒绝规则
# 设计：分别注入错误类型和额外字段，防止自动合并退回宽松模型
def test_run_event_preserves_strict_validation(extra: dict[str, object]) -> None:
    payload = {"run_id": "run-1", "goal": "read README", "ts": "now", **extra}
    with pytest.raises(ValidationError):
        RunStartedEvent.model_validate(payload)
