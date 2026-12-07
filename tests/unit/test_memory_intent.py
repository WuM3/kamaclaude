from __future__ import annotations

import pytest

from kama_claude.core.memory.intent import explicit_fact


@pytest.mark.parametrize("text", [
    "这次只跑单元测试",
    "这个仓库的测试命令是什么？",
    "如果我说「以后这个仓库统一用 `pytest`」，会发生什么？",
    "以后这个仓库统一用 `pytest`，然后执行它",
    "请记住这次用 pytest",
    "以后这个仓库不要使用 `pytest`",
])
def test_temporary_ambiguous_or_compound_requests_stay_in_chat(text: str) -> None:
    assert explicit_fact(text) is None


@pytest.mark.parametrize(("text", "expected"), [
    ("记住，本项目默认用 uv run pytest", ("test_command", "uv run pytest")),
    ("本仓库的测试命令改为 `python -m pytest`", ("test_command", "python -m pytest")),
    ("今后本仓库缩进统一用 4 个空格", ("convention.indentation", "缩进 = 4 个空格")),
    ("以后这个项目默认使用 PowerShell", ("convention.shell", "PowerShell")),
])
def test_standalone_project_directives(text: str, expected: tuple[str, str]) -> None:
    assert explicit_fact(text) == expected
