"""Wait for the daemon's Job assignment, then launch one explicitly described process."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading


def main() -> int:
    # 本脚本在独立进程中运行。stderr 先用于启动握手，stdout 留给命令或 MCP 协议数据。
    sys.stderr.buffer.write(
        (json.dumps({"worker": "ready", "version": 1, "pid": os.getpid()}) + "\n").encode()
    )
    sys.stderr.buffer.flush()
    # 先等 Core 从管道发来启动请求；Core 确认本 Worker 已加入 Job 后才会发送。
    line = sys.stdin.buffer.readline()
    if not line:
        return 0  # Core 在放行前退出，管道变为 EOF；尚未启动命令，可以直接结束。
    try:
        request = json.loads(line)
        if request.get("version") != 1 or not isinstance(request.get("argv"), list):
            raise ValueError("invalid Worker protocol")
        argv = request["argv"]
        if os.name == "nt" and str(argv[0]).lower().endswith((".cmd", ".bat")):
            # MCP 的 UTF-8 批处理启动器没有继承控制台时，也要显式设置代码页才能读中文路径。
            native_cmd = os.path.join(
                os.environ.get("SystemRoot", r"C:\Windows"), "System32", "cmd.exe"
            )
            argv = [
                native_cmd,
                "/d",
                "/s",
                "/c",
                "chcp 65001 >nul & " + subprocess.list2cmdline(argv),
            ]
        executable = None
        if os.name == "nt" and os.path.basename(argv[0]).lower() == "cmd.exe":
            # cmd /s /c 会去掉一对外层引号；直接按 cmd 规则传递整段命令，
            # 避免 list2cmdline 的 C 运行库转义把嵌套引号变成多余的反斜杠。
            executable = argv[0]
            argv = f'"{executable}" /d /s /c "{argv[-1]}"'
        # 收到请求意味着 Core 已准许执行；新命令及正常派生的子孙进程继承 Worker 的 Job。
        # 普通命令禁用交互输入；stdio=True 时把剩余 stdin/stdout 留给 MCP 通信。
        # 到这里才启动 argv 指定的程序；本 Worker 负责启动和等待，不负责理解用户 prompt。
        process = subprocess.Popen(
            argv,
            executable=executable,
            cwd=request["cwd"],
            env=request["env"],
            shell=False,
            stdin=sys.stdin if request.get("stdio") else subprocess.DEVNULL,
            stdout=sys.stdout,
            stderr=subprocess.PIPE if request.get("stdio") else subprocess.STDOUT,
            close_fds=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        sys.stderr.buffer.write(b'{"worker":"started"}\n')
        sys.stderr.buffer.flush()
        pump = None
        if process.stderr is not None:
            # 先发 started 再转发 MCP stderr，避免服务日志被 Core 误当成启动握手。
            pump = threading.Thread(
                target=shutil.copyfileobj, args=(process.stderr, sys.stderr.buffer), daemon=True
            )
            pump.start()
        code = process.wait()
        if pump is not None:
            pump.join(timeout=1)
        return code
    except Exception as exc:
        sys.stderr.buffer.write(
            (json.dumps({"worker": "error", "error": str(exc)}) + "\n").encode()
        )
        sys.stderr.buffer.flush()
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
