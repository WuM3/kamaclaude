from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from kama_claude.core import daemon, runner
from kama_claude.core.agents.loader import AgentProfileLoader
from kama_claude.core.bus.events import LlmTokenEvent
from kama_claude.core.config import (
    CompactionConfig,
    KamaConfig,
    McpConfig,
    McpServerConfig,
    TraceConfig,
)
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.server import SocketServer
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.permissions.policy import PermissionDecision, ToolPolicy
from kama_claude.core.runner import AgentRunner
from kama_claude.core.session.manager import SessionManager
from kama_claude.core.session.store import SessionStore
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import AgentResultTool, SpawnAgentTool
from tests.integration.test_s4_merge_contract import connected
from tests.integration.test_s7_mcp_transport import _STDIO_SERVER


@pytest.fixture
# 启动真实 Core 和 TCP 监听，保留运行 Task 以验证后台子任务的退出清理。
async def s7_core(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[CoreApp, int, asyncio.Task[None]], None]:
    ready = asyncio.Event()

    class ReadyServer(SocketServer):
        # 监听建好后通知测试，避免用固定延迟猜测服务状态。
        async def start(self) -> str:
            address = await super().start()
            ready.set()
            return address

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KAMA_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(daemon, "get_config", lambda: KamaConfig(
        port=free_port, trace=TraceConfig(enabled=False),
    ))
    monkeypatch.setattr(daemon, "SocketServer", ReadyServer)
    monkeypatch.setattr(daemon, "setup_logging", lambda config: None)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock(
        side_effect=NotImplementedError,
    ))
    core = CoreApp()
    task = asyncio.create_task(core.run())
    try:
        await asyncio.wait_for(ready.wait(), 3)
        yield core, free_port, task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# 功能：斜杠模板的实际参数与白名单到达模型，原始输入保留在 thread，事件可回放。
