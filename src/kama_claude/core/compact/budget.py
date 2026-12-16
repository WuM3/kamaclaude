from __future__ import annotations

import json
from copy import deepcopy
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kama_claude.core.llm.base import LLMProvider

TOOL_RESULT_LIMIT = 8_000
TOOL_RESULT_KEEP = 4_000
DEFAULT_CONTEXT_WINDOW = 200_000
MAX_OUTPUT_TOKENS = 8_192


class ContextBudgetExceeded(RuntimeError):
    reason = "context_budget_exceeded"


class RunBudgetExceeded(ContextBudgetExceeded):
    reason = "run_token_budget_exceeded"


def input_token_limit(provider: LLMProvider) -> int:
    limit = getattr(provider, "input_token_limit", None)
    if type(limit) is int and limit > 0:
        return limit
    return DEFAULT_CONTEXT_WINDOW - MAX_OUTPUT_TOKENS


def estimate_tokens(text: str) -> int:
    # UTF-8 bytes allow more room for Chinese and code than a character-count heuristic.
    return (len(text.encode("utf-8")) + 2) // 3


def estimate_request_tokens(
    messages: list[dict[str, Any]],
    *,
    system: str = "",
    tools: list[dict[str, object]] | None = None,
) -> int:
    payload = json.dumps(
        {"system": system, "tools": tools or [], "messages": messages},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return estimate_tokens(payload) + 32 + len(messages) * 4 + len(tools or []) * 8


def user_prompt_positions(messages: list[dict[str, Any]]) -> list[int]:
    # The tool protocol also uses the user role for tool_result messages.
    positions: list[int] = []
    for index, message in enumerate(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str) or (
            isinstance(content, list)
            and content
            and all(
                isinstance(block, dict) and block.get("type") != "tool_result"
                for block in content
            )
        ):
            positions.append(index)
    return positions


# 对消息列表中超长的 tool_result 内容做内存截断，返回处理后的新列表
def truncate_tool_results(
    messages: list[dict[str, Any]],
    limit: int = TOOL_RESULT_LIMIT,
    keep: int = TOOL_RESULT_KEEP,
) -> list[dict[str, Any]]:
    if type(limit) is not int or type(keep) is not int or not (0 < keep <= limit):
        raise ValueError("tool_result_keep must be positive and <= tool_result_limit")
    result = []
    for msg in deepcopy(messages):
        if msg.get("role") != "user":
            result.append(msg)
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue
        new_blocks = []
        for block in content:
            if block.get("type") == "tool_result" and isinstance(block.get("content"), str):
                text = block["content"]
                if len(text) > limit:
                    omitted = len(text) - keep
                    block = dict(block)
                    block["content"] = (
                        text[:keep]
                        + f"\n[... {omitted} chars omitted. Full output in run events.]"
                    )
            new_blocks.append(block)
        result.append({**msg, "content": new_blocks})
    return result
