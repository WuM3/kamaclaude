from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from kama_claude.core.tools.builtin.bash import BashTool
from kama_claude.core.tools.builtin.list_dir import ListDirTool
from kama_claude.core.tools.builtin.write_file import WriteFileTool

# ── bash ──────────────────────────────────────────────────────────────────────

# 功能：验证成功命令的 stdout 出现在 ToolResult.content 中，is_error 为 False
# 设计：用 echo 命令避免外部依赖，直接比较输出内容，无需 mock
@pytest.mark.asyncio
async def test_bash_success_stdout() -> None:
    result = await BashTool().invoke({"command": "echo hello"})
    assert not result.is_error
    assert "hello" in result.content


# 功能：验证非零退出码时 is_error=True 且 content 包含退出码标注
# 设计：`exit 2` 是最简单的非零退出；不依赖任何外部命令行为
@pytest.mark.asyncio
async def test_bash_nonzero_exit_is_error() -> None:
    result = await BashTool().invoke({"command": "exit 2"})
    assert result.is_error
    assert "[exit 2]" in result.content


# 功能：验证命令超时后 is_error=True，error_type 为 "timeout"
# 设计：使用当前虚拟环境的 Python 等待五秒，兼容 Windows 并避免依赖外部 sleep 命令
@pytest.mark.asyncio
async def test_bash_timeout() -> None:
    result = await BashTool().invoke({
        "command": f'"{Path(sys.executable).as_posix()}" -c "import time; time.sleep(5)"', "timeout": 1,
    })
    assert result.is_error
    assert result.error_type == "timeout"


# 功能：工具被取消时结束其子进程，取消信号仍向 AgentRunner 传播
# 设计：捕获真实命令进程，在启动后取消调用，检查进程已回收且没有吞掉 CancelledError
async def test_bash_cancellation_reaps_process(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    process: asyncio.subprocess.Process | None = None
    tool = BashTool()
    original = tool._start_process

    # 保存实际创建的进程，避免依赖额外的操作系统进程查询命令
    async def capture(command: str) -> asyncio.subprocess.Process:
        nonlocal process
        process = await original(command)
        started.set()
        return process

    monkeypatch.setattr(tool, "_start_process", capture)
    task = asyncio.create_task(tool.invoke({
        "command": f'"{Path(sys.executable).as_posix()}" -c "import time; time.sleep(5)"',
    }))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 4)
        assert process is not None and process.returncode is not None
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if process is not None:
            await tool._stop_process(process)


# 功能：验证 stderr 被合并到 stdout 输出中
# 设计：只写 stderr 的命令（>&2 echo），输出应该出现在合并后的 content 里
@pytest.mark.asyncio
async def test_bash_stderr_merged() -> None:
    result = await BashTool().invoke({"command": "echo err >&2"})
    assert not result.is_error
    assert "err" in result.content


# 功能：bash 工具确实支持 Bash 语法、管道、head 和中文输出
# 设计：使用 cmd 不支持的 ANSI-C 引号及管道命令，复现 README 中 Windows 找不到 head 的问题
async def test_bash_supports_posix_pipeline_and_utf8() -> None:
    result = await BashTool().invoke({"command": "printf '%s\\n' $'中文' 'second' | head -n 1"})
    assert not result.is_error, result.content
    assert result.content.strip() == "中文"


# 功能：命令工具中的 Python 与 Core 使用同一个项目虚拟环境
# 设计：从实际命令输出读取解释器路径，检查 Git Bash 环境调整没有切换到全局 Python
async def test_bash_preserves_python_environment() -> None:
    result = await BashTool().invoke({
        "command": "python -c 'import sys; print(sys.executable)'",
    })
    assert not result.is_error, result.content
    assert Path(result.content.strip()).resolve() == Path(sys.executable).resolve()


# 功能：多字节 UTF-8 输出按字节上限截断，避免中文输出超出工具声明的大小
# 设计：将上限缩小并通过真实 Python 子进程输出中文，检查截断标记前的实际 UTF-8 字节数
async def test_bash_output_limit_counts_utf8_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    from kama_claude.core.tools.builtin import bash

    monkeypatch.setattr(bash, "_MAX_OUTPUT_BYTES", 1023)
    result = await BashTool().invoke({
        "command": "python -c \"import sys; sys.stdout.write('\\u4e2d' * 1000)\"",
    })
    assert not result.is_error, result.content
    assert result.content.endswith("\n[truncated]")
    assert len(result.content.removesuffix("\n[truncated]").encode("utf-8")) == 1023


