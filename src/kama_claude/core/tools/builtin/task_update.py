from __future__ import annotations

import json

from kama_claude.core.task.manager import TaskManager
from kama_claude.core.task.model import TaskStatus
from kama_claude.core.tools.base import BaseTool, ToolResult


class TaskUpdateTool(BaseTool):
    name = "task_update"
    description = (
        "Update a task's status or dependency list. "
        "Set status to 'in_progress' when starting work on a task, "
        "'completed' when finished (automatically clears it from other tasks' blocked_by). "
        "Unfinished dependencies prevent starting or completing a task. "
        "Dependencies must exist and cannot refer to this task or form a cycle. "
        "Returns the updated task as JSON."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "task_id": {
                "type": "integer",
                "description": "ID of the task to update.",
            },
            "status": {
                "type": "string",
                "enum": ["pending", "in_progress", "completed"],
                "description": "New status for the task.",
            },
            "add_blocked_by": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Task IDs to add to blocked_by.",
            },
            "remove_blocked_by": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Task IDs to remove from blocked_by.",
            },
        },
        "required": ["task_id"],
    }

    # 持有 TaskManager 实例，供 invoke 调用
    def __init__(self, task_manager: TaskManager) -> None:
        self._manager = task_manager

    # 更新任务并返回 JSON 字符串
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        # 获取任务ID，统一转换为整数
        task_id = int(str(params["task_id"]))
        # 获取要更新的任务状态，未提供时为 None；status 改为 in_progress
        status: TaskStatus | None = params.get("status")  # type: ignore[assignment]
        # 获取需要新增的依赖任务列表，未提供时使用空列表
        raw_add: list[object] = list(params.get("add_blocked_by") or [])  # type: ignore[call-overload]
        # 获取需要移除的依赖任务列表
        raw_rem: list[object] = list(params.get("remove_blocked_by") or [])  # type: ignore[call-overload]
        # 将新增依赖任务的ID统一转换为整数
        add_blocked = [int(str(x)) for x in raw_add]
        # 将移除依赖任务的ID统一转换为整数
        remove_blocked = [int(str(x)) for x in raw_rem]
        try:
            # 调用任务管理器，更新任务状态和依赖关系
            task = self._manager.update(
                task_id,
                status=status,
                add_blocked_by=add_blocked or None,
                remove_blocked_by=remove_blocked or None,
            )
            # 将更新后的任务转换为字典，再序列化为JSON字符串返回
            return ToolResult(content=json.dumps(task.to_dict(), ensure_ascii=False))
        except ValueError as exc:
            # 如果更新失败，返回错误信息，并标记为工具执行错误
            return ToolResult(content=str(exc), is_error=True, error_type="runtime_error")