from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, Field

from kama_claude.core.task.manager import TaskManager
from kama_claude.core.tools.base import BaseTool, ToolResult


class TaskCreateParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    subject: str
    description: str = ""
    blocked_by: list[int] = Field(default_factory=list)


class TaskCreateTool(BaseTool):
    params_model = TaskCreateParams
    name = "task_create"
    description = (
        "Create a new task to track a unit of work. "
        "Use this to break down a complex goal into smaller, trackable steps. "
        "Returns the created task as JSON."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "subject": {
                "type": "string",
                "description": "Short title for the task.",
            },
            "description": {
                "type": "string",
                "description": "Optional longer description of what needs to be done.",
            },
            "blocked_by": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "IDs of tasks that must be completed before this one.",
            },
        },
        "required": ["subject"],
    }

    # 持有 TaskManager 实例，供 invoke 调用
    def __init__(self, task_manager: TaskManager) -> None:
        # Runner 创建 TaskCreateTool(task_manager) 时就执行这里，早于模型请求工具。
        # self 是这个工具对象；self._manager 保存传进来的同一个管理器，留给后面调用。
        self._manager = task_manager

    # 创建任务并返回 JSON 字符串
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        # 从 invocation.py 的 tool.invoke(...) 进入这里。
        # 例如 params={"subject": "读取样例数字"}；取出标题，其余可选参数使用默认值。
        p = TaskCreateParams.model_validate(params)
        try:
            # self._manager 就是 __init__ 中保存的对象；现在直接调用它的 create 方法。
            # 下一站是 task/manager.py：检查依赖、创建任务数据、写 JSON 文件，然后返回。
            # create 是同步方法，保存结束才回到这里；task 是任务卡数据，不是 asyncio Task。
            task = self._manager.create(p.subject, p.description, p.blocked_by)
            # 此时文件已由管理器保存。这里将返回的 Task 对象转成 dict，再转 JSON 字符串。
            # ToolResult 是统一的结果包装；它先返回 invoke_tool，随后由 invoke_tool 返回 Loop。
            return ToolResult(content=json.dumps(task.to_dict(), ensure_ascii=False))
        except ValueError as exc:
            return ToolResult(content=str(exc), is_error=True, error_type="runtime_error")