# 设计：经 SessionManager 和真实 Runner 读取中文文件，并故意请求隐藏工具验证执行边界。
async def test_skill_template_and_whitelist_reach_real_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    skills = tmp_path / ".kama/skills/custom"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(
        "---\nname: custom\ndescription: 读取目标\nallowed_tools:\n  - read_file\n---\n"
        "只读取 $ARGUMENTS，检查其内容。", encoding="utf-8",
    )
    (tmp_path / "样例.md").write_text("这是 S7 文件内容", encoding="utf-8")

    class SkillProvider:
        # 仅替代外部 LLM，保留真实白名单注册、文件工具、历史和事件文件。
        async def chat(self, messages: Any, tool_schemas: Any, bus: Any,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            assert "只读取 样例.md" in system and "$ARGUMENTS" not in system
            assert {tool["name"] for tool in tool_schemas} == {"read_file"}
            if step == 1:
                assert messages == [{"role": "user", "content": "/custom 样例.md"}]
                return LlmResponse(stop_reason="tool_use", tool_calls=[
                    ToolCallBlock("read", "read_file", {"path": "样例.md"}),
                    ToolCallBlock("hidden", "write_file", {"path": "禁止.txt", "content": "x"}),
                ])
            assert messages[-1]["content"][0]["content"] == "这是 S7 文件内容"
            assert messages[-1]["content"][1]["is_error"]
            return LlmResponse(stop_reason="end_turn", text="读取完成")

    store, bus = SessionStore(tmp_path / "sessions"), EventBus()
    manager = SessionManager(store, lambda: AgentRunner(KamaConfig(), bus=bus, provider=SkillProvider()), bus)
    session = await manager.create("chat")
    run_id = await manager.send_message(session.id, "/custom 样例.md")
    rows = _read_events(store.runs_dir(session.id) / run_id)
    assert [row["type"] for row in rows[:2]] == ["run.started", "skill.invoked"]
    assert rows[1]["arguments"] == "样例.md"
    assert rows[-1]["status"] == "success"
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
    assert not (tmp_path / "禁止.txt").exists()
    assert store.read_messages(session.id)[0]["content"] == "/custom 样例.md"


# 从指定 Run 的独立文件读取事件，供成功、失败和取消路径共用。
def _read_events(run_path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (run_path / "events.jsonl").read_text("utf-8").splitlines()]


@pytest.mark.parametrize("use_child", [False, True])
# 功能：配置的小截断阈值能传到父/子真实文件工具，模型按游标读到末尾，页内容与日志一致。
# 设计：只替代模型决策，保留 Runner、spawn、Loop、invocation 和文件读取，避免只测工具构造。
async def test_paged_reads_reach_model_intact_in_parent_and_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_child: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    original = "行甲🙂\r\n" * 70 + "关键结论在末尾"
    (tmp_path / "source.txt").write_bytes(original.encode("utf-8"))
    pages: list[str] = []
    outputs: list[str] = []

    async def collect(event: Any) -> None:
        if event.type == "tool.call_finished" and event.tool_name == "read_file":
            outputs.append(event.output)

    class PagedProvider:
        async def chat(self, messages: Any, tool_schemas: Any, bus: Any,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            if use_child and messages[0]["content"] == "父目标":
                if step == 1:
                    return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                        "spawn", "spawn_agent", {
                            "description": "分页检查", "prompt": "子目标", "subagent_type": "executor",
                        },
                    )])
                assert messages[-1]["content"][0]["content"] == "已读到关键结论在末尾"
                return LlmResponse(stop_reason="end_turn", text="父任务完成")
            offset = 0
            if step > 1:
                output = messages[-1]["content"][0]["content"]
                assert output == outputs[-1] and len(output) <= 160
                assert "chars omitted" not in output
                header, body = output.split("\n", 1)
                match = re.fullmatch(r"\[read_file offset=(\d+) next_offset=(\d+) eof=(true|false)\]", header)
                assert match is not None
                pages.append(body)
                if match[3] == "true":
                    assert "".join(pages) == original
                    return LlmResponse(stop_reason="end_turn", text="已读到关键结论在末尾")
                offset = int(match[2])
            return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                f"read-{step}", "read_file", {"path": "source.txt", "offset": offset},
            )])

    bus = EventBus()
    bus.subscribe(collect)
    config = KamaConfig(compaction=CompactionConfig(tool_result_limit=160, tool_result_keep=50))
    context = await AgentRunner(config, provider=PagedProvider(), bus=bus, runs_dir=tmp_path / "runs").run(
        "父目标" if use_child else "直接读取",
    )
    assert context.status == "success" and "".join(pages) == original
    assert len(outputs) > 1


