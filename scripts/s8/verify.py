"""Run S8 fault acceptance and record actual outcomes for the 24 planned scenarios."""

from __future__ import annotations

import fnmatch
import json
import platform
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCENARIOS = [
    ("多会话、切换与多窗口隔离", ["test_tcp_two_sessions*", "test_tui_switches_live*"]),
    ("重启后列表、历史和继续聊天", ["test_sqlite_session_restart*"]),
    ("重复/损坏/中断迁移", ["test_legacy_migration*", "test_migration_failure*"]),
    ("不完整模型流中断", ["test_real_core_kill*[model_stream]"]),
    ("完整响应提交后中断", ["test_real_core_kill*[response_committed]"]),
    ("多工具批次中途退出", ["test_real_core_kill*[between_tools]"]),
    ("只读工具执行中断重试", ["test_real_core_kill*[read_executing]"]),
    ("写入生效但结果未提交", ["test_real_core_kill*[write_unknown]"]),
    ("真实 MCP stdio 请求结果丢失", ["test_real_core_kill*[mcp_unknown]"]),
    ("结果已提交、客户端未收事件", ["test_real_core_kill*[result_committed]"]),
    ("待审批重启", ["test_restart_requires_new_approval_token[waiting_approval]"]),
    ("已审批但尚未执行时重启", ["test_restart_requires_new_approval_token[approved_pre_execute]"]),
    (
        "自动 compact 前后恢复",
        ["test_auto_compact_crash*[pre_compact]", "test_auto_compact_crash*[compacted]"],
    ),
    ("手动 compact 写入失败", ["test_manual_compact_transaction_failure*"]),
    ("父完成、后台子任务未完成", ["test_parent_child_runs*[background-background_child]"]),
    ("子完成、父尚未领取结果", ["test_parent_child_runs*[foreground-child_done]"]),
    ("并发恢复竞争", ["test_resume_race*"]),
    ("第二实例所有权冲突", ["test_instance_lock*"]),
    (
        "Worker 入 Job/握手阶段强杀",
        ["test_strong_kill_host*[before_assign]", "test_strong_kill_host*[after_assign]"],
    ),
    ("强杀后子孙进程回收", ["test_strong_kill_host*[command_started]"]),
    ("锁超时、工具结果事务失败", ["test_lock_timeout*", "test_tool_result_cursor*"]),
    ("损坏/未来 schema 保留数据", ["test_invalid_database_is_preserved*"]),
    ("终态 Run 不复活", ["test_resume_race_and_terminal*"]),
    (
        "重发消息稳定去重",
        [
            "test_sqlite_session_restart_and_request_identity",
            "test_real_core_kill*[result_committed]",
        ],
    ),
]


def matches(name: str, pattern: str) -> bool:
    # Parameter brackets are literal in pytest IDs, unlike fnmatch character classes.
    return fnmatch.fnmatchcase(name, pattern.replace("[", "[[]"))


def main() -> int:
    # 自动生成的报告放在忽略目录，避免重新创建已整理掉的 docs/s8。
    directory = ROOT / ".artifacts" / "s8"
    directory.mkdir(parents=True, exist_ok=True)
    xml_path = directory / "acceptance.xml"
    files = [
        *sorted((ROOT / "tests/unit").glob("test_s8_*.py")),
        *sorted((ROOT / "tests/integration").glob("test_s8_*.py")),
    ]
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *map(str, files), f"--junitxml={xml_path}"], cwd=ROOT
    )
    cases = []
    if xml_path.exists():
        for case in ET.parse(xml_path).iter("testcase"):
            status = (
                "failed"
                if any(case.find(tag) is not None for tag in ("failure", "error"))
                else "skipped"
                if case.find("skipped") is not None
                else "passed"
            )
            cases.append({"name": case.attrib["name"], "status": status})
    scenarios = []
    for index, (title, patterns) in enumerate(SCENARIOS, 1):
        selected = [c for c in cases if any(matches(c["name"], p) for p in patterns)]
        covered = all(any(matches(c["name"], p) for c in cases) for p in patterns)
        status = (
            "passed"
            if covered and selected and all(c["status"] == "passed" for c in selected)
            else "incomplete"
        )
        scenarios.append({"number": index, "scenario": title, "status": status, "tests": selected})
    report = {
        "recorded_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "passed_scenarios": sum(s["status"] == "passed" for s in scenarios),
        "total_scenarios": 24,
        "tests": cases,
        "scenarios": scenarios,
        "limits": [
            "No real model requests",
            "Process kill is not power-loss testing",
            "Windows Job coverage is Windows-only",
        ],
    }
    (directory / "acceptance.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    print(f"S8 scenarios: {report['passed_scenarios']}/24; report: {directory / 'acceptance.json'}")
    return result.returncode or (0 if report["passed_scenarios"] == 24 else 1)


if __name__ == "__main__":
    raise SystemExit(main())
