from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from kama_claude.core.compact.budget import truncate_tool_results
from kama_claude.core.tools.builtin.read_file import ReadFileTool


async def test_read_existing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "hello.txt"
    f.write_text("hello world", encoding="utf-8")
    result = await ReadFileTool().invoke({"path": f.name})
    assert not result.is_error
    assert result.content == "hello world"


async def test_file_not_found_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError):
        await ReadFileTool().invoke({"path": "missing.txt"})


# 功能：验证包含 `..` 的路径被拒绝并抛出 PermissionError
# 设计：传入 `"../secret.txt"` 这种最典型的目录遍历形式，确认安全边界第一道防线有效
async def test_path_traversal_dotdot_raises() -> None:
    with pytest.raises(PermissionError):
        await ReadFileTool().invoke({"path": "../secret.txt"})


# 功能：验证多级路径中嵌入的 `..` 经过路径规范化后也被正确检测
# 设计：使用 `"subdir/../../etc/passwd"` 测试路径 resolve 后的深度遍历，确认单层 `..` 过滤不足以覆盖此情况
async def test_path_traversal_nested_raises() -> None:
    with pytest.raises(PermissionError):
        await ReadFileTool().invoke({"path": "subdir/../../etc/passwd"})


async def test_large_file_can_be_read_past_old_512kb_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "big.txt"
    f.write_text("x" * (600 * 1024) + "末尾证据", encoding="utf-8")
    result = await ReadFileTool().invoke({"path": f.name})
    assert not result.is_error
    assert "next_offset=3500 eof=false" in result.content
    assert len(result.content) < 4000
    tail = await ReadFileTool().invoke({"path": f.name, "offset": 600 * 1024})
    assert "eof=true" in tail.content
    assert tail.content.endswith("末尾证据")


@pytest.mark.parametrize("budget", [8000, 200])
async def test_pages_round_trip_unicode_newlines_and_survive_s6_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int
) -> None:
    monkeypatch.chdir(tmp_path)
    original = ("中文🙂\r\nsource line\n" * 250) + "最后一行"
    (tmp_path / "source.txt").write_bytes(original.encode("utf-8"))
    tool = ReadFileTool(max_output_chars=budget)
    offset = 0
    pages = []
    while True:
        result = await tool.invoke({"path": "source.txt", "offset": offset})
        assert not result.is_error
        assert len(result.content) <= budget
        messages = [{"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "read", "content": result.content,
        }]}]
        assert truncate_tool_results(messages, limit=budget, keep=min(100, budget)) == messages
        header, body = result.content.split("\n", 1)
        match = re.fullmatch(r"\[read_file offset=(\d+) next_offset=(\d+) eof=(true|false)\]", header)
        assert match is not None and int(match[1]) == offset
        pages.append(body)
        next_offset = int(match[2])
        assert next_offset == offset + len(body)
        if match[3] == "true":
            break
        assert next_offset > offset
        offset = next_offset
    assert "".join(pages) == original


async def test_limit_is_characters_and_offset_past_eof_is_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file.txt").write_text("甲🙂乙末尾", encoding="utf-8")
    first = await ReadFileTool().invoke({"path": "file.txt", "limit": 2})
    assert first.content.endswith("\n甲🙂") and "next_offset=2 eof=false" in first.content
    last = await ReadFileTool().invoke({"path": "file.txt", "offset": 2})
    assert last.content.endswith("\n乙末尾") and "eof=true" in last.content
    beyond = await ReadFileTool().invoke({"path": "file.txt", "offset": 100})
    assert beyond.content == "[read_file offset=5 next_offset=5 eof=true]\n"


@pytest.mark.parametrize("params", [{"offset": -1}, {"offset": True}, {"limit": 0}, {"limit": 3501}])
async def test_invalid_page_arguments_are_rejected(params: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await ReadFileTool().invoke({"path": "source.txt", **params})


async def test_too_small_output_budget_reports_pagination_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "file.txt").write_text("x" * 100, encoding="utf-8")
    result = await ReadFileTool(max_output_chars=10).invoke({"path": "file.txt"})
    assert result.is_error and result.error_type == "schema_error"


async def test_empty_file_returns_empty_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "empty.txt"
    f.write_text("", encoding="utf-8")
    result = await ReadFileTool().invoke({"path": f.name})
    assert not result.is_error
    assert result.content == ""


async def test_absolute_path_is_rejected(tmp_path: Path) -> None:
    f = tmp_path / "outside.txt"
    f.write_text("outside", encoding="utf-8")
    with pytest.raises(PermissionError):
        await ReadFileTool().invoke({"path": str(f)})


async def test_link_outside_working_directory_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    try:
        (workspace / "link.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Creating symbolic links is unavailable on this system")
    monkeypatch.chdir(workspace)

    with pytest.raises(PermissionError):
        await ReadFileTool().invoke({"path": "link.txt"})
