"""Recompute usage and parent/child read overlap offline, without loading API credentials."""

import argparse
import json
from collections import defaultdict
from pathlib import Path


def summarize(path: Path) -> None:
    groups = defaultdict(list)
    seen = set()
    for raw in path.read_text("utf-8").splitlines():
        row = json.loads(raw)
        group = row["case"], row["mode"]
        identity = group, row["trial"]
        if identity in seen:
            raise ValueError(f"duplicate trial in {path}: {identity}")
        seen.add(identity)
        tokens = 0
        parent, children = set(), set()
        for call in row["calls"]:
            tokens += sum(call[key] for key in ("input", "read", "create", "output"))
            paths = parent if call["run"] == "parent" else children
            for tool in call["tools"]:
                if tool["name"] == "read_file" and tool.get("path"):
                    paths.add(tool["path"].replace("\\", "/").removeprefix("./"))
        if tokens != row["tokens"]:
            raise ValueError(f"token mismatch in {path}: {identity}")
        row["overlap"] = len(parent & children)
        groups[group].append(row)

    print(f"\n{path.name}")
    print("case mode passed tokens children shared_paths stopped_by_budget")
    for (case, mode), rows in groups.items():
        print(
            case, mode, f"{sum(row['passed'] for row in rows)}/{len(rows)}",
            sum(row["tokens"] for row in rows),
            sum(row["children"] for row in rows),
            sum(row["overlap"] for row in rows),
            sum(row.get("reason") == "run_token_budget_exceeded" for row in rows),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", type=Path, nargs="*")
    args = parser.parse_args()
    for path in args.files or sorted(Path(__file__).parent.glob("delegation-*.jsonl")):
        summarize(path)
