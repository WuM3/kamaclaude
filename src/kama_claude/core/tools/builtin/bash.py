from __future__ import annotations

import asyncio
import locale
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from kama_claude.core.tools.base import BaseTool, ToolResult

_MAX_OUTPUT_BYTES = 64 * 1024  # 64 KB
_DEFAULT_TIMEOUT = 60


class BashParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    command: str
    timeout: int = Field(default=_DEFAULT_TIMEOUT, ge=1, le=120)


def _decode_output(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(locale.getencoding(), errors="replace")


class BashTool(BaseTool):
    params_model = BashParams
    name = "bash"
    description = (
        "Execute a Bash command and return its output (stdout + stderr combined). "
        "Bash syntax and pipelines are supported, including on Windows via Git Bash. "
        "Use forward slashes in paths. Python commands use the same environment as the agent. "
        "Non-interactive only — commands requiring user input will hang and time out. "
        "Prefer short, focused commands. Output is truncated at 64 KB."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute.",
            },
            "timeout": {
                "type": "integer",
                "description": f"Maximum seconds to wait (default {_DEFAULT_TIMEOUT}, max 120).",
            },
        },
        "required": ["command"],
    }

    # 优先定位 Windows 的 Git Bash，其他平台从 PATH 查找实际 Bash
    def _find_bash(self) -> str:
        if sys.platform == "win32":
            candidates: list[Path] = []
            git = shutil.which("git")
            if git is not None:
                for root in list(Path(git).parents)[:3]:
                    candidates.extend((root / "bin/bash.exe", root / "usr/bin/bash.exe"))
            for key in ("ProgramFiles", "ProgramFiles(x86)"):
                if root_dir := os.environ.get(key):
                    candidates.append(Path(root_dir) / "Git/bin/bash.exe")
            if local_dir := os.environ.get("LOCALAPPDATA"):
                candidates.append(Path(local_dir) / "Programs/Git/bin/bash.exe")
            for candidate in candidates:
                if candidate.is_file():
                    return str(candidate)
        bash = shutil.which("bash")
        if bash is not None and (
            sys.platform != "win32"
            or Path(bash).parent.name.lower() not in {"system32", "sysnative"}
        ):
            return bash
        raise FileNotFoundError(
            "Bash executable not found; install Git Bash on Windows or bash on Unix"
        )

    # 使用非交互 Bash 执行命令，保留当前 Python 环境并统一 Windows 子进程的 UTF-8 输出
    async def _start_process(self, command: str) -> asyncio.subprocess.Process:
        bash = Path(self._find_bash())
        environment = os.environ.copy()
        paths = [Path(sys.executable).parent, bash.parent, bash.parent.parent / "usr/bin"]
        prefix = os.pathsep.join(str(path) for path in paths if path.is_dir())
        environment["PATH"] = prefix + os.pathsep + environment.get("PATH", "")
        if sys.platform == "win32":
            environment.update(LANG="C.UTF-8", LC_ALL="C.UTF-8", PYTHONUTF8="1")
        return await asyncio.create_subprocess_exec(
            str(bash), "--noprofile", "--norc", "-c", command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=environment,
            start_new_session=sys.platform != "win32",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )

    # 结束本工具启动的进程树并回收管道，避免超时或取消后留下后台命令
    async def _stop_process(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is None:
            if sys.platform == "win32":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(proc.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                await killer.wait()
                if proc.returncode is None:
                    proc.kill()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        await proc.communicate()

    # 在子进程中执行 shell 命令，合并 stdout/stderr，超时或非零退出码时返回错误
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        validated = BashParams.model_validate(params)
        command = validated.command
        timeout = validated.timeout

        try:
            proc = await self._start_process(command)
            try:
                stdout_bytes, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except TimeoutError:
                return ToolResult(
                    content=f"[timeout after {timeout}s]",
                    is_error=True,
                    error_type="timeout",
                )
            finally:
                # 外层 invoke_tool 的 wait_for 超时会取消这里的协程；普通通信异常也可能发生。
                # 只要子进程尚未结束，就必须先终止整棵进程树并回收，再把结果/取消交回调用方。
                if proc.returncode is None:
                    await self._stop_process(proc)
        except Exception as exc:
            return ToolResult(content=str(exc), is_error=True, error_type="runtime_error")

        # 先确定原始编码，再按 UTF-8 字节数限制展示文本，避免从中文字符中间切断
        utf8 = _decode_output(stdout_bytes).encode("utf-8")
        output = utf8[:_MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore")
        truncated = len(utf8) > _MAX_OUTPUT_BYTES
        if truncated:
            output += "\n[truncated]"

        returncode = proc.returncode or 0
        if returncode != 0:
            return ToolResult(
                content=f"[exit {returncode}]\n{output}",
                is_error=True,
                error_type="runtime_error",
            )
        return ToolResult(content=output or "[no output]")
