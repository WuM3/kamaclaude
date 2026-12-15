from __future__ import annotations

from kama_claude.core.context import ExecutionContext
from kama_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT, build_system_prompt


def test_prompt_follows_available_tools() -> None:
    assert build_system_prompt([]) == DEFAULT_SYSTEM_PROMPT
    tools = [{"name": name} for name in ("write_file", "task_create", "task_update", "task_get")]
    prompt = build_system_prompt(tools)
    assert "write_file" in prompt and "next_offset" not in prompt
    assert "blocked_by" in prompt and "task_get" in prompt and "task_list" not in prompt
    assert "task_update" not in build_system_prompt([{"name": "task_create"}])


def test_custom_prompt_keeps_priority_and_project_context() -> None:
    ctx = _make_ctx(system_prompt_override="custom", project_context="rules")
    prompt = build_system_prompt([{"name": "write_file"}])
    assert ctx.system_prompt(prompt) == "custom\n\n## Project Context\nrules"


def test_delegation_depends_on_available_tools() -> None:
    assert "run_in_background" not in build_system_prompt([{"name": "agent_result"}])
    foreground = build_system_prompt([{"name": "spawn_agent"}])
    assert "foreground" in foreground and "agent_result" not in foreground
    parallel = build_system_prompt([{"name": "spawn_agent"}, {"name": "agent_result"}])
    assert "run_in_background" in parallel and "agent_result" in parallel


def _make_ctx(**kwargs) -> ExecutionContext:
    defaults = dict(run_id="r1", goal="test goal", max_steps=5)
    defaults.update(kwargs)
    return ExecutionContext(**defaults)


def test_global_and_project_rules_present() -> None:
    ctx = _make_ctx(
        global_context="global line",
        project_context="project line",
    )
    prompt = ctx.system_prompt("BASE")
    assert "BASE" in prompt
    assert "## Global Context\nglobal line" in prompt
    assert "## Project Context\nproject line" in prompt
    assert prompt.index("Global") < prompt.index("Project")


# 功能：验证规则为空时 system prompt 只含 base
# 设计：不设置任何记忆字段，断言输出等于 base
def test_no_layers() -> None:
    ctx = _make_ctx()
    prompt = ctx.system_prompt("BASE_ONLY")
    assert prompt == "BASE_ONLY"


# 功能：验证只有 global_context 时只出现 Global section
# 设计：只设置 global_context，断言 Project 和 Session 标题不在 prompt 中
def test_only_global() -> None:
    ctx = _make_ctx(global_context="global content")
    prompt = ctx.system_prompt("BASE")
    assert "## Global Context" in prompt
    assert "## Project Context" not in prompt
    assert "## Session Notes" not in prompt
