from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel

if TYPE_CHECKING:
    from kama_claude.core.persistence.journal import RunJournal

from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.tools.base import BaseTool, ToolResult


class ToolCallConflictError(ValueError):
    """同一 run 中，一个 tool_use_id 被用于不同的调用。"""


@dataclass
class _Invocation:
    tool_name: str
    params: dict[str, object]
    task: asyncio.Task[ToolResult]


class ToolRegistry:
    def __init__(self, *, journal: RunJournal | None = None) -> None:
        self._tools: dict[str, BaseTool] = {}
        self._invocations: dict[tuple[str, str], _Invocation] = {}
        # 这里只保存 Runner 传来的对象；Loop 用它保存本 Run 做到哪，模型不能把它当工具调用。
        self.journal = journal
        self.result_events: dict[str, list[BaseModel]] = {}

    # Runner 每轮新建 Registry；(run_id, tool_use_id) 是本轮工具调用的幂等键。
    # 同一个请求重复进入时，共用正在执行的 Task 或已完成结果，不再次审批、写文件或创建任务。
    # 本方法只负责进程内保护；跨重启的状态和结果由 invoke_tool 调用 journal.previous 核对。
    async def invoke_once(
        self,
        run_id: str,
        tool_call: ToolCallBlock,
        invoke: Callable[[], Awaitable[ToolResult]],
    ) -> ToolResult:
        key = (run_id, tool_call.id)
        previous = self._invocations.get(key)
        if previous is None:

            async def execute() -> ToolResult:
                return await invoke()

            previous = _Invocation(
                tool_name=tool_call.name,
                params=deepcopy(tool_call.input),
                task=asyncio.create_task(execute()),
            )
            self._invocations[key] = previous
        elif previous.tool_name != tool_call.name or previous.params != tool_call.input:
            raise ToolCallConflictError(
                f"tool_use_id {tool_call.id!r} was already used with different arguments"
            )
        return await previous.task

    # 注册工具；同名覆盖
    def register(self, tool: BaseTool) -> None:
        # Runner 传进来的是已经创建好的工具对象，连同它保存的 TaskManager 一起保留。
        # 例如 self._tools["task_create"] = 那个 TaskCreateTool 对象；这里只保存，不执行。
        self._tools[tool.name] = tool

    # 按名称查找工具，不存在返回 None
    def get(self, name: str) -> BaseTool | None:
        # invoke_tool 调到这里时，name 来自模型请求中的工具名。
        # name="task_create" 就取回之前登记的同一个 TaskCreateTool；这里不会重新创建它。
        # 返回后，invoke_tool 会调用这个对象的 invoke()，实际进入 task_create.py。
        return self._tools.get(name)

    # 返回所有工具的 Anthropic 格式 schema 列表
    def tool_schemas(self) -> list[dict[str, object]]:
        # 发给模型的是名字、说明和参数格式；Python 工具对象仍保存在 Core 的 _tools 中。
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.input_schema,
            }
            for tool in self._tools.values()
        ]
