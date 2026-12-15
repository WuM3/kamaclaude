from __future__ import annotations

import re

from kama_claude.core.memory.model import COMMAND_LABELS, CONVENTION_LABELS

_SCOPE = r"(?:在)?(?:这个仓库|本仓库|当前仓库|这个项目|本项目|当前项目)(?:里|中)?"
_WHEN = r"(?:以后|今后|从现在起)"
_REMEMBER = r"(?:请)?(?:记住|记下|更新项目记忆)"
_DIRECTIVE = re.compile(
    rf"^(?:{_REMEMBER}[\s,，:：]*(?:{_SCOPE})?(?:{_WHEN})?"
    rf"|{_WHEN}(?:{_SCOPE})?|{_SCOPE}(?:{_WHEN})?)"
    r"[\s,，:：]*(?P<body>.+)$"
)
_VALUE = re.compile(
    r"^(?P<label>.*?)"
    r"(?P<verb>统一使用|统一用|一律使用|一律用|默认使用|默认用|更正为|改用|改成|改为|换成|使用|用|是|为)"
    r"\s*(?P<value>.+)$"
)
# Only standalone, unambiguous values may bypass chat and overwrite saved memory.
# Backtick-delimited literals are parsed separately so command arguments stay intact.
_AMBIGUOUS_VALUE = re.compile(
    r"[`，。；！？!?]|然后|并且|这次|本次|临时|暂时|还是|或者|是否|是不是|要不要"
    r"|什么|哪(?:个|条|种)|怎么|如何|为什么|能否|可否|不要|不用"
    r"|(?:吗|么|呢|吧|对不对|好不好|行不行|可不可以)$"
)
_COMMAND_PATTERNS = {
    "test_command": r"\b(?:pytest|unittest|vitest|jest)\b|\b(?:make|npm|pnpm|yarn|go|cargo|"
    r"dotnet)\s+(?:run\s+)?test\b",
    "lint_command": r"\b(?:ruff\s+check|eslint|flake8|pylint)\b|"
    r"\b(?:make|npm|pnpm)\s+(?:run\s+)?lint\b",
    "format_command": r"\b(?:ruff\s+format|black|prettier)\b",
    "build_command": r"\b(?:make|npm|pnpm|cargo|go|dotnet)\s+(?:run\s+)?build\b",
    "typecheck_command": r"\b(?:mypy|pyright|tsc)\b",
    "dev_command": r"\b(?:npm|pnpm|yarn)\s+(?:run\s+)?(?:dev|start)\b",
}
_RULE_LABELS = {
    label.casefold(): key for key, labels in CONVENTION_LABELS.items() for label in labels
}
_RULE_VALUES = {
    "convention.shell": r"(?:Windows\s+)?(?:PowerShell|pwsh|cmd(?:\.exe)?|bash|zsh)",
    "convention.python_version": r"Python\s+\d+\.\d+(?:\.\d+)?",
}


def explicit_fact(message: str) -> tuple[str, str] | None:
    """Recognize a standalone project directive without treating ordinary tasks as writes."""
    text = message.strip().rstrip("。！")
    match = _DIRECTIVE.fullmatch(text)
    if not match:
        return None
    statement = _VALUE.fullmatch(match["body"].strip().removeprefix("的"))
    if not statement:
        return None
    label = statement["label"].strip()
    value = statement["value"].strip()
    if re.search(r"这次|本次|这一轮|不要|不用|如果|是否|能否", label):
        return None
    if statement["verb"] in ("是", "为", "用", "使用") and not (
        re.match(_REMEMBER, text) or re.search(_WHEN, text[:match.start("body")])
    ):
        return None
    if value.startswith("`"):
        quoted = re.fullmatch(r"`([^`\r\n]+)`", value)
        if not quoted:
            return None
        value = quoted[1].strip()
    elif _AMBIGUOUS_VALUE.search(value):
        return None
    if not value or len(value) > 560:
        return None

    label = re.sub(r"\s+|之前的|原来的|现在的", "", label.casefold())
    for key, labels in COMMAND_LABELS.items():
        if label in labels or label == key:
            return key, value
    if label in _RULE_LABELS:
        return _RULE_LABELS[label], f"{label} = {value}"
    if not label:
        matches = [
            key for key, pattern in _COMMAND_PATTERNS.items()
            if re.search(pattern, value, re.IGNORECASE)
        ]
        if len(matches) == 1:
            return matches[0], value
        for key, pattern in _RULE_VALUES.items():
            if re.fullmatch(pattern, value, re.IGNORECASE):
                return key, value
    return None
