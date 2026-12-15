"""Project memory evaluation. Default mode is offline and never changes the checkout."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DATA = HERE / "memory_intent.jsonl"
BASE = "257ade0fc61fe38e944bcc95ca58c55770b58632"
COMMANDS = {
    "test_command": "uv run pytest tests/unit -q",
    "lint_command": "uv run ruff check src/demo42",
    "format_command": "uv run ruff format src/demo42",
    "build_command": "npm run build",
    "dev_command": "npm run dev",
}


def load_cases():
    cases = [json.loads(line) for line in DATA.read_text("utf-8").splitlines()]
    seen = set()
    for c in cases:
        value = c["expected"]
        if c["task"] == "write":
            valid = value is None or (
                isinstance(value, list)
                and len(value) == 2
                and all(isinstance(x, str) and x for x in value)
            )
        elif c["task"] == "retrieve":
            valid = (
                isinstance(value, list)
                and value == sorted(set(value))
                and set(value) <= COMMANDS.keys()
            )
        else:
            valid = False
        if not valid or c["id"] in seen or not all(c[k] for k in ("text", "intent", "reason")):
            raise ValueError(c)
        seen.add(c["id"])
    return cases


async def measure(src: Path, *, live=False):
    # Run each version in its own interpreter, including its original imports.
    sys.path.insert(0, str(src))
    from kama_claude.core.memory import intent, project, selection
    from kama_claude.core.persistence.database import Database

    provider = None
    calls = []
    if live:
        from kama_claude.core.config import get_config
        from kama_claude.core.llm.provider import AnthropicProvider

        class MeasuredProvider(AnthropicProvider):
            async def chat(self, messages, tool_schemas, bus, run_id, **kwargs):
                calls.append(run_id)
                return await super().chat(messages, tool_schemas, bus, run_id, **kwargs)

        config = get_config().llm
        if not config.memory_intent_fallback:
            raise SystemExit("Enable llm.memory_intent_fallback before using --live")
        provider = MeasuredProvider(config.default_model)
        print("Model:", config.default_model)

    digest = hashlib.sha256()
    for module in (intent, project, selection):
        path = Path(module.__file__).resolve()
        if not path.is_relative_to(src):
            raise RuntimeError(f"Unexpected import: {path}")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    answers = {}
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / ".git").mkdir()
        db = Database(root / "memory.db")
        try:
            store = project.ProjectMemoryStore(db)
            for key, cmd in COMMANDS.items():
                await store.save(root, key, cmd, "fixture")
            for c in load_cases():
                if c["task"] == "write":
                    answers[c["id"]] = intent.explicit_fact(c["text"])
                else:
                    options = {"provider": provider, "run_id": c["id"]} if live else {}
                    ref = await store.reference(root, c["text"], **options)
                    if ref and "\n\n" not in ref:
                        raise ValueError("Unexpected memory response")
                    answers[c["id"]] = sorted(
                        json.loads(block)["key"] for block in ref.split("\n\n")[1:]
                    )
        finally:
            db.close()
    return {"hash": digest.hexdigest(), "answers": answers, "calls": calls}


def compare_live():
    local = run_version(ROOT / "src")["answers"]
    live = asyncio.run(measure(ROOT / "src", live=True))
    reads = [c for c in load_cases() if c["task"] == "retrieve"]
    print("Intent calls:", len(live["calls"]), live["calls"])
    for mode, values in (("Rules", local), ("Hybrid", live["answers"])):
        correct = sum(values[c["id"]] == c["expected"] for c in reads)
        print(f"{mode}: {correct}/{len(reads)}")
    for c in reads:
        i = c["id"]
        if local[i] != live["answers"][i] or live["answers"][i] != c["expected"]:
            print(i, "rules", local[i], "hybrid", live["answers"][i], "expected", c["expected"])


def run_version(src):
    out = subprocess.check_output(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            str(Path(__file__).resolve()),
            "--worker",
            str(src),
        ]
    )
    return json.loads(out)


def display(value):
    if value is None:
        return "不写入"
    return "、".join(value) if value else "空集"


def report(cases, before, after):
    rows = [
        "# 项目记忆专项评测（纯规则）",
        "",
        "这里刻意关闭模型兜底。[真实 API 混合检索对比见评测说明](README.md)。",
        "",
        "固定同一份[题目与标注](memory_intent.jsonl)，分别运行两个版本。"
        "这是针对已知问题设计的合成诊断集，由 Codex 出题和初标，尚未人工复核。"
        "部分题目来自开发时的回归场景，不能推算真实用户成功率。",
        "",
        "写入题检查直接写入决策及键值，检索题单独检查返回的键集合。"
        "两组各自计分，写入题不实际修改检索题的数据库。",
        "",
        "| 指标 | 257ade0 | 工作区 |",
        "| --- | ---: | ---: |",
    ]
    old, new = before["answers"], after["answers"]

    def metric(title, group, hit):
        def score(answers):
            n = sum(hit(c["expected"], answers[c["id"]]) for c in group)
            return f"{n}/{len(group)}（{n / len(group):.1%}）" if group else "无样本"

        rows.append(f"| {title} | {score(old)} | {score(new)} |")

    writes = [c for c in cases if c["task"] == "write"]
    reads = [c for c in cases if c["task"] == "retrieve"]
    metric("写入判断及键值完全正确", writes, lambda e, a: e == a)
    metric(
        "不该写却判为写入 ↓",
        [c for c in writes if c["expected"] is None],
        lambda e, a: a is not None,
    )
    metric(
        "该写却未识别 ↓", [c for c in writes if c["expected"] is not None], lambda e, a: a is None
    )
    metric("检索集合完全一致", reads, lambda e, a: e == a)
    metric("多取至少一条 ↓", reads, lambda e, a: bool(set(a) - set(e)))
    metric("漏取至少一条 ↓", reads, lambda e, a: bool(set(e) - set(a)))
    metric("应当空返回时正确留空", [c for c in reads if not c["expected"]], lambda e, a: not a)
    counts = Counter()
    table = []
    for c in cases:
        i, e = c["id"], c["expected"]
        change = {
            (True, True): "都对",
            (True, False): "退步",
            (False, True): "改善",
            (False, False): "仍错",
        }[old[i] == e, new[i] == e]
        counts[change] += 1
        table.append(
            f"| {i} | {c['text']} | {display(e)} | {display(old[i])} "
            f"| {display(new[i])} | {change} |"
        )
    data_hash = hashlib.sha256(DATA.read_text("utf-8").encode()).hexdigest()
    rows.extend(
        [
            "",
            "、".join(f"{s} {counts[s]} 题" for s in ("改善", "退步", "仍错", "都对"))
            + "。箭头向下表示越低越好，多取和漏取可能同时发生。",
            "",
            "## 逐题对照",
            "",
            "| ID | 用户输入 | 预期 | 257ade0 | 工作区 | 结果 |",
            "| --- | --- | --- | --- | --- | --- |",
            *table,
            "",
            "## 复现信息",
            "",
            f"- 基线提交 `{BASE}`",
            f"- 题库 SHA-256  `{data_hash}`",
            f"- 基线源码 SHA-256  `{before['hash']}`",
            f"- 工作区源码 SHA-256  `{after['hash']}`",
            "- 源码摘要依次拼接 intent.py、project.py、selection.py，换行统一为 LF。",
            "- [标注和运行说明](README.md) · [独立的真实 API 轨迹](trace_review.md)",
        ]
    )
    return "\n".join(rows) + "\n"


def main():
    with TemporaryDirectory() as tmp:
        archive = Path(tmp) / "baseline.zip"
        subprocess.run(
            ["git", "archive", "--format=zip", "-o", str(archive), BASE, "src"],
            check=True,
            cwd=ROOT,
        )
        with ZipFile(archive) as z:
            z.extractall(tmp)
        before = run_version(Path(tmp).resolve() / "src")
    after = run_version(ROOT / "src")
    output = report(load_cases(), before, after)
    (HERE / "report.md").write_text(output, encoding="utf-8", newline="\n")
    print(output.split("## 逐题对照")[0])


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        print(json.dumps(asyncio.run(measure(Path(sys.argv[2])))))
    elif sys.argv[1:] == ["--live"]:
        compare_live()
    elif len(sys.argv) == 1:
        main()
    else:
        raise SystemExit("usage: python evals/eval_memory_intent.py [--live]")
