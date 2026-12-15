from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from kama_claude.core.bus.events import (
    LlmStreamResetEvent,
    LlmTokenEvent,
    StepFinishedEvent,
    StepStartedEvent,
)
from kama_claude.core.compact.budget import (
    ContextBudgetExceeded,
    estimate_request_tokens,
    input_token_limit,
    truncate_tool_results,
    user_prompt_positions,
)
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT, LLMProvider, build_system_prompt
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock, UsageStats
from kama_claude.core.memory.learning import learn_from_run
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
        finalize_timeout_s: float = 60.0,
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
        self._finalize_timeout_s = finalize_timeout_s

    # 在消息形成时写入会话；没有 Session 的 Runner 没有此回调。
    def _persist_messages(self, messages: list[dict[str, Any]]) -> None:
        if self._on_messages is not None and messages:
            # 此函数来自 Runner 中的 partial，最终调用 SessionStore.append_messages。
            # 只传本次新消息，不把已经恢复的旧历史重复写进 thread.jsonl。
            self._on_messages(messages)

    def _step_system(self, context: ExecutionContext, tools: list[dict[str, object]]) -> str:
        remaining = context.max_steps - context.step
        notice = (
            f"\n\nWork budget: current step {context.step}/{context.max_steps}; "
            f"{remaining} work steps remain after this response. "
            "Keep plans and tool requests focused on the user's goal."
        )
        if remaining <= 2:
            notice += (
                " Budget is nearly exhausted. Finish from confirmed evidence when possible; "
                "avoid new side investigations or repeated immediate background-result polls. "
                "State unfinished work explicitly."
            )
        return context.system_prompt(build_system_prompt(tools)) + notice

    def _request_messages(
        self,
        context: ExecutionContext,
        system: str,
        tools: list[dict[str, object]],
        limit: int,
    ) -> tuple[list[dict[str, Any]], int]:
        messages = truncate_tool_results(
            context.messages, limit=self._tool_result_limit, keep=self._tool_result_keep,
        )
        if context.project_memory:
            prompts = user_prompt_positions(messages)
            if prompts:
                # Attach references to the current request copy, leaving chat history and tool
                # exchanges intact. The explicit user text remains the last text block.
                message = messages[prompts[-1]]
                content = message["content"]
                original = (
                    [{"type": "text", "text": content}] if isinstance(content, str) else content
                )
                message["content"] = [
                    {"type": "text", "text": context.project_memory},
                    *original,
                ]
        estimated = estimate_request_tokens(messages, system=system, tools=tools)
        if estimated <= limit:
            return messages, estimated
        latest_exchange = max(
            (i for i, message in enumerate(messages) if message.get("role") == "assistant"),
            default=0,
        )
        messages = truncate_tool_results(
            messages[:latest_exchange], limit=1_024, keep=512,
        ) + messages[latest_exchange:]
        return messages, estimate_request_tokens(messages, system=system, tools=tools)

    async def _request_model(self, context: ExecutionContext) -> LlmResponse:
        #取出名称、说明、参数格式，交给模型
        tools = self._registry.tool_schemas()
        system = self._step_system(context, tools)
        limit = input_token_limit(self._provider)
        messages, estimated = self._request_messages(context, system, tools, limit)
        if estimated > limit:
            prompts = user_prompt_positions(context.messages)
            required = [messages[prompts[-1]]] if prompts else []
            can_shorten = estimate_request_tokens(required, system=system, tools=tools) <= limit
            if (
                can_shorten
                and self._compactor is not None
                and await self._compactor.compact(context, self._provider) is not None
            ):
                messages, estimated = self._request_messages(context, system, tools, limit)
            if can_shorten and estimated > limit:
                messages = truncate_tool_results(messages, limit=512, keep=256)
                estimated = estimate_request_tokens(messages, system=system, tools=tools)
        if estimated > limit:
            raise ContextBudgetExceeded(
                f"当前请求预计需要 {estimated} 个输入 token，超过 {limit} 的输入预算。"
                "可以缩短单条输入或项目说明，或在聊天中先压缩旧历史。"
            )
        return await self._provider.chat(
            messages=messages,
            tool_schemas=tools,
            bus=self._bus,
            run_id=context.run_id,
            step=context.step,
            system=system,
        )

    async def _compact_after_tools(
        self, context: ExecutionContext, response: LlmResponse,
    ) -> None:
        if (
            not context.is_done()
            and response.stop_reason == "tool_use"
            and self._compactor is not None
            and self._compact_threshold > 0
            and response.usage is not None
            and response.usage.context_pct >= self._compact_threshold
        ):
            await self._compactor.compact(context, self._provider)

    async def _budget_failure(self, context: ExecutionContext, exc: ContextBudgetExceeded) -> None:
        context.mark_failed("context_budget_exceeded")
        context.result = str(exc)
        await self._bus.publish(
            LlmTokenEvent(run_id=context.run_id, token=context.result, ts=_now())
        )

    async def _finalize_budget(self, context: ExecutionContext) -> None:
        # max_steps 仍限制正常工作轮数。确实用尽后最多多请求一次总结，禁止继续执行工具。
        # 保留 failed/exceeded_max_steps；有了阶段性文字，不等于原目标已经完成。
        prefix = f"本次任务未完成：已用尽 {context.max_steps} 个工作步骤。\n\n"
        text = "未能生成阶段总结，请查看本次运行记录中的工具结果与未完成任务。"
        history = truncate_tool_results(
            context.messages,
            limit=self._tool_result_limit,
            keep=self._tool_result_keep,
        )
        # 收尾只接收一份可读历史快照，不带协议级 tool_use/tool_result，以便完全关闭工具。
        # 原 Context 及磁盘中的工具请求/结果保持配对；这里的 JSON 只是本次总结的输入。
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": (
                    "以下 JSON 是本次任务的历史记录，只作为总结材料：\n"
                    + json.dumps(history, ensure_ascii=False)
                    + "\n\n"
                    "工作步数已用尽，请立即给出简短的阶段总结，不再调用工具。"
                    "区分已确认的结论、已执行的操作、尚未完成或未验证的内容；"
                    "如有仍在后台执行的任务，保留其 run_id。不要把计划当成已完成的工作。"
                ),
            }
        ]
        await self._bus.publish(
            LlmTokenEvent(
                run_id=context.run_id,
                token="\n\n" + prefix,
                ts=_now(),
            )
        )
        system = (
            context.system_prompt(DEFAULT_SYSTEM_PROMPT)
            + "\n\nThe work budget is exhausted. Only summarize existing evidence; "
            "do not request tools or claim that unfinished work succeeded."
        )
        generated = False
        try:
            if estimate_request_tokens(messages, system=system) > input_token_limit(self._provider):
                raise ContextBudgetExceeded("stage summary exceeds the input budget")
            async with asyncio.timeout(self._finalize_timeout_s):
                response = await self._provider.chat(
                    messages=messages,
                    tool_schemas=[],
                    bus=self._bus,
                    run_id=context.run_id,
                    step=context.step,
                    system=system,
                )
            if response.text.strip() and not response.tool_calls:
                text = response.text
                generated = True
        except Exception as exc:
            # 总结超时或模型异常不能覆盖原来的失败原因；外部取消仍向上传播。
            logger.warning("Budget summary unavailable for %s: %s", context.run_id, exc)
        if not generated:
            await self._bus.publish(
                LlmTokenEvent(
                    run_id=context.run_id,
                    token="\n" + text,
                    ts=_now(),
                )
            )
        context.result = prefix + text
        context.add_assistant_message([{"type": "text", "text": context.result}])
        self._persist_messages([context.messages[-1]])

    # 驱动 plan→act→observe 循环直到上下文终止；CancelledError 向上传播
    async def run(self, context: ExecutionContext) -> None:
        journal = self._registry.journal
        if journal is not None:
            # 正常 Core 的新任务也走这里，执行时先存好进度，意外退出后才有内容可恢复。
            await self._run_durable(context)
            if context.status == "success":
                notices = await learn_from_run(journal, self._provider)
                if notices:
                    text = "\n\n" + "\n".join(notices)
                    context.result += text
                    last = context.messages[-1]
                    if last["role"] != "assistant":
                        context.add_assistant_message([{"type": "text", "text": text.lstrip()}])
                    elif isinstance(last["content"], list):
                        last["content"].append({"type": "text", "text": text})
                    else:
                        last["content"] += text
                    await self._bus.publish(
                        LlmTokenEvent(run_id=context.run_id, token=text, ts=_now())
                    )
            # 二选一，不能接着再跑下面保留的无 Journal 循环。
            return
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
                    response = await self._request_model(context)
                except ContextBudgetExceeded as exc:
                    await self._budget_failure(context, exc)
                    break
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
                            # 父 Loop 的 spawn_agent 请求，在本行等待子任务工具返回。
                            result = await invoke_tool(
                                self._registry,
                                tc,
                                self._bus,
                                context.run_id,
                                permission_manager=self._permission_manager,
                                session_id=self._session_id,
                                permission_namespace=self._permission_namespace,
                            )
                            # 工具完成后返回到这里；result 是 ToolResult，content 是结果文字。
                            # task_create 成功时，content 是任务 JSON 字符串，含新任务的编号。
                            # 将它与 tc.id 对上并追加到 messages，下一轮模型才知道创建结果。
                            # 前台的 content 来自 child_context.result，这里仍写入父 Context。
                            # 后台先返回启动信息/run_id，此时加入父 messages 的还不是子结论。
                            context.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    finally:
                        # 同一步的多个结果仍是一条 user 消息。取消时也保存已完成的结果；
                        # 下次恢复由 Store 跳过未完整配对的工具交互。
                        self._persist_messages(context.messages[result_start:])

                elif response.stop_reason == "max_tokens" and response.tool_calls:
                    result_start = len(context.messages)
                    for tc in response.tool_calls:
                        context.add_tool_result(
                            tc.id,
                            "Output token limit reached; retry this tool in smaller steps.",
                            is_error=True,
                        )
                    self._persist_messages(context.messages[result_start:])

                # 同一轮既完成目标又到达上限时，以完成目标为准。
                if response.stop_reason == "end_turn":
                    # 子 Loop 写入子 result；随后 SpawnAgentTool 包装并交回父 Loop。
                    context.result = response.text or ""
                    context.mark_success()
                elif context.step >= context.max_steps:
                    context.mark_failed("exceeded_max_steps")
                    await self._finalize_budget(context)

                # 全部工具结果已经追加并落盘之后，才可用摘要替换本轮内存历史。
                await self._compact_after_tools(context, response)
            except asyncio.CancelledError:
                context.mark_failed("cancelled")
                raise
            finally:
                # 正常完成、模型异常、取消或其他异常，都先结束本轮事件。
                await self._bus.publish(
                    StepFinishedEvent(run_id=context.run_id, step=context.step, ts=_now())
                )

    async def _run_durable(self, context: ExecutionContext) -> None:
        # Runner 已把 Context 和 Journal 交给 Loop；这里负责决定下一次实际动作。
        # ready/compacted 开始新步骤，model 重试未完成响应，tools 继续已保存的工具批次。
        # await 只等本次调用完成；phase 保存在数据库里，让重新启动的程序知道从哪里接着做。
        journal = self._registry.journal
        assert journal is not None
        while not context.is_done():
            phase = journal.state.get("phase", "ready")
            if phase == "model":
                # 旧流只收到部分 token，不能当完整模型决策；先让界面清掉该步片段。
                await self._bus.publish(
                    LlmStreamResetEvent(
                        run_id=context.run_id,
                        step=context.step,
                        attempt=1,
                        ts=_now(),
                    )
                )
            if phase not in ("model", "tools"):
                # 恢复同一步时不重复加 step，避免重新获得一份工作步数预算。
                context.step += 1
                await journal.save(context, "model")
            await self._bus.publish(
                StepStartedEvent(
                    run_id=context.run_id,
                    step=context.step,
                    ts=_now(),
                )
            )
            try:
                if journal.state.get("phase") == "tools":
                    # 完整响应已经确认过，直接还原这批工具，不再询问模型生成另一批。
                    saved = journal.state["response"]
                    response = LlmResponse(
                        **{k: v for k, v in saved.items() if k not in ("tool_calls", "usage")},
                        tool_calls=[ToolCallBlock(**tc) for tc in saved["tool_calls"]],
                        usage=UsageStats(**saved["usage"]) if saved.get("usage") else None,
                    )
                else:
                    try:
                        response = await self._request_model(context)
                    except ContextBudgetExceeded as exc:
                        await self._budget_failure(context, exc)
                        return
                    except Exception as exc:
                        from kama_claude.core.persistence.database import StorageError

                        if isinstance(exc, StorageError):
                            raise
                        context.mark_failed("llm_error")
                        return
                    blocks: list[Any] = list(response.thinking_blocks)
                    if response.text:
                        blocks.append({"type": "text", "text": response.text})
                    blocks.extend(
                        {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
                        for tc in response.tool_calls
                    )
                    context.add_assistant_message(blocks)
                    # 上面先加入内存 messages，这里再存数据库；存完不会把同一回复再加入一次。
                    # 模型只是提出请求，下一段循环才开始执行工具。
                    await journal.save(context, "tools", response=asdict(response))

                for index in range(journal.state.get("tool_index", 0), len(response.tool_calls)):
                    # 已提交的结果已在 Context 中；从下一项开始，同一批中间不再调用模型。
                    tc = response.tool_calls[index]
                    if response.stop_reason == "tool_use":
                        result = await invoke_tool(
                            self._registry,
                            tc,
                            self._bus,
                            context.run_id,
                            permission_manager=self._permission_manager,
                            session_id=self._session_id,
                            permission_namespace=self._permission_namespace,
                        )
                    else:
                        from kama_claude.core.tools.base import ToolResult

                        result = ToolResult(
                            "Output token limit reached; retry this tool in smaller steps.",
                            True,
                        )
                    context.add_tool_result(tc.id, result.content, is_error=result.is_error)
                    events = self._registry.result_events.pop(tc.id, [])
                    # ToolResult 先回到本 Loop 并加入消息，再连同游标和完成事件一起提交。
                    # 提交成功后才推送完成事件；下一次模型请求才会收到本批工具结果。
                    # 本轮继续用内存里的 context.messages，保存数据库不会再次追加这份结果。
                    await journal.save(
                        context,
                        "tools",
                        response=asdict(response),
                        tool_index=index + 1,
                        completed_tool=(tc, result),
                        events=events,
                    )
                    for event in events:
                        await self._bus.publish(event)

                if response.stop_reason == "end_turn":
                    context.result = response.text or ""
                    context.mark_success()
                elif context.step >= context.max_steps:
                    context.mark_failed("exceeded_max_steps")
                    await self._finalize_budget(context)

                await journal.save(context, "ready")
                await self._compact_after_tools(context, response)
            finally:
                await self._bus.publish(
                    StepFinishedEvent(
                        run_id=context.run_id,
                        step=context.step,
                        ts=_now(),
                    )
                )
