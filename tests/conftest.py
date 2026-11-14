from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
# 为每个测试隔离权限策略文件，避免读取或改写用户的真实审批决定
def isolated_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAMA_POLICY_FILE", str(tmp_path / "policy.toml"))
    monkeypatch.setenv("KAMA_GLOBAL_CONTEXT_FILE", str(tmp_path / "global-context.md"))
    monkeypatch.setenv("KAMA_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("KAMA_DATABASE", str(tmp_path / "state.sqlite3"))


@pytest.fixture
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return port  # socket released; daemon can bind to this port


@pytest.fixture
async def running_daemon(
    free_port: int,
    tmp_path: Path,
) -> AsyncGenerator[subprocess.Popen[bytes], None]:
    env = os.environ.copy()
    env["KAMA_PORT"] = str(free_port)
    env["KAMA_LOG_FILE"] = ""
    env["KAMA_LOG_LEVEL"] = "WARNING"
    env["KAMA_TRACE_FILE"] = str(tmp_path / "trace.jsonl")
    env["KAMA_SESSIONS_DIR"] = str(tmp_path / "sessions")
    env["KAMA_DATABASE"] = str(tmp_path / "state.sqlite3")
    env["KAMA_POLICY_FILE"] = str(tmp_path / "policy.toml")
    # 常规 IPC 测试不使用用户密钥；真实 API 测试单独使用 integration 标记。
    env["ANTHROPIC_API_KEY"] = ""
    env["ANTHROPIC_AUTH_TOKEN"] = ""

    proc = subprocess.Popen([sys.executable, "-m", "kama_claude.core"], env=env)

    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                pytest.fail(f"Daemon exited during startup (code={proc.returncode})")
            try:
                _reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", free_port),
                    timeout=0.25,
                )
                writer.close()
                await writer.wait_closed()
                break
            except (OSError, TimeoutError):
                await asyncio.sleep(0.05)
        else:
            pytest.fail("Daemon did not start within 10 seconds")

        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
