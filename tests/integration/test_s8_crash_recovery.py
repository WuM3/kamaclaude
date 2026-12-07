from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from kama_claude.core.ipc.client import IpcError, SocketClient

REPO = Path(__file__).resolve().parents[2]


def launch(
    tmp_path: Path,
    port: int,
    fault: str = "",
    *,
    ask: bool = False,
    mcp: bool = False,
    scenario: str = "",
    child_id: str = "",
):
    project = tmp_path / "含 空格 project"
    project.mkdir(exist_ok=True)
    (project / "input.txt").write_text("中文材料", "utf-8")
    env = os.environ.copy()
    env.update(
        KAMA_PORT=str(port),
        KAMA_TRACE_ENABLED="0",
        KAMA_LOG_FILE="",
        KAMA_LOG_LEVEL="ERROR",
        KAMA_DATABASE=str(tmp_path / "db.sqlite3"),
        KAMA_SESSIONS_DIR=str(tmp_path / "sessions"),
        KAMA_PERMISSION_TIMEOUT_S="0",
        ANTHROPIC_API_KEY="",
        ANTHROPIC_AUTH_TOKEN="",
        S8_FAULT_POINT=fault,
        S8_MARKER=str(tmp_path / "marker"),
        S8_PROJECT=str(project),
        S8_ASK="1" if ask else "0",
        S8_SCENARIO="mcp" if mcp else scenario,
        S8_CHILD_ID=child_id,
        KAMA_COMPACT_THRESHOLD="0.5" if scenario == "compact" else "0",
        PYTHONUTF8="1",
    )
    # A real interpreter PID is needed for a genuine strong-kill test, not a venv redirector.
    executable = str(Path(sys.base_prefix) / "python.exe") if os.name == "nt" else sys.executable
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO / "src"), str(Path(sys.prefix) / "Lib/site-packages"), env.get("PYTHONPATH", "")]
    )
    log = (tmp_path / "core-errors.log").open("ab")
    proc = subprocess.Popen(
        [executable, str(REPO / "scripts/s8/fault_core.py")],
        env=env,
        stdout=log,
        stderr=log,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    log.close()
    return proc, project


async def connect(port: int, proc, tmp_path: Path):
    for _ in range(150):
        if proc.poll() is not None:
            pytest.fail((tmp_path / "core-errors.log").read_text("utf-8"))
        client = SocketClient("127.0.0.1", port, request_timeout=10)
        try:
            await client.connect()
            receiver = asyncio.create_task(client.run_event_loop())
            await client.send_command("core.ping", {"client": "s8-test"})
            return client, receiver
        except OSError:
            await asyncio.sleep(0.05)
    pytest.fail("test Core did not start")


async def wait_marker(path: Path):
    for _ in range(150):
        if path.exists():
            return
        await asyncio.sleep(0.05)
    pytest.fail("fault point not reached")


async def close_client(client, receiver):
    await client.close()
    receiver.cancel()
    await asyncio.gather(receiver, return_exceptions=True)


def stop(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


@pytest.mark.parametrize(
    "fault",
    [
        "model_stream",
        "response_committed",
        "between_tools",
        "read_executing",
        "write_unknown",
        "result_committed",
        "mcp_unknown",
    ],
)
async def test_real_core_kill_resume_and_effects(tmp_path: Path, free_port: int, fault: str):
    proc, project = launch(tmp_path, free_port, fault, mcp=fault == "mcp_unknown")
    client, receiver = await connect(free_port, proc, tmp_path)
    turn = None
    try:
        sid = (
            await client.send_command(
                "session.create", {"mode": "chat", "project_dir": str(project)}
            )
        )["session_id"]
        turn = asyncio.create_task(
            client.send_command(
                "session.send_message",
                {"session_id": sid, "content": "test", "request_id": "stable-1"},
            )
        )
        await wait_marker(tmp_path / "marker")
        runs = (await client.send_command("run.list", {"session_id": sid}))["runs"]
        rid = runs[0]["run_id"]
        stop(proc)
        await close_client(client, receiver)
        await asyncio.gather(turn, return_exceptions=True)
        if fault == "result_committed":
            (project / "report.txt").write_text("user changed after commit", "utf-8")
        proc, _ = launch(tmp_path, free_port, mcp=fault == "mcp_unknown")
        client, receiver = await connect(free_port, proc, tmp_path)
        assert any(
            s["id"] == sid for s in (await client.send_command("session.list", {}))["sessions"]
        )
        result = await client.send_command("run.resume", {"run_id": rid})
        if fault in ("write_unknown", "mcp_unknown"):
            assert result["status"] == "paused"
            row = (await client.send_command("run.list", {"session_id": sid}))["runs"][0]
            unknown = row["unknown_tools"]
            assert len(unknown) == 1
            if fault == "write_unknown":
                assert (project / "report.txt").read_text("utf-8") == "confirmed"
                (project / "report.txt").write_text("edited while paused", "utf-8")
                assert (
                    await client.send_command("run.resume", {"run_id": rid, "decision": "pause"})
                )["status"] == "paused"
                assert (project / "report.txt").read_text("utf-8") == "edited while paused"
            else:
                assert (project / "mcp-effects.txt").read_text("utf-8") == "effect\n"
            result = await client.send_command(
                "run.resume",
                {"run_id": rid, "decision": "replay", "tool_use_id": unknown[0]["tool_use_id"]},
            )
            assert result["status"] == "success"
            if fault == "mcp_unknown":
                assert (project / "mcp-effects.txt").read_text("utf-8") == "effect\neffect\n"
        else:
            assert result["status"] == "success"
        if fault == "result_committed":
            assert (project / "report.txt").read_text("utf-8") == "user changed after commit"
        history = await client.send_command("session.get_history", {"session_id": sid})
        assert history["status"] == "waiting_for_input"
        assert len(history["run_ids"]) == 1
        duplicate = await client.send_command(
            "session.send_message", {"session_id": sid, "content": "test", "request_id": "stable-1"}
        )
        assert duplicate["run_id"] == rid
        events = []
        client.on_event(lambda event: _collect(events, event))
        await client.send_command("event.subscribe", {"topics": ["*"], "scope": f"session:{sid}"})
        for _ in range(50):
            if any(e["type"] == "session.waiting_for_input" for e in events):
                break
            await asyncio.sleep(0.01)
        seq = [
            e["seq"]
            for e in events
            if e.get("run_id") == rid and not e["type"].startswith("session.")
        ]
        assert seq == sorted(set(seq))
        assert all(e["session_id"] == sid for e in events)
        with sqlite3.connect(tmp_path / "db.sqlite3") as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
            assert conn.execute("SELECT status FROM runs").fetchone()[0] == "success"
    finally:
        stop(proc)
        await close_client(client, receiver)
        if turn:
            await asyncio.gather(turn, return_exceptions=True)


async def _collect(events, event):
    events.append(event)


@pytest.mark.parametrize(
    "scenario,fault", [("background", "background_child"), ("foreground", "child_done")]
)
async def test_parent_child_runs_recover_without_duplicate_spawn(
    tmp_path: Path, free_port: int, scenario: str, fault: str
):
    proc, project = launch(tmp_path, free_port, fault, scenario=scenario)
    client, receiver = await connect(free_port, proc, tmp_path)
    turn = None
    try:
        sid = (await client.send_command("session.create", {"project_dir": str(project)}))[
            "session_id"
        ]
        turn = asyncio.create_task(
            client.send_command("session.send_message", {"session_id": sid, "content": "parent"})
        )
        await wait_marker(tmp_path / "marker")
        if scenario == "background":
            await turn
        rows = (await client.send_command("run.list", {"session_id": sid}))["runs"]
        parent = next(r for r in rows if not r["parent_run_id"])
        child = next(r for r in rows if r["parent_run_id"])
        assert child["parent_run_id"] == parent["run_id"]
        stop(proc)
        await close_client(client, receiver)
        await asyncio.gather(turn, return_exceptions=True)
        proc, _ = launch(tmp_path, free_port, scenario=scenario)
        client, receiver = await connect(free_port, proc, tmp_path)
        rid = child["run_id"] if scenario == "background" else parent["run_id"]
        assert (await client.send_command("run.resume", {"run_id": rid}))["status"] == "success"
        rows = (await client.send_command("run.list", {"session_id": sid}))["runs"]
        assert len(rows) == 2 and all(r["status"] == "success" for r in rows)
        stop(proc)
        await close_client(client, receiver)
        proc, _ = launch(tmp_path, free_port, scenario="query_child", child_id=child["run_id"])
        client, receiver = await connect(free_port, proc, tmp_path)
        result = await client.send_command(
            "session.send_message", {"session_id": sid, "content": "query child"}
        )
        with sqlite3.connect(tmp_path / "db.sqlite3") as conn:
            stored = conn.execute(
                "SELECT result FROM tool_calls WHERE run_id=? AND tool_use_id='query-1'",
                (result["run_id"],),
            ).fetchone()
            if scenario == "background":
                assert "CHILD RESULT" in stored[0]
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM runs WHERE parent_run_id=?", (parent["run_id"],)
                ).fetchone()[0]
                == 1
            )
    finally:
        stop(proc)
        await close_client(client, receiver)
        if turn:
            await asyncio.gather(turn, return_exceptions=True)


