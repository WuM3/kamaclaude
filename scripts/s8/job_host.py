"""Controlled host for Windows Job tests. Never accepts arbitrary PIDs for termination."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

from kama_claude.core.processes.windows_job import WindowsJob
from kama_claude.core.tools.builtin.shell import ShellTool

root, stage = Path(sys.argv[1]), sys.argv[2]
original_assign = WindowsJob.assign


def assign(self, pid):
    if stage == "before_assign":
        (root / "host.json").write_text(json.dumps({"worker_pid": pid, "stage": stage}), "utf-8")
        while True:
            time.sleep(0.1)
    original_assign(self, pid)
    if stage == "after_assign":
        (root / "host.json").write_text(json.dumps({"worker_pid": pid, "stage": stage}), "utf-8")
        while True:
            time.sleep(0.1)


WindowsJob.assign = assign


async def main():
    tool = ShellTool()
    command = f'"{sys.executable}" "{root / "tree.py"}" "{root}"'
    process = await tool._start_process(command)
    (root / "host.json").write_text(
        json.dumps({"worker_pid": process.pid, "stage": "command_started"}), "utf-8"
    )
    await process.communicate()


asyncio.run(main())
