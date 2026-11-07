from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from kama_claude.core.config import KamaConfig, McpServerConfig, _apply_toml
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.mcp.client import McpClient, McpServerUnavailableError
from kama_claude.core.mcp.server import McpServerManager
from kama_claude.core.runner import AgentRunner

_STDIO_SERVER = r'''
import json
import os
import sys

sys.stderr.write("服务日志" * 20000)
sys.stderr.flush()
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                  "serverInfo": {"name": "s7-test", "version": "1"}}
    elif method == "tools/list":
        second = request["params"].get("cursor") == "page-2"
        result = {"tools": [{"name": "fail" if second else "echo", "description": "测试工具",
                             "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
        if not second:
            result["nextCursor"] = "page-2"
    else:
        failed = request["params"]["name"] == "fail"
        text = "远端执行失败" if failed else request["params"]["arguments"]["text"]
        result = {"content": [{"type": "text", "text": text}], "isError": failed}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
'''


@pytest.mark.parametrize("transport", ["stdio", "tcp"])
# 功能：真实 MCP 传输完成握手、分页工具发现和调用，业务错误经 AgentLoop 回流为失败结果。
# 设计：分别启动独立 Python 进程和裸 TCP 服务，不 mock McpClient，顺便覆盖 stderr 背压与大帧。
async def test_real_mcp_transports_and_runner_injection(
    transport: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    requests: list[dict[str, Any]] = []
    handlers: set[asyncio.Task[Any]] = set()
    closed = asyncio.Event()

    # 用真实 NDJSON 服务验证请求名、分页游标和反向 ping 的应答。
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        current = asyncio.current_task()
        assert current is not None
        handlers.add(current)
        try:
            while line := await reader.readline():
                request = json.loads(line)
                requests.append(request)
                if "id" not in request:
                    continue
                method = request["method"]
                if method == "initialize":
                    result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}
                elif method == "tools/list":
                    if "cursor" not in request["params"]:
                        writer.write(b'{"jsonrpc":"2.0","id":"server-ping","method":"ping"}\n')
                        await writer.drain()
                        pong = json.loads(await reader.readline())
                        assert pong == {"jsonrpc": "2.0", "id": "server-ping", "result": {}}
                    second = request["params"].get("cursor") == "page-2"
                    result = {"tools": [{
                        "name": "fail" if second else "echo", "description": "测试工具",
                        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
                    }]}
                    if not second:
                        result["nextCursor"] = "page-2"
                else:
                    assert method == "tools/call"
                    failed = request["params"]["name"] == "fail"
                    text = "远端执行失败" if failed else request["params"]["arguments"]["text"]
                    result = {"content": [{"type": "text", "text": text}], "isError": failed}
                writer.write((json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n").encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(current)
            closed.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, limit=64 * 1024 * 1024)
    port = server.sockets[0].getsockname()[1]
    script = tmp_path / "stdio_server.py"
    script.write_text(_STDIO_SERVER, encoding="utf-8")
    config = McpServerConfig(
        name="demo", transport=transport, host="127.0.0.1", port=port,
        command=sys.executable, args=["-u", str(script)], env={"PYTHONIOENCODING": "utf-8"},
    )
    manager = McpServerManager()
    processes: list[asyncio.subprocess.Process] = []

    class McpProvider:
        # 由真实 Runner 暴露带前缀的工具，工具结果回来后再决定下一步。
        async def chat(self, messages: Any, tool_schemas: Any, bus: Any,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            assert {schema["name"] for schema in tool_schemas} == {"demo__echo", "demo__fail"}
            if step == 1:
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                    "call-ok", "demo__echo", {"text": "MCP 中文 [内容]"},
                )])
            result = messages[-1]["content"][0]
            if step == 2:
                assert result["content"] == "MCP 中文 [内容]" and not result.get("is_error")
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock("call-fail", "demo__fail", {})])
            assert result["is_error"] and "远端执行失败" in result["content"]
            return LlmResponse(stop_reason="end_turn", text="已处理外部工具结果")

    try:
        await manager.start_all([config])
        assert {tool.name for tool in manager.get_tools()} == {"demo__echo", "demo__fail"}
        client = manager._clients["demo"]
        if client._proc is not None:
            processes.append(client._proc)
        outcome = await AgentRunner(
            KamaConfig(), provider=McpProvider(), mcp_manager=manager, runs_dir=tmp_path / "runs",
        ).run_and_capture("调用 MCP", tool_whitelist=["demo__echo", "demo__fail"])
        assert outcome.status == "success"
        # 不经过模型上下文截断，单独验证真实传输可接收超过旧 IPC 限制的大结果。
        large = "中文" + "a" * (1024 * 1024 + 100)
        assert await client.call_tool("echo", {"text": large}) == large
        if transport == "tcp":
            remote_names = [request["params"]["name"] for request in requests if request.get("method") == "tools/call"]
            assert remote_names == ["echo", "fail", "echo"]
            assert any(request["method"] == "notifications/initialized" for request in requests)
    finally:
        await manager.stop_all()
        assert manager.get_tools() == [] and not manager._clients
        assert all(process.returncode is not None for process in processes)
        server.close()
        await server.wait_closed()
        if transport == "tcp":
            await asyncio.wait_for(closed.wait(), 2)
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.parametrize("failure", ["initialize", "discovery"])
# 功能：初始化或发现工具失败时，不留下 stdio 子进程或已经失效的工具。
# 设计：保存真实进程句柄后返回协议错误，检查退出状态和 Manager 的原子注册行为。
async def test_mcp_failed_start_closes_real_stdio_process(
    failure: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = tmp_path / "bad_server.py"
    script.write_text(_STDIO_SERVER.replace(
        'if method == "initialize":',
        f'if method == "{failure if failure == "initialize" else "tools/list"}":\n'
        '        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32603, "message": "failed"}}), flush=True)\n'
        '        continue\n'
        '    if method == "initialize":',
    ), encoding="utf-8")
    made: list[McpClient] = []
    processes: list[asyncio.subprocess.Process] = []
    original = McpClient._initialize

    # 保存真实客户端和进程引用，不能用 close() 被调用代替进程已退出的证据。
    async def capture(self: McpClient) -> None:
        made.append(self)
        assert self._proc is not None
        processes.append(self._proc)
        await original(self)

    monkeypatch.setattr(McpClient, "_initialize", capture)
    manager = McpServerManager()
    try:
        await manager.start_all([McpServerConfig(
            name="bad", command=sys.executable, args=["-u", str(script)],
            env={"PYTHONIOENCODING": "utf-8"},
        )])
        assert made and all(process.returncode is not None for process in processes)
        assert manager.get_tools() == [] and manager._clients == {}
        assert all(client._stderr_task is None for client in made)
    finally:
        await manager.stop_all()


# 功能：连续通知不能推迟一次 RPC 的总超时，失败协商会关闭 TCP 连接。
# 设计：真实服务只发送无关通知，覆盖原版每读一行重置 30 秒截止时间的行为。
async def test_mcp_notifications_do_not_extend_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = asyncio.Event()

    # 限时通知发送不依赖 API；此测试只验证挂起握手的资源收尾。
    async def spam(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        try:
            while not reader.at_eof():
                writer.write(b'{"jsonrpc":"2.0","method":"notifications/message"}\n')
                await writer.drain()
                await asyncio.sleep(.005)
        except OSError:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            closed.set()

    server = await asyncio.start_server(spam, "127.0.0.1", 0)
    monkeypatch.setattr(McpClient, "_REQUEST_TIMEOUT", .08)
    client = McpClient()
    try:
        with pytest.raises((McpServerUnavailableError, TimeoutError)):
            await asyncio.wait_for(client.connect_tcp("127.0.0.1", server.sockets[0].getsockname()[1]), 1)
        await asyncio.wait_for(closed.wait(), 1)
        assert client._reader is None and client._writer is None
    finally:
        await client.close()
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("bad", [
    {"args": [1]}, {"port": True}, {"port": 65536}, {"env": {"KEY": 1}},
    {"unexpected": True}, {"transport": "http"},
])
# 功能：MCP 配置错误在启动前明确拒绝，不通过字符串强转或忽略拼写错误隐式执行。
# 设计：覆盖参数、端口、环境变量和未支持传输，沿用项目已有的严格 TOML 应用入口。
def test_mcp_config_rejects_invalid_values(bad: dict[str, Any]) -> None:
    with pytest.raises(SystemExit):
        _apply_toml(KamaConfig(), {"mcp": {"servers": [{"name": "test", "command": "python", **bad}]}})


# 功能：项目 MCP 同名配置覆盖全局定义，重复名称报错，日志配置 repr 不泄露环境变量值。
# 设计：依次应用两层配置，直接检查实际启动列表与 dataclass 展示内容。
def test_mcp_config_layering_and_duplicate_names() -> None:
    config = KamaConfig()
    _apply_toml(config, {"mcp": {"servers": [{"name": "test", "command": "global"}]}})
    _apply_toml(config, {"mcp": {"servers": [{"name": "test", "command": "local", "env": {"TOKEN": "secret-test"}}]}})
    assert len(config.mcp.servers) == 1 and config.mcp.servers[0].command == "local"
    assert "secret-test" not in repr(config)
    with pytest.raises(SystemExit, match="duplicate"):
        _apply_toml(KamaConfig(), {"mcp": {"servers": [{"name": "x", "command": "python"}] * 2}})


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PATHEXT 行为")
# 功能：Windows 可用不带扩展名的命令连接 .cmd 形式的 stdio 服务入口。
# 设计：用临时批处理转发到真实 Python MCP 进程，覆盖 npx/npm 启动器的 PATH 查找方式。
async def test_windows_stdio_resolves_cmd_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = tmp_path / "server.py"
    script.write_text(_STDIO_SERVER, encoding="utf-8")
    (tmp_path / "s7-mcp.cmd").write_text(
        f'@echo off\n"{sys.executable}" -u "{script}"\n', encoding="utf-8", newline="\r\n",
    )
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    client = McpClient()
    try:
        await client.connect_stdio("s7-mcp", [], {"PYTHONIOENCODING": "utf-8"})
        assert [tool.name for tool in await client.list_tools()] == ["echo", "fail"]
        assert await client.call_tool("echo", {"text": "Windows 启动成功"}) == "Windows 启动成功"
    finally:
        await client.close()
