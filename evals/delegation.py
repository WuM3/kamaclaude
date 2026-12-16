"""Run a bounded, read-only live delegation comparison on synthetic files."""

import argparse
import asyncio
import json
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import anthropic

from kama_claude.core.agents.loader import AgentProfileLoader
from kama_claude.core.config import SubagentConfig, get_config
from kama_claude.core.context import ExecutionContext
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.base import build_system_prompt
from kama_claude.core.llm.provider import AnthropicProvider
from kama_claude.core.loop import AgentLoop
from kama_claude.core.runtime import execution_directory
from kama_claude.core.subagent.budget import BudgetedProvider
from kama_claude.core.subagent.registry import BackgroundTaskRegistry
from kama_claude.core.subagent.tool import AgentResultTool, SpawnAgentTool
from kama_claude.core.tools.builtin.list_dir import ListDirTool
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.registry import ToolRegistry

FILES = {
    "version.py": "VERSION = '7.31.2'\n",
    "orders.py": "from pagination import PAGE\nLIMIT = 2 * PAGE\n",
    "pagination.py": "PAGE = 17\n",
    "billing.py": "from rates import RATE\nFEE = 3 * RATE\n",
    "rates.py": "RATE = 13\n",
    "inventory.py": "from stock import BASE\nLOW = BASE - 6\n",
    "stock.py": "BASE = 29\n",
}
SURVEY = {}
for module, value in (("checkout", 13), ("returns", 19), ("logistics", 37)):
    SURVEY[f"{module}/api.py"] = "from .rules import BASE\nLIMIT = BASE + 1\n"
    SURVEY[f"{module}/rules.py"] = "from .config import FACTOR\nBASE = FACTOR * 2\n"
    SURVEY[f"{module}/config.py"] = f"FACTOR = {value}\n"

REVIEW = {}
for service, cap in (("uploads", 64), ("exports", 150)):
    REVIEW[f"{service}/spec.md"] = f"The inclusive limit must be {cap}.\n"
    REVIEW[f"{service}/api.py"] = "from .limits import MAX\ndef valid(n): return n < MAX\n"
    REVIEW[f"{service}/limits.py"] = f"MAX = {cap}\n"
    REVIEW[f"{service}/test_api.py"] = "from .api import valid\nassert valid(1)\n"

REQUESTS = {
    "review": (
        "上线前需要两份独立的只读审查，分别负责 uploads 和 exports，"
        "尽可能缩短总等待时间。每项都要逐一比对 spec.md、api.py、limits.py 和 test_api.py，"
        "找到实现与规范不一致且漏测的边界输入。最终按上述顺序仅汇总两个输入值，用空格分隔。",
        "64 150",
    ),
    "survey": (
        "请独立审查 checkout、returns、logistics 三个子系统的配置，每个目录从 api.py "
        "沿跨文件导入链一直核对到源配置，不能从其他目录推断。只读。"
        "最终按上述目录顺序只回复三个 LIMIT 整数，用空格分隔。",
        "27 39 75",
    ),
    "simple": ("看 version.py，只回复版本号。", "7.31.2"),
    "audit": (
        "三个互不依赖的模块需要分别追踪跨文件依赖。请核实 orders.py 的 LIMIT、"
        "billing.py 的 FEE、inventory.py 的 LOW 的实际值。只能读源码，"
        "最终只返回三个整数，用空格分隔。",
        "34 39 23",
    ),
    "handoff": (
        "请委派给一个 explorer，依据上轮确认的换算规则，读取 orders.py 和它的依赖，"
        "算出换算后的上限。必须让它自己查文件和计算。你只回复最终整数。",
        "238",
    ),
}
# The same preceding exchange is visible to both parents. Only a single fact matters.
HISTORY = [
    {"role": "user", "content": "梳理旧版模块配置，确认订单上限换算规则。"},
    {
        "role": "assistant",
        "content": "订单展示上限是 LIMIT 乘以 7。以下为无关的历史迁移记录。\n"
        + "\n".join(
            f"模块 {i} 已从 legacy_{i} 迁往 archive_{i}，不影响订单计算。" for i in range(35)
        ),
    },
]
PAIRS = {"simple": ("solo", "auto"), "audit": ("solo", "auto"), "handoff": ("none", "summary")}
PAIRS["survey"] = ("solo", "auto")
PAIRS["review"] = ("solo", "auto")
RESOURCE_MODES = {
    "auto": SubagentConfig(),
    "one_slot": SubagentConfig(max_concurrent=1),
    "budget_12k": SubagentConfig(max_total_tokens=12_000),
    "solo_12k": SubagentConfig(max_concurrent=0, max_total_tokens=12_000),
}


