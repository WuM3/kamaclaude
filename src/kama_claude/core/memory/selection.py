from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from kama_claude.core.compact.budget import estimate_tokens
from kama_claude.core.memory.model import COMMAND_LABELS, ProjectMemory

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_STOP_WORDS = frozenset("a an are can do for how i in is of on please the to what we".split())
_SHARED_COMMAND_TERMS = frozenset(
    (
        "命令 command run exec check verify validate shell start format "
        "bash cmd powershell pwsh python python3 node npx npm pnpm yarn uv pip pipx "
        "cargo go dotnet make py js ts sh ps1"
    ).split()
)
# Expand search keys only. A query synonym must never grant permission to write memory.
_TOOLS = {
    "test_command": {"pytest", "unittest", "vitest", "jest"},
    "lint_command": {"eslint", "pylint", "flake8", "ruff"},
    "format_command": {"prettier", "black", "ruff"},
    "typecheck_command": {"mypy", "pyright", "tsc"},
}
_QUERY_ALIASES = {
    "test_command": ("单测",),
    "lint_command": ("ruff check", "linting"),
    "format_command": (
        "ruff format", "formatting", "format command", "run format",
        "format code", "format the code", "format 代码", "npm format",
    ),
    "typecheck_command": ("type check", "type checking"),
    "dev_command": ("启动服务", "dev server", "npm start", "start command"),
}
_COMMAND_ALIASES = {
    key: re.compile(
        "|".join(
            rf"(?<![a-z0-9]){re.escape(label)}(?![a-z0-9])" if label.isascii()
            else re.escape(label)
            for label in (*labels, *_QUERY_ALIASES.get(key, ()))
            if label not in {"start", "format"}  # Ambiguous outside a command phrase.
        ),
        re.IGNORECASE,
    )
    for key, labels in COMMAND_LABELS.items()
}
_NEGATED = re.compile(
    r"不要|不用|无需|不必|别跑|跳过|不跑|不执行|\b(?:skip|without|avoid|do not|don['’]t|not)\b",
    re.IGNORECASE,
)
_CLAUSE_BREAK = re.compile(
    r"[,，。；;！!？?\n]|但是|而是|只(?:做|跑|执行)|\b(?:but|instead)\b"
    rf"|(?={_NEGATED.pattern})", re.IGNORECASE,
)
_COMMAND_REQUEST = re.compile(
    r"命令|哪(?:一)?[条行]|(?:敲|输入|运行|执行|跑)\s*(?:哪|什么)"
    r"|\bcommands?\b|\b(?:what|which)\b.{0,24}\b(?:run|type|execute)\b",
    re.IGNORECASE,
)
_CHANGE_VERIFICATION = re.compile(
    r"验收|回归(?:验证|检查)|(?:运行|执行|跑|做)\s*(?:一遍)?\s*回归"
    r"|(?:验证|核对|确认|检查|自查|自检).{0,12}(?:改动|变更|补丁|修改)"
    r"|(?:改动|变更|补丁|修改|提交|合并).{0,12}(?:验证|核对|确认|自查|自检)"
    r"|\b(?:verify|verification|validate|validation|check|confirm)\b"
    r".{0,40}\b(?:changes?|patch|commit|merge)\b",
    re.IGNORECASE,
)
_PROJECT_CHECK_REQUEST = re.compile(
    r"(?:按照?|依照|沿用).{0,8}(?:仓库|项目).{0,12}(?:约定|标准|流程)"
    r".{0,12}(?:验收|回归|验证)"
    r"|\b(?:using|with|run)\b.{0,18}\b(?:repo(?:sitory)?|project)(?:['’]s)?\s+"
    r"(?:(?:usual|standard|existing)\s+)?(?:regression\s+)?(?:checks?|verification suite)\b",
    re.IGNORECASE,
)