# 功能：内建编排依次运行三种角色，实际执行任务卡、写文件和审查，审批通过同一 IPC 连接。
# 设计：保留 Core、会话、工具和文件系统，只替换外部模型决策，检查冷上下文与独立日志。
async def test_orchestrate_runs_three_isolated_roles_over_ipc(
    s7_core: tuple[CoreApp, int, asyncio.Task[None]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port, _ = s7_core
    roles = ["planner", "executor", "reviewer"]
    profiles = {name: AgentProfileLoader().load(name) for name in roles}
    children: dict[str, str] = {}
    parent_runs: set[str] = set()
    seen: list[dict[str, Any]] = []
    approvals: list[asyncio.Task[Any]] = []
    (tmp_path / ".kama").mkdir(exist_ok=True)
    (tmp_path / ".kama/context.md").write_text("PARENT_PROJECT_CONTEXT", encoding="utf-8")

    class OrchestratorProvider:
        # 同一个 Provider 同时接到父子调用，以系统提示区分真实角色和其工具范围。
        async def chat(self, messages: Any, tool_schemas: Any, bus: EventBus,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            for role, profile in profiles.items():
                assert profile is not None
                if system.startswith(profile.system_prompt):
                    children[role] = run_id
                    assert "PARENT_PROJECT_CONTEXT" not in system and "PARENT_NOTE" not in system
                    assert {tool["name"] for tool in tool_schemas} == set(profile.allowed_tools)
                    if step == 1:
                        assert messages == [{"role": "user", "content": f"S7 自包含目标 {role}"}]
                        name, params = {
                            "planner": ("task_create", {"subject": "验证输出"}),
                            "executor": ("write_file", {"path": "结果.txt", "content": "S7 执行成功"}),
                            "reviewer": ("read_file", {"path": "结果.txt"}),
                        }[role]
                        return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock("same", name, params)])
                    assert not messages[-1]["content"][0].get("is_error")
                    await bus.publish(LlmTokenEvent(run_id=run_id, token=f"{role} 完成", ts="t"))
                    return LlmResponse(stop_reason="end_turn", text=f"{role} 完成")
            parent_runs.add(run_id)
            assert "S7 工作流目标" in system and "$ARGUMENTS" not in system
            assert "PARENT_PROJECT_CONTEXT" in system and "PARENT_NOTE" not in system
            assert {tool["name"] for tool in tool_schemas} == {
                "spawn_agent", "agent_result", "task_create", "task_update", "task_list",
            }
            if step <= 3:
                role = roles[step - 1]
                if step > 1:
                    assert messages[-1]["content"][0]["content"] == f"{roles[step - 2]} 完成"
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                    f"spawn-{step}", "spawn_agent", {
                        "description": f"任务 [{role}]", "prompt": f"S7 自包含目标 {role}",
                        "subagent_type": role,
                    },
                )])
            return LlmResponse(stop_reason="end_turn", text="三个角色已完成")

    provider = OrchestratorProvider()
    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: provider)
    async with connected(port) as client:
        # 回调不等 RPC 响应，接收循环才能继续处理审批响应和子任务事件。
        async def collect(event: dict[str, Any]) -> None:
            seen.append(event)
            if event["type"] == "permission.requested":
                approvals.append(asyncio.create_task(client.send_command("permission.respond", {
                    "tool_use_id": event["tool_use_id"], "decision": "allow_once",
                })))

        client.on_event(collect)
        await client.send_command("event.subscribe", {"topics": ["*"]})
        created = await client.send_command("session.create", {"mode": "chat"})
        sid = created["session_id"]
        store = core._session_manager()._store
        directory = store.session_dir(sid)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "notes.md").write_text("PARENT_NOTE", "utf-8")
        result = await asyncio.wait_for(client.send_command("session.send_message", {
            "session_id": sid, "content": "/orchestrate S7 工作流目标",
        }), 10)
        await asyncio.gather(*approvals)
    assert len(parent_runs) == 1 and result["run_id"] in parent_runs
    assert list(children) == roles and len(set(children.values())) == 3
    assert (tmp_path / "结果.txt").read_text("utf-8") == "S7 执行成功"
    assert [e["run_id"] for e in seen if e["type"] == "subagent.started"] == list(children.values())
    for role, run_id in children.items():
        path = store.runs_dir(sid) / run_id
        rows = _read_events(path)
        assert {row["run_id"] for row in rows} == {run_id}
        assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
        assert rows[0]["type"] == "subagent.started" and rows[0]["parent_run_id"] == result["run_id"]
        assert rows[-1]["type"] == "subagent.finished" and rows[-1]["status"] == "success"
        if role == "planner":
            assert (path / ".tasks/task_1.json").is_file()
    root_rows = _read_events(store.runs_dir(sid) / result["run_id"])
    assert {row["run_id"] for row in root_rows} == parent_runs
    assert root_rows[-1]["status"] == "success"
    thread = json.dumps(store.read_messages(sid), ensure_ascii=False)
    assert "S7 自包含目标 planner" in thread and "验证输出" not in thread


