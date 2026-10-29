from __future__ import annotations

import asyncio
import json
import sys
import time

import kama_claude
from kama_claude.core.bus.commands import PingCommand, PongResult
from kama_claude.core.bus.envelope import JsonRpcError, JsonRpcRequest, JsonRpcSuccess
from kama_claude.core.config import KamaConfig


# 同步入口：运行 ping 协程，连接失败时打印错误并退出
def cmd_ping(config: KamaConfig) -> None:
    try:
        asyncio.run(_ping(config))
    except (ConnectionRefusedError, OSError):
        print(f"error: core not running ({config.host}:{config.port})", file=sys.stderr)
        sys.exit(1)


# 向 core 守护进程发送 ping 请求，打印 pong 响应及延迟
async def _ping(config: KamaConfig) -> None:
    t0 = time.monotonic()
    reader, writer = await asyncio.open_connection(config.host, config.port)

    try:
        command = PingCommand(client=f"cli/{kama_claude.__version__}")
        req = JsonRpcRequest(
            id="cli-1",
            method=command.type,
            params=command.model_dump(exclude={"type"}),
        )
        writer.write(req.model_dump_json().encode() + b"\n")
        await writer.drain()

        line = await asyncio.wait_for(reader.readline(), timeout=10.0)
        latency_ms = int((time.monotonic() - t0) * 1000)
    finally:
        writer.close()
        await writer.wait_closed()

    raw = json.loads(line)
    if "error" in raw:
        err = JsonRpcError.model_validate(raw)
        print(f"error: {err.error.code} {err.error.message}", file=sys.stderr)
        sys.exit(1)

    resp = JsonRpcSuccess.model_validate(raw)
    result = PongResult.model_validate(resp.result)
    print(f"pong server={result.server_version} uptime={result.uptime_ms}ms latency={latency_ms}ms")
    # 通过 json.loads()、JsonRpcSuccess.model_validate() 和 PongResult.model_validate()，
    # 把响应逐步转回可以使用的数据，再打印。
