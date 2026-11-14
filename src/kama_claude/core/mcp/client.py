from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kama_claude.core.processes.manager import ManagedProcess, start_managed

log = logging.getLogger(__name__)


class McpServerUnavailableError(Exception):
    pass


class McpToolError(Exception):
    pass


@dataclass
class McpToolDef:
    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)


class McpClient:
    _STREAM_LIMIT = 64 * 1024 * 1024
    _REQUEST_TIMEOUT = 30.0
    _CLOSE_TIMEOUT = 2.0
    _PROTOCOL_VERSION = "2024-11-05"

    # 复用一条 stdio 或裸 TCP NDJSON 连接；锁保护完整的请求和响应交互。
    def __init__(self) -> None:
        self._id = 0
        self._proc: ManagedProcess | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._lock = asyncio.Lock()
        self._stderr_task: asyncio.Task[None] | None = None

    # 启动本地服务进程并握手；启动中断或协商失败时同样回收进程。
    async def connect_stdio(
        self,
        command: str,
        args: list[str],
        env: dict[str, str] | None = None,
    ) -> None:
        try:
            async with asyncio.timeout(self._REQUEST_TIMEOUT):
                # Windows 的 npx/npm 常由 .cmd 提供，按 PATH/PATHEXT 解析实际入口。
                executable = shutil.which(command) or command
                # 本地 MCP 服务也经 Worker 启动，例如 python my_mcp_server.py；不局限于 cmd.exe。
                self._proc = await start_managed(
                    [executable, *args],
                    cwd=Path.cwd(),
                    stdio=True,
                    env={**os.environ, **(env or {})},
                )
                self._reader, self._writer = self._proc.stdout, self._proc.stdin
                self._stderr_task = asyncio.create_task(self._drain_stderr())
                await self._initialize()
        except BaseException:
            await self.close()
            raise

    # 连接约定使用换行 JSON 的专用 TCP 服务，不执行 HTTP 请求。
    async def connect_tcp(self, host: str, port: int) -> None:
        # 这里连接已经运行的服务，不启动本地程序，因此不需要 Worker。
        try:
            async with asyncio.timeout(self._REQUEST_TIMEOUT):
                self._reader, self._writer = await asyncio.open_connection(
                    host,
                    port,
                    limit=self._STREAM_LIMIT,
                )
                await self._initialize()
        except BaseException:
            await self.close()
            raise

    # 确认服务器选择了支持的协议版本，再发送 initialized 通知。
    async def _initialize(self) -> None:
        response = await self._call(
            "initialize",
            {
                "protocolVersion": self._PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "kama-claude", "version": "0.0.1"},
            },
        )
        if response.get("protocolVersion") != self._PROTOCOL_VERSION:
            raise McpToolError("MCP server selected an unsupported protocol version")
        await self._notify("notifications/initialized", {})

    # 按游标读取完整工具目录，拒绝重复游标和无法注册的工具定义。
    async def list_tools(self) -> list[McpToolDef]:
        tools: list[McpToolDef] = []
        cursors: set[str] = set()
        names: set[str] = set()
        params: dict[str, Any] = {}
        while True:
            response = await self._call("tools/list", params)
            definitions = response.get("tools", [])
            if not isinstance(definitions, list):
                raise McpToolError("MCP tools/list must return a tools array")
            for definition in definitions:
                if not isinstance(definition, dict):
                    raise McpToolError("Invalid MCP tool definition")
                name = definition.get("name")
                schema = definition.get("inputSchema", {})
                if not isinstance(name, str) or not name or name in names:
                    raise McpToolError("MCP tool names must be non-empty and unique")
                if not isinstance(schema, dict):
                    raise McpToolError(f"MCP tool {name!r} has an invalid inputSchema")
                names.add(name)
                tools.append(McpToolDef(name, str(definition.get("description", "")), schema))
            cursor = response.get("nextCursor")
            if cursor is None:
                return tools
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise McpToolError("MCP tools/list returned an invalid or repeated cursor")
            cursors.add(cursor)
            params = {"cursor": cursor}

    # 远端业务错误转为异常，再由 McpTool 变成模型可见的失败结果。
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        response = await self._call("tools/call", {"name": name, "arguments": arguments})
        parts: list[str] = []
        content = response.get("content", [])
        if not isinstance(content, list):
            raise McpToolError("Invalid MCP tool result content")
        for item in content:
            if not isinstance(item, dict):
                raise McpToolError("Invalid MCP content block")
            if item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif item.get("type") == "resource" and isinstance(item.get("resource"), dict):
                resource = item["resource"]
                parts.append(str(resource.get("text", resource.get("uri", ""))))
            else:
                parts.append(f"[MCP {item.get('type', 'unknown')} content]")
        result = "\n".join(parts)
        if response.get("isError"):
            raise McpToolError(result or "MCP tool execution failed")
        return result

    # 持续排空 stderr，避免服务的日志阻塞其 stdout 响应。
    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        while data := await self._proc.stderr.read(8192):
            log.debug("mcp stderr: %s", data.decode("utf-8", errors="replace").rstrip())

    # 先关闭输入并等待退出，再逐级终止；始终等待进程回收并收走 stderr 任务。
    async def close(self) -> None:
        writer, self._writer = self._writer, None
        self._reader = None
        try:
            if writer is not None:
                writer.close()
            if self._proc is not None:
                proc = self._proc
                try:
                    await asyncio.wait_for(proc.wait(), self._CLOSE_TIMEOUT)
                except TimeoutError:
                    if proc.returncode is None:
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), self._CLOSE_TIMEOUT)
                    except TimeoutError:
                        if proc.returncode is None:
                            proc.kill()
                        await proc.wait()
            if writer is not None:
                try:
                    await asyncio.wait_for(writer.wait_closed(), self._CLOSE_TIMEOUT)
                except (OSError, TimeoutError):
                    pass
        finally:
            if self._stderr_task is not None:
                self._stderr_task.cancel()
                await asyncio.gather(self._stderr_task, return_exceptions=True)
                self._stderr_task = None
            self._proc = None

    # 每次 RPC 使用总截止时间，通知和无关帧不能无限延长等待。
    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._id += 1
        request_id = self._id
        try:
            async with asyncio.timeout(self._REQUEST_TIMEOUT), self._lock:
                await self._write_line(
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": params,
                    }
                )
                while True:
                    line = await self._read_line()
                    try:
                        message = json.loads(line)
                    except json.JSONDecodeError:
                        log.debug("mcp: ignoring invalid JSON frame")
                        continue
                    if not isinstance(message, dict):
                        continue
                    if "method" in message:
                        if "id" in message:
                            await self._answer_server_request(message)
                        continue
                    if str(message.get("id")) != str(request_id):
                        continue
                    if "error" in message:
                        raise McpToolError(str(message["error"]))
                    result = message.get("result")
                    if not isinstance(result, dict):
                        raise McpToolError("MCP response must contain a result object")
                    return result
        except TimeoutError as exc:
            raise McpServerUnavailableError(f"MCP request timed out: {method}") from exc
        except (OSError, ValueError) as exc:
            raise McpServerUnavailableError(f"MCP connection failed: {exc}") from exc

    # 回答服务器的 ping；未声明支持的客户端能力明确拒绝，避免双方互等。
    async def _answer_server_request(self, request: dict[str, Any]) -> None:
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        if request["method"] == "ping":
            response["result"] = {}
        else:
            response["error"] = {"code": -32601, "message": "Unsupported client method"}
        await self._write_line(response)

    # JSON-RPC 通知没有请求编号，也不等候响应。
    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write_line({"jsonrpc": "2.0", "method": method, "params": params})

    # 将一条 JSON-RPC 消息编码为 UTF-8 NDJSON 后刷新管道。
    async def _write_line(self, message: dict[str, Any]) -> None:
        if self._writer is None or self._writer.is_closing():
            raise McpServerUnavailableError("MCP writer unavailable")
        self._writer.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
        await self._writer.drain()

    # 只跳过空行；EOF、超长帧和损坏的 UTF-8 均交给请求方处理。
    async def _read_line(self) -> str:
        if self._reader is None:
            raise McpServerUnavailableError("MCP reader unavailable")
        while True:
            data = await self._reader.readline()
            if not data:
                raise McpServerUnavailableError("MCP server closed connection")
            line = data.decode("utf-8").strip()
            if line:
                return line
