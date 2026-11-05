from __future__ import annotations

import subprocess
import sys


def test_event_bus_imports_before_session_manager_in_fresh_process() -> None:
    # 整套测试可能已加载 Manager，必须在新进程中验证首次导入，才能捕获循环依赖。
    script = """
from kama_claude.core.events.bus import EventBus
from kama_claude.core.session import SessionManager
from kama_claude.core.session.manager import SessionManager as ManagerImplementation

assert SessionManager is ManagerImplementation
"""
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
