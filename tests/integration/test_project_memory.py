from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from kama_claude.cli.main import app
from kama_claude.core import runner
from kama_claude.core.config import KamaConfig
from kama_claude.core.daemon import CoreApp
from kama_claude.core.events.bus import EventBus
from kama_claude.core.ipc.client import SocketClient
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.memory.learning import learn_from_run
from kama_claude.core.persistence.journal import RunJournal
from tests.integration.test_s4_merge_contract import connected
from tests.integration.test_s4_merge_contract import session_core as session_core


async def _create_session(client: SocketClient, path: Path) -> str:
    result = await client.send_command("session.create", {"project_dir": str(path)})
    return result["session_id"]


async def _send(
    client: SocketClient, session_id: str, message: str, **params: Any,
) -> dict[str, Any]:
    return await client.send_command(
        "session.send_message", {"session_id": session_id, "content": message, **params},
    )


async def _entries(client: SocketClient, session_id: str) -> list[dict[str, Any]]:
    return (await client.send_command("memory.list", {"session_id": session_id}))["memories"]


async def test_project_memory_lifecycle_through_cli_and_chat(
    session_core: tuple[CoreApp, int],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, port = session_core
    repo = tmp_path / "project"
    (repo / ".git").mkdir(parents=True)
    subfolder = repo / "src"
    subfolder.mkdir()
    other = tmp_path / "another-project"
    other.mkdir()
    captured: list[list[dict[str, Any]]] = []

    class Model:
        async def chat(
            self,
            messages: list[dict[str, object]],
            tool_schemas: list[dict[str, object]],
            bus: EventBus,
            run_id: str,
            *,
            step: int = 0,
            system: str | None = None,
        ) -> LlmResponse:
            assert "Project memory retrieved" not in (system or "")
            captured.append(messages)
            return LlmResponse("end_turn", text="完成")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: Model())
    monkeypatch.setattr("kama_claude.cli.main.get_config", lambda: KamaConfig(port=port))

    async def cli(*arguments: str) -> dict[str, Any]:
        result = await asyncio.to_thread(CliRunner().invoke, app, ["memory", *arguments])
        assert result.exit_code == 0, result.output
        return json.loads(result.stdout)

    query = "如何运行测试？"
    async with connected(port) as client:
        async def new_session(directory: Path) -> str:
            return (await client.send_command(
                "session.create", {"project_dir": str(directory)},
            ))["session_id"]

        source, target, outsider = [
            await new_session(directory) for directory in (repo, subfolder, other)
        ]
        assert (await cli(
            "set", "Test_Command", "测试命令为 uv run pytest -q", "--session", source,
        ))["memory"]["source_session_id"] == source
        assert (await cli("list", "--session", outsider))["memories"] == []

        for sid in (target, outsider):
            await client.send_command("session.send_message", {"session_id": sid, "content": query})
        assert "uv run pytest -q" in str(captured[0])
        assert captured[0][-1]["content"][-1] == {"type": "text", "text": query}
        assert captured[1][-1]["content"] == query
        history = await client.send_command("session.get_history", {"session_id": target})
        assert history["messages"][0] == {"role": "user", "content": query}

        await cli("set", "test_command", "测试命令为 uv run pytest -x", "--session", target)
        updated = (await cli("list", "--session", source))["memories"]
        assert len(updated) == 1 and updated[0]["content"].endswith("-x")
        assert updated[0]["source_session_id"] == target
        for query_text in ("帮我整理目录", query):
            sid = await new_session(repo)
            await client.send_command(
                "session.send_message", {"session_id": sid, "content": query_text},
            )
        assert captured[2][-1]["content"] == "帮我整理目录"
        assert "uv run pytest -x" in str(captured[3])
        assert "uv run pytest -q" not in str(captured[3])

        assert (await cli("forget", "test_command", "--session", source))["deleted"]
        another = await new_session(repo)
        await client.send_command("session.send_message", {"session_id": another, "content": query})
        assert captured[4][-1]["content"] == query


