from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from kama_claude.core.runtime import project_path
from kama_claude.core.skills.loader import _valid_name


@dataclass
class AgentProfile:
    name: str
    description: str
    system_prompt: str
    allowed_tools: list[str] = field(default_factory=list)
    model: str = ""


# 项目本地 > 用户全局 > 内建。同名配置无效时不降级到其他权限的角色。
class AgentProfileLoader:
    _BUILTIN_DIR = Path(__file__).parent / "builtin"

    def _directories(self) -> tuple[Path, ...]:
        return (
            project_path(".kama/agents"),
            Path("~/.kama/agents").expanduser(),
            self._BUILTIN_DIR,
        )

    def discover(self) -> dict[str, AgentProfile]:
        """Build a stable catalogue for this project's tool registry only."""
        names = {
            path.stem
            for directory in self._directories()
            for path in directory.glob("*.toml")
            if _valid_name(path.stem)
        }
        return {name: profile for name in sorted(names) if (profile := self.load(name))}

    # 查找指定角色配置；未找到返回 None
    def load(self, name: str) -> AgentProfile | None:
        if not _valid_name(name):
            return None
        for directory in self._directories():
            path = directory / f"{name}.toml"
            if path.exists():
                if not path.is_file() or path.is_symlink():
                    return None
                try:
                    return self._parse(path, name)
                except (OSError, ValueError):
                    return None
        return None

    # 解析 TOML 角色配置文件
    def _parse(self, path: Path, name: str) -> AgentProfile:
        with open(path, "rb") as f:
            data = tomllib.load(f)
        agent = data.get("agent")
        if not isinstance(agent, dict) or not agent:
            raise ValueError("agent must be a table")
        if any(
            not isinstance(agent.get(key, ""), str)
            for key in (
                "description",
                "system_prompt",
                "model",
            )
        ):
            raise ValueError("agent text fields must be strings")
        allowed = agent.get("allowed_tools", [])
        if not isinstance(allowed, list) or any(not isinstance(tool, str) for tool in allowed):
            raise ValueError("agent.allowed_tools must be a string list")
        return AgentProfile(
            name=name,
            description=agent.get("description", ""),
            system_prompt=agent.get("system_prompt", "").strip(),
            allowed_tools=allowed,
            model=agent.get("model", ""),
        )
