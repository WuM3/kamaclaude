from __future__ import annotations

import json
import logging
import os
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kama_claude.core.session.model import Session

logger = logging.getLogger(__name__)

MessageContent = str | list[dict[str, Any]]


# 返回当前 UTC 时间的 ISO 8601 字符串
def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionStore:
    # 初始化 session 文件存储根目录
    def __init__(self, root: Path) -> None:
        self._root = root.expanduser()
        self._root.mkdir(parents=True, exist_ok=True)

    # 返回指定 session 的目录路径
    def session_dir(self, sid: str) -> Path:
        return self._root / sid

    # 返回指定 session 下的 runs 目录路径
    def runs_dir(self, sid: str) -> Path:
        return self.session_dir(sid) / "runs"

    # 将 session meta 写入 meta.json
    def write_meta(self, session: Session) -> None:
        path = self.session_dir(session.id)
        path.mkdir(parents=True, exist_ok=True)
        (path / "meta.json").write_text(
            json.dumps(session.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # 从 meta.json 读取 session meta
    def read_meta(self, sid: str) -> Session:
        data = json.loads((self.session_dir(sid) / "meta.json").read_text(encoding="utf-8"))
        return Session.from_dict(data)

    # 追加一条 Anthropic API 消息到 thread.jsonl
    def append_message(
        self,
        sid: str,
        role: str,
        content: MessageContent,
        run_id: str | None = None,
    ) -> None:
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

    # 批量追加一次 run 新产生的消息到 thread.jsonl
    def append_messages(
        self,
        sid: str,
        messages: list[dict[str, Any]],
        run_id: str,
    ) -> None:
        for msg in messages:
            self.append_message(
                sid,
                role=str(msg["role"]),
                content=msg["content"],
                run_id=run_id,
            )

    # 读取完整 thread 并返回可直接传给 Anthropic 的 messages
    def read_messages(
        self, sid: str, *, limit: int = 8_000, keep: int = 4_000, truncate: bool = True,
    ) -> list[dict[str, Any]]:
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
                    if next_msg is not None and next_msg["role"] == "user"
                    and isinstance(next_msg["content"], list) else []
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
        directory = self.session_dir(sid)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "thread.jsonl"
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f") + "_" + uuid.uuid4().hex[:8]
        temporary = directory / f".thread_{stamp}.tmp"
        backup = directory / f"thread_{stamp}.jsonl.bak"
        payload = "".join(
            json.dumps({"ts": _now(), "role": msg["role"], "content": msg["content"]},
                       ensure_ascii=False) + "\n" for msg in messages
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
