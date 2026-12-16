from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import asdict
from typing import Any

from pydantic import BaseModel

from kama_claude.core.context import ExecutionContext
from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.persistence.database import (
    TERMINAL,
    Database,
    OwnershipError,
    RecoveryRequired,
    dumps,
    now,
    put_event,
    replace_thread,
)
from kama_claude.core.tools.base import RETIRED_NOTE_TOOL, ToolResult

__all__ = ["RunJournal", "RecoveryRequired", "context_state", "restore_context", "recover_run"]


def context_state(context: ExecutionContext) -> dict[str, Any]:
    data = asdict(context)
    # messages 已是推进或压缩后的历史。恢复时若保留初始化用的 prefill_messages，
    # ExecutionContext.__post_init__ 会用旧历史覆盖它，丢掉本轮已经确认的工具结果。
    data["prefill_messages"] = []
    return data


def restore_context(state: dict[str, Any]) -> ExecutionContext:
    restored = dict(state)
    restored.pop("session_notes", None)
    return ExecutionContext(**restored)


class RunJournal:
    """The Loop waits for each commit before issuing its next external operation."""

    def __init__(self, db: Database, sid: str, run_id: str, *, child: bool = False) -> None:
        # Runner 为每个父/子 Run 创建 Journal，Loop 经它读写同一份执行进度。
        self.db, self.sid, self.run_id = db, sid, run_id
        self.child = child
        row = db.get_run(run_id)
        self.version = row["version"] if row else 0
        self.state: dict[str, Any] = (row or {}).get("checkpoint") or {}

    async def initialize(self, context: ExecutionContext, metadata: dict[str, Any]) -> None:
        def initialize(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT owner FROM runs WHERE id=?", (self.run_id,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO runs(id,session_id,status,owner,metadata,created_at,updated_at) "
                    "VALUES(?,?,'running',?,?,?,?)",
                    (self.run_id, self.sid, self.db.instance_id, dumps(metadata), now(), now()),
                )
            elif row[0] != self.db.instance_id:
                raise OwnershipError("run is not owned by this Core; use run.resume")
            elif "budget_tokens" in metadata:
                # 恢复期间后台子任务可能刚完成计费，保留数据库中的最新总量。
                conn.execute(
                    "UPDATE runs SET metadata=json_set(?, '$.budget_tokens', "
                    "coalesce(json_extract(metadata,'$.budget_tokens'), ?)) WHERE id=?",
                    (dumps(metadata), metadata["budget_tokens"], self.run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET metadata=? WHERE id=?", (dumps(metadata), self.run_id)
                )

        await self.db.acall(initialize)
        if not self.state:
            await self.save(context, "ready")

    async def save_compaction(self, context: ExecutionContext) -> None:
        # A request prepared in the model phase must resume the same step after a restart.
        phase = "model" if self.state.get("phase") == "model" else "compacted"
        await self.save(context, phase, compacted=True)

    async def save(
        self,
        context: ExecutionContext,
        phase: str,
        *,
        response: dict[str, Any] | None = None,
        tool_index: int = 0,
        completed_tool: tuple[ToolCallBlock, ToolResult] | None = None,
        events: list[BaseModel] | None = None,
        terminal: bool = False,
        compacted: bool = False,
    ) -> None:
        # phase 说明下次从模型还是工具继续；tool_index 是同批工具中下一项的位置。
        # 例如两个工具完成了第一个，就保存 tool_index=1，而不是重新执行整批。
        # 这些值会随 Context 存入 SQLite；重启后读取，不能靠上次已经消失的 await 恢复位置。
        state = {
            "context": context_state(context),
            "phase": phase,
            "response": response,
            "tool_index": tool_index,
        }
        expected = self.version
        status = context.status if terminal else "running"
        if terminal and context.reason == "cancelled":
            status = "cancelled"

        def commit(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            # 只有仍属于本实例、版本仍等于 expected 的 Run 才能前进。
            # 旧 Journal 或重复恢复者无法覆盖已经更新的恢复点。
            changed = conn.execute(
                "UPDATE runs SET checkpoint=?,version=version+1,status=?,updated_at=? "
                "WHERE id=? AND version=? AND owner=? AND status='running'",
                (dumps(state), status, now(), self.run_id, expected, self.db.instance_id),
            ).rowcount
            if changed != 1:
                raise OwnershipError("run ownership/checkpoint version changed")
            conn.execute(
                "INSERT INTO checkpoints VALUES(?,?,?,?)",
                (self.run_id, expected + 1, dumps(state), now()),
            )
            # context.messages 在 Loop/Compactor 中已修改好；这里只把同一份消息保存到数据库。
            replace_thread(
                conn,
                self.sid,
                self.run_id if self.child else self.sid,
                context.messages,
                self.run_id,
            )
            if compacted:
                conn.execute(
                    "INSERT INTO summaries(session_id,run_id,messages,ts) VALUES(?,?,?,?)",
                    (self.sid, self.run_id, dumps(context.messages), now()),
                )
            if completed_tool is not None:
                # 这里和上面的 Context、游标共用事务，不能只存结果却没推进上下文，
                # 也不能只推进游标却丢掉结果，否则重启后会漏执行或重复执行工具。
                tc, result = completed_tool
                params = dumps(tc.input)
                previous = conn.execute(
                    "SELECT name,params FROM tool_calls WHERE run_id=? AND tool_use_id=?",
                    (self.run_id, tc.id),
                ).fetchone()
                if previous is not None and (previous[0] != tc.name or previous[1] != params):
                    raise ValueError("tool identity conflict")
                conn.execute(
                    "INSERT INTO tool_calls"
                    "(run_id,tool_use_id,name,params,status,result,updated_at) "
                    "VALUES(?,?,?,?,'completed',?,?) ON CONFLICT(run_id,tool_use_id) "
                    "DO UPDATE SET status='completed',result=excluded.result,"
                    "updated_at=excluded.updated_at",
                    (self.run_id, tc.id, tc.name, params, dumps(asdict(result)), now()),
                )
            saved_events = []
            for event in events or []:
                data = event.model_dump()
                data["session_id"] = self.sid
                saved_events.append(put_event(conn, data))
            return saved_events

        # SQLite 无法取消进行中的提交。先等提交完成、同步本 Journal 的版本，
        # 再向 Runner 抛出取消；它才能用正确版本保存 cancelled 终态。
        operation = asyncio.create_task(self.db.acall(commit))
        cancelled = False
        while True:
            try:
                saved = await asyncio.shield(operation)
                break
            except asyncio.CancelledError:
                if operation.cancelled():
                    raise
                cancelled = True
        self.version += 1
        self.state = state
        for event, data in zip(events or [], saved, strict=True):
            for key in ("seq", "session_id", "event_id"):
                setattr(event, key, data[key])
        if cancelled:
            raise asyncio.CancelledError

    async def previous(self, tc: ToolCallBlock, *, safe: bool) -> ToolResult | None:
        # invoke_tool 先查数据库：已完成就返回旧 ToolResult；新调用只登记 prepared。
        # prepared 还未执行，executing/unknown 则可能已有外部效果，不能一概重放。
        def prepare(conn: sqlite3.Connection) -> ToolResult | None:
            row = conn.execute(
                "SELECT * FROM tool_calls WHERE run_id=? AND tool_use_id=?",
                (self.run_id, tc.id),
            ).fetchone()
            if row is not None:
                if row["name"] != tc.name or row["params"] != dumps(tc.input):
                    raise ValueError(
                        f"tool_use_id {tc.id!r} was already used with different arguments"
                    )
                if row["status"] == "completed":
                    return ToolResult(**json.loads(row["result"]))
                if (
                    row["status"] in ("executing", "unknown")
                    and tc.name != RETIRED_NOTE_TOOL
                    and not (safe and row["recovery_safe"])
                ):
                    # 原记录与当前工具都声明可安全恢复，才允许自动重试未知调用。
                    raise RecoveryRequired(
                        f"unknown result: {tc.name} ({tc.id}); Pause / Abandon / Replay"
                    )
            else:
                conn.execute(
                    "INSERT INTO tool_calls"
                    "(run_id,tool_use_id,name,params,status,recovery_safe,updated_at) "
                    "VALUES(?,?,?,?,'prepared',?,?)",
                    (self.run_id, tc.id, tc.name, dumps(tc.input), int(safe), now()),
                )
            return None

        return await self.db.acall(prepare)

    async def executing(self, tc: ToolCallBlock) -> None:
        # 参数和权限检查通过后、实际 tool.invoke 前调用；提交成功才允许产生外部效果。
        def start(conn: sqlite3.Connection) -> None:
            owner = conn.execute(
                "SELECT owner,status,version FROM runs WHERE id=?", (self.run_id,)
            ).fetchone()
            if (
                owner is None
                or owner[0] != self.db.instance_id
                or owner[1] != "running"
                or owner[2] != self.version
            ):
                raise OwnershipError("run ownership lost before tool execution")
            conn.execute(
                "UPDATE tool_calls SET status='executing',updated_at=? "
                "WHERE run_id=? AND tool_use_id=?",
                (now(), self.run_id, tc.id),
            )

        await self.db.acall(start)

    async def pause(self, reason: str) -> None:
        def pause(conn: sqlite3.Connection) -> None:
            row = conn.execute("SELECT metadata FROM runs WHERE id=?", (self.run_id,)).fetchone()
            metadata = json.loads(row[0]) if row else {}
            metadata["pause_reason"] = reason
            changed = conn.execute(
                "UPDATE runs SET status='paused',updated_at=?,metadata=? "
                "WHERE id=? AND owner=? AND version=?",
                (now(), dumps(metadata), self.run_id, self.db.instance_id, self.version),
            ).rowcount
            if changed != 1:
                raise OwnershipError("run changed before pause")

        await self.db.acall(pause)

    async def unknown(self, tc: ToolCallBlock) -> None:
        await self.db.acall(
            lambda conn: conn.execute(
                "UPDATE tool_calls SET status='unknown' WHERE run_id=? AND tool_use_id=?",
                (self.run_id, tc.id),
            )
        )


async def recover_run(
    db: Database,
    run_id: str,
    decision: str = "resume",
    tool_use_id: str | None = None,
) -> dict[str, Any]:
    """CAS takeover plus a single-use, audited replay decision in the same transaction."""

    # SessionManager 传来用户决定。这里只改变持久状态、记录审计，不直接执行工具；
    # 返回 running 后才由 Runner 重建协程，重新经过正常参数和权限检查。
    def claim(conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None or (row["checkpoint"] is None and decision not in ("pause", "abandon")):
            raise RecoveryRequired("run has no reliable checkpoint")
        # 处理的是中断后的决定；/pause 不能在这里暂停一个仍然 running 的任务。
        if row["status"] in TERMINAL or row["status"] == "running":
            raise RecoveryRequired(f"run cannot be resumed from {row['status']}")
        unknown = conn.execute(
            "SELECT * FROM tool_calls WHERE run_id=? AND status IN ('executing','unknown') "
            "AND recovery_safe=0 AND name<>?",
            (run_id, RETIRED_NOTE_TOOL),
        ).fetchall()
        if decision == "replay":
            # Replay 必须指明一个未知调用，保存当时的工具名和参数，不能批量放行。
            matches = [r for r in unknown if r["tool_use_id"] == tool_use_id]
            if len(matches) != 1:
                raise RecoveryRequired("Replay requires the exact unknown tool_use_id")
            tc = matches[0]
            conn.execute(
                "INSERT INTO recovery_decisions(run_id,tool_use_id,decision,name,params,"
                "instance_id,ts) VALUES(?,?,?,?,?,?,?)",
                (run_id, tool_use_id, decision, tc["name"], tc["params"], db.instance_id, now()),
            )
            conn.execute(
                "UPDATE tool_calls SET status='prepared' WHERE run_id=? AND tool_use_id=?",
                (run_id, tool_use_id),
            )
            unknown = [r for r in unknown if r["tool_use_id"] != tool_use_id]
        else:
            conn.execute(
                "INSERT INTO recovery_decisions(run_id,tool_use_id,decision,instance_id,ts) "
                "VALUES(?,?,?,?,?)",
                (run_id, tool_use_id, decision, db.instance_id, now()),
            )
        # pause 保持暂停，abandon 结束原任务；resume/replay 只有没有其余未知调用时才继续。
        status = (
            "abandoned"
            if decision == "abandon"
            else "paused"
            if decision == "pause" or unknown
            else "running"
        )
        # CAS（比较后更新）：状态和版本都符合刚读到的值，才算接管成功。
        # 接管同时递增版本，使旧实例/旧 Journal 后续的执行及保存检查失效。
        changed = conn.execute(
            "UPDATE runs SET status=?,owner=?,version=version+1,updated_at=? "
            "WHERE id=? AND version=? AND status=?",
            (status, db.instance_id, now(), run_id, row["version"], row["status"]),
        ).rowcount
        if changed != 1:
            raise OwnershipError("another client already claimed this Run")
        return {
            "status": status,
            "session_id": row["session_id"],
            "parent_run_id": row["parent_run_id"],
        }

    return await db.acall(claim)