async def test_parent_delegates_selected_context_to_discovered_role(
    s7_core: tuple[CoreApp, int, asyncio.Task[None]], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port, _ = s7_core
    profiles = tmp_path / ".kama" / "agents"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "orders.toml").write_text(
        '[agent]\ndescription="检查订单查询"\nsystem_prompt="ORDER_ROLE"\n'
        'allowed_tools=["read_file"]', encoding="utf-8",
    )
    child_ids = []

    class Provider:
        async def chat(self, messages: Any, tool_schemas: Any, bus: EventBus,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            if system.startswith("ORDER_ROLE"):
                assert len(messages) == 1 and messages[0]["role"] == "user"
                goal = messages[0]["content"]
                assert "PARENT_ONLY" not in goal and "orders.py" in goal
                assert goal.count("get_orders") == 1 and "只读" in goal and "核对分页" in goal
                assert [tool["name"] for tool in tool_schemas] == ["read_file"]
                child_ids.append(run_id)
                return LlmResponse(stop_reason="end_turn", text="审查完成")
            if step == 1:
                spawn = next(t for t in tool_schemas if t["name"] == "spawn_agent")
                assert "orders: 检查订单查询" in spawn["description"]
                assert "ORDER_ROLE" not in spawn["description"]
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                    "audit", "spawn_agent", {
                        "description": "订单审查", "subagent_type": "orders", "prompt": "核对分页",
                        "context_mode": "summary", "context_summary": {
                            "findings": "入口为 get_orders", "files": ["orders.py"],
                            "constraints": "只读",
                        },
                    },
                )])
            assert messages[-1]["content"][0]["content"] == "审查完成"
            return LlmResponse(stop_reason="end_turn", text="汇总完成")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: Provider())
    core._permission_manager = PermissionManager({
        "spawn_agent": ToolPolicy(default=PermissionDecision.ALLOW),
    })
    async with connected(port) as client:
        created = await client.send_command("session.create", {"mode": "chat"})
        result = await asyncio.wait_for(client.send_command("session.send_message", {
            "session_id": created["session_id"], "content": "检查订单查询 PARENT_ONLY",
        }), 10)
    db = core._session_manager()._store.db
    assert db is not None and len(child_ids) == 1
    child = db.get_run(child_ids[0])
    assert child and child["parent_run_id"] == result["run_id"]
    assert child["metadata"]["context_mode"] == "summary"
    assert child["checkpoint"]["context"]["goal"].count("get_orders") == 1
    assert db.get_run(result["run_id"])["status"] == "success"


class BackgroundProvider:
    # 用事件控制真实子循环的完成时刻，以稳定覆盖 pending、失败与取消。
    def __init__(self, fail: bool = False) -> None:
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.fail = fail
        self.child_id = ""
        self.results: list[dict[str, Any]] = []

    # 父循环启动或查询，子循环等待释放；不访问外部模型服务。
    async def chat(self, messages: Any, tool_schemas: Any, bus: EventBus,
                   run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
        if messages[0]["content"] == "后台独立目标":
            self.child_id = run_id
            self.entered.set()
            await self.release.wait()
            if self.fail:
                raise RuntimeError("controlled model failure")
            return LlmResponse(stop_reason="end_turn", text="后台已完成")
        if step == 1:
            if messages[-1]["content"] == "启动后台":
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock("spawn", "spawn_agent", {
                    "description": "后台测试", "prompt": "后台独立目标", "run_in_background": True,
                })])
            return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                "query", "agent_result", {"run_id": self.child_id, "wait_seconds": 0},
            )])
        self.results.append(messages[-1]["content"][0])
        return LlmResponse(stop_reason="end_turn", text="本轮结束")


