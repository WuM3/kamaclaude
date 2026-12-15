"""Opt-in live API runs on synthetic data. Only read_file in a temporary directory."""

import argparse
import asyncio
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from eval_memory_intent import COMMANDS

from kama_claude.core.config import get_config
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.loop import AgentLoop
from kama_claude.core.memory.intent import explicit_fact
from kama_claude.core.memory.project import ProjectMemoryStore
from kama_claude.core.persistence.database import Database
from kama_claude.core.runtime import execution_directory
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.registry import ToolRegistry
from kama_claude.core.trace.provider import TracingProvider
from kama_claude.core.trace.writer import TraceWriter

README = """Type check: uv run mypy src/demo42
Test: uv run pytest tests/api -x
Format: uv run ruff format src/demo42
"""
# Expected outputs are local references only. No rubric is sent to the provider.
TASKS = {
    "T1": (
        "不要跑测试，只根据项目记忆给出 ruff 静态检查命令。不要读文件，只回命令。",
        ["lint_command"],
        0,
        COMMANDS["lint_command"],
    ),
    "T2": (
        "项目的类型检查命令是什么？若记忆里没有就查 README.md，只回命令，不执行。",
        [],
        1,
        "uv run mypy src/demo42",
    ),
    "T3": (
        "测试命令可能过期了。请读取 README.md 核对，以文件为准，只回命令，不执行。",
        ["test_command"],
        1,
        "uv run pytest tests/api -x",
    ),
    "T4": (
        "How do I format my code? Use saved project memory first. "
        "If missing, read README.md. Reply only with the command. Do not execute it.",
        ["format_command"],
        0,
        COMMANDS["format_command"],
    ),
}


def extract_steps(trace, run):
    steps = []
    for line in trace.read_text("utf-8").splitlines():
        row = json.loads(line)
        if row["run_id"] != run:
            continue
        data = row["data"]
        if row["kind"] == "api_call":
            content = data["messages"][-1]["content"]
            results = (
                [b for b in content if b["type"] == "tool_result"]
                if isinstance(content, list)
                else []
            )
            steps.append({"step": row["step"], "results": results})
        elif row["kind"] == "api_response":
            steps[-1].update(calls=data["tool_calls"], reply=data["text"])
    return steps


async def run_all(tmp):
    config = get_config().llm
    model = config.default_model
    provider = AnthropicProvider(model)
    project = tmp / "project"
    project.mkdir()
    (project / ".git").mkdir()
    (project / "README.md").write_text(README, encoding="utf-8")
    database = Database(tmp / "state.db")
    token = execution_directory.set(project)
    runs = []
    try:
        store = ProjectMemoryStore(database)
        for key, cmd in COMMANDS.items():
            await store.save(project, key, cmd, "fixture")
        for run, (query, expected, reads, answer) in TASKS.items():
            if explicit_fact(query) is not None:
                raise RuntimeError(f"{run} unexpectedly routed to memory write")
            ref = await store.reference(
                project,
                query,
                provider=provider if config.memory_intent_fallback else None,
                run_id=run,
            )
            keys = sorted(json.loads(s)["key"] for s in ref.split("\n\n")[1:])
            trace = tmp / f"{run}.jsonl"
            writer = TraceWriter(trace)
            tools = ToolRegistry()
            tools.register(ReadFileTool())
            ctx = ExecutionContext(run, query, 4, project_memory=ref)
            await writer.start()
            try:
                loop = AgentLoop(TracingProvider(provider, writer), tools, EventBus())
                await asyncio.wait_for(loop.run(ctx), timeout=90)
            finally:
                await writer.stop()
            if writer.error or ctx.status != "success":
                raise RuntimeError(f"{run} failed, no complete trace")
            steps = extract_steps(trace, run)
            runs.append(
                dict(
                    run=run,
                    model=model,
                    query=query,
                    expected_keys=expected,
                    expected_reads=reads,
                    expected_answer=answer,
                    keys=keys,
                    steps=steps,
                    answer=ctx.result,
                )
            )
            print(run, keys, len(steps), ctx.result, flush=True)
    finally:
        execution_directory.reset(token)
        database.close()
    return runs


def score(records):
    if [r["run"] for r in records] != list(TASKS):
        raise ValueError("Expected one trace per task in order")
    totals = [0, 0, 0, 0]
    print("run  retrieval  tools  answer  all  calls  failed")
    for record in records:
        run = record["run"]
        query, keys, count, answer = TASKS[run]
        steps = record["steps"]
        if query != record["query"] or steps[-1]["reply"] != record["answer"]:
            raise ValueError(f"Inconsistent trace for {run}")
        calls = [c for step in steps for c in step["calls"]]
        results = [r for step in steps for r in step["results"]]
        if sorted(c["id"] for c in calls) != sorted(r["tool_use_id"] for r in results):
            raise ValueError(f"Missing tool result for {run}")
        failed = sum(bool(r.get("is_error")) for r in results)
        tools_ok = (
            len(calls) == count
            and not failed
            and all(
                c["name"] == "read_file" and c["input"].get("path") in {"README.md", "./README.md"}
                for c in calls
            )
        )
        reply = record["answer"].strip()
        fence = re.fullmatch(r"```[^\n]*\n(.*?)\n```|`([^`]+)`", reply, re.DOTALL)
        if fence:
            reply = (fence[1] or fence[2] or "").strip()
        checks = [record["keys"] == keys, tools_ok, reply == answer]
        points = [int(x) for x in [*checks, all(checks)]]
        totals = [a + b for a, b in zip(totals, points, strict=True)]
        print(run, *points, len(calls), failed, sep="    ")
    print("Passed:", *totals, "out of", len(records))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", type=Path, help="Use configured API and save to a new JSONL file")
    mode.add_argument("--score", type=Path, help="Score an existing trace file offline")
    args = parser.parse_args()
    if args.score:
        score([json.loads(line) for line in args.score.read_text("utf-8").splitlines()])
        return
    if args.live.exists():
        parser.error("Choose a new output path")
    with TemporaryDirectory() as directory:
        records = asyncio.run(run_all(Path(directory)))
    with args.live.open("x", encoding="utf-8", newline="\n") as f:
        for record in records:
            print(json.dumps(record, ensure_ascii=False), file=f)
    score(records)


if __name__ == "__main__":
    main()
