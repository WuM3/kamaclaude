from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kama_claude.core.persistence.database import (
    Database,
    dumps,
    now,
    put_session,
    read_thread,
    replace_thread,
)
from kama_claude.core.session.model import Session

logger = logging.getLogger(__name__)

MessageContent = str | list[dict[str, Any]]


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionStore:
    # Core 传入 database 时以 SQLite 为主存储；省略时保留旧文件后端供迁移和兼容。
    def __init__(self, root: Path, *, database: Path | None = None) -> None:
        self._root = root.expanduser()
        self._root.mkdir(parents=True, exist_ok=True)
        self.db = Database(database) if database is not None else None

    async def async_call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        # 保留文件存储接口；实际 daemon 的 SQLite 和文件导出均在专用线程上执行。
        operation = getattr(self, method)
        if self.db is not None:
            return await self.db.acall(lambda conn: operation(*args, **kwargs))
        return await asyncio.to_thread(operation, *args, **kwargs)

    def list_sessions(self) -> list[Session]:
        if self.db is not None:
            rows = self.db.call(
                lambda conn: conn.execute(
                    "SELECT data FROM sessions ORDER BY updated_at DESC,id"
                ).fetchall()
            )
            return [Session.from_dict(json.loads(row[0])) for row in rows]
        return [self.read_meta(path.parent.name) for path in self._root.glob("*/meta.json")]

    # 返回指定 session 的目录路径
    def session_dir(self, sid: str) -> Path:
        if not sid or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in sid
        ):
            raise ValueError("invalid session id")
        return self._root / sid

    # 返回指定 session 下的 runs 目录路径
    def runs_dir(self, sid: str) -> Path:
        return self.session_dir(sid) / "runs"

    # 保存会话元数据：实际 Core 写 SQLite，兼容文件后端写 meta.json。
    def write_meta(self, session: Session) -> None:
        if self.db is not None:
            self.db.call(lambda conn: put_session(conn, session.to_dict()))
            return
        path = self.session_dir(session.id)
        path.mkdir(parents=True, exist_ok=True)
        (path / "meta.json").write_text(
            json.dumps(session.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # 从当前主存储读取会话元数据。
    def read_meta(self, sid: str) -> Session:
        if self.db is not None:
            row = self.db.call(
                lambda conn: conn.execute(
                    "SELECT data FROM sessions WHERE id=?",
                    (sid,),
                ).fetchone()
            )
            if row is None:
                raise FileNotFoundError(sid)
            return Session.from_dict(json.loads(row[0]))
        data = json.loads((self.session_dir(sid) / "meta.json").read_text(encoding="utf-8"))
        return Session.from_dict(data)

    # 追加一条模型消息；数据库保存当前消息与归档，文件后端追加 thread.jsonl。
    def append_message(
        self,
        sid: str,
        role: str,
        content: MessageContent,
        run_id: str | None = None,
    ) -> None:
        if self.db is not None:

            def append(conn: Any) -> None:
                messages = read_thread(conn, sid)
                messages.append({"role": role, "content": content})
                replace_thread(conn, sid, sid, messages, run_id)

            self.db.call(append)
            return
        # 正常 Core 已在上面的数据库分支返回；下面只在没有配置 database 的文件后端中执行。
        # role/content 是之后要交给模型的消息；ts/run_id 只供本地排查“哪一轮写的”。
        row: dict[str, Any] = {"ts": _now(), "role": role, "content": content}
        if run_id is not None:
            row["run_id"] = run_id
        path = self.session_dir(sid)
        path.mkdir(parents=True, exist_ok=True)
        with (path / "thread.jsonl").open("ab+") as f:
            # 上次写入若被中断，先结束残行，防止本轮 user 消息也被拼进损坏的 JSON。
            if f.tell():
                f.seek(-1, 2)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))

    # 批量追加本次 Run 的消息；S8 Loop 的逐工具提交由 RunJournal 统一完成。
    def append_messages(
        self,
        sid: str,
        messages: list[dict[str, Any]],
        run_id: str,
    ) -> None:
        if self.db is not None:
            self.db.call(
                lambda conn: replace_thread(
                    conn,
                    sid,
                    sid,
                    read_thread(conn, sid) + messages,
                    run_id,
                )
            )
            return
        for msg in messages:
            self.append_message(
                sid,
                role=str(msg["role"]),
                content=msg["content"],
                run_id=run_id,
            )

    # 返回本会话当前要继续使用的消息；正常 Core 从数据库读取，不以 thread.jsonl 为来源。
    def read_messages(
        self,
        sid: str,
        *,
        limit: int = 8_000,
        keep: int = 4_000,
        truncate: bool = True,
    ) -> list[dict[str, Any]]:
        if self.db is not None:
            from kama_claude.core.compact.budget import truncate_tool_results

            # read_thread 只取 active=1；可能读到“摘要 + 压缩以后新增的消息”。
            clean = self._trim_orphan_tool_use(self.db.call(lambda conn: read_thread(conn, sid)))
            return truncate_tool_results(clean, limit=limit, keep=keep) if truncate else clean
        path = self.session_dir(sid) / "thread.jsonl"
        if not path.exists():
            return []

        messages: list[dict[str, Any]] = []
        for line_no, line in enumerate(path.read_bytes().splitlines(), start=1):
            if not line:
                continue
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("skip broken thread row sid=%s line=%s", sid, line_no)
                continue
            if not isinstance(row, dict):
                logger.warning("skip invalid thread row sid=%s line=%s", sid, line_no)
                continue
            role = row.get("role")
            if role not in ("user", "assistant"):
                logger.warning(
                    "skip unknown thread role sid=%s line=%s role=%s",
                    sid,
                    line_no,
                    role,
                )
                continue
            content = row.get("content", "")
            if not isinstance(content, str) and not (
                isinstance(content, list) and all(isinstance(block, dict) for block in content)
            ):
                logger.warning("skip invalid thread content sid=%s line=%s", sid, line_no)
                continue
            # 读取时去掉本地记录字段，不能把整条 JSONL（含 ts/run_id）直接发给模型 API。
            messages.append({"role": role, "content": content})

        from kama_claude.core.compact.budget import truncate_tool_results

        clean = self._trim_orphan_tool_use(messages)
        return truncate_tool_results(clean, limit=limit, keep=keep) if truncate else clean

    # 工具调用与紧随其后的整批结果原子恢复；不完整交互保留在磁盘，不发给模型。
    def _trim_orphan_tool_use(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        clean: list[dict[str, Any]] = []
        skip_result = False
        for index, msg in enumerate(messages):
            if skip_result:
                skip_result = False
                continue
            content = msg["content"]
            if not isinstance(content, list):
                clean.append(msg)
                continue

            uses = [b for b in content if b.get("type") == "tool_use"]
            if msg["role"] == "assistant" and uses:
                # 一条 assistant 可以请求多个工具；对应结果必须紧跟在下一条 user 中。
                # 例如调用编号是 [read-1, note-1]，结果也必须各有一个，不能缺少或重复。
                next_msg = messages[index + 1] if index + 1 < len(messages) else None
                results = (
                    next_msg["content"]
                    if next_msg is not None
                    and next_msg["role"] == "user"
                    and isinstance(next_msg["content"], list)
                    else []
                )
                use_ids = [b.get("id") for b in uses]
                result_ids = [
                    b.get("tool_use_id") for b in results if b.get("type") == "tool_result"
                ]
                if (
                    next_msg is not None
                    and all(isinstance(uid, str) and uid for uid in use_ids + result_ids)
                    and len(set(use_ids)) == len(use_ids)
                    and len(result_ids) == len(use_ids)
                    and set(result_ids) == set(use_ids)
                ):
                    clean.extend([msg, next_msg])
                    skip_result = True
                else:
                    # 不完整的整组交互只从本次模型输入中跳过，原始文件和后续新问题仍保留。
                    logger.warning("skip interrupted tool exchange in thread")
                continue

            # 没有相邻 tool_use 的 tool_result 不能进入 API；混合消息中的新文本仍保留。
            if msg["role"] == "user" and any(b.get("type") == "tool_result" for b in content):
                remaining = [b for b in content if b.get("type") != "tool_result"]
                if remaining:
                    clean.append({"role": "user", "content": remaining})
                continue
            clean.append(msg)
        return clean

    # 备份原始 thread 后写入摘要消息对
    def write_compacted(self, sid: str, messages: list[dict[str, Any]]) -> None:
        if self.db is not None:

            def compact(conn: Any) -> None:
                # 手动 /compact 把摘要设为当前历史；replace_thread 会保留原消息但标为 active=0。
                replace_thread(conn, sid, sid, messages)
                conn.execute(
                    "INSERT INTO summaries(session_id,messages,ts) VALUES(?,?,?)",
                    (sid, dumps(messages), now()),
                )

            self.db.call(compact)
            return
        directory = self.session_dir(sid)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "thread.jsonl"
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex[:8]
        temporary = directory / f".thread_{stamp}.tmp"
        backup = directory / f"thread_{stamp}.jsonl.bak"
        payload = "".join(
            json.dumps(
                {"ts": _now(), "role": msg["role"], "content": msg["content"]}, ensure_ascii=False
            )
            + "\n"
            for msg in messages
        ).encode("utf-8")
        try:
            with temporary.open("xb") as file:
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            if path.exists():
                shutil.copyfile(path, backup)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    # 读取 notes.md 全文，文件不存在时返回空字符串
    def read_notes(self, sid: str) -> str:
        # 主动笔记仍在单独文件中；Runner 每个新 Run 开始时读它，与数据库里的聊天历史分开。
        path = self.session_dir(sid) / "notes.md"
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8")

    # 将一条主动笔记追加到 notes.md
    def append_note(self, sid: str, content: str, run_id: str) -> None:
        path = self.session_dir(sid)
        path.mkdir(parents=True, exist_ok=True)
        with (path / "notes.md").open("a", encoding="utf-8") as f:
            f.write(f"## Note ({_now()}, {run_id})\n{content}\n\n")

    def export(self, sid: str, destination: Path) -> None:
        """Explicit compatibility export; exports never drive live execution."""
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "meta.json").write_text(
            json.dumps(self.read_meta(sid).to_dict(), ensure_ascii=False, indent=2),
            "utf-8",
        )
        messages = (
            self.db.call(lambda conn: read_thread(conn, sid))
            if self.db is not None
            else self.read_messages(sid, truncate=False)
        )
        (destination / "thread.jsonl").write_text(
            "".join(dumps(msg) + "\n" for msg in messages),
            "utf-8",
        )
        (destination / "notes.md").write_text(self.read_notes(sid), "utf-8")
