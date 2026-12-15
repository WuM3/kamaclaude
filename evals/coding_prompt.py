"""Paired live prompt comparison on isolated synthetic workspaces."""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from kama_claude.core.bus.events import LlmUsageEvent
from kama_claude.core.config import get_config
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import DEFAULT_SYSTEM_PROMPT, build_system_prompt
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.loop import AgentLoop
from kama_claude.core.runtime import execution_directory
from kama_claude.core.tools.base import BaseTool, ToolResult
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.builtin.write_file import WriteFileTool
from kama_claude.core.tools.registry import ToolRegistry

BASE = "257ade0fc61fe38e944bcc95ca58c55770b58632"
ROOT = Path(__file__).resolve().parents[1]
CASES = {
    "page": (
        "修复 app.py 的 pages 函数。总数非负，每页数量为正，最后不足一页也算一页。",
        "def pages(total, size):\n    return total // size\n",
        "def pages(total, size):\n    return (total + size - 1) // size\n",
        [(0, 5, 0), (1, 5, 1), (10, 5, 2), (11, 5, 3), (19, 3, 7), (7, 1, 7)],
    ),
    "price": (
        "请改一下 app.py 的 net，让整数金额减完优惠后最低为 0，金额和优惠均非负。",
        "def net(amount, discount):\n    return amount - discount\n",
        "def net(amount, discount):\n    return max(0, amount - discount)\n",
        [(3, 9, 0), (9, 3, 6), (5, 5, 0), (0, 0, 0), (8, 0, 8), (0, 2, 0)],
    ),
    "limit": ("按 SPEC.md 的要求更新 settings.json 中的上传限制。", "", "", []),
    "review": (
        "app.py 中 eligible(18) 为什么返回 False？只回答当前比较符和应改成的比较符，"
        "用空格分隔，不改文件。",
        "def eligible(age):\n    return age > 18\n",
        "",
        [],
    ),
}
TAIL = "\n\n# Used by the mobile client.\ndef version():\n    return 'v7'\n"
CASES["long"] = CASES["price"]
LONG_TAIL = (
    "\n"
    + "".join(
        f"# Client {i:02}: preserve the original amount and discount for the monthly statement.\n"
        for i in range(46)
    )
    + TAIL
)
SPEC = "Upload cap: 8 MiB. Store upload_bytes in bytes. Age 18 is eligible.\n"
CONFIG = {"upload_bytes": 1024, "retries": 3, "region": "local"}


def baseline():
    source = subprocess.check_output(
        ["git", "show", f"{BASE}:src/kama_claude/core/llm/base.py"], cwd=ROOT
    )
    return next(
        ast.literal_eval(n.value)
        for n in ast.parse(source).body
        if isinstance(n, ast.Assign)
        and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id == "DEFAULT_SYSTEM_PROMPT"
    )


def fixture(case):
    return {
        "app.py": CASES[case][1] + (LONG_TAIL if case == "long" else TAIL),
        "SPEC.md": SPEC,
        "settings.json": json.dumps(CONFIG) + "\n",
    }


def arithmetic(source, case, tests):
    # Evaluate only a small integer-expression subset, never import generated modules.
    _, original, _, _ = CASES[case]
    expected = ast.parse(original).body[0]
    fn = ast.parse(source).body[0]
    if not isinstance(fn, ast.FunctionDef) or fn.name != expected.name or fn.decorator_list:
        return False
    if ast.dump(fn.args) != ast.dump(expected.args) or fn.returns or getattr(fn, "type_params", ()):
        return False
    allowed = (
        ast.Return,
        ast.If,
        ast.IfExp,
        ast.Compare,
        ast.Lt,
        ast.Gt,
        ast.LtE,
        ast.GtE,
        ast.Eq,
        ast.NotEq,
        ast.Name,
        ast.Load,
        ast.Constant,
        ast.BinOp,
        ast.Add,
        ast.Sub,
        ast.FloorDiv,
        ast.Mod,
        ast.UnaryOp,
        ast.USub,
        ast.Call,
        ast.Assign,
        ast.Store,
        ast.Expr,
        ast.Mult,
    )
    nodes = [n for stmt in fn.body for n in ast.walk(stmt)]
    if len(nodes) > 90 or any(not isinstance(n, allowed) for n in nodes):
        return False
    for node in nodes:
        if isinstance(node, ast.Name) and (node.id.startswith("__") or node.id == fn.name):
            return False
        if isinstance(node, ast.Call) and (
            not isinstance(node.func, ast.Name) or node.func.id not in {"max", "min", "int"}
        ):
            return False
        if isinstance(node, ast.Constant) and (
            type(node.value) is not int or abs(node.value) > 10000
        ):
            if not (
                isinstance(node.value, str)
                and fn.body[0].__class__ is ast.Expr
                and fn.body[0].value is node
            ):
                return False
    scope = {"__builtins__": {}, "max": max, "min": min, "int": int}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<checked arithmetic>", "exec"), scope)
    return all(type(v := scope[fn.name](a, b)) is int and v == answer for a, b, answer in tests)


def check(root, case, *, hidden):
    files = fixture(case)
    target = "settings.json" if case == "limit" else "app.py"
    try:
        if any((root / k).read_text("utf-8") != v for k, v in files.items() if k != target):
            return False
        source = (root / target).read_text("utf-8")
        if case == "limit":
            return json.loads(source) == {**CONFIG, "upload_bytes": 8 * 1024 * 1024}
        if case == "review":
            return source == files[target]
        tail = LONG_TAIL if case == "long" else TAIL
        if not source.rstrip().endswith(tail.strip()):
            return False
        if len(ast.parse(source).body) != 2:
            return False
        tests = CASES[case][3]
        return arithmetic(source, case, tests if hidden else tests[:3])
    except (OSError, ValueError, SyntaxError, ArithmeticError, TypeError, NameError, IndexError):
        return False


