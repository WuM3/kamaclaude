from __future__ import annotations

import json
import re
import sqlite3
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kama_claude.core.memory.intent import explicit_fact
from kama_claude.core.memory.model import COMMAND_LABELS
from kama_claude.core.memory.project import project_id

_MAKEFILES = {"makefile", "gnumakefile"}
_RULE_FILES = {"agents.md", "contributing.md", ".kama/context.md"}
_SOURCES = _MAKEFILES | _RULE_FILES | {"pyproject.toml", ".editorconfig"}
_PAGE = re.compile(r"^\[read_file offset=(\d+) next_offset=(\d+) eof=(true|false)\]\r?\n")
_TARGET = re.compile(r"^([\w.-]+):([^=]*?)(?:\s*#.*)?$")
_FIELD = re.compile(r"^([\w-]+)\s*=")
_TARGET_KEYS = {
    label: key for key, labels in COMMAND_LABELS.items() for label in labels if label.isascii()
}
_SETTINGS = {
    "line-length": "convention.line_length",
    "requires-python": "convention.python_version",
    "indent_style": "convention.indent_style",
    "indent_size": "convention.indentation",
    "charset": "convention.encoding",
    "end_of_line": "convention.line_ending",
}


@dataclass(frozen=True)
class FactEvidence:
    key: str
    content: str
    path: str
    tool_use_id: str
    quote: str


def _complete_reads(
    directory: Path, rows: list[sqlite3.Row],
) -> dict[str, list[tuple[str, str]]]:
    root = Path(project_id(directory))
    pending: dict[str, tuple[int, list[tuple[str, str]]]] = {}
    completed: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        params = json.loads(row["params"])
        result = json.loads(row["result"])
        path, text = params.get("path"), result.get("content")
        if result.get("is_error") or not isinstance(path, str) or not isinstance(text, str):
            continue
        resolved = (directory / path).resolve()
        if not resolved.is_relative_to(root):
            continue
        source = resolved.relative_to(root).as_posix().casefold()
        if source not in _SOURCES:
            continue
        offset = params.get("offset", 0)
        header = _PAGE.match(text)
        eof = True
        if header:
            text = text[header.end():]
            if offset != int(header[1]) or offset + len(text) != int(header[2]):
                continue
            eof = header[3] == "true"
        elif offset != 0:
            continue
        if offset == 0:
            pending[source] = (0, [])
            completed.pop(source, None)
        expected, pages = pending.get(source, (-1, []))
        if offset != expected or offset + len(text) > 32_000:
            continue
        pages.append((row["tool_use_id"], text))
        if eof:
            completed[source] = pages
            pending.pop(source, None)
        else:
            pending[source] = (offset + len(text), pages)
    return completed


def _make_facts(text: str) -> Iterator[tuple[str, str, str]]:
    lines = text.splitlines()
    for index, line in enumerate(lines[:-1]):
        target = _TARGET.fullmatch(line)
        if not target or target[1] not in _TARGET_KEYS or not lines[index + 1].startswith("\t"):
            continue
        key = _TARGET_KEYS[target[1]]
        recipe = lines[index + 1].strip().lstrip("@-+").strip()
        has_more = index + 2 < len(lines) and lines[index + 2].startswith("\t")
        if not target[2].strip() and not has_more and recipe and not (
            "$" in recipe or recipe.endswith("\\") or recipe.startswith("#")
        ):
            yield key, recipe, lines[index + 1].strip()
        else:
            yield key, f"make {target[1]}", line


def _toml_facts(text: str) -> Iterator[tuple[str, str, str]]:
    try:
        tables: list[dict[str, Any]] = [tomllib.loads(text)]
    except tomllib.TOMLDecodeError:
        return
    confirmed: dict[str, set[str | int]] = {}
    for table in tables:
        for name, value in table.items():
            if isinstance(value, dict):
                tables.append(value)
            elif (name in COMMAND_LABELS or name in _SETTINGS) and type(value) in (str, int):
                confirmed.setdefault(name, set()).add(value)
    for line in text.splitlines():
        quote = line.strip()
        field = _FIELD.match(quote)
        if not field or field[1] not in confirmed:
            continue
        name = field[1]
        try:
            value = tomllib.loads(quote).get(name)
        except tomllib.TOMLDecodeError:
            continue
        if type(value) not in (str, int) or value not in confirmed[name]:
            continue
        if name in COMMAND_LABELS and isinstance(value, str):
            yield name, value.strip(), quote
        elif name in _SETTINGS:
            yield _SETTINGS[name], f"{name} = {value}", quote


def _rule_facts(path: str, text: str) -> Iterator[tuple[str, str, str]]:
    in_section = False
    in_fence = False
    for line in text.splitlines():
        quote = line.strip()
        if path == ".editorconfig":
            if quote.startswith("["):
                in_section = quote == "[*]"
            field = _FIELD.match(quote)
            if in_section and field and field[1] in _SETTINGS and quote.partition("=")[2].strip():
                yield _SETTINGS[field[1]], quote, quote
        elif quote.startswith(("```", "~~~")):
            in_fence = not in_fence
        elif not in_fence:
            fact = explicit_fact(quote.lstrip("-* ").strip())
            if fact:
                yield fact[0], fact[1], quote


def project_evidence(directory: Path, rows: list[sqlite3.Row]) -> list[FactEvidence]:
    facts: dict[tuple[str, str, str], FactEvidence] = {}
    for path, pages in _complete_reads(directory, rows).items():
        text = "".join(page for _, page in pages)
        if path in _MAKEFILES:
            declarations = _make_facts(text)
        elif path == "pyproject.toml":
            declarations = _toml_facts(text)
        else:
            declarations = _rule_facts(path, text)
        for key, content, quote in declarations:
            if not 0 < len(content) <= 600 or not 0 < len(quote) <= 650:
                continue
            tool_use_id = next((call for call, page in pages if quote in page), None)
            if tool_use_id is not None:
                facts[(key, content, path)] = FactEvidence(key, content, path, tool_use_id, quote)
    return list(facts.values())
