from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from kama_claude.core.runtime import project_directory
from kama_claude.core.tools.base import BaseTool, ToolResult

_DEFAULT_PAGE_CHARS = 3_500
_SKIP_CHUNK_CHARS = 64 * 1024


class ReadFileParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    path: str
    offset: int = Field(default=0, ge=0, strict=True)
    limit: int = Field(default=_DEFAULT_PAGE_CHARS, ge=1, le=_DEFAULT_PAGE_CHARS, strict=True)


def _read_page(relative_path: Path, offset: int, limit: int) -> tuple[str, bool, int]:
    root = project_directory().resolve()
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise PermissionError(f"path escapes current working directory: {relative_path}")
    # offset 按解码后的字符计数，不能对 UTF-8 字节直接 seek，否则可能切开一个汉字。
    # 分块跳过旧内容，只保留本页；newline="" 保留 CRLF，翻页时字符位置一致。
    with path.open("r", encoding="utf-8", errors="replace", newline="") as file:
        position = 0
        while position < offset:
            skipped = file.read(min(offset - position, _SKIP_CHUNK_CHARS))
            if not skipped:
                break
            position += len(skipped)
        text = file.read(limit + 1)
        return text[:limit], len(text) <= limit, position


def _page_header(offset: int, next_offset: int, eof: bool) -> str:
    return f"[read_file offset={offset} next_offset={next_offset} eof={str(eof).lower()}]\n"


class ReadFileTool(BaseTool):
    retry_safe = True
    recovery_safe = True
    params_model = ReadFileParams
    name = "read_file"
    description = (
        "Read the text content of a file. "
        "Path must be relative to the current working directory. "
        "Reads up to 3500 decoded characters per page; offset and next_offset count characters, "
        "not bytes or lines. A paged result starts with offset/next_offset/eof metadata. "
        "If eof=false, call again using next_offset to continue until eof=true. "
        "Small complete files are returned as plain text."
    )
    input_schema: dict[str, object] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Relative path to the file (relative to current working directory).",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "description": "Character offset (default 0); use the previous page's next_offset.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": _DEFAULT_PAGE_CHARS,
                "description": "Maximum characters on this page (default 3500).",
            },
        },
        "required": ["path"],
    }

    def __init__(self, *, max_output_chars: int = 8_000) -> None:
        # 与当前 Loop 的 S6 截断阈值共用预算，避免一页还没读完就被二次截掉。
        if max_output_chars <= 0:
            raise ValueError("max_output_chars must be positive")
        self._max_output_chars = max_output_chars

    # 只接受当前目录内的相对路径；实际读盘交给线程，避免阻塞事件循环。
    async def invoke(self, params: dict[str, object]) -> ToolResult:
        path_str = params["path"]
        if not isinstance(path_str, str):
            raise TypeError("path must be a string")
        p = ReadFileParams.model_validate(params)
        path_str = p.path
        path = Path(path_str)
        if path.is_absolute() or path.drive or path.root:
            raise PermissionError(f"path must be relative: {path_str}")
        if ".." in path.parts:
            raise PermissionError(f"path traversal not allowed: {path_str}")

        text, eof, offset = await asyncio.to_thread(
            _read_page, path, p.offset, min(p.limit, self._max_output_chars)
        )
        if p.offset == 0 and eof:
            return ToolResult(content=text)

        # 元数据也计入截断预算。缩小正文后，next_offset 必须按实际交付的字符数计算。
        while True:
            header = _page_header(offset, offset + len(text), eof)
            available = self._max_output_chars - len(header)
            if available < 1:
                return ToolResult(
                    content="read_file metadata exceeds tool_result_limit; increase the limit.",
                    is_error=True,
                    error_type="schema_error",
                )
            if len(text) <= available:
                return ToolResult(content=header + text)
            text = text[:available]
            eof = False
