from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kama_claude.core.bus.events import StepFinishedEvent, StepStartedEvent
from kama_claude.core.compact.budget import truncate_tool_results
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT, LLMProvider
from kama_claude.core.tools.invocation import invoke_tool
from kama_claude.core.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from kama_claude.core.compact.compactor import Compactor
    from kama_claude.core.permissions.manager import PermissionManager

logger = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class AgentLoop:
    # 初始化循环所需的三个依赖：LLM provider、工具注册表、事件总线
    def __init__(
        self,
        provider: LLMProvider,
        registry: ToolRegistry,
        bus: EventBus,
        *,
        on_messages: Callable[[list[dict[str, Any]]], None] | None = None,
        permission_manager: PermissionManager | None = None,
        session_id: str = "",
        permission_namespace: str = "",
        compactor: Compactor | None = None,
        compact_threshold: float = 0.0,
        tool_result_limit: int = 8_000,
        tool_result_keep: int = 4_000,
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._bus = bus
        self._on_messages = on_messages
        self._permission_manager = permission_manager
        self._session_id = session_id
        self._permission_namespace = permission_namespace
        self._compactor = compactor
        self._compact_threshold = compact_threshold
        self._tool_result_limit = tool_result_limit
        self._tool_result_keep = tool_result_keep

    # 在消息形成时写入会话；没有 Session 的 Runner 没有此回调。
    def _persist_messages(self, messages: list[dict[str, Any]]) -> None:
        if self._on_messages is not None and messages:
            # 此函数来自 Runner 中的 partial，最终调用 SessionStore.append_messages。
            # 只传本次新消息，不把已经恢复的旧历史重复写进 thread.jsonl。
            self._on_messages(messages)

    # 驱动 plan→act→observe 循环直到上下文终止；CancelledError 向上传播
    async def run(self, context: ExecutionContext) -> None:
        # Runner 传父 Context，SpawnAgentTool._run_child 传子 Context；同一个方法可运行不同对象。
        # 以下 context 始终是这次调用收到的对象，不因当前在等待一个子任务就自动变成子 Context。
        while not context.is_done():
            context.step += 1
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

            try:
                # 等模型返回完整响应；等待网络时，事件循环仍可处理其他任务。
                try:
                    # _provider 来自 Runner：默认是真实 AnthropicProvider，启用 Trace 时
                    # 外层是 TracingProvider，它再调用内部的真实 Provider。接口名不等于实现名。
                    response = await self._provider.chat(
                        messages=truncate_tool_results(
                            context.messages, limit=self._tool_result_limit,
                            keep=self._tool_result_keep,
                        ),
                        # 发给模型的是工具的名字、说明和参数格式，Python 工具对象留在 Core。
                        tool_schemas=self._registry.tool_schemas(),
                        bus=self._bus,
                        run_id=context.run_id,
                        step=context.step,
                        system=context.system_prompt(DEFAULT_SYSTEM_PROMPT),
                    )
                except Exception as exc:
                    logger.error("LLM request failed: %s", exc)
                    context.mark_failed("llm_error")
                    break

                # 先保存模型发出的工具请求，后面的工具结果才能与请求对应。

                # 把请求放进上下文
                blocks: list[dict[str, object]] = list(response.thinking_blocks)
                if response.text:
                    blocks.append({"type": "text", "text": response.text})
                for tc in response.tool_calls:
                    blocks.append(
                        {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                    )
                context.add_assistant_message(blocks)
                # 完整响应一返回就落盘；此时若有 tool_use，模型只是提出要求，还没有执行工具。
                self._persist_messages([context.messages[-1]])

                # 工具在本进程执行；错误也作为结果写回，让模型有机会调整策略。
                if response.stop_reason == "tool_use":
                    # 记住工具结果从 messages 的哪个位置开始，后面只写这段新增消息。
                    result_start = len(context.messages)
                    try:
                        # 同一响应里的工具依次 await 执行，中间不会再次调用模型。
                        for tc in response.tool_calls:
                            # tc 是模型提出的工具请求数据。例如 name="task_create"，
                            # input={"subject": "读取样例数字"}；模型此时只提出了要求。
                            # 把请求和 Runner 准备好的工具名录交给 invoke_tool，进入 invocation.py。
                            # 校验参数、限时调用工具并发布事件；普通工具错误转为结果，取消继续传播。
                            # 若当前是父 Loop 且 tc.name="spawn_agent"，本行等待创建子任务的工具返回。
                            result = await invoke_tool(
                                self._registry, tc, self._bus, context.run_id,
                                permission_manager=self._permission_manager,
                                session_id=self._session_id,
                                permission_namespace=self._permission_namespace,
                            )
                            # 工具完成后返回到这里；result 是 ToolResult，content 是结果文字。
                            # task_create 成功时，content 是任务 JSON 字符串，含新任务的编号。
                            # 将它与 tc.id 对上并追加到 messages，下一轮模型才知道创建结果。
                            # spawn_agent 前台：content 来自 child_context.result，但这里 context 仍是父对象。
                            # spawn_agent 后台：content 先是启动信息/run_id；本次加入父 messages 的还不是子结论。
                            context.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    finally:
                        # 同一步的多个结果仍是一条 user 消息。取消时也保存已完成的结果；
                        # 下次恢复由 Store 跳过未完整配对的工具交互。
                        self._persist_messages(context.messages[result_start:])

                elif response.stop_reason == "max_tokens" and response.tool_calls:
                    result_start = len(context.messages)
                    for tc in response.tool_calls:
                        context.add_tool_result(
                            tc.id, "Output token limit reached; retry this tool in smaller steps.",
                            is_error=True,
                        )
                    self._persist_messages(context.messages[result_start:])

                # 同一轮既完成目标又到达上限时，以完成目标为准。
                if response.stop_reason == "end_turn":
                    # 子 Loop 调到这里时写的是子 result；随后 SpawnAgentTool 才把它包装并交回父 Loop。
                    context.result = response.text or ""
                    context.mark_success()
                elif context.step >= context.max_steps:
                    context.mark_failed("exceeded_max_steps")

                # 全部工具结果已经追加并落盘之后，才可用摘要替换本轮内存历史。
                if (
                    not context.is_done() and response.stop_reason == "tool_use"
                    and self._compactor is not None and self._compact_threshold > 0
                    and response.usage is not None
                    and response.usage.context_pct >= self._compact_threshold
                ):
                    await self._compactor.compact(context, self._provider)
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            finally:
                # 正常完成、模型异常、取消或其他异常，都先结束本轮事件。
                await self._bus.publish(
                    StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
                )
