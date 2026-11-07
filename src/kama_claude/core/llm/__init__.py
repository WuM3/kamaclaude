from typing import TYPE_CHECKING, Any

from kama_claude.core.llm.base import LLMProvider
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats

if TYPE_CHECKING:
    from kama_claude.core.llm.provider import AnthropicProvider

__all__ = ["AnthropicProvider", "LLMProvider", "LlmResponse", "ToolCallBlock", "UsageStats"]


# 到调用方真正取 Provider 时才导入实现，ping 和 IPC 启动无需加载整个模型 SDK。
def __getattr__(name: str) -> Any:
    if name == "AnthropicProvider":
        from kama_claude.core.llm.provider import AnthropicProvider

        return AnthropicProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
