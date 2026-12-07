from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

MemoryWriteMethod = Literal["manual", "explicit", "extracted"]

COMMAND_LABELS = {
    "test_command": ("测试命令", "测试入口", "单元测试", "测试", "test", "tests"),
    "lint_command": ("静态检查", "代码检查", "lint"),
    "format_command": ("格式化", "format"),
    "build_command": ("构建", "build"),
    "typecheck_command": ("类型检查", "typecheck", "type-check"),
    "dev_command": ("开发服务器", "开发服务", "dev", "start"),
}
CONVENTION_LABELS = {
    "convention.indentation": ("缩进",),
    "convention.indent_style": ("缩进风格",),
    "convention.line_length": ("行宽", "行长"),
    "convention.shell": ("终端", "默认终端"),
    "convention.python_version": ("Python版本",),
    "convention.encoding": ("编码",),
    "convention.line_ending": ("换行符",),
}


@dataclass(frozen=True)
class ProjectMemory:
    key: str
    content: str
    source_session_id: str
    updated_at: str
    write_method: MemoryWriteMethod = "manual"
    source_run_id: str | None = None
