from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anthropic
import httpx
import pytest

from kama_claude.core.compact.budget import truncate_tool_results
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.config import get_config
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm import provider as provider_module
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.llm.types import LlmResponse
from kama_claude.core.session import store as store_module
from kama_claude.core.session.store import SessionStore
from kama_claude.tui.app import KamaTuiApp, LLMStreamBlock
from tests.unit.test_llm_provider import FakeStream, _make_final


# 功能：截断以字符计数，并且后续修改返回的深层结构不会污染原始消息
# 设计：用中文工具输出及嵌套工具参数验证副本隔离，覆盖实际会话持久化所依赖的不变式
def test_budget_copies_nested_messages_and_counts_characters() -> None:
    messages = [
        {"role": "assistant", "content": [{"type": "tool_use", "input": {"path": "a"}}]},
        {"role": "user", "content": [{"type": "tool_result", "content": "中文输出" * 100}]},
    ]
    original = copy.deepcopy(messages)
    result = truncate_tool_results(messages, limit=100, keep=30)
    assert result[1]["content"][0]["content"].startswith(("中文输出" * 100)[:30])
    assert "370 chars omitted" in result[1]["content"][0]["content"]
    result[0]["content"][0]["input"]["path"] = "changed"
    assert messages == original


# 功能：TOML 的压缩参数能被环境变量覆盖，非法的保留长度组合会提前报错
# 设计：通过真实 get_config 读取临时配置，避免只验证一个没有接入运行时的配置对象
def test_compaction_config_environment_and_cross_field_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.toml"
    path.write_text('[compaction]\nauto_threshold=0.8\ntool_result_limit=100\ntool_result_keep=40\n', encoding="utf-8")
    monkeypatch.setenv("KAMA_CONFIG", str(path))
    monkeypatch.setenv("KAMA_COMPACT_TOOL_KEEP", "20")
    config = get_config().compaction
    assert (config.auto_threshold, config.tool_result_limit, config.tool_result_keep) == (0.8, 100, 20)
    monkeypatch.setenv("KAMA_COMPACT_TOOL_KEEP", "101")
    with pytest.raises(SystemExit, match="tool_result_keep"):
        get_config()


# 功能：手动压缩替换失败时原始 thread 不变；连续成功压缩的备份也不会互相覆盖
# 设计：只使最终 os.replace 失败，覆盖已写完临时文件和备份后发生故障的最危险时刻
def test_compact_store_atomic_failure_and_unique_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SessionStore(tmp_path)
    store.append_message("s", "user", "完整原文" * 100)
    path = store.session_dir("s") / "thread.jsonl"
    original = path.read_bytes()
    summary = [{"role": "user", "content": "summary"}, {"role": "assistant", "content": "ack"}]
    with monkeypatch.context() as patch:
        patch.setattr(store_module.os, "replace", MagicMock(side_effect=OSError("disk failure")))
        with pytest.raises(OSError, match="disk failure"):
            store.write_compacted("s", summary)
    assert path.read_bytes() == original
    assert not list(path.parent.glob("*.tmp"))
    store.write_compacted("s", summary)
    store.write_compacted("s", summary)
    backups = list(path.parent.glob("thread_*.jsonl.bak"))
    assert len(backups) == 3 and any(p.read_bytes() == original for p in backups)
    assert store.read_messages("s") == summary


@pytest.mark.parametrize("text", ["", "扩写" * 1_000])
# 功能：空摘要或比原历史更长的摘要不会替换原始消息
# 设计：对真实 Compactor 注入无益的模型响应，确认返回 None 且不会写 summary 文件
async def test_non_beneficial_compaction_keeps_history(tmp_path: Path, text: str) -> None:
    provider = MagicMock(chat=AsyncMock(return_value=LlmResponse(stop_reason="end_turn", text=text)))
    messages = [{"role": "user", "content": "原始目标"}]
    assert await Compactor(EventBus(), tmp_path, "s").compact_messages(messages, provider) is None
    assert messages == [{"role": "user", "content": "原始目标"}]
    assert not list(tmp_path.glob("summary_*.md"))


@pytest.mark.parametrize("sdk_wrapped", [False, True])
@pytest.mark.parametrize("with_tasks", [False, True])
# 功能：原始网络错误及 SDK 包装错误均可恢复流，TUI 显示重试后的完整结果，水位不越界
# 设计：首条流在片段后中断，第二条流成功，将真实 Provider 的事件直接送入真实 TUI 渲染器
async def test_stream_retry_resets_partial_text(
    monkeypatch: pytest.MonkeyPatch, sdk_wrapped: bool, with_tasks: bool,
) -> None:
    error = (
        anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
        if sdk_wrapped else httpx.ReadError("dropped")
    )

    class Dropped(FakeStream):
        @property
        # 先交付一个片段，再模拟流式连接中断
        def text_stream(self):
            # 在异步迭代过程中抛异常，覆盖已经显示了部分文字的重试路径
            async def generate():
                yield "失败片段"
                raise error
            return generate()

    final = _make_final(input_tokens=400_000)
    client = MagicMock()
    client.messages.stream.side_effect = [Dropped([], final), FakeStream(["完整", "回复"], final)]
    monkeypatch.setattr(provider_module, "_RETRY_BACKOFF_S", (0, 0, 0))
    app = KamaTuiApp("127.0.0.1", 0)
    blocks = []
    app._append = blocks.append
    events = []

    # 收集实际发布的事件并同步驱动界面的回复块
    async def receive(event):
        events.append(event)
        app._handle_event(event.model_dump())

    bus = EventBus()
    bus.subscribe(receive)
    tools = [{"name": name, "input_schema": {"type": "object"}}
             for name in ("task_create", "task_update")] if with_tasks else []
    response = await AnthropicProvider("test-model", client).chat([], tools, bus, "r", step=1)
    streams = [block for block in blocks if isinstance(block, LLMStreamBlock)]
    assert response.text == "完整回复" and len(streams) == 1
    assert streams[0]._text == "完整回复"
    assert [event.type for event in events].count("llm.stream_reset") == 1
    assert response.usage is not None and response.usage.context_pct == 1.0
    for call in client.messages.stream.call_args_list:
        assert ("task_create" in call.kwargs["system"][0]["text"]) == with_tasks


# 功能：用户取消模型等待时不会被当作网络错误继续重试
# 设计：在流中直接取消，确认取消信号向调用者传播，且客户端只被请求一次
async def test_stream_cancellation_is_not_retried() -> None:
    client = MagicMock()
    client.messages.stream.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await AnthropicProvider("test-model", client).chat([], [], EventBus(), "r")
    assert client.messages.stream.call_count == 1