async def test_project_memory_explicit_language_and_temporary_task(
    session_core: tuple[CoreApp, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, port = session_core
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    other = tmp_path / "different"
    (other / "tests" / "unit").mkdir(parents=True)
    captured: list[list[dict[str, Any]]] = []
    command = "python -m pytest tests/unit -q"

    class Model:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            assert not run_id.endswith(":memory")
            captured.append(messages)
            if messages[-1]["content"] == "这次只跑单元测试":
                return LlmResponse("tool_use", [
                    ToolCallBlock("directory", "list_dir", {"path": "tests"}),
                ])
            return LlmResponse("end_turn", text="已完成这一轮")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: Model())
    async with connected(port) as client:
        a = await _create_session(client, project)
        b = await _create_session(client, project)
        c = await _create_session(client, other)
        tokens: list[str] = []

        async def observe(event: dict[str, Any]) -> None:
            tokens.append(event["token"])

        client.on_event(observe)
        await client.send_command("event.subscribe", {"scope": f"session:{a}", "topics": ["llm.token"]})
        first = await _send(client, a, f"以后这个仓库统一用 `{command}`")
        assert not captured
        assert any("已保存项目记忆" in token for token in tokens)
        record, = await _entries(client, b)
        assert (record["key"], record["content"]) == ("test_command", command)
        assert record["write_method"] == "explicit"
        assert (record["source_session_id"], record["source_run_id"]) == (a, first["run_id"])
        a_history = await client.send_command("session.get_history", {"session_id": a})
        assert "已保存项目记忆" in a_history["messages"][-1]["content"][0]["text"]

        query = "怎么运行单元测试？"
        await _send(client, b, query)
        await _send(client, c, query)
        assert command in str(captured[0])
        assert captured[1][-1]["content"] == query
        assert await _entries(client, c) == []

        # A question without punctuation must reach chat and leave the saved command intact.
        await _send(client, b, "本项目默认用 pytest 吗")
        assert command in str(captured[-1][-1]["content"])
        assert "本项目默认用 pytest 吗" in str(captured[-1][-1]["content"])
        assert await _entries(client, a) == [record]

        await _send(client, c, "这次只跑单元测试")
        assert "unit" in str(captured[-1][-1]["content"])
        assert await _entries(client, c) == []
        c_history = await client.send_command("session.get_history", {"session_id": c})
        assert {"role": "user", "content": "这次只跑单元测试"} in c_history["messages"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_chat_resolves_ambiguous_commands_before_main_request(
    session_core: tuple[CoreApp, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    core, port = session_core
    project = tmp_path / "intent"
    project.mkdir()
    requests = []
    decision = '{"required":["lint_command"],"excluded":["test_command"]}'

    class Model:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            requests.append((run_id, messages))
            if run_id.endswith(":intent"):
                assert not tool_schemas
                return LlmResponse("end_turn", text=decision)
            return LlmResponse("end_turn", text="完成")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: Model())
    monkeypatch.setattr(core._config.llm, "memory_intent_fallback", enabled)
    async with connected(port) as client:
        sid = await _create_session(client, project)
        await _send(client, sid, "本项目默认用 pytest")
        await _send(client, sid, "本项目默认用 ruff check src")
        assert not requests
        before = await _entries(client, sid)
        query = "只跑静态检查，测试就免了"
        result = await _send(client, sid, query)
        run = result["run_id"]
        assert [r[0] for r in requests] == ([run + ":intent", run] if enabled else [run])
        prompt = str(requests[-1][1][-1]["content"])
        assert "ruff check src" in prompt and query in prompt
        assert ("pytest" in prompt) == (not enabled)
        history = await client.send_command("session.get_history", {"session_id": sid})
        assert "required" not in str(history) and "required" not in prompt
        assert await _entries(client, sid) == before


async def test_project_memory_extracts_once_checks_evidence_and_preserves_confirmed_value(
    session_core: tuple[CoreApp, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    repo = tmp_path / "repository"
    (repo / ".git").mkdir(parents=True)
    makefile = repo / "Makefile"
    first_command = "python -m pytest tests/unit -q"
    makefile.write_text(f"test:\n\t{first_command}\n", "utf-8")
    extractions: list[str] = []

    class Model:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            if run_id.endswith(":memory"):
                extractions.append(run_id)
                assert tool_schemas == []
                data = json.loads(messages[0]["content"])
                evidence, = data["observations"]
                assert evidence["key"] == "test_command" and evidence["path"] == "makefile"
                citation = {"tool_use_id": evidence["tool_use_id"], "quote": evidence["quote"]}
                return LlmResponse("end_turn", text=json.dumps({"candidates": [
                    {"key": "test_command", "content": evidence["content"], "evidence": citation},
                    {"key": "build_command", "content": "unverified", "evidence": citation},
                    {"key": "convention.fake", "content": "unverified", "evidence": {
                        "tool_use_id": "unknown", "quote": "made up",
                    }},
                ]}))
            if step == 1:
                return LlmResponse("tool_use", [
                    ToolCallBlock("config", "read_file", {"path": "Makefile"}),
                ])
            return LlmResponse("end_turn", text="测试入口已核对。")

    model = Model()
    monkeypatch.setattr(runner, "AnthropicProvider", lambda name: model)
    async with connected(port) as client:
        sid = await _create_session(client, repo)
        task = "检查项目配置中的测试入口"
        original = await _send(client, sid, task, request_id="first-request")
        retry = await _send(client, sid, task, request_id="first-request")
        assert retry == original
        db = core._get_store().db
        assert db is not None
        original_id = original["run_id"]
        assert await learn_from_run(RunJournal(db, sid, original_id), model) == []
        assert extractions == [f"{original_id}:memory"]
        extracted, = await _entries(client, sid)
        assert extracted["content"] == first_command
        assert extracted["write_method"] == "extracted" and extracted["source_run_id"] == original_id

        same = await _send(client, sid, task)
        assert (await _entries(client, sid)) == [extracted]
        confirmed = await _send(client, sid, f"本仓库的测试命令更正为 `{first_command}`")
        confirmed_entry, = await _entries(client, sid)
        assert confirmed_entry["write_method"] == "explicit"
        assert confirmed_entry["source_run_id"] == confirmed["run_id"]

        makefile.write_text("test:\n\tpython -m pytest tests/integration -q\n", "utf-8")
        conflict = await _send(client, sid, task)
        assert (await _entries(client, sid)) == [confirmed_entry]
        history = await client.send_command("session.get_history", {"session_id": sid})
        assert "有冲突，保留已有值" in history["messages"][-1]["content"][-1]["text"]

        set_result = await client.send_command("memory.set", {
            "session_id": sid, "key": "test_command", "content": "uv run pytest tests/unit -q",
        })
        assert set_result["memory"]["write_method"] == "manual"
        assert set_result["memory"]["source_run_id"] is None
        assert (await client.send_command("memory.forget", {
            "session_id": sid, "key": "test_command",
        }))["deleted"]
        assert await learn_from_run(RunJournal(db, sid, original_id), model) == []
        assert await _entries(client, sid) == []
        assert extractions == [f"{result['run_id']}:memory" for result in (original, same, conflict)]


async def test_summarize_replies_in_history_after_compaction(
    session_core: tuple[CoreApp, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    constraint = "仅允许改 tests 目录。"
    todo = "待办：核对 Windows 上的恢复结果。"
    recent = "这条近期原文必须保留。"
    reply = f"## 摘要\n- {constraint}\n- {todo}\n- {recent}"

    class CompactionModel:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            prompt = messages[0]["content"]
            assert constraint in prompt and todo in prompt
            assert "exact wording" in prompt and "unresolved decisions" in prompt
            assert recent not in prompt
            return LlmResponse("end_turn", text=f"## 约束\n{constraint}\n## 剩余事项\n{todo}")

    class SummaryModel:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            assert tool_schemas == []
            assert "直接作为聊天回复" in system and "旧便笺正文" not in system
            assert constraint in str(messages) and todo in str(messages)
            assert {"role": "user", "content": recent} in messages
            return LlmResponse("end_turn", text=reply)

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: SummaryModel())
    manager = core._session_manager()
    manager._provider = CompactionModel()
    async with connected(port) as client:
        sid = await _create_session(client, tmp_path)
        store = core._get_store()
        directory = store.session_dir(sid)
        directory.mkdir(parents=True)
        notes = directory / "notes.md"
        notes.write_text("旧便笺正文", "utf-8")
        store.append_message(sid, "user", constraint + "早期材料" * 300)
        store.append_message(sid, "assistant", todo)
        store.append_message(sid, "user", recent)
        store.append_message(sid, "assistant", "已确认")
        await client.send_command("session.compact", {"session_id": sid})
        await _send(client, sid, "/summarize")
        history = await client.send_command("session.get_history", {"session_id": sid})
        assert history["messages"][-1] == {
            "role": "assistant", "content": [{"type": "text", "text": reply}],
        }
        assert {"role": "user", "content": recent} in history["messages"]
        assert notes.read_text("utf-8") == "旧便笺正文"


async def test_project_memory_learns_paged_development_rule_after_success(
    session_core: tuple[CoreApp, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    core, port = session_core
    repo = tmp_path / "repository"
    repo.mkdir()
    section = "[tool.ruff]\n"
    (repo / "pyproject.toml").write_text(section + "line-length = 100\n", "utf-8")
    requests: list[str] = []
    fail = True

    class Model:
        async def chat(self, messages, tool_schemas, bus, run_id, *, step=0, system=None):
            if run_id.endswith(":memory"):
                requests.append(run_id)
                fact, = json.loads(messages[0]["content"])["observations"]
                assert fact["tool_use_id"] == "settings" and fact["key"] == "convention.line_length"
                candidate = {
                    "key": fact["key"], "content": fact["content"],
                    "evidence": {"tool_use_id": fact["tool_use_id"], "quote": fact["quote"]},
                }
                return LlmResponse("end_turn", text=json.dumps({"candidates": [candidate]}))
            if step == 1:
                params = {"path": "pyproject.toml"}
                if not fail:
                    params["limit"] = len(section)
                return LlmResponse("tool_use", [ToolCallBlock("config", "read_file", params)])
            if fail:
                raise RuntimeError("mock work request failed before success")
            if step == 2:
                return LlmResponse("tool_use", [ToolCallBlock(
                    "settings", "read_file", {"path": "pyproject.toml", "offset": len(section)},
                )])
            return LlmResponse("end_turn", text="已核对配置。")

    monkeypatch.setattr(runner, "AnthropicProvider", lambda model: Model())
    async with connected(port) as client:
        sid = await _create_session(client, repo)
        failed = await _send(client, sid, "核对行宽约定")
        db = core._get_store().db
        assert db is not None and db.get_run(failed["run_id"])["status"] == "failed"
        assert requests == [] and await _entries(client, sid) == []
        fail = False
        completed = await _send(client, sid, "核对行宽约定")
        entry, = await _entries(client, sid)
        assert entry["key"] == "convention.line_length" and entry["content"] == "line-length = 100"
        assert requests == [f"{completed['run_id']}:memory"]
