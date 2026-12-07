from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")
SCHEMA_VERSION = 3
TERMINAL = {"success", "failed", "cancelled", "abandoned"}


def now() -> str:
    return datetime.now(UTC).isoformat()


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class StorageError(RuntimeError):
    """A durable write failed. The caller must stop advancing execution."""


class OwnershipError(StorageError):
    pass


class RecoveryRequired(RuntimeError):
    pass


# Session 保存会话资料；Run 保存一次任务及其恢复点；tool_calls 记录本次任务中的调用。
# messages.channel 用 Session ID 存父任务对话，用子 Run ID 存子任务对话，避免混入同一历史。
# 工具身份是 (run_id, tool_use_id)，子任务身份是 (parent_run_id, spawn_id)，均由唯一约束保护。
_SCHEMA = """
CREATE TABLE sessions (
 id TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE runs (
 id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
 parent_run_id TEXT REFERENCES runs(id), spawn_id TEXT, status TEXT NOT NULL,
 owner TEXT, version INTEGER NOT NULL DEFAULT 0, checkpoint TEXT, metadata TEXT NOT NULL,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(parent_run_id, spawn_id)
);
CREATE INDEX runs_session ON runs(session_id, created_at);
CREATE TABLE requests (
 session_id TEXT NOT NULL REFERENCES sessions(id), request_id TEXT NOT NULL,
 content TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES runs(id),
 PRIMARY KEY(session_id, request_id)
);
CREATE TABLE messages (
 id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
 channel TEXT NOT NULL, seq INTEGER NOT NULL, run_id TEXT, role TEXT NOT NULL,
 content TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, ts TEXT NOT NULL,
 UNIQUE(channel, seq)
);
CREATE INDEX messages_channel ON messages(channel, active, seq);
CREATE TABLE tool_calls (
 run_id TEXT NOT NULL REFERENCES runs(id), tool_use_id TEXT NOT NULL,
 name TEXT NOT NULL, params TEXT NOT NULL, status TEXT NOT NULL,
 result TEXT, recovery_safe INTEGER NOT NULL DEFAULT 0,
 updated_at TEXT NOT NULL, PRIMARY KEY(run_id, tool_use_id)
);
CREATE TABLE checkpoints (
 run_id TEXT NOT NULL REFERENCES runs(id), version INTEGER NOT NULL,
 state TEXT NOT NULL, ts TEXT NOT NULL, PRIMARY KEY(run_id, version)
);
CREATE TABLE summaries (
 id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
 run_id TEXT, messages TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE TABLE events (
 id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, run_id TEXT,
 sequence_key TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL,
 UNIQUE(sequence_key, seq)
);
CREATE INDEX events_session ON events(session_id, id);
CREATE TABLE recovery_decisions (
 id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
 tool_use_id TEXT, decision TEXT NOT NULL, name TEXT, params TEXT,
 instance_id TEXT NOT NULL, ts TEXT NOT NULL
);
CREATE TABLE daemons (
 instance_id TEXT PRIMARY KEY, generation INTEGER NOT NULL UNIQUE,
 pid INTEGER NOT NULL, started_at TEXT NOT NULL, heartbeat TEXT NOT NULL,
 stopped_at TEXT
);
CREATE TABLE migrations (
 source TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, report TEXT NOT NULL, ts TEXT NOT NULL
);
"""

_PROJECT_MEMORY_SCHEMA = """
CREATE TABLE project_memories (
    project_id TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    source_session_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, key)
);
"""

_MEMORY_V3_STATEMENTS = (
    "ALTER TABLE project_memories ADD COLUMN write_method TEXT NOT NULL DEFAULT 'manual' "
    "CHECK(write_method IN ('manual','explicit','extracted'))",
    "ALTER TABLE project_memories ADD COLUMN source_run_id TEXT REFERENCES runs(id)",
    """CREATE TABLE memory_run_actions (
        run_id TEXT NOT NULL REFERENCES runs(id),
        kind TEXT NOT NULL CHECK(kind IN ('explicit','extract')),
        PRIMARY KEY (run_id, kind)
    )""",
)


def put_session(conn: sqlite3.Connection, data: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO sessions VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET "
        "data=excluded.data, updated_at=excluded.updated_at",
        (data["id"], dumps(data), data["updated_at"]),
    )


def read_thread(conn: sqlite3.Connection, channel: str) -> list[dict[str, Any]]:
    # 只读当前继续聊天要用的消息；摘要和新消息都可以是 active=1，它不表示“还没压缩”。
    return [
        {"role": row[0], "content": json.loads(row[1])}
        for row in conn.execute(
            "SELECT role,content FROM messages WHERE channel=? AND active=1 ORDER BY seq",
            (channel,),
        )
    ]


