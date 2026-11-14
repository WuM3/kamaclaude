from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from kama_claude.core.session.store import SessionStore
from kama_claude.core.tools.base import BaseTool, ToolResult


class NoteSaveParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    content: str


class NoteSaveTool(BaseTool):
    params_model = NoteSaveParams
    name = "note_save"
    description = (
        "Save a concise fact or decision to this session's notes. "
        "These notes are visible in future turns of the same session."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "content": {
                "type": "string",
                "description": "The durable fact or decision to remember.",
            },
        },
        "required": ["content"],
    }

    # 绑定当前 session 与 run，使工具调用能写入对应 notes.md
    def __init__(self, store: SessionStore, session_id: str, run_id: str) -> None:
        # Runner 创建工具时就填好这些值；store 是 Manager 传下来的同一个读写对象。
        # 后面 invoke() 收到的只有模型给出的 content，也能知道应写到哪个会话目录。
        self._store = store
        self._session_id = session_id
        self._run_id = run_id

    # 将非空 content 追加到 session notes.md
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        content = NoteSaveParams.model_validate(params).content.strip()
        if not content:
            return ToolResult(
                content="empty content",
                is_error=True,
                error_type="runtime_error",
            )
        # 单独写 notes.md；Runner 下一轮读回，不会在这里把它再次追加进当前 context.messages。
        self._store.append_note(self._session_id, content, self._run_id)
        # saved 先返回 invoke_tool，再返回 Loop，成为 tool_result；不会在这里发网络响应。
        return ToolResult(content="saved")