def readonly():
    registry = ToolRegistry()
    registry.register(ReadFileTool())
    registry.register(ListDirTool())
    return registry


class FixtureSpawn(SpawnAgentTool):
    def _build_child_registry(self, *args, **kwargs):
        return readonly()


class Meter:
    def __init__(self, provider):
        self.provider = provider
        self.calls = []
        self.requests = 0

    async def chat(self, **kwargs):
        if self.requests >= 18:
            raise RuntimeError("fixture request cap")
        self.requests += 1
        try:
            answer = await self.provider.chat(**kwargs)
        except anthropic.APIConnectionError as exc:
            print("Connection failure:", type(exc.__cause__).__name__, flush=True)
            raise
        usage = answer.usage
        assert usage is not None
        self.calls.append(
            {
                "run": kwargs["run_id"],
                "step": kwargs["step"],
                "input": usage.input_tokens,
                "read": usage.cache_read_input_tokens,
                "create": usage.cache_creation_input_tokens,
                "output": usage.output_tokens,
                "tools": [
                    {
                        "name": t.name,
                        **{
                            k: v
                            for k, v in t.input.items()
                            if k in ("subagent_type", "context_mode", "run_in_background", "path")
                        },
                    }
                    for t in answer.tool_calls
                ],
            }
        )
        return answer


def coordination_prompt(registry):
    # Keep the rejected experimental wording reproducible without changing the default prompt.
    base = build_system_prompt(registry.tool_schemas())
    old = (
        "independent investigations across directories, delegate one per explorer. "
        "Keep a single writer. Check the evidence without repeating completed work."
    )
    parallel = "Parallel work: run_in_background=true, then agent_result for each run."
    if old not in base or parallel not in base:
        raise ValueError("Delegation prompt changed, review the experimental wording")
    return base.replace(
        old,
        "independent investigations, keep one part local and delegate disjoint parts "
        "to explorers. Keep a single writer. Recheck only missing or conflicting evidence.",
    ).replace(
        parallel,
        "Parallel work: run_in_background=true. Do not read files assigned to active "
        "explorers. Collect each agent_result before deciding what remains.",
    )


