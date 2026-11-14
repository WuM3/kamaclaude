from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

# active：刚创建；running：正在处理一条消息；waiting_for_input：本轮结束；closed：已关闭。
# 这是会话状态；Run 自己另有 success/failed 等执行结果，两者不能互相替代。
SessionStatus = Literal["active", "running", "waiting_for_input", "closed", "interrupted", "paused"]
SessionMode = Literal["one_shot", "chat"]


class Session(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", validate_assignment=True)

    id: str
    mode: SessionMode
    status: SessionStatus
    title: str
    created_at: str
    updated_at: str
    run_ids: list[str] = Field(default_factory=list)
    project_dir: str = Field(default_factory=lambda: str(Path.cwd()))

    # 将 Session 转为可写入 meta.json 的普通 dict
    def to_dict(self) -> dict[str, Any]:
        return self.model_dump()

    # 从 meta.json 的 dict 还原 Session 对象
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Session:
        return cls.model_validate(data)