def replace_thread(
    conn: sqlite3.Connection,
    sid: str,
    channel: str,
    messages: list[dict[str, Any]],
    run_id: str | None = None,
) -> None:
    """Archive the changed suffix; preserve the original history for inspection/export."""
    # Loop 每次传来当前有效消息。保留相同的前缀，只归档发生变化的后半段；
    # compact 后旧消息仍在数据库中，active=0 表示不再送入模型，并非删除历史。
    # 保存只是把传入的消息同步到磁盘，不会再把它们追加回 context.messages。
    rows = conn.execute(
        "SELECT id,role,content FROM messages WHERE channel=? AND active=1 ORDER BY seq",
        (channel,),
    ).fetchall()
    prefix = 0
    for row, msg in zip(rows, messages, strict=False):
        if row[1] != msg["role"] or json.loads(row[2]) != msg["content"]:
            break
        prefix += 1
    if prefix < len(rows):
        conn.executemany(
            "UPDATE messages SET active=0 WHERE id=?", [(r[0],) for r in rows[prefix:]]
        )
    seq = conn.execute(
        "SELECT COALESCE(MAX(seq),0) FROM messages WHERE channel=?",
        (channel,),
    ).fetchone()[0]
    for msg in messages[prefix:]:
        seq += 1
        conn.execute(
            "INSERT INTO messages(session_id,channel,seq,run_id,role,content,ts) "
            "VALUES(?,?,?,?,?,?,?)",
            (sid, channel, seq, run_id, msg["role"], dumps(msg["content"]), now()),
        )


def put_event(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    data = dict(data)
    # seq 只在各自的 Run 或 Session 生命周期内递增；event_id 是全库递增的事件游标。
    # 窗口切换按 Session 的 event_id 接续，单 Run 展示按 seq 去重，两者不能混用。
    key = (
        f"session:{data.get('session_id')}"
        if data.get("type", "").startswith("session.")
        else str(data.get("run_id") or data.get("session_id") or "core")
    )
    seq = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE sequence_key=?",
        (key,),
    ).fetchone()[0]
    data["seq"] = seq
    cursor = conn.execute(
        "INSERT INTO events(session_id,run_id,sequence_key,seq,data) VALUES(?,?,?,?,?)",
        (data.get("session_id"), data.get("run_id"), key, seq, "{}"),
    )
    data["event_id"] = cursor.lastrowid
    conn.execute("UPDATE events SET data=? WHERE id=?", (dumps(data), cursor.lastrowid))
    return data


class InstanceLock:
    """Kernel owned file lock; a dead process cannot leave a live ownership lease."""

    def __init__(self, path: Path) -> None:
        # 锁由操作系统随文件句柄管理；Core 被强杀后会释放，不靠旧 PID 或心跳猜测存活。
        self._file = path.open("a+b")
        if self._file.tell() == 0:
            self._file.write(b"\0")
            self._file.flush()
        self._file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                getattr(fcntl, "flock")(
                    self._file.fileno(),
                    getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"),
                )
        except OSError as exc:
            self._file.close()
            raise OwnershipError(f"another Core owns database {path.with_suffix('')}") from exc

    def close(self) -> None:
        self._file.close()


