from __future__ import annotations

import asyncio
import ctypes
import json
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

import pytest

from kama_claude.core.runtime import execution_directory
from kama_claude.core.tools.builtin.shell import ShellTool

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job Object acceptance")
REPO = Path(__file__).resolve().parents[2]


def kernel():
    lib = ctypes.WinDLL("kernel32", use_last_error=True)
    lib.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    lib.OpenProcess.restype = wintypes.HANDLE
    lib.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    lib.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    lib.CloseHandle.argtypes = [wintypes.HANDLE]
    return lib


def own_process_handle(pid: int):
    handle = kernel().OpenProcess(0x100000 | 0x1000 | 0x0001, False, pid)
    assert handle, f"test process {pid} exited before its identity could be retained"
    return handle


async def wait_file(path: Path):
    for _ in range(150):
        if path.exists():
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"test marker not created: {path}")


def write_tree(root: Path):
    # The descendant is a distinct native Python process with an inherited Job.
    (root / "tree.py").write_text(
        "import subprocess,sys,time,os\nfrom pathlib import Path\n"
        "root=Path(sys.argv[1])\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        "(root/'tree.json').write_text(__import__('json').dumps([os.getpid(),child.pid]))\n"
        "time.sleep(60)\n",
        "utf-8",
    )


async def test_native_shell_unicode_spaces_and_environment(tmp_path: Path):
    root = tmp_path / "中文 含空格"
    root.mkdir()
    (root / "probe.py").write_text("import sys; print('中文输出'); print(sys.executable)", "utf-8")
    token = execution_directory.set(root)
    try:
        result = await ShellTool().invoke({"command": "python probe.py"})
        assert not result.is_error, result.content
        assert "中文输出" in result.content
        assert Path(result.content.splitlines()[-1]).resolve() == Path(sys.executable).resolve()
    finally:
        execution_directory.reset(token)


@pytest.mark.parametrize("stage", ["before_assign", "after_assign", "command_started"])
async def test_strong_kill_host_at_worker_admission_or_with_descendants(tmp_path: Path, stage: str):
    write_tree(tmp_path)
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO / "src"), str(Path(sys.prefix) / "Lib/site-packages")]
    )
    host = subprocess.Popen(
        [
            str(Path(sys.base_prefix) / "python.exe"),
            str(REPO / "scripts/s8/job_host.py"),
            str(tmp_path),
            stage,
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    handles = []
    lib = kernel()
    try:
        await wait_file(tmp_path / "host.json")
        info = json.loads((tmp_path / "host.json").read_text("utf-8"))
        handles.append(own_process_handle(info["worker_pid"]))
        if stage == "command_started":
            await wait_file(tmp_path / "tree.json")
            handles.extend(
                own_process_handle(pid)
                for pid in json.loads((tmp_path / "tree.json").read_text("utf-8"))
            )
        host.kill()  # exactly the test-created Core-like host, not a stored/reused PID
        host.wait(timeout=5)
        for handle in handles:
            assert await asyncio.to_thread(lib.WaitForSingleObject, handle, 3000) == 0
        if stage != "command_started":
            assert not (tmp_path / "tree.json").exists()
    finally:
        if host.poll() is None:
            host.kill()
        host.wait(timeout=5)
        for handle in handles:
            if lib.WaitForSingleObject(handle, 0) != 0:
                lib.TerminateProcess(handle, 99)  # retained identity of a test-owned process
            lib.CloseHandle(handle)
        if host.stderr:
            host.stderr.close()


@pytest.mark.parametrize("operation", ["timeout", "cancel"])
async def test_shell_timeout_cancel_reaps_descendants(tmp_path: Path, operation: str):
    write_tree(tmp_path)
    tool = ShellTool()
    task = asyncio.create_task(
        tool.invoke(
            {
                "command": f'"{sys.executable}" "{tmp_path / "tree.py"}" "{tmp_path}"',
                "timeout": 2,
            }
        )
    )
    handles = []
    lib = kernel()
    try:
        await wait_file(tmp_path / "tree.json")
        handles.extend(
            own_process_handle(pid)
            for pid in json.loads((tmp_path / "tree.json").read_text("utf-8"))
        )
        if operation == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 4)
        else:
            result = await task
            assert result.error_type == "timeout"
        for handle in handles:
            assert lib.WaitForSingleObject(handle, 1000) == 0
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for handle in handles:
            if lib.WaitForSingleObject(handle, 0) != 0:
                lib.TerminateProcess(handle, 99)
            lib.CloseHandle(handle)