def search_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for word in _WORD.findall(text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff":
            # Character pairs match overlapping Chinese phrases without a tokenizer dependency.
            terms.update(word[i:i + 2] for i in range(len(word) - 1))
        elif len(word) > 1 and word not in _STOP_WORDS:
            terms.add(word.removesuffix("s") if len(word) > 3 else word)
    return terms


# Unresolved scope can make an otherwise strong keyword match misleading.
_UNCLEAR_SCOPE = re.compile(
    r"免了|算了|不必了|不用了|先不|暂缓|不需要|除外|略过|省略|别做|别执行"
    r"|\b(?:except|unless|leave out|no need|not necessary)\b", re.IGNORECASE,
)
# A lexical miss alone is too broad: only consider plausible project operations.
_INDIRECT_CHECK = re.compile(
    r"用例|回归|验收|跑一遍|打包|编译|代码风格|代码规范|排版|启动项目|质量检查"
    r"|\b(?:format|reformat|style|regression|compile|package|launch|validate)\b"
    r".{0,30}\b(?:code|source|repo|project|suite|app|service|checks?)\b",
    re.IGNORECASE,
)


@dataclass
class CommandMatch:
    scores: dict[str, int]
    candidates: set[str]  # Empty means the local decision is final.


def match_commands(query: str, entries: Iterable[ProjectMemory]) -> CommandMatch:
    """Prefer named categories, then specific command terms, then generic verification."""
    requested: set[str] = set()
    positive: list[str] = []
    excluded_terms: set[str] = set()
    excluded_keys: set[str] = set()
    for clause in _CLAUSE_BREAK.split(query):
        if _NEGATED.match(clause):
            excluded_terms.update(search_terms(clause))
            excluded_keys.update(k for k, pat in _COMMAND_ALIASES.items() if pat.search(clause))
            continue
        positive.append(clause)
        requested.update(key for key, pattern in _COMMAND_ALIASES.items() if pattern.search(clause))

    text = " ".join(positive)
    terms = search_terms(text) - _SHARED_COMMAND_TERMS
    # Ruff spans two categories. Its subcommand or an explicit label resolves the choice.
    for key, tools in _TOOLS.items():
        if (terms & tools) - {"ruff", "black"}:
            requested.add(key)
    excluded_terms.difference_update(terms, _SHARED_COMMAND_TERMS)
    scores: dict[str, int] = {}
    eligible: set[str] = set()
    for entry in entries:
        if entry.key not in COMMAND_LABELS:
            continue
        content = search_terms(entry.content)
        if requested and entry.key not in requested:
            continue
        if excluded_terms & content:
            continue
        # An explicit tool mismatch is stronger evidence than a shared category.
        # Opaque wrappers such as "make test" don't tell us which tool they use.
        tools = _TOOLS.get(entry.key, set())
        if terms & tools and content & tools and not (terms & tools & content):
            continue
        eligible.add(entry.key)
        score = (3 if requested else 0) + len(terms & content)
        if score:
            scores[entry.key] = score

    # Never substitute tests for a requested but missing check, or undo an exclusion.
    if (
        not scores and not requested and not excluded_terms and "test_command" in eligible
        and asks_for_change_verification(text)
    ):
        scores["test_command"] = 3
    if scores and (_UNCLEAR_SCOPE.search(query) or (
        len(scores) > 1 and (not requested or re.search(r"只(?:做|跑|执行)|\bonly\b", query, re.I))
    )):
        return CommandMatch(scores, set(scores))
    if not scores and not requested and _INDIRECT_CHECK.search(text):
        return CommandMatch(scores, eligible - excluded_keys)
    return CommandMatch(scores, set())


def asks_for_change_verification(query: str) -> bool:
    return bool(
        _PROJECT_CHECK_REQUEST.search(query)
        or (_CHANGE_VERIFICATION.search(query) and _COMMAND_REQUEST.search(query))
    )


def join_with_budget(items: Iterable[str], budget: int, *, limit: int) -> str:
    selected: list[str] = []
    for item in items:
        cost = estimate_tokens(item + "\n\n")
        if cost > budget:
            continue
        selected.append(item)
        budget -= cost
        if len(selected) == limit:
            break
    return "\n\n".join(selected)
