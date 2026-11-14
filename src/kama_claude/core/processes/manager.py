from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from kama_claude.core.processes.windows_job import WindowsJob


class ManagedProcess:
    # BashTool、ShellTool 和 MCP stdio 共用此包装；进程是 Worker，Job 句柄留在 Core。
    def __init__(self, process: asyncio.subprocess.Process, job: WindowsJob | None) -> None:
        self.process, self.job = process, job
        self._monitor = asyncio.create_task(self._watch_exit())

    def __getattr__(self, name: str) -> Any:
        return getattr(self.process, name)

    def kill_tree(self) -> None:
        if self.job is not None:
            self.job.close()
        elif os.name != "nt":
            try:
                getattr(os, "killpg")(self.process.pid, getattr(signal, "SIGKILL"))
            except ProcessLookupError:
                pass
        elif self.process.returncode is None:
            self.process.kill()

    def kill(self) -> None:
        self.kill_tree()

    def terminate(self) -> None:
        self.kill_tree()

    async def _watch_exit(self) -> None:
        # Worker 已退出时，孙进程可能仍持有输出管道，使 Process.wait 一直等 EOF。
        # 观察到退出就先关闭 Job 回收子孙进程，随后 wait 才能正常完成管道收尾。
        while self.process.returncode is None:
            await asyncio.sleep(0.02)
        self.kill_tree()

    async def wait(self) -> int:
        result = await self.process.wait()
        await self._monitor
        return result

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.process.stdin is not None:
            self.process.stdin.close()

        async def drain(stream: asyncio.StreamReader | None) -> bytes:
            kept = bytearray()
            if stream is not None:
                while chunk := await stream.read(8192):
                    # 超过保留上限仍继续读取并丢弃，防止子进程因管道写满而卡住。
                    kept.extend(chunk[: max(0, 256 * 1024 - len(kept))])
            return bytes(kept)

        output, error = await asyncio.gather(drain(self.process.stdout), drain(self.process.stderr))
        await self.wait()
        return output, error

    async def stop(self) -> None:
        self.kill_tree()
        await self.communicate()


async def start_managed(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    stdio: bool = False,
) -> ManagedProcess:
    job = WindowsJob() if os.name == "nt" else None
    proc: asyncio.subprocess.Process | None = None
    managed: ManagedProcess | None = None
    try:
        # Windows 的 .venv/python.exe 可能先派生解释器，早于 Core 分配 Job。
        # Worker 仅用标准库，直接启动基础解释器；用户命令的 PATH 仍使用项目虚拟环境。
        worker_python = (
            str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
        )
        # Core 在这句真正新建 Worker 进程；它只运行 worker.py，还没启动 argv 中的命令。
        proc = await asyncio.create_subprocess_exec(
            worker_python,
            "-u",
            str(Path(__file__).with_name("worker.py")),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        managed = ManagedProcess(proc, job)
        assert proc.stdin is not None and proc.stderr is not None
        async with asyncio.timeout(10):
            # Worker 先发 ready 并等 stdin；此时尚未启动用户命令，Core 有机会先分配 Job。
            ready = json.loads(await proc.stderr.readline())
            if (
                ready.get("worker") != "ready"
                or ready.get("version") != 1
                or not isinstance(ready.get("pid"), int)
            ):
                raise RuntimeError("Shell Worker handshake failed")
            if job is not None:
                job.assign(proc.pid)  # 分配失败就抛错清理，绝不向未受管 Worker 发送命令。
                if ready["pid"] != proc.pid:
                    # 若启动器与实际解释器 PID 不同，实际 Worker 也必须确认加入 Job。
                    job.assign(ready["pid"])
            # argv 指定 cmd.exe、Bash 或本地 MCP 服务等实际程序，不是用户输入的自然语言问题。
            request = {
                "version": 1,
                "argv": argv,
                "cwd": str(cwd),
                "env": env or os.environ.copy(),
                "stdio": stdio,
            }
            # 命令、目录和环境通过一行 UTF-8 JSON 明确传递；入 Job 成功后才放行。
            proc.stdin.write((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            started = json.loads(await proc.stderr.readline())
            if started != {"worker": "started"}:
                raise RuntimeError(f"Shell Worker startup failed: {started}")
        return managed
    except BaseException:
        # 包括启动途中取消：都要关闭 Job、收走 Worker 和管道，再把原异常交回调用者。
        if managed is not None:
            await managed.stop()
        else:
            if job is not None:
                job.close()
            if proc is not None and proc.returncode is None:
                proc.kill()
                await proc.wait()
        raise
