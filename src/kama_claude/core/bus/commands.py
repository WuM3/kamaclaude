from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Discriminator, Field

from kama_claude.core.bus.base import ProtocolModel
from kama_claude.core.memory.model import ProjectMemory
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
    topics: list[str]  # fnmatch 模式，如 ["step.*", "tool.*"]
    scope: str = "global"  # "global" | "run:<run_id>"
    replay_from_run: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]+$")
    after_seq: int = Field(default=0, ge=0)  # 从该序号之后续传
    after_event_id: int = Field(default=0, ge=0)


class EventUnsubscribeCommand(ProtocolModel):
    type: Literal["event.unsubscribe"] = "event.unsubscribe"
    subscription_id: str


class EventUnsubscribeResult(ProtocolModel):
    removed: bool


class EventSubscribeResult(ProtocolModel):
    subscription_id: str
    replayed_count: int = 0


class SessionCreateCommand(ProtocolModel):
    type: Literal["session.create"] = "session.create"
    mode: SessionMode = "chat"
    title: str = ""
    project_dir: str | None = None


class SessionCreateResult(ProtocolModel):
    session_id: str
    status: SessionStatus


class SessionSendMessageCommand(ProtocolModel):
    type: Literal["session.send_message"] = "session.send_message"
    session_id: str
    content: str
    request_id: str | None = Field(default=None, min_length=1, max_length=200)


class SessionSendMessageResult(ProtocolModel):
    run_id: str


class SessionGetHistoryCommand(ProtocolModel):
    type: Literal["session.get_history"] = "session.get_history"
    session_id: str


class SessionGetHistoryResult(ProtocolModel):
    messages: list[dict[str, Any]]
    status: SessionStatus
    event_cursor: int = 0
    run_ids: list[str] = Field(default_factory=list)
    run_sequences: dict[str, int] = Field(default_factory=dict)
    pending_events: list[dict[str, Any]] = Field(default_factory=list)
    message_runs: list[str] = Field(default_factory=list)
    context_pct: float = 0.0
    subagents: list[dict[str, Any]] = Field(default_factory=list)


class SessionListCommand(ProtocolModel):
    type: Literal["session.list"] = "session.list"


class SessionListResult(ProtocolModel):
    sessions: list[dict[str, Any]]


class SessionOpenCommand(ProtocolModel):
    type: Literal["session.open"] = "session.open"
    session_id: str


class SessionOpenResult(ProtocolModel):
    session: dict[str, Any]


class RunListCommand(ProtocolModel):
    type: Literal["run.list"] = "run.list"
    session_id: str | None = None


class RunListResult(ProtocolModel):
    runs: list[dict[str, Any]]


class RunResumeCommand(ProtocolModel):
    type: Literal["run.resume"] = "run.resume"
    run_id: str
    decision: Literal["resume", "pause", "abandon", "replay"] = "resume"
    tool_use_id: str | None = None
    session_id: str | None = None


class RunResumeResult(ProtocolModel):
    run_id: str
    status: str


class SessionCloseCommand(ProtocolModel):
    type: Literal["session.close"] = "session.close"
    session_id: str


class SessionCloseResult(ProtocolModel):
    status: SessionStatus


class PermissionRespondCommand(ProtocolModel):
    type: Literal["permission.respond"] = "permission.respond"
    tool_use_id: str
    decision: Literal["allow_once", "always_allow", "deny_once", "always_deny"]
    session_id: str | None = None


class PermissionRespondResult(ProtocolModel):
    ok: bool = True


class SessionCompactCommand(ProtocolModel):
    type: Literal["session.compact"] = "session.compact"
    session_id: str
    focus: str = ""


class SessionCompactResult(ProtocolModel):
    summary_tokens: int
    saved_tokens: int


class MemorySetCommand(ProtocolModel):
    type: Literal["memory.set"] = "memory.set"
    session_id: str
    key: str
    content: str


class MemorySetResult(ProtocolModel):
    memory: ProjectMemory


class MemoryListCommand(ProtocolModel):
    type: Literal["memory.list"] = "memory.list"
    session_id: str
    offset: int = Field(default=0, ge=0)


class MemoryListResult(ProtocolModel):
    memories: list[ProjectMemory]
    next_offset: int | None = None


class MemoryForgetCommand(ProtocolModel):
    type: Literal["memory.forget"] = "memory.forget"
    session_id: str
    key: str


class MemoryForgetResult(ProtocolModel):
    deleted: bool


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
    | SessionCompactCommand
    | EventUnsubscribeCommand
    | SessionListCommand
    | SessionOpenCommand
    | MemorySetCommand
    | MemoryListCommand
    | MemoryForgetCommand
    | RunListCommand
    | RunResumeCommand,
    # S8 session/recovery operations share the same validated wire models.
    Discriminator("type"),
]
