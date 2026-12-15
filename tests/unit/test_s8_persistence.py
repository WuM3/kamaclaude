from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from kama_claude.core.bus.envelope import HandlerError
from kama_claude.core.bus.events import LlmTokenEvent
from kama_claude.core.compact.budget import estimate_request_tokens
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.config import KamaConfig
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.loop import AgentLoop
from kama_claude.core.memory.project import ProjectMemoryStore, project_id
from kama_claude.core.persistence.database import (
    Database,
    OwnershipError,
    StorageError,
    read_thread,
)
from kama_claude.core.persistence.journal import RecoveryRequired, RunJournal, recover_run
from kama_claude.core.persistence.migration import migrate_legacy
from kama_claude.core.runner import AgentRunner
from kama_claude.core.session.manager import SessionManager
from kama_claude.core.session.model import Session
from kama_claude.core.session.store import SessionStore
from kama_claude.core.tools.base import ToolResult
from kama_claude.core.tools.registry import ToolRegistry


class FinalProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[list[dict[str, object]], int]] = []

    async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
        self.calls.append((messages, step))
        return LlmResponse("end_turn", text="完成")


def make_manager(store: SessionStore, provider=None) -> SessionManager:
    bus = EventBus()
    bus.database = store.db
    return SessionManager(
        store, lambda: AgentRunner(KamaConfig(), bus=bus, provider=provider or FinalProvider()), bus
    )