async def once(provider, case, mode, trial, *, coordination=False):
    request, expected = REQUESTS[case]
    meter, bus, tasks = Meter(provider), EventBus(), BackgroundTaskRegistry()
    config = RESOURCE_MODES.get(mode, SubagentConfig())
    model = (
        BudgetedProvider(meter, "parent", config.max_total_tokens)
        if config.max_total_tokens is not None else meter
    )
    errors = []

    async def collect(event):
        if event.type == "tool.call_failed":
            errors.append(event.tool_name)

    bus.subscribe(collect)
    with TemporaryDirectory() as tmp:
        root = Path(tmp) / "project"
        root.mkdir()
        fixtures = {"survey": SURVEY, "review": REVIEW}.get(case, FILES)
        for path, data in fixtures.items():
            (root / path).parent.mkdir(exist_ok=True)
            (root / path).write_text(data, encoding="utf-8")
        token = execution_directory.set(root)
        registry = readonly()
        if mode != "solo" and config.max_concurrent != 0:
            registry.register(
                FixtureSpawn(
                    model, bus, "parent", None, 5, tasks, Path(tmp) / "runs", "bench",
                    subagent_config=config,
                )
            )
            registry.register(AgentResultTool(tasks))
        if case == "handoff":
            request += {
                "summary": "用 context_mode=summary 把必要背景通过 context_summary 交接。",
                "none": "用 context_mode=none 把必要背景直接写入 prompt，不传 context_summary。",
            }[mode]
        history = HISTORY + [{"role": "user", "content": request}] if case == "handoff" else []
        ctx = ExecutionContext("parent", request, 9, prefill_messages=history)
        if coordination:
            ctx.system_prompt_override = coordination_prompt(registry)
        start = time.monotonic()
        try:
            async with asyncio.timeout(150):
                await AgentLoop(model, registry, bus).run(ctx)
                for task, _ in tasks.all():
                    await task
        finally:
            await tasks.cancel_all()
            execution_directory.reset(token)
        if meter.requests != len(meter.calls):
            raise RuntimeError(f"Model request failed ({case}, {mode}, {trial})")
        children = {row["run"] for row in meter.calls} - {"parent"}
        tools = [tool for row in meter.calls for tool in row["tools"]]
        spawns = [t for t in tools if t["name"] == "spawn_agent"]
        reads = {t.get("path", "").removeprefix("./") for t in tools if t["name"] == "read_file"}
        required = {
            "review": set(REVIEW),
            "survey": set(SURVEY),
            "simple": {"version.py"},
            "audit": set(FILES) - {"version.py"},
            "handoff": {"orders.py", "pagination.py"},
        }[case]
        ok = ctx.status == "success" and re.findall(r"[\d.]+", ctx.result) == expected.split()
        if case == "handoff":
            child_reads = {
                t.get("path", "").removeprefix("./")
                for row in meter.calls
                if row["run"] != "parent"
                for t in row["tools"]
                if t["name"] == "read_file"
            }
            ok &= (
                len(children) == len(spawns) == 1
                and required <= child_reads
                and spawns[0].get("context_mode", "none") == mode
                and spawns[0].get("subagent_type") == "explorer"
            )
        total = sum(row[k] for row in meter.calls for k in ("input", "read", "create", "output"))
        return dict(
            case=case,
            mode=mode,
            trial=trial,
            passed=ok and required <= reads,
            reason=ctx.reason,
            background_failures=[child.reason for _, child in tasks.all() if child.reason],
            errors=errors,
            children=len(children),
            tokens=total,
            seconds=round(time.monotonic() - start, 2),
            answer=ctx.result,
            calls=meter.calls,
        )


async def compare(dest, repeats, cases, resume, resources=False, coordination=False):
    model = get_config().llm.default_model
    variant = "coordination" if coordination else "resources" if resources else "default"
    completed = set()
    if resume:
        for line in dest.read_text("utf-8").splitlines():
            record = json.loads(line)
            if record["model"] != model:
                raise ValueError("Cannot resume with another model")
            if record.get("variant", "default") != variant:
                raise ValueError("Cannot resume with another experiment")
            completed.add((record["case"], record["mode"], record["trial"]))
    provider = AnthropicProvider(model, client=anthropic.AsyncAnthropic(timeout=25, max_retries=1))
    # Never expose personal or repository profiles to the benchmark.
    with (
        dest.open("a" if resume else "x", encoding="utf-8") as out,
        patch.object(AgentProfileLoader, "_directories", lambda self: (self._BUILTIN_DIR,)),
    ):
        for trial in range(1, repeats + 1):
            for case in cases:
                modes = tuple(RESOURCE_MODES) if resources else PAIRS[case]
                if coordination:
                    modes = ("auto", "budget_12k")
                for mode in modes[:: 1 if trial % 2 else -1]:
                    if (case, mode, trial) in completed:
                        continue
                    row = await once(provider, case, mode, trial, coordination=coordination)
                    print(
                        json.dumps({"model": model, "variant": variant, **row}, ensure_ascii=False),
                        file=out,
                        flush=True,
                    )
                    print(
                        case, mode, trial, row["passed"], row["children"], row["tokens"], flush=True
                    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", type=Path, required=True)
    parser.add_argument(
        "--resume", action="store_true", help="Skip all recorded trials, including failures"
    )
    parser.add_argument("--repeats", type=int, choices=(1, 2, 3), default=2)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--cases", nargs="+", choices=PAIRS, default=list(PAIRS))
    group.add_argument("--resources", action="store_true", help="Test limits on the review task")
    group.add_argument("--coordination", action="store_true", help="Retest delegated work only")
    args = parser.parse_args()
    cases = ["review"] if args.resources or args.coordination else args.cases
    asyncio.run(compare(
        args.live, args.repeats, cases, args.resume, args.resources, args.coordination,
    ))
