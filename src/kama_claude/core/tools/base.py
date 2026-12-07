from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from pydantic import BaseModel

RETIRED_NOTE_TOOL = "note_save"


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    # "runtime_error" | "timeout" | "schema_error" | "permission_denied" | "rate_limited"
    error_type: str | None = None
    outcome_unknown: bool = False


class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]
    params_model: ClassVar[type[BaseModel] | None] = None
    # 只有重复执行不会增加副作用的工具才设为 True；Bash 和创建任务默认不重试。
    # 错误类型表示“为什么失败”，这个声明表示“失败后能不能放心再做一次”。
    retry_safe: ClassVar[bool] = False
    # Crash recovery is stricter than ordinary retry: overwriting a file is still a side effect.
    recovery_safe: ClassVar[bool] = False
    # None 使用普通工具的 120 秒；多轮子任务可声明更长的执行时限。
    execution_timeout_s: float | None = None

    # 执行工具调用，返回结果或错误
    # 这里约定“每个工具都要实现 invoke”。调用时会进入实际工具类的方法：
    # Registry 取到 TaskCreateTool 对象，就执行 task_create.py 的 TaskCreateTool.invoke。
    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...
