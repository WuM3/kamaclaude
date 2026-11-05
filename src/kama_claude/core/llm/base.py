from __future__ import annotations

from typing import Protocol

from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse

DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful AI assistant. "
    "Use the available tools to complete the user's goal. "
    "For a multi-step goal, use task_create to keep a small plan, including blocked_by "
    "dependencies when later work needs earlier results. Use task_list or task_get to "
    "check the plan. Start only tasks with no unfinished dependencies: mark them "
    "in_progress before doing the work, and completed only after checking the result. "
    "If a tool fails, inspect its error and adjust the plan instead of claiming success. "
    "Simple goals may be completed directly without creating tasks. "
    "When the goal is fully achieved, respond with a final answer and do not call any more tools."
)


class LLMProvider(Protocol):
    # 流式调用 LLM 并发布进度事件，返回完整响应
    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse: ...
