from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    error_type: str | None = None  # "runtime_error" | "timeout" | "schema_error"


class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]

    # 执行工具调用，返回结果或错误
    # 这里约定“每个工具都要实现 invoke”。调用时会进入实际工具类的方法：
    # Registry 取到 TaskCreateTool 对象，就执行 task_create.py 的 TaskCreateTool.invoke。
    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...