@pytest.mark.parametrize("fault", ["waiting_approval", "approved_pre_execute"])
async def test_restart_requires_new_approval_token(tmp_path: Path, free_port: int, fault: str):
    proc, project = launch(tmp_path, free_port, fault, ask=True)
    client, receiver = await connect(free_port, proc, tmp_path)
    events = []
    client.on_event(lambda event: _collect(events, event))
    turn = None
    try:
        sid = (await client.send_command("session.create", {"project_dir": str(project)}))[
            "session_id"
        ]
        await client.send_command("event.subscribe", {"topics": ["*"], "scope": f"session:{sid}"})
        turn = asyncio.create_task(
            client.send_command("session.send_message", {"session_id": sid, "content": "approval"})
        )
        for _ in range(150):
            requests = [e for e in events if e["type"] == "permission.requested"]
            if requests:
                break
            await asyncio.sleep(0.02)
        assert requests
        old = requests[-1]["tool_use_id"]
        rid = requests[-1]["run_id"]
        if fault == "approved_pre_execute":
            await client.send_command(
                "permission.respond",
                {"tool_use_id": old, "decision": "allow_once", "session_id": sid},
            )
            await wait_marker(tmp_path / "marker")
        assert not (project / "report.txt").exists()
        stop(proc)
        await close_client(client, receiver)
        await asyncio.gather(turn, return_exceptions=True)
        proc, _ = launch(tmp_path, free_port, ask=True)
        client, receiver = await connect(free_port, proc, tmp_path)
        events = []
        client.on_event(lambda event: _collect(events, event))
        history = await client.send_command("session.get_history", {"session_id": sid})
        await client.send_command(
            "event.subscribe",
            {"topics": ["*"], "scope": f"session:{sid}", "after_event_id": history["event_cursor"]},
        )
        turn = asyncio.create_task(client.send_command("run.resume", {"run_id": rid}))
        for _ in range(150):
            requests = [e for e in events if e["type"] == "permission.requested"]
            if requests:
                break
            await asyncio.sleep(0.02)
        assert requests and requests[-1]["tool_use_id"] != old
        with pytest.raises(IpcError):
            await client.send_command(
                "permission.respond",
                {"tool_use_id": old, "decision": "allow_once", "session_id": sid},
            )
        assert not (project / "report.txt").exists()
        await client.send_command(
            "permission.respond",
            {
                "tool_use_id": requests[-1]["tool_use_id"],
                "decision": "allow_once",
                "session_id": sid,
            },
        )
        assert (await turn)["status"] == "success"
        assert (project / "report.txt").read_text("utf-8") == "confirmed"
    finally:
        stop(proc)
        await close_client(client, receiver)
        if turn:
            await asyncio.gather(turn, return_exceptions=True)


