from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from kama_claude.core.bus.events import StepFinishedEvent, StepStartedEvent
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import LLMProvider
from kama_claude.core.tools.invocation import invoke_tool
from kama_claude.core.tools.registry import ToolRegistry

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
    ) -> None:
        self._provider = provider
        self._registry = registry
        self._bus = bus

    # 驱动 plan→act→observe 循环直到上下文终止；CancelledError 向上传播
    async def run(self, context: ExecutionContext) -> None:
        while not context.is_done():
            context.step += 1
            await self._bus.publish(
                StepStartedEvent(run_id=context.run_id, step=context.step, ts=_now())
            )

            try:
                # 等模型返回完整响应；等待网络时，事件循环仍可处理其他任务。
                try:
                    response = await self._provider.chat(
                        messages=context.messages,
                        tool_schemas=self._registry.tool_schemas(),
                        bus=self._bus,
                        run_id=context.run_id,
                        step=context.step,
                    )
                except Exception as exc:
                    logger.error("LLM request failed: %s", exc)
                    context.mark_failed("llm_error")
                    break

                # 先保存模型发出的工具请求，后面的工具结果才能与请求对应。
                blocks: list[dict[str, object]] = []
                if response.text:
                    blocks.append({"type": "text", "text": response.text})
                for tc in response.tool_calls:
                    blocks.append(
                        {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                    )
                context.add_assistant_message(blocks)

                # 工具在本进程执行；错误也作为结果写回，让模型有机会调整策略。
                if response.stop_reason == "tool_use":
                    for tc in response.tool_calls:
                        # 校验参数、限时调用工具并发布事件；普通工具错误转为结果，取消继续传播。
                        result = await invoke_tool(
                            self._registry, tc, self._bus, context.run_id
                        )
                        context.add_tool_result(tc.id, result.content, is_error=result.is_error)

                # 同一轮既完成目标又到达上限时，以完成目标为准。
                if response.stop_reason == "end_turn":
                    context.result = response.text or ""
                    context.mark_success()
                elif context.step >= context.max_steps:
                    context.mark_failed("exceeded_max_steps")
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            finally:
                # 正常完成、模型异常、取消或其他异常，都先结束本轮事件。
                await self._bus.publish(
                    StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
                )