# 功能：新建 Runner 的下一轮消息仍可查询后台结果，其他会话不能访问该注册表。
# 设计：真实 SessionManager 连续处理 pending、完成和跨会话查询，避免只测同一个工具实例。
async def test_background_registry_survives_turns_and_is_session_scoped(tmp_path: Path) -> None:
    provider, bus = BackgroundProvider(), EventBus()
    made: list[AgentRunner] = []

    # 每次创建新 Runner，让测试能发现注册表只绑定单轮的回归。
    def factory() -> AgentRunner:
        instance = AgentRunner(KamaConfig(), bus=bus, provider=provider)
        made.append(instance)
        return instance

    manager = SessionManager(SessionStore(tmp_path), factory, bus)
    session = await manager.create("chat")
    try:
        await manager.send_message(session.id, "启动后台")
        await asyncio.wait_for(provider.entered.wait(), 2)
        await manager.send_message(session.id, "查询")
        assert provider.results[-1]["content"] == "still running"
        provider.release.set()
        task, context = manager._background_tasks[session.id].get(provider.child_id)  # type: ignore[misc]
        await asyncio.wait_for(task, 2)
        await manager.send_message(session.id, "再次查询")
        assert provider.results[-1]["content"] == "后台已完成" and context.status == "success"
        other = await manager.create("chat")
        await manager.send_message(other.id, "查询他人的结果")
        assert provider.results[-1]["is_error"] and "Unknown run_id" in provider.results[-1]["content"]
        assert len(made) == 4
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("ending", ["failure", "session_close", "core_shutdown"])
# 功能：后台模型失败和会话/Core 关闭都能形成准确的业务结果、结束事件及可关闭的日志。
# 设计：根 Run 已完成但子任务仍在等待，覆盖只取消 Core._running_runs 时会漏掉的后台任务。
async def test_background_failure_and_shutdown_are_finalized(
    s7_core: tuple[CoreApp, int, asyncio.Task[None]], monkeypatch: pytest.MonkeyPatch,
    ending: str,
) -> None:
    core, port, core_task = s7_core
    provider = BackgroundProvider(fail=ending == "failure")
    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: provider)
    core._permission_manager = PermissionManager(policies={
        "spawn_agent": ToolPolicy(default=PermissionDecision.ALLOW),
    })
    async with connected(port) as client:
        created = await client.send_command("session.create", {"mode": "chat"})
        sid = created["session_id"]
        await client.send_command("session.send_message", {"session_id": sid, "content": "启动后台"})
        await asyncio.wait_for(provider.entered.wait(), 2)
        manager = core._session_manager()
        registry = manager._background_tasks[sid]
        task, context = registry.get(provider.child_id)  # type: ignore[misc]
        if ending == "failure":
            provider.release.set()
            await asyncio.wait_for(task, 2)
            assert context.reason == "llm_error"
        elif ending == "session_close":
            await client.send_command("session.close", {"session_id": sid})
            assert task.cancelled() and context.reason == "cancelled"
        else:
            core_task.cancel()
            await asyncio.gather(core_task, return_exceptions=True)
            assert task.cancelled() and context.reason == "cancelled"
        result = await AgentResultTool(registry).invoke({"run_id": provider.child_id})
        assert result.is_error and context.status == "failed"
        rows = _read_events(manager._store.runs_dir(sid) / provider.child_id)
        assert rows[-2]["type"] == "run.finished" and rows[-2]["reason"] == context.reason
        assert rows[-1]["type"] == "subagent.finished" and rows[-1]["status"] == "failed"
        assert all(task.done() for task, _ in registry.all())


