from __future__ import annotations

import os
import sys
from pathlib import Path

from kama_claude.core.processes.manager import ManagedProcess, start_managed
from kama_claude.core.runtime import project_directory
from kama_claude.core.tools.builtin.bash import BashTool


class ShellTool(BashTool):
    # 复用 BashTool 的校验、超时、输出及清理，只替换实际启动的命令解释器。
    # Windows 明确使用 cmd 语法；BashTool 仍保留 Bash 语义，二者都交给 start_managed 管理。
    name = "shell"
    description = (
        "Execute a native non-interactive shell command in the Session project directory. "
        "Windows uses system cmd.exe (/d /s /c): use cmd syntax, not Bash or PowerShell. "
        "Unix uses /bin/sh. Python uses the agent environment. Output is limited to 64 KB. "
        "The command and its descendants are terminated on timeout/cancel; on Windows "
        "the Job Object also cleans up when Core exits or is killed."
    )

    async def _start_process(self, command: str) -> ManagedProcess:
        # command 来自模型工具参数，如 "git status --short"；自然语言 prompt 已先交给模型。
        if sys.platform == "win32":
            executable = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/cmd.exe"
            argv = [str(executable), "/d", "/s", "/c", command]
        else:
            argv = ["/bin/sh", "-c", command]
        environment = os.environ.copy()
        environment["PATH"] = (
            str(Path(sys.executable).parent) + os.pathsep + environment.get("PATH", "")
        )
        environment["PYTHONUTF8"] = "1"
        # 在这里转到 processes/manager.py，先起 Worker 并加入 Job，再允许启动实际命令。
        return await start_managed(argv, cwd=project_directory(), env=environment)