@pytest.mark.parametrize("fault", ["pre_compact", "compacted"])
async def test_auto_compact_crash_keeps_context_and_work_budget(
    tmp_path: Path, free_port: int, fault: str
):
    proc, project = launch(tmp_path, free_port, fault, scenario="compact")
    client, receiver = await connect(free_port, proc, tmp_path)
    turn = None
    try:
        sid = (await client.send_command("session.create", {"project_dir": str(project)}))[
            "session_id"
        ]
        # The current request and its tool results must survive compaction unchanged.
        with sqlite3.connect(tmp_path / "db.sqlite3") as database:
            database.executemany(
                "INSERT INTO messages(session_id,channel,seq,role,content,ts) VALUES(?,?,?,?,?,?)",
                [
                    (sid, sid, 1, "user", json.dumps("Earlier task " * 100), "t"),
                    (sid, sid, 2, "assistant", json.dumps("Earlier answer"), "t"),
                ],
            )
        turn = asyncio.create_task(
            client.send_command("session.send_message", {"session_id": sid, "content": "compact"})
        )
        await wait_marker(tmp_path / "marker")
        rid = (await client.send_command("run.list", {"session_id": sid}))["runs"][0]["run_id"]
        stop(proc)
        await close_client(client, receiver)
        await asyncio.gather(turn, return_exceptions=True)
        proc, _ = launch(tmp_path, free_port, scenario="compact")
        client, receiver = await connect(free_port, proc, tmp_path)
        assert (await client.send_command("run.resume", {"run_id": rid}))["status"] == "success"
        history = await client.send_command("session.get_history", {"session_id": sid})
        assert ("SUMMARY" in str(history["messages"])) == (fault == "compacted")
        assert {"role": "user", "content": "compact"} in history["messages"]
        assert (await client.send_command("run.list", {"session_id": sid}))["runs"][0]["step"] == 2
    finally:
        stop(proc)
        await close_client(client, receiver)
        if turn:
            await asyncio.gather(turn, return_exceptions=True)