# 功能：并行子 Agent 复用模型工具 ID 时仍分别审批，不覆盖或错误拒绝另一条调用。
# 设计：两个真实子循环同时停在 write_file 审批，明确等到两张卡再放行并检查两个文件。
async def test_parallel_children_have_independent_permission_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    manager = PermissionManager(timeout_s=5)
    bus, registry = EventBus(), BackgroundTaskRegistry()
    waiting: list[dict[str, Any]] = []
    both_waiting = asyncio.Event()

    # 只收集审批，不提前放行，确保两个请求真实重叠。
    async def collect(event: Any) -> None:
        if event.type == "permission.requested":
            waiting.append(event.model_dump())
            if len(waiting) == 2:
                both_waiting.set()

    class ParallelProvider:
        # 两个子 Agent 故意返回相同工具 ID，历史中的 ID 必须保持一致。
        async def chat(self, messages: Any, tool_schemas: Any, bus: Any,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            if step == 1:
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                    "same-model-id", "write_file", {"path": messages[0]["content"], "content": run_id},
                )])
            assert messages[-2]["content"][0]["id"] == "same-model-id"
            assert messages[-1]["content"][0]["tool_use_id"] == "same-model-id"
            assert not messages[-1]["content"][0].get("is_error")
            return LlmResponse(stop_reason="end_turn", text="完成")

    bus.subscribe(collect)
    tool = SpawnAgentTool(
        ParallelProvider(), bus, "parent", manager, 3, registry, tmp_path / "runs", "session",
    )
    tasks = [asyncio.create_task(tool.invoke({
        "description": name, "prompt": name, "subagent_type": "executor",
    })) for name in ("a.txt", "b.txt")]
    try:
        await asyncio.wait_for(both_waiting.wait(), 2)
        assert len({event["tool_use_id"] for event in waiting}) == 2
        for event in waiting:
            manager.respond(event["tool_use_id"], "allow_once")
        results = await asyncio.gather(*tasks)
        assert all(not result.is_error for result in results)
        assert (tmp_path / "a.txt").is_file() and (tmp_path / "b.txt").is_file()
        assert not manager._pending
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# 功能：Core 接受首个客户端前已发现 MCP 工具，真实 IPC 运行可立即调用本地 stdio 服务。
# 设计：在监听入口检查实际工具目录，再通过模型决策和权限审批完成外部进程调用及退出回收。
async def test_core_discovers_mcp_before_accepting_clients(
    tmp_path: Path, free_port: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready = asyncio.Event()
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "mcp_server.py"
    script.write_text(_STDIO_SERVER, encoding="utf-8")
    config = KamaConfig(port=free_port, trace=TraceConfig(enabled=False), mcp=McpConfig(servers=[
        McpServerConfig(name="demo", command=sys.executable, args=["-u", str(script)], env={"PYTHONIOENCODING": "utf-8"}),
    ]))

    class ReadyServer(SocketServer):
        # 工具发现不得落后于 TCP 监听，否则第一条消息可能拿到空的工具目录。
        async def start(self) -> str:
            assert core._mcp_manager is not None
            assert {tool.name for tool in core._mcp_manager.get_tools()} == {"demo__echo", "demo__fail"}
            address = await super().start()
            ready.set()
            return address

    class Provider:
        # 只替代外部 LLM；stdio 工具、权限管理和网络传输全部保留真实实现。
        async def chat(self, messages: Any, tool_schemas: Any, bus: Any,
                       run_id: str, *, step: int = 0, system: str = "") -> LlmResponse:
            assert "demo__echo" in {schema["name"] for schema in tool_schemas}
            if step == 1:
                return LlmResponse(stop_reason="tool_use", tool_calls=[ToolCallBlock(
                    "external", "demo__echo", {"text": "首轮 MCP 成功"},
                )])
            assert messages[-1]["content"][0]["content"] == "首轮 MCP 成功"
            assert not messages[-1]["content"][0].get("is_error")
            return LlmResponse(stop_reason="end_turn", text="完成")

    monkeypatch.setenv("KAMA_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(daemon, "get_config", lambda: config)
    monkeypatch.setattr(daemon, "SocketServer", ReadyServer)
    monkeypatch.setattr(daemon, "setup_logging", lambda config: None)
    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: Provider())
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock(side_effect=NotImplementedError))
    core = CoreApp()
    task = asyncio.create_task(core.run())
    process: asyncio.subprocess.Process | None = None
    try:
        await asyncio.wait_for(ready.wait(), 5)
        assert core._mcp_manager is not None
        process = core._mcp_manager._clients["demo"]._proc
        assert process is not None and process.returncode is None
        assert core._permission_manager is not None
        core._permission_manager._policies["demo__echo"] = ToolPolicy(default=PermissionDecision.ALLOW)
        async with connected(free_port) as client:
            session = await client.send_command("session.create", {"mode": "chat"})
            result = await client.send_command("session.send_message", {"session_id": session["session_id"], "content": "使用外部工具"})
            rows = _read_events(core._session_manager()._store.runs_dir(session["session_id"]) / result["run_id"])
            assert rows[-1]["status"] == "success"
            assert any(row["type"] == "tool.call_finished" and row["tool_name"] == "demo__echo" for row in rows)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if process is not None:
            assert process.returncode is not None
