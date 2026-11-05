from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar

from pydantic import BaseModel


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    # "runtime_error" | "timeout" | "schema_error" | "permission_denied"
    error_type: str | None = None


class BaseTool(ABC):
    name: str
    description: str
    input_schema: dict[str, object]
    params_model: ClassVar[type[BaseModel] | None] = None

    # 执行工具调用，返回结果或错误
    # 这里约定“每个工具都要实现 invoke”。调用时会进入实际工具类的方法：
    # Registry 取到 TaskCreateTool 对象，就执行 task_create.py 的 TaskCreateTool.invoke。
    @abstractmethod
    async def invoke(self, params: dict[str, object]) -> ToolResult: ...