async def test_tui_switches_live_approvals_and_retains_sessions_on_exit(
    tmp_path: Path, free_port: int
):
    from kama_claude.tui.app import ChatTextArea, KamaTuiApp, PermissionSelect, SessionPicker

    proc, project = launch(tmp_path, free_port, ask=True)
    client, receiver = await connect(free_port, proc, tmp_path)
    try:
        sid = (await client.send_command("session.create", {"project_dir": str(project)}))[
            "session_id"
        ]
        app = KamaTuiApp("127.0.0.1", free_port)
        async with app.run_test(size=(110, 40)) as pilot:
            for _ in range(100):
                if app._client is not None:
                    break
                await pilot.pause(0.02)
            assert app._session_id == sid
            prompt = app.query_one(ChatTextArea)
            prompt.text = "execute in A"
            await pilot.press("enter")
            for _ in range(150):
                if app._pending_permission_blocks:
                    break
                await pilot.pause(0.02)
            assert app._pending_permission_blocks
            old_token = next(iter(app._pending_permission_blocks))
            await pilot.press("ctrl+n")
            for _ in range(100):
                if app._session_id != sid and not app._switching:
                    break
                await pilot.pause(0.02)
            assert app._session_id != sid and not app._pending_permission_blocks
            assert not app._busy and app._last_context_pct == 0
            await app._switch_to(sid)
            await pilot.pause(0.1)
            assert old_token in app._pending_permission_blocks
            app.query_one(PermissionSelect).focus()
            await pilot.press("y")
            for _ in range(100):
                if not app._busy:
                    break
                await pilot.pause(0.02)
            assert not app._busy and (project / "report.txt").exists()
            await pilot.press("ctrl+l")
            await pilot.pause(0.1)
            assert isinstance(app.screen, SessionPicker)
            await pilot.press("escape")
            await app.action_quit()
        sessions = (await client.send_command("session.list", {}))["sessions"]
        assert len(sessions) == 2 and all(s["status"] != "closed" for s in sessions)
    finally:
        stop(proc)
        await close_client(client, receiver)


async def test_tcp_two_sessions_subscriptions_and_reopen(tmp_path: Path, free_port: int):
    proc, project = launch(tmp_path, free_port)
    client, receiver = await connect(free_port, proc, tmp_path)
    other, other_receiver = await connect(free_port, proc, tmp_path)
    events, other_events = [], []
    try:
        a = (await client.send_command("session.create", {"project_dir": str(project)}))[
            "session_id"
        ]
        b = (await other.send_command("session.create", {"project_dir": str(project)}))[
            "session_id"
        ]
        client.on_event(lambda event: _collect(events, event))
        other.on_event(lambda event: _collect(other_events, event))
        sub = await client.send_command(
            "event.subscribe", {"topics": ["*"], "scope": f"session:{a}"}
        )
        await other.send_command("event.subscribe", {"topics": ["*"], "scope": f"session:{b}"})
        await asyncio.gather(
            client.send_command("session.send_message", {"session_id": a, "content": "A"}),
            other.send_command("session.send_message", {"session_id": b, "content": "B"}),
        )
        assert events and all(e["session_id"] == a for e in events)
        assert other_events and all(e["session_id"] == b for e in other_events)
        await client.send_command("event.unsubscribe", {"subscription_id": sub["subscription_id"]})
        await client.send_command("session.close", {"session_id": a})
        assert (await client.send_command("session.get_history", {"session_id": a}))[
            "status"
        ] == "closed"
        await client.send_command("session.open", {"session_id": a})
        assert (await client.send_command("session.get_history", {"session_id": a}))[
            "status"
        ] == "waiting_for_input"
    finally:
        stop(proc)
        await close_client(client, receiver)
        await close_client(other, other_receiver)
