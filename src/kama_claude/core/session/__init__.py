from __future__ import annotations

from typing import TYPE_CHECKING

from kama_claude.core.session.model import Session, SessionMode, SessionStatus
from kama_claude.core.session.store import MessageContent, SessionStore

if TYPE_CHECKING:
    from kama_claude.core.session.manager import SessionManager

__all__ = [
    "MessageContent",
    "Session",
    "SessionManager",
    "SessionMode",
    "SessionStatus",
    "SessionStore",
]


def __getattr__(name: str) -> type[SessionManager]:
    # 协议模型只需要 Session 的数据类型；到真正使用管理器时再导入，避免绕回 EventBus。
    if name == "SessionManager":
        from kama_claude.core.session.manager import SessionManager

        return SessionManager
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
