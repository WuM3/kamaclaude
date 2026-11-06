from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from kama_claude.core.tools.base import BaseTool, ToolResult

_MAX_BYTES = 512 * 1024  # 512 KB


class ReadFileParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str


def _read_prefix(relative_path: Path) -> bytes:
    root = Path.cwd().resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise PermissionError(f"path escapes current working directory: {relative_path}")
    # 多读一个字节用于判断是否截断，避免先把整个大文件读入内存。
    with path.open("rb") as file:
        return file.read(_MAX_BYTES + 1)


class ReadFileTool(BaseTool):
    retry_safe = True
    params_model = ReadFileParams
    name = "read_file"
    description = (
        "Read the text content of a file. "
        "Path must be relative to the current working directory. "
        "Files larger than 512 KB are truncated."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path to the file (relative to current working directory).",
            }
        },
        "required": ["path"],
    }

    # 只接受当前目录内的相对路径；实际读盘交给线程，避免阻塞事件循环。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        path_str = params["path"]
        if not isinstance(path_str, str):
            raise TypeError("path must be a string")
        path_str = ReadFileParams.model_validate(params).path
        path = Path(path_str)
        if path.is_absolute() or path.drive or path.root:
            raise PermissionError(f"path must be relative: {path_str}")
        if ".." in path.parts:
            raise PermissionError(f"path traversal not allowed: {path_str}")

        raw = await asyncio.to_thread(_read_prefix, path)
        truncated = len(raw) > _MAX_BYTES
        text = raw[:_MAX_BYTES].decode("utf-8", errors="replace")
        if truncated:
            text += "\n[truncated]"

        return ToolResult(content=text)
