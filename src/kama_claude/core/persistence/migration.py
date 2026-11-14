from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from kama_claude.core.persistence.database import (
    Database,
    StorageError,
    dumps,
    now,
    put_event,
    put_session,
    replace_thread,
)
from kama_claude.core.session.model import Session


def migrate_legacy(db: Database, root: Path) -> list[dict[str, Any]]:
    """Import each legacy session atomically, preserving damaged rows in a backup/report."""
    # Core 启动时和显式迁移脚本调用；按源文件内容计算指纹，让重复执行不重复导入。
    reports: list[dict[str, Any]] = []
    for meta in sorted(root.glob("*/meta.json")):
        directory = meta.parent
        files = [
            meta,
            *sorted(directory.glob("thread*.jsonl*")),
            *sorted(directory.glob("runs/*/events.jsonl")),
        ]
        digest = hashlib.sha256()
        for path in files:
            digest.update(str(path.relative_to(directory)).encode())
            digest.update(path.read_bytes())
        fingerprint = digest.hexdigest()
        source = str(directory.resolve())
        previous = db.call(
            lambda conn: conn.execute(
                "SELECT fingerprint,report FROM migrations WHERE source=?",
                (source,),
            ).fetchone()
        )
        if previous is not None:
            # 源资料变化时只报告冲突，不拿旧 JSONL 覆盖已经在 SQLite 中继续使用的会话。
            report = json.loads(previous[1])
            report["status"] = "unchanged" if previous[0] == fingerprint else "conflict"
            reports.append(report)
            continue
        report = {"source": source, "status": "imported", "damaged_rows": [], "messages": 0}
        backup = root / ".legacy-backup" / directory.name / fingerprint
        # 先备份再进入事务；损坏行即使无法解析，原始字节仍在源文件和备份中保留。
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(directory, backup, dirs_exist_ok=True)
        report["backup"] = str(backup)
        try:
            data = json.loads(meta.read_text("utf-8"))
            session = Session.from_dict(data)
            if session.id != directory.name:
                raise ValueError("metadata id differs from directory")
            if session.status == "running":
                session.status = "waiting_for_input"  # 旧资料没有可靠检查点，只能继续新一轮聊天。
            messages: list[dict[str, Any]] = []
            path = directory / "thread.jsonl"
            if path.exists():
                for number, line in enumerate(path.read_bytes().splitlines(), 1):
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or row.get("role") not in (
                            "user",
                            "assistant",
                        ):
                            raise ValueError("invalid role")
                        content = row["content"]
                        if not isinstance(content, str) and not (
                            isinstance(content, list) and all(isinstance(b, dict) for b in content)
                        ):
                            raise ValueError("invalid content")
                        messages.append({"role": row["role"], "content": content})
                    except (ValueError, KeyError, TypeError):
                        report["damaged_rows"].append(f"thread.jsonl:{number}")
            report["messages"] = len(messages)

            def import_session(conn: sqlite3.Connection) -> None:
                # 一个会话的元数据、消息、事件和迁移记录共用事务；失败则一起回滚。
                # 旧事件用于查看历史，不据此伪造可执行的 Run 检查点。
                if conn.execute("SELECT 1 FROM sessions WHERE id=?", (session.id,)).fetchone():
                    raise ValueError("session already exists; refusing to overwrite")
                put_session(conn, session.to_dict())
                replace_thread(conn, session.id, session.id, messages)
                for run_path in sorted(directory.glob("runs/*/events.jsonl")):
                    for number, line in enumerate(run_path.read_bytes().splitlines(), 1):
                        try:
                            event = json.loads(line)
                            if not isinstance(event, dict) or not isinstance(
                                event.get("type"), str
                            ):
                                raise ValueError("invalid event")
                            event["session_id"] = session.id
                            event.setdefault("run_id", run_path.parent.name)
                            put_event(conn, event)
                        except (ValueError, TypeError):
                            report["damaged_rows"].append(
                                f"{run_path.relative_to(directory)}:{number}"
                            )
                conn.execute(
                    "INSERT INTO migrations VALUES(?,?,?,?)",
                    (source, fingerprint, dumps(report), now()),
                )

            db.call(import_session)
        except StorageError as exc:
            report["status"] = "failed"
            report["error"] = str(exc)
            reports.append(report)
            (root / "migration-report.json").write_text(
                json.dumps(reports, ensure_ascii=False, indent=2),
                "utf-8",
            )
            raise
        except (ValueError, KeyError, TypeError) as exc:
            report["status"] = "failed"
            report["error"] = str(exc)
        reports.append(report)
    if reports:
        (root / "migration-report.json").write_text(
            json.dumps(reports, ensure_ascii=False, indent=2),
            "utf-8",
        )
    return reports
