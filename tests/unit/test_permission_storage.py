from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from kama_claude.core.permissions.storage import load_policy_file, save_policy_file


# 功能：按真正的 TOML 读取注释、引号和含点的工具名，仅接受 allow/deny。
def test_load_real_toml_syntax(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        '[always]\nbash = "allow" # remembered\n"mcp.read" = \'deny\'\n'
        'unknown = "ask"\ninvalid = 1\n[other]\nbash = "deny"\n', encoding="utf-8",
    )
    assert load_policy_file(path) == {"bash": "allow", "mcp.read": "deny"}


# 功能：保存 always 决定时保留其他配置，工具名中的点和引号也能原样读回。
def test_save_preserves_other_sections_and_roundtrips_names(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    path.write_text(
        '# my configuration\n[before]\nkeep = true\n[always] # managed\nbash = "deny"\n'
        '[after]\nvalue = "保留"\n', encoding="utf-8",
    )
    decisions = {"bash": "allow", 'custom.工具"': "deny"}
    save_policy_file(decisions, path)
    assert load_policy_file(path) == decisions
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["before"] == {"keep": True}
    assert data["after"] == {"value": "保留"}
    assert "# my configuration" in path.read_text(encoding="utf-8")


# 功能：替换失败时旧文件仍然完整，且不会遗留临时文件。
def test_failed_replace_preserves_old_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "policy.toml"
    original = '[always]\nbash = "deny"\n'
    path.write_text(original, encoding="utf-8")

    def fail_replace(*args: object) -> None:
        raise OSError("disk error")

    monkeypatch.setattr("kama_claude.core.permissions.storage.os.replace", fail_replace)
    with pytest.raises(OSError, match="disk error"):
        save_policy_file({"bash": "allow"}, path)
    assert path.read_text(encoding="utf-8") == original
    assert list(tmp_path.iterdir()) == [path]


# 功能：损坏策略文件不会阻止 Core 启动，也不会在下一次保存时被悄悄覆盖。
def test_corrupt_file_is_reported_and_not_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "policy.toml"
    original = '[always\nbash = "deny"\n'
    path.write_text(original, encoding="utf-8")
    assert load_policy_file(path) == {}
    with pytest.raises(tomllib.TOMLDecodeError):
        save_policy_file({"bash": "allow"}, path)
    assert path.read_text(encoding="utf-8") == original
