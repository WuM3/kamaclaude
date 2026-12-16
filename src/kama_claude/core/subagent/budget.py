"""Share a soft token budget across all model calls descended from one root Run."""

from __future__ import annotations

from kama_claude.core.compact.budget import (
    RunBudgetExceeded,
    estimate_request_tokens,
    input_token_limit,
)
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import LLMProvider, build_system_prompt
from kama_claude.core.llm.types import LlmResponse
from kama_claude.core.persistence.database import Database, StorageError


class BudgetedProvider:
    def __init__(
        self, inner: LLMProvider, root_id: str, limit: int, db: Database | None = None,
    ) -> None:
        self._inner = inner
        self.root_id = root_id
        self.limit = limit
        self.db = db
        self.local_tokens = 0

    @property
    def input_token_limit(self) -> int:
        return input_token_limit(self._inner)

    async def _charge(self, delta: int, *, reserve: bool = False) -> None:
        # 首次记忆检索时 Journal 还未初始化。之后所有子任务直接使用根 Run 的账本。
        if self.db is None:
            if not reserve or self.local_tokens + delta <= self.limit:
                self.local_tokens += delta
                return
        else:
            # 一条 SQL 完成检查和占用，避免并发子任务同时花掉同一份余额。
            changed = await self.db.acall(
                lambda conn: conn.execute(
                    "UPDATE runs SET metadata=json_set(metadata, '$.budget_tokens', "
                    "coalesce(json_extract(metadata, '$.budget_tokens'), 0) + ?) "
                    "WHERE id=? AND parent_run_id IS NULL AND "
                    "(? OR coalesce(json_extract(metadata, '$.budget_tokens'), 0) + ? <= ?)",
                    (delta, self.root_id, not reserve, delta, self.limit),
                ).rowcount
            )
            if changed:
                return
            if not reserve:
                raise StorageError("missing root Run for token settlement")
        raise RunBudgetExceeded(
            f"父子 Agent 共用的 {self.limit} Token 预算不足，无法再预留 {delta} 个输入 Token。"
        )

    async def chat(
        self,
        messages: list[dict[str, object]],
        tool_schemas: list[dict[str, object]],
        bus: EventBus,
        run_id: str,
        *,
        step: int = 0,
        system: str | None = None,
    ) -> LlmResponse:
        estimate = estimate_request_tokens(
            messages, tools=tool_schemas, system=system or build_system_prompt(tool_schemas),
        )
        await self._charge(estimate, reserve=True)
        # 请求中断或没有 usage 时保留预估输入，避免重试和重启将消耗清零。
        response = await self._inner.chat(
            messages=messages, tool_schemas=tool_schemas, bus=bus, run_id=run_id,
            step=step, system=system,
        )
        usage = response.usage
        if usage is not None:
            actual = (
                usage.input_tokens + usage.output_tokens
                + usage.cache_read_input_tokens + usage.cache_creation_input_tokens
            )
            await self._charge(actual - estimate)
        return response