async def test_bash_decodes_native_windows_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from kama_claude.core.tools.builtin import bash

    monkeypatch.setattr(bash.locale, "getencoding", lambda: "cp936")
    encoded = "中文输出".encode("cp936").hex()
    result = await BashTool().invoke({
        "command": f"python -c \"import sys; sys.stdout.buffer.write(bytes.fromhex('{encoded}'))\"",
    })
    assert not result.is_error, result.content
    assert result.content == "中文输出"


async def test_bash_truncation_keeps_complete_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    from kama_claude.core.tools.builtin import bash

    monkeypatch.setattr(bash, "_MAX_OUTPUT_BYTES", 1024)
    result = await BashTool().invoke({
        "command": "python -c \"import sys; sys.stdout.write('\\u4e2d' * 1000)\"",
    })
    assert not result.is_error, result.content
    assert result.content == "中" * 341 + "\n[truncated]"


# ── write_file ────────────────────────────────────────────────────────────────

# 功能：验证 write_file 写入文件后内容可以被读取，返回字节数
# 设计：写入临时目录，断言文件存在且内容一致；用 tmp_path fixture 自动清理
@pytest.mark.asyncio
async def test_write_file_creates_and_returns_size(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    result = await WriteFileTool().invoke(
        {"path": str(target), "content": "hello world"}
    )
    assert not result.is_error
    assert "11" in result.content  # "hello world" = 11 bytes
    assert target.read_text() == "hello world"


# 功能：验证 write_file 自动创建不存在的父目录
# 设计：路径包含两层不存在的子目录，确认写入后目录结构被创建
@pytest.mark.asyncio
async def test_write_file_creates_parent_dirs(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b" / "file.txt"
    result = await WriteFileTool().invoke({"path": str(target), "content": "x"})
    assert not result.is_error
    assert target.exists()


# 功能：验证 write_file 拒绝包含 .. 的路径并抛出 PermissionError
# 设计：.. 路径遍历与 read_file 遵循相同规则，用相同的断言模式保持一致性
@pytest.mark.asyncio
async def test_write_file_rejects_traversal() -> None:
    with pytest.raises(PermissionError):
        await WriteFileTool().invoke({"path": "../secret.txt", "content": "x"})


# ── list_dir ──────────────────────────────────────────────────────────────────

# 功能：验证 list_dir 输出包含目录中的文件名
# 设计：在 tmp_path 创建已知结构，断言文件名出现在 content 中；不约束格式细节
@pytest.mark.asyncio
async def test_list_dir_shows_files(tmp_path: Path) -> None:
    (tmp_path / "foo.py").write_text("x")
    (tmp_path / "bar.md").write_text("y")
    result = await ListDirTool().invoke({"path": str(tmp_path)})
    assert not result.is_error
    assert "foo.py" in result.content
    assert "bar.md" in result.content


# 功能：验证 list_dir 按 max_depth 限制递归深度（depth=1 时不展示孙级目录内容）
# 设计：创建 parent/child/grandchild 三层，depth=1 时 grandchild 不应出现在输出中
@pytest.mark.asyncio
async def test_list_dir_respects_max_depth(tmp_path: Path) -> None:
    child = tmp_path / "child"
    child.mkdir()
    grandchild = child / "grandchild"
    grandchild.mkdir()
    (grandchild / "deep.txt").write_text("x")

    result = await ListDirTool().invoke({"path": str(tmp_path), "max_depth": 1})
    assert not result.is_error
    assert "child" in result.content
    assert "deep.txt" not in result.content


# 功能：验证对不存在的路径 list_dir 抛出 FileNotFoundError
# 设计：直接传入不存在的路径字符串，预期抛出标准异常（invocation.py 捕获后返回 error ToolResult）
@pytest.mark.asyncio
async def test_list_dir_missing_path_raises() -> None:
    with pytest.raises(FileNotFoundError):
        await ListDirTool().invoke({"path": "/this/does/not/exist"})


# 功能：验证 list_dir 拒绝包含 .. 的路径
# 设计：与 read_file 和 write_file 保持一致的安全规则
@pytest.mark.asyncio
async def test_list_dir_rejects_traversal() -> None:
    with pytest.raises(PermissionError):
        await ListDirTool().invoke({"path": "../"})
