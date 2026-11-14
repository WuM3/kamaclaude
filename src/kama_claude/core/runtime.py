from __future__ import annotations

from contextvars import ContextVar
from pathlib import Path

# Runner 把当前会话目录写入 ContextVar，子 asyncio Task 会继承；文件工具经 project_path 读取。
# 不用 os.chdir()：它会改变整个 Core 的目录，导致并行会话相互影响。退出时用 token 还原。
execution_directory: ContextVar[Path | None] = ContextVar("execution_directory", default=None)
# 工具调用层设置当前模型调用 ID，spawn_agent 用它绑定子 Run，恢复时避免重复派发。
invocation_id: ContextVar[str] = ContextVar("invocation_id", default="")


def project_directory() -> Path:
    return execution_directory.get() or Path.cwd()


def project_path(path: str | Path) -> Path:
    return project_directory() / path
