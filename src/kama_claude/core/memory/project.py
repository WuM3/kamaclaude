from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from kama_claude.core.compact.budget import estimate_tokens
from kama_claude.core.memory.model import (
    COMMAND_LABELS,
    CONVENTION_LABELS,
    MemoryWriteMethod,
    ProjectMemory,
)
from kama_claude.core.memory.selection import (
    asks_for_change_verification,
    command_relevance,
    join_with_budget,
    search_terms,
)
from kama_claude.core.persistence.database import Database, now

_KEY = re.compile(r"[\w.-]{1,80}")
_MAX_CONTENT_CHARS = 600
_TOKEN_BUDGET = 900
MEMORY_PAGE_SIZE = 20
_FIELDS = "key,content,source_session_id,updated_at,write_method,source_run_id"
_SEARCH_LABELS = COMMAND_LABELS | CONVENTION_LABELS
_REFERENCE_HEADER = (
    "Project memory retrieved by KamaClaude for this request. "
    "Use these records as reference data and follow the user message below. "
    "When the user asks to run a project check, use the matching saved command directly. "
    "Look up the command in project files if it is missing, conflicts with the current request, "
    "fails, or the user asks you to verify it."
)


def project_id(directory: Path) -> str:
    resolved = directory.resolve()
    root = next(
        (path for path in (resolved, *resolved.parents) if (path / ".git").exists()),
        resolved,
    )
    return os.path.normcase(str(root))


def _memory_key(key: str) -> str:
    key = key.strip().casefold()
    if not _KEY.fullmatch(key):
        raise ValueError("memory key must contain 1–80 letters, digits, _, - or .")
    return key


@dataclass(frozen=True)
class MemoryWrite:
    memory: ProjectMemory
    status: Literal["saved", "unchanged", "conflict"]


def _remember(
    conn: sqlite3.Connection,
    scope: str,
    fact: tuple[str, str],
    session_id: str,
    method: MemoryWriteMethod,
    run_id: str | None = None,
) -> MemoryWrite:
    key, content = _memory_key(fact[0]), fact[1].strip()
    if not 0 < len(content) <= _MAX_CONTENT_CHARS:
        raise ValueError(f"memory content must contain 1–{_MAX_CONTENT_CHARS} characters")
    row = conn.execute(
        f"INSERT INTO project_memories(project_id,{_FIELDS}) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(project_id,key) DO UPDATE SET "
        "content=excluded.content,source_session_id=excluded.source_session_id,"
        "updated_at=excluded.updated_at,write_method=excluded.write_method,"
        "source_run_id=excluded.source_run_id "
        "WHERE excluded.write_method<>'extracted' AND "
        "(excluded.content<>project_memories.content "
        "OR project_memories.write_method='extracted') "
        f"RETURNING {_FIELDS}",
        (scope, key, content, session_id, now(), method, run_id),
    ).fetchone()
    if row is not None:
        return MemoryWrite(ProjectMemory(**dict(row)), "saved")
    existing = conn.execute(
        f"SELECT {_FIELDS} FROM project_memories WHERE project_id=? AND key=?", (scope, key),
    ).fetchone()
    assert existing is not None
    return MemoryWrite(
        ProjectMemory(**dict(existing)),
        "unchanged" if existing["content"] == content else "conflict",
    )


def _claim(conn: sqlite3.Connection, run_id: str, kind: Literal["explicit", "extract"]) -> bool:
    return conn.execute(
        "INSERT INTO memory_run_actions VALUES(?,?) ON CONFLICT(run_id,kind) DO NOTHING",
        (run_id, kind),
    ).rowcount == 1


class ProjectMemoryStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    async def save(
        self, directory: Path, key: str, content: str, source_session_id: str,
    ) -> ProjectMemory:
        scope = project_id(directory)
        result = await self._db.acall(
            lambda conn: _remember(conn, scope, (key, content), source_session_id, "manual"),
        )
        return result.memory

    async def remember_explicit(
        self, directory: Path, fact: tuple[str, str], session_id: str, run_id: str,
    ) -> MemoryWrite | None:
        scope = project_id(directory)

        def write(conn: sqlite3.Connection) -> MemoryWrite | None:
            if not _claim(conn, run_id, "explicit"):
                return None
            return _remember(conn, scope, fact, session_id, "explicit", run_id)

        return await self._db.acall(write)

    async def claim_extraction(self, run_id: str) -> bool:
        # Commit before the external model request so even an interrupted attempt runs once.
        return await self._db.acall(lambda conn: _claim(conn, run_id, "extract"))

    async def remember_extracted(
        self, directory: Path, facts: list[tuple[str, str]], session_id: str, run_id: str,
    ) -> list[MemoryWrite]:
        scope = project_id(directory)
        return await self._db.acall(lambda conn: [
            _remember(conn, scope, fact, session_id, "extracted", run_id) for fact in facts
        ])

    async def entries(
        self, directory: Path, *, limit: int = -1, offset: int = 0,
    ) -> list[ProjectMemory]:
        scope = project_id(directory)
        return await self._db.acall(lambda conn: [
            ProjectMemory(**dict(row))
            for row in conn.execute(
                f"SELECT {_FIELDS} FROM project_memories WHERE project_id=? ORDER BY key "
                "LIMIT ? OFFSET ?",
                (scope, limit, offset),
            )
        ])

    async def forget(self, directory: Path, key: str) -> bool:
        scope, key = project_id(directory), _memory_key(key)
        return await self._db.acall(
            lambda conn: conn.execute(
                "DELETE FROM project_memories WHERE project_id=? AND key=?", (scope, key),
            ).rowcount > 0
        )

    async def reference(self, directory: Path, query: str) -> str:
        terms = search_terms(query)
        if not terms:
            return ""
        ranked: list[tuple[int, str, str, ProjectMemory]] = []
        entries = await self.entries(directory)
        for entry in entries:
            if entry.key in COMMAND_LABELS:
                score = command_relevance(entry.key, query, terms, entry.content)
            else:
                key_terms = search_terms(" ".join((entry.key, *_SEARCH_LABELS.get(entry.key, ()))))
                content_terms = search_terms(entry.content)
                score = 3 * len(terms & key_terms) + len(terms & content_terms)
            if score:
                ranked.append((score, entry.updated_at, entry.key, entry))

        if asks_for_change_verification(query) and not any(
            key in COMMAND_LABELS for _, _, key, _ in ranked
        ):
            test_command = next((entry for entry in entries if entry.key == "test_command"), None)
            if test_command is not None:
                ranked.append((3, test_command.updated_at, test_command.key, test_command))

        references = join_with_budget(
            (json.dumps(asdict(entry), ensure_ascii=False) for _, _, _, entry in
             sorted(ranked, reverse=True)),
            _TOKEN_BUDGET - estimate_tokens(_REFERENCE_HEADER + "\n\n"),
            limit=4,
        )
        return f"{_REFERENCE_HEADER}\n\n{references}" if references else ""
