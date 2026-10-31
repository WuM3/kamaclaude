from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Discriminator

from kama_claude.core.bus.base import ProtocolModel


class PingCommand(ProtocolModel):
    type: Literal["core.ping"] = "core.ping"
    client: str


class PongResult(ProtocolModel):
    server_version: str
    uptime_ms: int
    received_at: str  # ISO 8601


class AgentRunCommand(ProtocolModel):
    type: Literal["agent.run"] = "agent.run"
    goal: str


class AgentRunResult(ProtocolModel):
    run_id: str


class EventSubscribeCommand(ProtocolModel):
    type: Literal["event.subscribe"] = "event.subscribe"
    topics: list[str]          # fnmatch 模式，如 ["step.*", "tool.*"]
    scope: str = "global"      # "global" | "run:<run_id>"
    replay_from_run: str | None = None  # 设置则先从 events.jsonl 回放历史再接实时流


class EventSubscribeResult(ProtocolModel):
    subscription_id: str
    replayed_count: int = 0


# 根据 type 字段决定命令类型的判别联合
Command = Annotated[
    PingCommand | AgentRunCommand | EventSubscribeCommand,
    Discriminator("type"),
]