class Database:
    """One connection on one dedicated thread; every submitted operation is a transaction."""

    def __init__(self, path: Path, *, busy_timeout_ms: int = 5000) -> None:
        self.path = path.expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.instance_id = uuid.uuid4().hex
        # CoreApp 创建这个 Database；连接也在同一个专用线程中创建和使用。
        # 多个会话把操作排到这一条队列，不让 asyncio 任务直接共享 sqlite3.Connection。
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kama-sqlite")
        self._thread_id = 0
        self._conn: sqlite3.Connection
        self._lock: InstanceLock | None = None
        self._closed = False
        try:
            self._executor.submit(self._open, busy_timeout_ms).result()
        except Exception:
            self._executor.shutdown(wait=True)
            raise

    def _open(self, timeout: int) -> None:
        self._thread_id = threading.get_ident()
        try:
            conn = sqlite3.connect(self.path, timeout=timeout / 1000)
            self._conn = conn
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout={int(timeout)}")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, SCHEMA_VERSION):
                raise StorageError(
                    f"unsupported SQLite schema {version}; expected {SCHEMA_VERSION}"
                )
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise StorageError("SQLite integrity check failed; original database preserved")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            if version == 0:
                # 建表和版本号一起提交，避免建到一半失败后留下看似可用的 schema。
                conn.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + _SCHEMA
                    + _PROJECT_MEMORY_SCHEMA
                    + ";\n".join(_MEMORY_V3_STATEMENTS)
                    + ";"
                    + f"\nPRAGMA user_version={SCHEMA_VERSION};\nCOMMIT;"
                )
            elif version < SCHEMA_VERSION:
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    # Another opener may have migrated while we waited for the write lock.
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version == 1:
                        conn.execute(_PROJECT_MEMORY_SCHEMA)
                    if version in (1, 2):
                        for statement in _MEMORY_V3_STATEMENTS:
                            conn.execute(statement)
                        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    elif version != SCHEMA_VERSION:
                        raise StorageError(f"unsupported SQLite schema {version}")
        except (sqlite3.Error, StorageError) as exc:
            if hasattr(self, "_conn"):
                self._conn.close()
            raise StorageError(f"cannot open {self.path}: {exc}") from exc

    def _execute(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        try:
            # Journal/Store 传来的 fn 在这里接收真实连接；其中的写入一起提交或回滚。
            with self._conn:
                return fn(self._conn)
        except sqlite3.Error as exc:
            raise StorageError(f"SQLite transaction failed: {exc}") from exc

    def call(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise StorageError("database is closed")
        if threading.get_ident() == self._thread_id:
            # Store.async_call 已在此线程时直接复用连接，避免再次排队等待自己而死锁。
            return fn(self._conn)
        return self._executor.submit(self._execute, fn).result()

    async def acall(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise StorageError("database is closed")
        # 等待时让出事件循环。shield 保护已投递的操作，调用方仍可能收到取消；
        # RunJournal.save 还会等提交结束并同步版本，随后才向上抛出取消。
        return await asyncio.shield(asyncio.wrap_future(self._executor.submit(self._execute, fn)))

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        def read(conn: sqlite3.Connection) -> dict[str, Any] | None:
            row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            data = dict(row)
            for key in ("checkpoint", "metadata"):
                data[key] = json.loads(data[key]) if data[key] else None
            return data

        return self.call(read)

    async def start_instance(self) -> None:
        # Core 在开放 TCP 入口前先独占数据库，再接管上一代留下的状态。
        self._lock = InstanceLock(Path(str(self.path) + ".lock"))

        def start(conn: sqlite3.Connection) -> None:
            generation = conn.execute(
                "SELECT COALESCE(MAX(generation),0)+1 FROM daemons"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO daemons VALUES(?,?,?,?,?,NULL)",
                (
                    self.instance_id,
                    generation,
                    os.getpid(),
                    now(),
                    now(),
                ),
            )
            # running 只能说明旧进程没记下结束；executing 也不能证明外部操作未发生。
            # 因此标记中断/未知，等待恢复决策；已成功、取消或放弃的 Run 保持终态。
            conn.execute("UPDATE runs SET status='interrupted',owner=NULL WHERE status='running'")
            conn.execute("UPDATE tool_calls SET status='unknown' WHERE status='executing'")
            for row in conn.execute("SELECT data FROM sessions").fetchall():
                data = json.loads(row[0])
                if data["status"] == "running":
                    data["status"] = "interrupted"
                    put_session(conn, data)

        try:
            await self.acall(start)
        except BaseException:
            self._lock.close()
            self._lock = None
            raise

    async def heartbeat(self) -> None:
        await self.acall(
            lambda conn: conn.execute(
                "UPDATE daemons SET heartbeat=? WHERE instance_id=?",
                (now(), self.instance_id),
            )
        )

    async def persist_event(self, data: dict[str, Any]) -> dict[str, Any]:
        def persist(conn: sqlite3.Connection) -> dict[str, Any]:
            sid = data.get("session_id")
            if not sid and data.get("run_id"):
                row = conn.execute(
                    "SELECT session_id FROM runs WHERE id=?", (data["run_id"],)
                ).fetchone()
                if row is not None:
                    data["session_id"] = row[0]
            return put_event(conn, data)

        return await self.acall(persist)

    async def events(
        self,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        after_id: int = 0,
        after_seq: int = 0,
    ) -> list[dict[str, Any]]:
        def read(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            if run_id is not None:
                rows = conn.execute(
                    "SELECT data FROM events WHERE sequence_key=? AND seq>? ORDER BY id",
                    (run_id, after_seq),
                )
            else:
                rows = conn.execute(
                    "SELECT data FROM events WHERE session_id=? AND id>? ORDER BY id",
                    (session_id, after_id),
                )
            return [json.loads(row[0]) for row in rows]

        return await self.acall(read)

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.call(
                lambda conn: conn.execute(
                    "UPDATE daemons SET stopped_at=? WHERE instance_id=?",
                    (now(), self.instance_id),
                )
            )
        finally:
            self._executor.submit(self._conn.close).result()
            self._closed = True
            self._executor.shutdown(wait=True)
            if self._lock is not None:
                self._lock.close()
                self._lock = None
