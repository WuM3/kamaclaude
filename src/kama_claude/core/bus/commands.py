from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Discriminator, Field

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
    replay_from_run: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]+$")
    after_seq: int = Field(default=0, ge=0)  # 从该序号之后续传


class EventSubscribeResult(ProtocolModel):
    subscription_id: str
    replayed_count: int = 0


# 根据 type 字段决定命令类型的判别联合
Command = Annotated[
    PingCommand
    | AgentRunCommand
    | EventSubscribeCommand,
    Discriminator("type"),
]
