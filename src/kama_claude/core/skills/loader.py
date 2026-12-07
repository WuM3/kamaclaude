from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

from kama_claude.core.runtime import project_path


@dataclass
class Skill:
    name: str
    description: str
    system_prompt_template: str
    allowed_tools: list[str] | None = None


_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)


# 命令名只对应搜索目录内的一个名称，不能用路径穿越读取其他 Markdown。
def _valid_name(name: str) -> bool:
    return bool(name) and all(c.isalnum() or c in "_-" for c in name)


# 解析 Markdown skill 文件，提取 frontmatter 和正文 system prompt
def _parse_skill_file(path: Path) -> Skill:
    text = path.read_text(encoding="utf-8-sig")
    name = path.parent.name if path.name == "SKILL.md" else path.stem
    description = ""
    allowed_tools: list[str] | None = None
    body = text

    m = _FRONTMATTER_RE.match(text)
    if m:
        front = m.group(1)
        body = text[m.end() :]
        lines = front.splitlines()
        i = 0
        in_tools = False
        while i < len(lines):
            line = lines[i]
            stripped = line.strip()
            if stripped and not line[0].isspace() and not stripped.startswith("-"):
                in_tools = False
            if stripped.startswith("name:"):
                name = stripped[len("name:") :].strip().strip('"').strip("'")
            elif stripped.startswith("description:"):
                val = stripped[len("description:") :].strip().strip('"').strip("'")
                # YAML 块标量：> (折叠) 或 | (保留换行)，后续缩进行是内容
                if val in (">", "|"):
                    fold = val == ">"
                    parts: list[str] = []
                    i += 1
                    while i < len(lines) and (
                        lines[i].startswith(" ") or lines[i].startswith("\t")
                    ):
                        parts.append(lines[i].strip())
                        i += 1
                    description = (" ".join(parts) if fold else "\n".join(parts)).strip()
                    continue
                else:
                    description = val
            elif stripped.startswith("allowed_tools:"):
                in_tools = True
                allowed_tools = []
                value = stripped[len("allowed_tools:") :].strip()
                if value:
                    if not value.startswith("[") or not value.endswith("]"):
                        raise ValueError("allowed_tools must be a list")
                    allowed_tools.extend(
                        tool.strip().strip("\"'") for tool in value[1:-1].split(",") if tool.strip()
                    )
            elif in_tools and allowed_tools is not None and stripped.startswith("- "):
                allowed_tools.append(stripped[2:].strip().strip("\"'"))
            i += 1

    if allowed_tools is not None and not all(
        re.fullmatch(r"[\w.-]+", tool) for tool in allowed_tools
    ):
        raise ValueError("allowed_tools contains an invalid tool name")

    return Skill(
        name=name,
        description=description,
        system_prompt_template=body.strip(),
        allowed_tools=allowed_tools,
    )


# 按三级优先级（项目本地 > 用户全局 > 内建）查找并解析 skill
class SkillLoader:
    _BUILTIN_DIR = Path(__file__).parent / "builtin"

    # 按优先级查找 skill 文件；未找到返回 None
    def resolve(self, name: str) -> Skill | None:
        if not _valid_name(name):
            return None
        for path in self._search_paths(name):
            if path.is_file():
                try:
                    return replace(_parse_skill_file(path), name=name)
                except (OSError, ValueError):
                    return None
        return None

    # 返回候选路径列表，同时支持扁平文件（name.md）和目录式（name/SKILL.md）两种格式
    def _search_paths(self, name: str) -> list[Path]:
        dirs = [
            project_path(".kama/skills"),
            Path("~/.kama/skills").expanduser(),
            self._BUILTIN_DIR,
        ]
        paths: list[Path] = []
        for d in dirs:
            paths.append(d / f"{name}.md")
            paths.append(d / name / "SKILL.md")
        return paths

    # 列出所有可用 skill 名称（内建 + 用户全局 + 项目本地，去重后以项目本地覆盖为准）
    def list_all(self) -> list[str]:
        seen: dict[str, None] = {}
        for d in [
            self._BUILTIN_DIR,
            Path("~/.kama/skills").expanduser(),
            project_path(".kama/skills"),
        ]:
            if d.exists():
                for f in sorted(d.glob("*.md")):
                    if _valid_name(f.stem):
                        seen[f.stem] = None
                for f in sorted(d.glob("*/SKILL.md")):
                    if _valid_name(f.parent.name):
                        seen[f.parent.name] = None
        return list(seen)

    # 列出所有可用 Skill 对象（含描述），项目本地覆盖同名内建
    def list_all_skills(self) -> list[Skill]:
        # 与真正执行命令共用 resolve，补全显示的来源、优先级与工具范围才一致。
        return [skill for name in self.list_all() if (skill := self.resolve(name)) is not None]

    # 将 $ARGUMENTS 替换为用户传入的参数字符串
    def render_prompt(self, skill: Skill, arguments: str) -> str:
        return skill.system_prompt_template.replace("$ARGUMENTS", arguments)
