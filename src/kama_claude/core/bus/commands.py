from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Discriminator, Field

from kama_claude.core.bus.base import ProtocolModel
from kama_claude.core.session.model import SessionMode, SessionStatus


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


class SessionCreateCommand(ProtocolModel):
    type: Literal["session.create"] = "session.create"
    mode: SessionMode = "chat"
    title: str = ""


class SessionCreateResult(ProtocolModel):
    session_id: str
    status: SessionStatus


class SessionSendMessageCommand(ProtocolModel):
    type: Literal["session.send_message"] = "session.send_message"
    session_id: str
    content: str


class SessionSendMessageResult(ProtocolModel):
    run_id: str


class SessionGetHistoryCommand(ProtocolModel):
    type: Literal["session.get_history"] = "session.get_history"
    session_id: str


class SessionGetHistoryResult(ProtocolModel):
    messages: list[dict[str, Any]]
    status: SessionStatus


class SessionCloseCommand(ProtocolModel):
    type: Literal["session.close"] = "session.close"
    session_id: str


class SessionCloseResult(ProtocolModel):
    status: SessionStatus


class PermissionRespondCommand(ProtocolModel):
    type: Literal["permission.respond"] = "permission.respond"
    tool_use_id: str
    decision: Literal["allow_once", "always_allow", "deny_once", "always_deny"]


class PermissionRespondResult(ProtocolModel):
    ok: bool = True


class SessionCompactCommand(ProtocolModel):
    type: Literal["session.compact"] = "session.compact"
    session_id: str
    focus: str = ""


class SessionCompactResult(ProtocolModel):
    summary_tokens: int
    saved_tokens: int


# 根据 type 字段决定命令类型的判别联合
Command = Annotated[
    PingCommand
    | AgentRunCommand
    | EventSubscribeCommand
    | SessionCreateCommand
    | SessionSendMessageCommand
    | SessionGetHistoryCommand
    | SessionCloseCommand
    | PermissionRespondCommand
    | SessionCompactCommand,
    Discriminator("type"),
]
