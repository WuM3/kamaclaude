from __future__ import annotations

import re
from collections.abc import Iterable

from kama_claude.core.compact.budget import estimate_tokens
from kama_claude.core.memory.model import COMMAND_LABELS

_WORD = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_STOP_WORDS = frozenset("a an are can do for how i in is of on please the to what we".split())
_SHARED_COMMAND_TERMS = frozenset(
    (
        "命令 command run exec check verify validate shell "
        "bash cmd powershell pwsh python python3 node npx npm pnpm yarn uv pip pipx "
        "cargo go dotnet make py js ts sh ps1"
    ).split()
)
_COMMAND_ALIASES = {
    key: re.compile(
        "|".join(
            rf"(?<![a-z0-9]){re.escape(label)}(?![a-z0-9])" if label.isascii()
            else re.escape(label)
            for label in labels
        ),
        re.IGNORECASE,
    )
    for key, labels in COMMAND_LABELS.items()
}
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


def command_relevance(key: str, query: str, terms: set[str], content: str) -> int:
    # Category aliases and specific tool names are evidence. Shared executables are not.
    alias = _COMMAND_ALIASES[key].search(query)
    specific_terms = terms.intersection(search_terms(content)) - _SHARED_COMMAND_TERMS
    return 3 * bool(alias) + len(specific_terms)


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