async def seed_run(
    store: SessionStore, *, tools: list[ToolCallBlock] | None = None
) -> tuple[Session, RunJournal, ExecutionContext]:
    assert store.db
    session = Session(
        id="sess-a",
        mode="chat",
        status="running",
        title="测试",
        created_at="t",
        updated_at="t",
        run_ids=["r1"],
    )
    store.write_meta(session)
    context = ExecutionContext("r1", "完成任务", 4)
    journal = RunJournal(store.db, session.id, "r1")
    await journal.initialize(
        context, {"goal": "完成任务", "model": "test", "tool_names": ["read_file", "write_file"]}
    )
    context.step = 1
    if tools:
        from dataclasses import asdict

        context.add_assistant_message(
            [{"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input} for tc in tools]
        )
        await journal.save(context, "tools", response=asdict(LlmResponse("tool_use", tools)))
    else:
        await journal.save(context, "model")
    return session, journal, context


async def test_sqlite_session_restart_and_request_identity(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    store = SessionStore(tmp_path / "sessions", database=path)
    assert store.db
    await store.db.start_instance()
    manager = make_manager(store)
    session = await manager.create("chat")
    first = await manager.send_message(session.id, "你好", request_id="req-1")
    assert await manager.send_message(session.id, "你好", request_id="req-1") == first
    with pytest.raises(HandlerError):
        await manager.send_message(session.id, "different", request_id="req-1")
    assert len(await manager.get_history(session.id)) == 2
    store.db.close()
    store = SessionStore(tmp_path / "sessions", database=path)
    assert store.db
    try:
        await store.db.start_instance()
        manager = make_manager(store)
        assert (await manager.list_sessions())[0]["id"] == session.id
        assert (await manager.get_history(session.id))[-1]["content"] == [
            {"type": "text", "text": "完成"}
        ]
        await manager.send_message(session.id, "继续", request_id="req-2")
        assert len(await manager.get_history(session.id)) == 4
    finally:
        store.db.close()


async def test_schema_v1_migration_preserves_interrupted_run(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    root = tmp_path / "sessions"
    original = SessionStore(root, database=path)
    assert original.db
    try:
        await original.db.start_instance()
        session, journal, _ = await seed_run(original)
    finally:
        original.db.close()

    # The remaining tables and the checkpoint below match the v1 database format.
    with sqlite3.connect(path) as conn:
        checkpoint = journal.state
        checkpoint["context"].pop("project_memory")
        checkpoint["context"]["session_notes"] = "来自旧版本的便笺"
        conn.execute("UPDATE runs SET checkpoint=? WHERE id='r1'", (json.dumps(checkpoint),))
        conn.execute("DROP TABLE memory_run_actions")
        conn.execute("DROP TABLE project_memories")
        conn.execute("PRAGMA user_version=1")

    upgraded = SessionStore(root, database=path)
    assert upgraded.db
    try:
        assert upgraded.db.call(lambda conn: conn.execute("PRAGMA user_version").fetchone()[0]) == 3
        await upgraded.db.start_instance()
        provider = FinalProvider()
        manager = make_manager(upgraded, provider)
        assert (await manager.resume("r1"))["status"] == "success"
        assert provider.calls[0] == ([{"role": "user", "content": "完成任务"}], 1)
        memories = ProjectMemoryStore(upgraded.db)
        await memories.save(Path(session.project_dir), "runner", "测试入口", session.id)
    finally:
        upgraded.db.close()

    reopened = Database(path)
    try:
        entries = await ProjectMemoryStore(reopened).entries(Path(session.project_dir))
        assert [entry.content for entry in entries] == ["测试入口"]
    finally:
        reopened.close()


async def test_schema_v2_migration_marks_existing_memory_as_manually_saved(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    Database(path).close()
    scope = project_id(tmp_path)
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            DROP TABLE memory_run_actions;
            DROP TABLE project_memories;
            CREATE TABLE project_memories (
                project_id TEXT NOT NULL, key TEXT NOT NULL, content TEXT NOT NULL,
                source_session_id TEXT NOT NULL, updated_at TEXT NOT NULL,
                PRIMARY KEY (project_id, key)
            );
            PRAGMA user_version=2;
        """)
        conn.execute(
            "INSERT INTO project_memories VALUES(?,?,?,?,?)",
            (scope, "test_command", "pytest tests/unit", "sess-old", "2026-01-01"),
        )
    database = Database(path)
    try:
        entry, = await ProjectMemoryStore(database).entries(tmp_path)
        assert entry.content == "pytest tests/unit" and entry.source_session_id == "sess-old"
        assert entry.updated_at == "2026-01-01"
        assert entry.write_method == "manual" and entry.source_run_id is None
    finally:
        database.close()


async def test_project_memory_routes_verification_without_injecting_unrelated_commands(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "state.sqlite3")
    project = tmp_path / "project"
    project.mkdir()
    memory = ProjectMemoryStore(database)
    test_command = "python -m pytest tests/unit -q"
    lint_command = "python -m ruff check ."
    try:
        await memory.save(project, "test_command", test_command, "sess-test")
        await memory.save(project, "lint_command", lint_command, "sess-lint")

        for query in (
            "发布前确认一下这个补丁，终端里输入什么？",
            "What should I run to check these changes before shipping?",
            "之前约定的 pytest 怎么调用？",
            "修好后按本仓库的既定流程跑回归验证。",
            "Run this repository's standard regression checks after the fix.",
        ):
            reference = await memory.reference(project, query)
            assert test_command in reference
            assert lint_command not in reference

        reference = await memory.reference(
            project, "验证这次代码改动，应该执行哪条静态检查命令？",
        )
        assert lint_command in reference
        assert test_command not in reference
        assert await memory.reference(project, "用 Python 解析本地 JSON。") == ""
        assert await memory.reference(project, "检查 CSV 列名，该运行哪条命令？") == ""
        assert await memory.reference(project, "按项目的标准整理提交说明。") == ""
        assert await memory.reference(tmp_path / "other", "验收改动时该敲哪一行？") == ""
    finally:
        database.close()


async def test_project_memory_selects_only_requested_commands(tmp_path: Path) -> None:
    database = Database(tmp_path / "state.sqlite3")
    memory = ProjectMemoryStore(database)
    commands = {
        "test": "uv run pytest tests/unit -q",
        "lint": "uv run ruff check .",
        "format": "uv run ruff format .",
        "dev": "npm run dev",
        "build": "npm run build",
    }
    try:
        for name, command in commands.items():
            await memory.save(tmp_path, f"{name}_command", command, "sess")
        cases = [
            ("用 ruff 做静态检查", {"lint"}),
            ("ruff check 怎么跑", {"lint"}),
            ("ruff format 怎么跑", {"format"}),
            ("不要跑测试，只做静态检查", {"lint"}),
            ("跑静态检查不要跑测试", {"lint"}),
            ("不要用 ruff", set()),
            ("不要用 ruff，做静态检查", set()),
            ("不要执行测试，告诉我测试命令", {"test"}),
            ("怎么 format 代码", {"format"}),
            ("跑单测和静态检查", {"test", "lint"}),
            ("跑 pytest 和静态检查", {"test", "lint"}),
            ("用 jest 跑测试", set()),
            ("用 prettier 格式化", set()),
            ("How do I start the tests?", {"test"}),
            ("What format is this file?", set()),
            ("Don't run tests, just run lint", {"lint"}),
            ("不要运行测试", set()),
            ("验证这次改动，该运行哪条类型检查命令？", set()),
            ("How do I run a type check to verify these changes?", set()),
            ("怎么启动开发服务器", {"dev"}),
            ("How do I run the format command?", {"format"}),
        ]
        for query, expected in cases:
            result = await memory.reference(tmp_path, query)
            assert {k for k, v in commands.items() if v in result} == expected, query

        await memory.save(tmp_path, "typecheck_command", "uv run mypy src", "sess")
        assert "uv run mypy src" in await memory.reference(tmp_path, "How do I run a type check?")
    finally:
        database.close()


@pytest.mark.parametrize("state", ["prepared", "executing", "unknown", "completed"])
async def test_retired_note_save_can_resume_old_run_without_rewriting_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path = tmp_path / "state.sqlite3"
    root = tmp_path / "sessions"
    original = SessionStore(root, database=path)
    assert original.db
    call = ToolCallBlock("old-note", "note_save", {"content": "不应追加"})
    try:
        await original.db.start_instance()
        session, journal, context = await seed_run(original, tools=[call])
        session.project_dir = str(tmp_path)
        original.write_meta(session)
        await journal.initialize(context, {
            "goal": "完成任务", "tool_names": ["note_save"], "skill_name": "summarize",
        })
        await journal.previous(call, safe=False)
        if state in ("executing", "unknown"):
            await journal.executing(call)
        if state == "unknown":
            await journal.unknown(call)
        elif state == "completed":
            result = ToolResult("saved")
            context.add_tool_result(call.id, result.content)
            await journal.save(
                context, "tools", response=journal.state["response"],
                tool_index=1, completed_tool=(call, result),
            )
        legacy = journal.state
        legacy["context"]["session_notes"] = "旧便笺只留档"
        legacy["context"]["system_prompt_override"] = "Call note_save to write the summary."
        original.db.call(lambda conn: conn.execute(
            "UPDATE runs SET checkpoint=? WHERE id='r1'", (json.dumps(legacy),),
        ))
        notes = original.session_dir(session.id) / "notes.md"
        notes.parent.mkdir(parents=True)
        notes.write_text("旧便笺只留档", "utf-8")
    finally:
        original.db.close()

    class Model:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            assert step == 2 and tool_schemas == []
            assert "直接作为聊天回复" in system
            assert "旧便笺只留档" not in system and "Call note_save" not in system
            result = messages[-1]["content"][0]
            assert result["tool_use_id"] == "old-note"
            if state == "completed":
                assert result["content"] == "saved" and not result.get("is_error")
            else:
                assert result["is_error"] and "已退役" in result["content"]
            return LlmResponse("end_turn", text="恢复后给出摘要")

    upgraded = SessionStore(root, database=path)
    assert upgraded.db
    try:
        await upgraded.db.start_instance()
        manager = make_manager(upgraded, Model())
        assert (await manager.resume("r1"))["status"] == "success"
        assert notes.read_text("utf-8") == "旧便笺只留档"
        row = upgraded.db.get_run("r1")
        assert row is not None and "session_notes" not in row["checkpoint"]["context"]
        assert upgraded.read_messages(session.id)[-1]["content"][0]["text"] == "恢复后给出摘要"
    finally:
        upgraded.db.close()


async def test_preflight_compaction_persists_in_same_model_step(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "state.sqlite3")
    assert store.db
    try:
        await store.db.start_instance()
        session, journal, context = await seed_run(store)
        latest = context.messages[0]
        context.messages = [
            {"role": "user", "content": "旧对话" * 350},
            {"role": "assistant", "content": "已确认"},
            latest,
        ]
        context.global_context = "固定背景" * 200

        class BudgetProvider:
            input_token_limit = 1_600
            calls: list[str] = []

            async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
                self.calls.append(run_id)
                assert estimate_request_tokens(
                    messages, system=system, tools=tool_schemas,
                ) <= self.input_token_limit
                if run_id == "compact":
                    return LlmResponse("end_turn", text="较早的对话已处理。")
                assert step == 1 and journal.state["phase"] == "model"
                assert journal.state["context"]["messages"][-1] == latest
                return LlmResponse("end_turn", text="继续完成任务")

        provider = BudgetProvider()
        bus = EventBus()
        compactor = Compactor(bus, tmp_path, session.id, persist=journal.save_compaction)
        await AgentLoop(provider, ToolRegistry(journal=journal), bus, compactor=compactor).run(context)

        assert provider.calls == ["compact", "r1"]
        assert context.status == "success" and context.step == 1
        assert store.db.call(lambda c: c.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]) == 1
    finally:
        store.db.close()


async def test_resume_partial_tool_batch_does_not_replay_committed_write(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    store = SessionStore(tmp_path / "sessions", database=path)
    assert store.db
    await store.db.start_instance()
    calls = [
        ToolCallBlock("write-1", "write_file", {"path": "report.txt", "content": "one"}),
        ToolCallBlock("read-2", "read_file", {"path": "README.md"}),
    ]
    session, journal, ctx = await seed_run(store, tools=calls)
    await journal.previous(calls[0], safe=False)
    await journal.executing(calls[0])
    result = ToolResult("already wrote report")
    ctx.add_tool_result(calls[0].id, result.content)
    await journal.save(
        ctx,
        "tools",
        response=journal.state["response"],
        tool_index=1,
        completed_tool=(calls[0], result),
    )
    store.db.close()
    store = SessionStore(tmp_path / "sessions", database=path)
    assert store.db
    try:
        await store.db.start_instance()
        provider = FinalProvider()
        manager = make_manager(store, provider)
        assert (await manager.resume("r1"))["status"] == "success"
        assert provider.calls[0][1] == 2
        results = provider.calls[0][0][-1]["content"]
        assert [b["tool_use_id"] for b in results] == ["write-1", "read-2"]
        assert store.db.get_run("r1")["checkpoint"]["context"]["max_steps"] == 4
        assert not (Path(session.project_dir) / "report.txt").exists()
    finally:
        store.db.close()


@pytest.mark.parametrize(
    "name,safe",
    [("read_file", True), ("write_file", False), ("mcp__remote__action", False), ("shell", False)],
)
async def test_inflight_recovery_policy_and_audited_single_replay(
    tmp_path: Path, name: str, safe: bool
) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    try:
        await store.db.start_instance()
        tc = ToolCallBlock("t1", name, {"path": "a"})
        _, journal, ctx = await seed_run(store, tools=[tc])
        await journal.previous(tc, safe=safe)
        await journal.executing(tc)
        await journal.pause("test interruption")
        claim = await recover_run(store.db, "r1")
        restored = RunJournal(store.db, "sess-a", "r1")
        if safe:
            assert claim["status"] == "running"
            assert await restored.previous(tc, safe=True) is None
        else:
            assert claim["status"] == "paused"
            with pytest.raises(RecoveryRequired):
                await restored.previous(tc, safe=False)
            assert (await recover_run(store.db, "r1", "replay", "t1"))["status"] == "running"
            assert await restored.previous(tc, safe=False) is None
            rows = store.db.call(
                lambda conn: conn.execute(
                    "SELECT name,params FROM recovery_decisions WHERE decision='replay'"
                ).fetchall()
            )
            assert rows[0][0] == name and json.loads(rows[0][1]) == tc.input
    finally:
        store.db.close()


async def test_tool_result_cursor_and_event_roll_back_together(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    try:
        tc = ToolCallBlock("t1", "write_file", {"path": "a", "content": "a"})
        _, journal, ctx = await seed_run(store, tools=[tc])
        await journal.previous(tc, safe=False)
        await journal.executing(tc)
        before = store.db.get_run("r1")
        store.db.call(
            lambda conn: conn.execute(
                "CREATE TRIGGER fail_result BEFORE UPDATE ON tool_calls BEGIN SELECT RAISE(ABORT,'injected disk failure'); END"
            )
        )
        ctx.add_tool_result("t1", "written")
        event = LlmTokenEvent(run_id="r1", token="done", ts="t")
        with pytest.raises(StorageError):
            await journal.save(
                ctx,
                "tools",
                response=journal.state["response"],
                tool_index=1,
                completed_tool=(tc, ToolResult("written")),
                events=[event],
            )
        assert store.db.get_run("r1") == before
        assert not await store.db.events(run_id="r1")
        assert len(store.db.call(lambda conn: read_thread(conn, "sess-a"))) == 2
    finally:
        store.db.close()


async def test_instance_lock_and_version_fencing(tmp_path: Path) -> None:
    path = tmp_path / "db"
    first, second = Database(path), Database(path)
    try:
        await first.start_instance()
        with pytest.raises(OwnershipError):
            await second.start_instance()
        assert first.call(lambda c: c.execute("PRAGMA synchronous").fetchone()[0]) == 2
        assert first.call(lambda c: c.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    finally:
        second.close()
        first.close()


async def test_resume_race_and_terminal_runs_not_revived(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    try:
        _, journal, _ = await seed_run(store)
        await journal.pause("interrupted")
        results = await asyncio.gather(
            recover_run(store.db, "r1"), recover_run(store.db, "r1"), return_exceptions=True
        )
        assert sum(isinstance(r, dict) and r["status"] == "running" for r in results) == 1
        for status in ("success", "failed", "cancelled", "abandoned"):
            store.db.call(
                lambda conn: conn.execute("UPDATE runs SET status=? WHERE id='r1'", (status,))
            )
            with pytest.raises(RecoveryRequired):
                await recover_run(store.db, "r1")
    finally:
        store.db.close()


@pytest.mark.parametrize("decision", ["resume", "abandon"])
async def test_one_shot_recovery_closes_only_after_terminal_run(
    tmp_path: Path, decision: str
) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    try:
        session, journal, _ = await seed_run(store)
        session.mode = "one_shot"
        store.write_meta(session)
        store.append_message(session.id, "user", "完成任务")
        await journal.pause("interrupted")
        provider = FinalProvider()
        manager = make_manager(store, provider)
        await manager.resume("r1", "pause")
        assert manager.get_status(session.id) == "paused"
        assert provider.calls == []
        result = await manager.resume("r1", decision)
        assert result["status"] == ("success" if decision == "resume" else "abandoned")
        assert manager.get_status(session.id) == "closed"
        assert (await manager.list_sessions())[0]["status"] == "closed"
        assert (await manager.get_history(session.id))[0]["content"] == "完成任务"
        events = store.db.call(
            lambda conn: [
                json.loads(row[0])["type"] for row in conn.execute("SELECT data FROM events")
            ]
        )
        assert events[-1] == "session.closed"
        assert "session.waiting_for_input" not in events
        with pytest.raises(HandlerError, match="closed"):
            await manager.send_message(session.id, "不要自动开始新一轮")
    finally:
        store.db.close()


def test_legacy_migration_backup_repetition_damage_and_conflict(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    legacy = SessionStore(root)
    session = Session(
        id="sess-old",
        mode="chat",
        status="waiting_for_input",
        title="中文",
        created_at="t",
        updated_at="t",
    )
    legacy.write_meta(session)
    legacy.append_message(session.id, "user", "hello")
    path = root / session.id / "thread.jsonl"
    with path.open("ab") as file:
        file.write(b'{"role":"user","content":"\xe4\xb8')
    original = path.read_bytes()
    db = Database(tmp_path / "db")
    try:
        report = migrate_legacy(db, root)[0]
        assert report["messages"] == 1 and len(report["damaged_rows"]) == 1
        assert (Path(report["backup"]) / "thread.jsonl").read_bytes() == original
        assert migrate_legacy(db, root)[0]["status"] == "unchanged"
        assert db.call(lambda conn: read_thread(conn, session.id)) == [
            {"role": "user", "content": "hello"}
        ]
        path.write_text("{}", "utf-8")
        assert migrate_legacy(db, root)[0]["status"] == "conflict"
        assert (
            db.call(lambda conn: conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0])
            == 0
        )
    finally:
        db.close()


@pytest.mark.parametrize("kind", ["corrupt", "future"])
def test_invalid_database_is_preserved(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "db"
    if kind == "corrupt":
        path.write_bytes(b"not a SQLite database")
    else:
        with sqlite3.connect(path) as conn:
            conn.execute("PRAGMA user_version=999")
    before = path.read_bytes()
    with pytest.raises(StorageError):
        Database(path)
    assert path.read_bytes() == before


async def test_lock_timeout_keeps_last_confirmed_checkpoint(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    blocker = sqlite3.connect(tmp_path / "db")
    try:
        _, journal, ctx = await seed_run(store)
        before = store.db.get_run("r1")
        store.db.call(lambda c: c.execute("PRAGMA busy_timeout=20"))
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(StorageError, match="locked"):
            await journal.save(ctx, "model")
        blocker.rollback()
        assert store.db.get_run("r1") == before
        await journal.save(ctx, "model")
        assert store.db.get_run("r1")["version"] == before["version"] + 1
    finally:
        blocker.close()
        store.db.close()


async def test_manual_compact_transaction_failure_preserves_original_history(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    try:
        manager = make_manager(store)
        session = await manager.create("chat")
        store.append_message(session.id, "user", "long material " * 1000)
        store.append_message(session.id, "assistant", "previous reply")
        store.append_message(session.id, "user", "latest request")
        original = store.read_messages(session.id, truncate=False)
        manager._provider = FinalProvider()
        store.db.call(
            lambda c: c.execute(
                "CREATE TRIGGER fail_summary BEFORE INSERT ON summaries BEGIN SELECT RAISE(ABORT,'summary failure'); END"
            )
        )
        with pytest.raises(StorageError):
            await manager.compact(session.id)
        assert store.read_messages(session.id, truncate=False) == original
        assert (
            store.db.call(lambda c: c.execute("SELECT COUNT(*) FROM summaries").fetchone()[0]) == 0
        )
        store.db.call(lambda c: c.execute("DROP TRIGGER fail_summary"))
        await manager.compact(session.id)
        assert store.read_messages(session.id)[0]["content"] == "完成"
        assert store.read_messages(session.id)[-1]["content"] == "latest request"
        archived = store.db.call(
            lambda c: c.execute("SELECT COUNT(*) FROM messages WHERE active=0").fetchone()[0]
        )
        assert archived == len(original)
    finally:
        store.db.close()


def test_migration_failure_rolls_back_and_can_be_retried(tmp_path: Path) -> None:
    root = tmp_path / "legacy"
    source = SessionStore(root)
    session = Session(
        id="sess-old", mode="chat", status="active", title="", created_at="t", updated_at="t"
    )
    source.write_meta(session)
    source.append_message(session.id, "user", "first")
    source.append_message(session.id, "assistant", "second")
    original = (root / session.id / "thread.jsonl").read_bytes()
    db = Database(tmp_path / "db")
    try:
        db.call(
            lambda c: c.execute(
                "CREATE TRIGGER fail_import BEFORE INSERT ON messages WHEN NEW.seq=2 BEGIN SELECT RAISE(ABORT,'interrupted import'); END"
            )
        )
        with pytest.raises(StorageError):
            migrate_legacy(db, root)
        assert db.call(lambda c: c.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]) == 0
        assert db.call(lambda c: c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]) == 0
        assert (root / session.id / "thread.jsonl").read_bytes() == original
        db.call(lambda c: c.execute("DROP TRIGGER fail_import"))
        assert migrate_legacy(db, root)[0]["status"] == "imported"
    finally:
        db.close()


async def test_session_project_directories_are_isolated_without_chdir(tmp_path: Path) -> None:
    origin = Path.cwd()
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    seen = {}

    class DirectoryProvider:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            if step == 1:
                return LlmResponse(
                    "tool_use", [ToolCallBlock("read", "read_file", {"path": "data.txt"})]
                )
            seen[run_id] = messages[-1]["content"][0]["content"]
            return LlmResponse("end_turn", text="done")

    try:
        manager = make_manager(store, DirectoryProvider())
        sessions = []
        for label in ("A", "B"):
            directory = tmp_path / label
            directory.mkdir()
            (directory / "data.txt").write_text(label, "utf-8")
            sessions.append(await manager.create("chat", project_dir=str(directory)))
        runs = await asyncio.gather(*(manager.send_message(s.id, "read") for s in sessions))
        assert [seen[rid] for rid in runs] == ["A", "B"]
        assert Path.cwd() == origin
        destination = tmp_path / "export"
        store.export(sessions[0].id, destination)
        assert json.loads((destination / "meta.json").read_text("utf-8"))["id"] == sessions[0].id
    finally:
        store.db.close()


async def test_same_tool_id_different_arguments_and_stale_journal_rejected(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    try:
        _, journal, ctx = await seed_run(store)
        tc = ToolCallBlock("t", "read_file", {"path": "first"})
        await journal.previous(tc, safe=True)
        with pytest.raises(ValueError, match="different arguments"):
            await journal.previous(ToolCallBlock("t", "read_file", {"path": "other"}), safe=True)
        stale = RunJournal(store.db, "sess-a", "r1")
        await journal.save(ctx, "model")
        with pytest.raises(OwnershipError):
            await stale.executing(tc)
        with pytest.raises(OwnershipError):
            await stale.save(ctx, "model")
    finally:
        store.db.close()


async def test_cancellation_during_commit_keeps_version_for_terminal_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore(tmp_path / "sessions", database=tmp_path / "db")
    assert store.db
    entered, release = threading.Event(), threading.Event()
    try:
        _, journal, ctx = await seed_run(store)
        execute = store.db._execute

        def delayed(fn):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test did not release the database commit")
            return execute(fn)

        monkeypatch.setattr(store.db, "_execute", delayed)
        saving = asyncio.create_task(journal.save(ctx, "model"))
        assert await asyncio.to_thread(entered.wait, 2)
        saving.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await saving
        monkeypatch.setattr(store.db, "_execute", execute)
        assert journal.version == store.db.get_run("r1")["version"]
        ctx.mark_failed("cancelled")
        await journal.save(ctx, "finished", terminal=True)
        assert store.db.get_run("r1")["status"] == "cancelled"
    finally:
        release.set()
        store.db.close()
