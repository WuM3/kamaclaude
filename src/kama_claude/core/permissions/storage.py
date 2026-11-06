from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import tomllib
from pathlib import Path

_DEFAULT_POLICY_PATH = Path("~/.kama/policy.toml")
_ALWAYS_HEADER = re.compile(r'''^\s*\[(?:always|"always"|'always')\]\s*(?:#.*)?$''')
logger = logging.getLogger(__name__)


# 加载 policy.toml 中 [always] 节，返回 {tool_name: "allow"/"deny"}；文件不存在时返回空字典
def load_policy_file(path: Path | None = None) -> dict[str, str]:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError):
        logger.warning("permission: cannot load policy file %s", p, exc_info=True)
        return {}
    always = data.get("always", {})
    if not isinstance(always, dict):
        return {}
    return {k: v for k, v in always.items() if isinstance(v, str) and v in {"allow", "deny"}}


# 将 {tool_name: "allow"/"deny"} 写入 policy.toml，覆盖 [always] 节
def save_policy_file(always: dict[str, str], path: Path | None = None) -> None:
    p = (path or _DEFAULT_POLICY_PATH).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        original = p.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        original = "# 由 kama-core 管理 [always]；其余配置保持原样。\n"
    # 已有文件损坏时拒绝覆盖，避免保存一个新决定时丢掉用户原来的配置。
    tomllib.loads(original)
    block = ["[always]\n"]
    for tool, decision in sorted(always.items()):
        if decision not in {"allow", "deny"}:
            raise ValueError(f"invalid always decision: {decision}")
        # 引用键名；例如 mcp.read 中的点属于工具名，不应被 TOML 当作嵌套表。
        block.append(f'{json.dumps(tool, ensure_ascii=False)} = "{decision}"\n')
    lines = original.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if _ALWAYS_HEADER.match(line)), None)
    if start is None:
        content = original.rstrip() + "\n\n" + "".join(block)
    else:
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")),
            len(lines),
        )
        content = "".join(lines[:start] + block + ["\n"] + lines[end:])
    tomllib.loads(content)

    # 先在同目录写完临时文件，再原子替换；中途失败时旧策略文件仍然完整。
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=p.parent,
            prefix=f".{p.name}.", suffix=".tmp", delete=False,
        ) as file:
            temporary = Path(file.name)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, p)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
