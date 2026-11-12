from __future__ import annotations

import pytest

from kama_claude.core.config import KamaConfig, _apply_env, _apply_toml


def test_execution_limits_defaults_toml_and_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    config = KamaConfig()
    assert config.subagent.run_timeout_s == 600
    assert config.subagent.result_wait_s == 60
    assert config.agent.finalize_timeout_s == 60
    _apply_toml(config, {
        "agent": {"max_steps": 12, "finalize_timeout_s": 15},
        "subagent": {"run_timeout_s": 300, "result_wait_s": 30},
    })
    assert config.agent.max_steps == 12 and config.agent.finalize_timeout_s == 15
    assert config.subagent.run_timeout_s == 300 and config.subagent.result_wait_s == 30
    monkeypatch.setenv("KAMA_FINALIZE_TIMEOUT_S", "10")
    monkeypatch.setenv("KAMA_SUBAGENT_TIMEOUT_S", "900")
    monkeypatch.setenv("KAMA_AGENT_RESULT_WAIT_S", "0")
    _apply_env(config)
    assert config.agent.finalize_timeout_s == 10
    assert config.subagent.run_timeout_s == 900 and config.subagent.result_wait_s == 0


@pytest.mark.parametrize("section,key,value", [
    ("agent", "finalize_timeout_s", 0),
    ("agent", "finalize_timeout_s", True),
    ("subagent", "run_timeout_s", -1),
    ("subagent", "run_timeout_s", float("inf")),
    ("subagent", "result_wait_s", 91),
    ("subagent", "result_wait_s", float("nan")),
    ("subagent", "result_wait_s", "60"),
])
def test_invalid_execution_toml_is_rejected(section: str, key: str, value: object) -> None:
    with pytest.raises(SystemExit, match="Config error"):
        _apply_toml(KamaConfig(), {section: {key: value}})


@pytest.mark.parametrize("name,value", [
    ("KAMA_FINALIZE_TIMEOUT_S", "0"),
    ("KAMA_SUBAGENT_TIMEOUT_S", "nan"),
    ("KAMA_SUBAGENT_TIMEOUT_S", "inf"),
    ("KAMA_AGENT_RESULT_WAIT_S", "91"),
    ("KAMA_AGENT_RESULT_WAIT_S", "-1"),
    ("KAMA_AGENT_RESULT_WAIT_S", "bad"),
])
def test_invalid_execution_environment_is_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str,
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match=name):
        _apply_env(KamaConfig())
