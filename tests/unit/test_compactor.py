from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from kama_claude.core.compact.budget import estimate_request_tokens
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, UsageStats


def _stub_provider(summary: str = "## 1. Original Goal\nTest\n## 2. Completed Steps\n- done") -> Any:
    provider = MagicMock()
    provider.chat = AsyncMock(return_value=LlmResponse(
        stop_reason="end_turn",
        text=summary,
        usage=UsageStats(input_tokens=100, output_tokens=30),
    ))
    return provider


def _make_messages(n: int = 5) -> list[dict[str, Any]]:
    msgs = []
    for i in range(n):
        msgs.append({"role": "user", "content": f"user message {i} " + "x" * 200})
        msgs.append({"role": "assistant", "content": f"assistant reply {i} " + "y" * 200})
    return msgs


# 功能：验证 compact_messages 成功时 provider.chat 被调用一次且不传工具 schema
# 设计：stub provider 返回非空摘要，断言 chat 调用一次，tool_schemas=[]
async def test_compact_messages_calls_provider(tmp_path: Path) -> None:
    provider = _stub_provider()
    bus = EventBus()
    compactor = Compactor(bus, tmp_path, "sess-1")
    messages = _make_messages()

    result = await compactor.compact_messages(messages, provider)

    assert result is not None
    provider.chat.assert_called_once()
    call_kwargs = provider.chat.call_args
    assert call_kwargs.kwargs.get("tool_schemas") == [] or call_kwargs.args[1] == []


# 功能：验证 compact_messages 返回的摘要文本来自 provider 响应
# 设计：stub provider 返回固定摘要字符串，断言 result.summary_text 等于该字符串
async def test_compact_messages_returns_summary(tmp_path: Path) -> None:
    expected = "## 1. Original Goal\nDo X\n## 2. Completed\n- step one"
    provider = _stub_provider(summary=expected)
    bus = EventBus()
    compactor = Compactor(bus, tmp_path, "sess-1")

    result = await compactor.compact_messages(_make_messages(), provider)

    assert result is not None
    assert result.summary_text == expected


async def test_compact_summarizes_old_history_and_keeps_two_recent_turns(tmp_path: Path) -> None:
    provider = _stub_provider()
    bus = EventBus()
    compactor = Compactor(bus, tmp_path, "sess-1")
    ctx = ExecutionContext(run_id="r1", goal="test", max_steps=5)
    original = _make_messages()
    ctx.messages = original

    await compactor.compact(ctx, provider)

    assert len(ctx.messages) == 6
    assert ctx.messages[0]["role"] == "user"
    assert ctx.messages[1]["role"] == "assistant"
    assert ctx.messages[2:] == original[-4:]
    request = provider.chat.call_args.kwargs["messages"]
    assert "user message 2 " in str(request)
    assert "user message 3 " not in str(request)


async def test_compact_oversized_history_in_bounded_requests(tmp_path: Path) -> None:
    provider = _stub_provider(summary="Earlier checks completed.")
    provider.input_token_limit = 1_200
    compactor = Compactor(EventBus(), tmp_path, "sess-1")
    old = {"role": "user", "content": "历史材料" * 1_000}
    latest = {"role": "user", "content": [{"type": "text", "text": "只处理测试目录。"}]}

    result = await compactor.compact_messages([old, latest], provider)

    assert result is not None
    assert result.messages[-1] == latest
    assert provider.chat.call_count > 1
    for call in provider.chat.call_args_list:
        assert estimate_request_tokens(
            call.kwargs["messages"], system=call.kwargs["system"],
        ) <= provider.input_token_limit
    assert "Earlier checks completed." in str(provider.chat.call_args.kwargs["messages"])


async def test_compact_long_single_turn_keeps_goal_and_latest_tool_pair(tmp_path: Path) -> None:
    provider = _stub_provider(summary="Earlier checks completed.")
    context = ExecutionContext("run-1", "保持最新约束", 5)
    for invocation_id, content in (("older", "早期输出" * 300), ("latest", "近期结果")):
        context.add_assistant_message(
            [{"type": "tool_use", "id": invocation_id, "name": "read_file", "input": {}}]
        )
        context.add_tool_result(invocation_id, content)
    original = context.messages

    result = await Compactor(EventBus(), tmp_path, "sess-1").compact(context, provider)

    assert result is not None
    assert context.messages[2:] == [original[0], *original[-2:]]
    prompt = str(provider.chat.call_args.kwargs["messages"])
    assert "早期输出" in prompt and "近期结果" not in prompt


# 功能：验证 compact() 在 session 目录写入 summary_*.md 文件
# 设计：使用 tmp_path，调用 compact() 后检查目录内是否存在 summary_ 开头的文件
async def test_compact_writes_summary_file(tmp_path: Path) -> None:
    provider = _stub_provider()
    bus = EventBus()
    compactor = Compactor(bus, tmp_path, "sess-1")
    ctx = ExecutionContext(run_id="r1", goal="test", max_steps=5)
    ctx.messages = _make_messages()

    await compactor.compact(ctx, provider)

    summary_files = list(tmp_path.glob("summary_*.md"))
    assert len(summary_files) == 1


# 功能：验证 compact() 成功后发布 ContextCompactedEvent 事件
# 设计：订阅 EventBus，收集事件，断言收到类型为 context.compacted 的事件
async def test_compact_publishes_event(tmp_path: Path) -> None:
    provider = _stub_provider()
    bus = EventBus()
    received: list[Any] = []

    async def handler(event: Any) -> None:
        received.append(event)

    bus.subscribe(handler)
    compactor = Compactor(bus, tmp_path, "sess-1")
    ctx = ExecutionContext(run_id="r1", goal="test", max_steps=5)
    ctx.messages = _make_messages()

    await compactor.compact(ctx, provider)

    types = [getattr(e, "type", None) for e in received]
    assert "context.compacted" in types


# 功能：验证 provider 抛异常时 context.messages 保持不变
# 设计：stub provider.chat 抛 RuntimeError，断言 compact() 返回 None 且 messages 未被修改
async def test_compact_failure_preserves_context(tmp_path: Path) -> None:
    provider = MagicMock()
    provider.chat = AsyncMock(side_effect=RuntimeError("LLM error"))
    bus = EventBus()
    compactor = Compactor(bus, tmp_path, "sess-1")
    ctx = ExecutionContext(run_id="r1", goal="test", max_steps=5)
    original_messages = _make_messages()
    ctx.messages = list(original_messages)

    result = await compactor.compact(ctx, provider)

    assert result is None
    assert ctx.messages == original_messages