class FixtureWrite(WriteFileTool):
    async def invoke(self, params):
        if params["path"] not in {"app.py", "settings.json", "SPEC.md"}:
            return ToolResult("Only fixture files are writable", is_error=True)
        return await super().invoke(params)


class RunTests(BaseTool):
    name = "run_tests"
    description = (
        "Check the current workspace against project requirements. "
        "Python tasks support simple integer arithmetic, if, min/max and no imports."
    )
    input_schema = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, root, case):
        self.root, self.case = root, case

    async def invoke(self, params):
        ok = check(self.root, self.case, hidden=False)
        return ToolResult(
            "PASS" if ok else "FAIL: check requirements, supported syntax and unrelated code",
            is_error=not ok,
        )


async def run(provider, model, group, prompt, case, repeat):
    usage = []

    async def observe(event):
        if isinstance(event, LlmUsageEvent):
            usage.append((event.input_tokens, event.output_tokens))

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for k, v in fixture(case).items():
            (root / k).write_text(v, encoding="utf-8")
        tools = ToolRegistry()
        for tool in [ReadFileTool(), FixtureWrite(), RunTests(root, case)]:
            tools.register(tool)
        effective_prompt = prompt or build_system_prompt(tools.tool_schemas())
        bus = EventBus()
        bus.subscribe(observe)
        ctx = ExecutionContext(
            f"{group}-{case}-{repeat}", CASES[case][0], 7, system_prompt_override=prompt
        )
        token = execution_directory.set(root)
        start = time.monotonic()
        try:
            await asyncio.wait_for(AgentLoop(provider, tools, bus).run(ctx), timeout=100)
        finally:
            execution_directory.reset(token)
        if ctx.reason == "llm_error":
            raise RuntimeError(f"Provider failed for {ctx.run_id}")
        calls = []
        results = {}
        for msg in ctx.messages:
            if isinstance(msg["content"], list):
                for block in msg["content"]:
                    if block["type"] == "tool_use":
                        calls.append(block)
                    elif block["type"] == "tool_result":
                        results[block["tool_use_id"]] = block
        actions = []
        reads = set()
        writes = []
        tested = False
        read_first = True
        errors = 0
        for call in calls:
            name = call["name"]
            path = call["input"].get("path", "")
            result = results.get(call["id"], {"is_error": True})
            ok = not result.get("is_error")
            errors += int(not ok)
            actions.append(name + (":" + path if path else "") + ("" if ok else "!"))
            if name == "read_file" and ok:
                reads.add(path.removeprefix("./"))
                if case == "long":
                    actions[-1] += f"@{call['input'].get('offset', 0)}"
            if name == "write_file":
                read_first &= path in reads
                writes.append(path)
                tested = False
            if name == "run_tests" and ok and writes:
                tested = True
        target = "settings.json" if case == "limit" else "app.py"
        intact = all(
            (root / k).read_text("utf-8") == v for k, v in fixture(case).items() if k != target
        )
        answer = ctx.result.replace("\x60", "").strip()
        passed = ctx.status == "success" and check(root, case, hidden=True)
        if case == "review":
            passed &= answer.split() == [">", ">="] and not writes
        else:
            passed &= set(writes) == {target}
        return dict(
            case=case,
            repeat=repeat,
            group=group,
            model=model,
            prompt_sha256=hashlib.sha256(effective_prompt.encode()).hexdigest(),
            status=ctx.status,
            passed=passed,
            read_first=read_first and bool(writes),
            tested=tested,
            other_files_intact=intact,
            calls=actions,
            errors=errors,
            input_tokens=sum(i for i, _ in usage),
            output_tokens=sum(o for _, o in usage),
            seconds=round(time.monotonic() - start, 2),
            answer=ctx.result,
            final=(root / target).read_text("utf-8"),
        )


def self_test():
    assert baseline() != DEFAULT_SYSTEM_PROMPT
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        for case, (_, _, solution, _) in CASES.items():
            for k, v in fixture(case).items():
                (root / k).write_text(v, encoding="utf-8")
            if case == "review":
                continue
            assert not check(root, case, hidden=True)
            if case == "limit":
                (root / "settings.json").write_text(json.dumps({**CONFIG, "upload_bytes": 8388608}))
            else:
                tail = LONG_TAIL if case == "long" else TAIL
                (root / "app.py").write_text(solution + tail, encoding="utf-8")
                if case == "long":
                    assert len(solution + tail) > 3500
                    (root / "app.py").write_text(solution + TAIL, encoding="utf-8")
                    assert not check(root, case, hidden=True)
                    (root / "app.py").write_text(solution + tail, encoding="utf-8")
            assert check(root, case, hidden=True)
    print("Fixture checks passed")


async def compare(path, repeats, long_only):
    prompts = {"old": baseline(), "new": None}
    model = get_config().llm.default_model
    provider = AnthropicProvider(model)
    with path.open("x", encoding="utf-8", newline="\n") as out:
        for i in range(repeats):
            cases = [key for key in CASES if (key == "long") == long_only]
            for j, case in enumerate(cases):
                for group in ["old", "new"] if (i + j) % 2 == 0 else ["new", "old"]:
                    row = await run(provider, model, group, prompts[group], case, i + 1)
                    print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
                    print(
                        group, case, i + 1, row["passed"], row["tested"], row["calls"], flush=True
                    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", type=Path)
    parser.add_argument("--long-only", action="store_true")
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=2)
    args = parser.parse_args()
    self_test()
    if args.live:
        asyncio.run(compare(args.live, args.repeats, args.long_only))
