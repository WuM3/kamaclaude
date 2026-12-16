from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 7437
_DEFAULT_LOG_LEVEL = "INFO"
_DEFAULT_LOG_FILE = "~/.kama/logs/core.log"
_DEFAULT_LOG_FORMAT = "text"
_DEFAULT_CONFIG_PATH = "~/.kama/config.toml"
_DEFAULT_MAX_STEPS = 20
_DEFAULT_MODEL = "claude-sonnet-4-6"
_DEFAULT_TRACE_FILE = "~/.kama/traces/daemon.jsonl"


@dataclass
class LoggingConfig:
    level: str = _DEFAULT_LOG_LEVEL
    file: str = _DEFAULT_LOG_FILE
    format: str = _DEFAULT_LOG_FORMAT  # "text" | "json"


@dataclass
class AgentConfig:
    max_steps: int = _DEFAULT_MAX_STEPS
    finalize_timeout_s: float = 60.0  # 用尽工作步数后，额外一次无工具总结的时限


@dataclass
class SubagentConfig:
    run_timeout_s: float = 600.0  # 前台、后台子 Loop 共用的总时限（含模型、工具、审批）
    result_wait_s: float = 60.0  # agent_result 默认在 Core 内等待，最多允许 90 秒
    # 不设置时不限。并发按会话统计，0 关闭委派。Token 按根 Run 及其全部后代统计。
    max_concurrent: int | None = None
    max_total_tokens: int | None = None


@dataclass
class LlmConfig:
    default_model: str = _DEFAULT_MODEL
    router: str = "static"  # "static" | "rule_based" (S4) | "cost_budget" (S6)
    memory_intent_fallback: bool = True


@dataclass
class TraceConfig:
    enabled: bool = True
    file: str = _DEFAULT_TRACE_FILE
    include_llm_payload: bool = True  # false 时 LLM 记录只保留摘要


@dataclass
class PermissionConfig:
    timeout_s: float = 60.0  # 审批超时秒数；0 表示不超时


@dataclass
class CompactionConfig:
    auto_threshold: float = 0.0  # 0 关闭按水位提前压缩，请求超预算时仍尝试压缩
    tool_result_limit: int = 8_000  # tool_result 截断触发字符数
    tool_result_keep: int = 4_000  # 截断后保留的前缀字符数


@dataclass
class McpServerConfig:
    name: str
    transport: str = "stdio"  # "stdio" | "tcp"
    command: str = ""  # stdio 专用：可执行文件路径
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict, repr=False)
    host: str = "localhost"  # tcp 专用
    port: int = 3000  # tcp 专用


@dataclass
class McpConfig:
    servers: list[McpServerConfig] = field(default_factory=list)


@dataclass
class StorageConfig:
    database: str = ""  # empty: KAMA_SESSIONS_DIR/state.sqlite3


@dataclass
class KamaConfig:
    host: str = _DEFAULT_HOST
    port: int = _DEFAULT_PORT
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    subagent: SubagentConfig = field(default_factory=SubagentConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    trace: TraceConfig = field(default_factory=TraceConfig)
    permission: PermissionConfig = field(default_factory=PermissionConfig)
    compaction: CompactionConfig = field(default_factory=CompactionConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)


# 构建并返回运行时配置：默认值 → TOML → .env → 系统环境变量（后者优先级最高）
def get_config() -> KamaConfig:
    config = KamaConfig()

    # .env 必须在读取 KAMA_CONFIG 之前加载，以便 .env 中的 KAMA_CONFIG 能影响 TOML 路径
    load_dotenv(".env", override=False)

    explicit = os.environ.get("KAMA_CONFIG")
    if explicit:
        config_paths = [Path(explicit).expanduser()]
    else:
        config_paths = [
            Path(_DEFAULT_CONFIG_PATH).expanduser(),
            Path(".kama/config.toml"),
        ]

    for config_path in config_paths:
        if config_path.exists():
            try:
                with open(config_path, "rb") as f:
                    data = tomllib.load(f)
            except tomllib.TOMLDecodeError as e:
                raise SystemExit(f"Config parse error ({config_path}): {e}") from e
            _apply_toml(config, data)

    _apply_env(config)
    if config.compaction.tool_result_keep > config.compaction.tool_result_limit:
        raise SystemExit("compaction.tool_result_keep must be <= tool_result_limit")
    return config


# 将已解析的 TOML 根表写入 config；未知小节或类型错误时退出进程
def _apply_toml(config: KamaConfig, data: dict[str, Any]) -> None:
    unknown = set(data.keys()) - {
        "core",
        "logging",
        "agent",
        "subagent",
        "llm",
        "trace",
        "permission",
        "compaction",
        "mcp",
        "storage",
    }
    if unknown:
        raise SystemExit(f"Unknown top-level config keys: {', '.join(sorted(unknown))}")

    if "storage" in data:
        storage = data["storage"]
        if (
            not isinstance(storage, dict)
            or set(storage) - {"database"}
            or not isinstance(storage.get("database", ""), str)
        ):
            raise SystemExit("Config error: [storage] supports a string database path")
        config.storage.database = storage.get("database", "")

    if "core" in data:
        core = data["core"]
        if not isinstance(core, dict):
            raise SystemExit("Config error: [core] must be a table")
        unknown_core: set[str] = set(core.keys()) - {"host", "port"}
        if unknown_core:
            raise SystemExit(f"Unknown [core] keys: {', '.join(sorted(unknown_core))}")
        if "host" in core:
            val = core["host"]
            if not isinstance(val, str):
                raise SystemExit("Config error: core.host must be a string")
            config.host = val
        if "port" in core:
            val = core["port"]
            if not isinstance(val, int):
                raise SystemExit("Config error: core.port must be an integer")
            config.port = val

    if "logging" in data:
        log = data["logging"]
        if not isinstance(log, dict):
            raise SystemExit("Config error: [logging] must be a table")
        unknown_log: set[str] = set(log.keys()) - {"level", "file", "format"}
        if unknown_log:
            raise SystemExit(f"Unknown [logging] keys: {', '.join(sorted(unknown_log))}")
        for key in ("level", "file", "format"):
            if key in log:
                val = log[key]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: logging.{key} must be a string")
                setattr(config.logging, key, val)

    if "agent" in data:
        agent = data["agent"]
        if not isinstance(agent, dict):
            raise SystemExit("Config error: [agent] must be a table")
        unknown_agent: set[str] = set(agent.keys()) - {"max_steps", "finalize_timeout_s"}
        if unknown_agent:
            raise SystemExit(f"Unknown [agent] keys: {', '.join(sorted(unknown_agent))}")
        if "max_steps" in agent:
            val = agent["max_steps"]
            if not isinstance(val, int) or val <= 0:
                raise SystemExit("Config error: agent.max_steps must be a positive integer")
            config.agent.max_steps = val
        if "finalize_timeout_s" in agent:
            config.agent.finalize_timeout_s = _seconds(
                agent["finalize_timeout_s"], "agent.finalize_timeout_s"
            )

    if "subagent" in data:
        subagent = data["subagent"]
        if not isinstance(subagent, dict):
            raise SystemExit("Config error: [subagent] must be a table")
        unknown_subagent = set(subagent) - {
            "run_timeout_s", "result_wait_s", "max_concurrent", "max_total_tokens",
        }
        if unknown_subagent:
            raise SystemExit(f"Unknown [subagent] keys: {', '.join(sorted(unknown_subagent))}")
        for key in ("max_concurrent", "max_total_tokens"):
            if key in subagent:
                value = subagent[key]
                if type(value) is not int or not 0 <= value <= 2**63 - 1:
                    raise SystemExit(f"Config error: subagent.{key} must be a nonnegative integer")
                setattr(config.subagent, key, value)
        if "run_timeout_s" in subagent:
            config.subagent.run_timeout_s = _seconds(
                subagent["run_timeout_s"], "subagent.run_timeout_s"
            )
        if "result_wait_s" in subagent:
            config.subagent.result_wait_s = _seconds(
                subagent["result_wait_s"], "subagent.result_wait_s", allow_zero=True, maximum=90
            )

    if "llm" in data:
        llm = data["llm"]
        if not isinstance(llm, dict):
            raise SystemExit("Config error: [llm] must be a table")
        unknown_llm = set(llm) - {"default_model", "router", "memory_intent_fallback"}
        if unknown_llm:
            raise SystemExit(f"Unknown [llm] keys: {', '.join(sorted(unknown_llm))}")
        if "default_model" in llm:
            val = llm["default_model"]
            if not isinstance(val, str):
                raise SystemExit("Config error: llm.default_model must be a string")
            config.llm.default_model = val
        if "router" in llm:
            val = llm["router"]
            if not isinstance(val, str):
                raise SystemExit("Config error: llm.router must be a string")
            config.llm.router = val
        if "memory_intent_fallback" in llm:
            val = llm["memory_intent_fallback"]
            if not isinstance(val, bool):
                raise SystemExit("Config error: llm.memory_intent_fallback must be a boolean")
            config.llm.memory_intent_fallback = val

    if "trace" in data:
        trace = data["trace"]
        if not isinstance(trace, dict):
            raise SystemExit("Config error: [trace] must be a table")
        unknown_trace: set[str] = set(trace.keys()) - {"enabled", "file", "include_llm_payload"}
        if unknown_trace:
            raise SystemExit(f"Unknown [trace] keys: {', '.join(sorted(unknown_trace))}")
        if "enabled" in trace:
            val = trace["enabled"]
            if not isinstance(val, bool):
                raise SystemExit("Config error: trace.enabled must be a boolean")
            config.trace.enabled = val
        if "file" in trace:
            val = trace["file"]
            if not isinstance(val, str):
                raise SystemExit("Config error: trace.file must be a string")
            config.trace.file = val
        if "include_llm_payload" in trace:
            val = trace["include_llm_payload"]
            if not isinstance(val, bool):
                raise SystemExit("Config error: trace.include_llm_payload must be a boolean")
            config.trace.include_llm_payload = val

    if "permission" in data:
        perm = data["permission"]
        if not isinstance(perm, dict):
            raise SystemExit("Config error: [permission] must be a table")
        unknown_perm: set[str] = set(perm.keys()) - {"timeout_s"}
        if unknown_perm:
            raise SystemExit(f"Unknown [permission] keys: {', '.join(sorted(unknown_perm))}")
        if "timeout_s" in perm:
            val = perm["timeout_s"]
            if not isinstance(val, (int, float)) or val < 0:
                raise SystemExit("Config error: permission.timeout_s must be a non-negative number")
            config.permission.timeout_s = float(val)

    if "compaction" in data:
        comp = data["compaction"]
        if not isinstance(comp, dict):
            raise SystemExit("Config error: [compaction] must be a table")
        unknown_comp: set[str] = set(comp.keys()) - {
            "auto_threshold",
            "tool_result_limit",
            "tool_result_keep",
        }
        if unknown_comp:
            raise SystemExit(f"Unknown [compaction] keys: {', '.join(sorted(unknown_comp))}")
        if "auto_threshold" in comp:
            val = comp["auto_threshold"]
            if type(val) not in (int, float) or not (0.0 <= val <= 1.0):
                raise SystemExit("Config error: compaction.auto_threshold must be between 0 and 1")
            config.compaction.auto_threshold = float(val)
        if "tool_result_limit" in comp:
            val = comp["tool_result_limit"]
            if type(val) is not int or val <= 0:
                raise SystemExit("compaction.tool_result_limit must be positive")
            config.compaction.tool_result_limit = val
        if "tool_result_keep" in comp:
            val = comp["tool_result_keep"]
            if type(val) is not int or val <= 0:
                raise SystemExit("compaction.tool_result_keep must be positive")
            config.compaction.tool_result_keep = val

    if "mcp" in data:
        mcp = data["mcp"]
        if not isinstance(mcp, dict):
            raise SystemExit("Config error: [mcp] must be a table")
        unknown_mcp: set[str] = set(mcp.keys()) - {"servers"}
        if unknown_mcp:
            raise SystemExit(f"Unknown [mcp] keys: {', '.join(sorted(unknown_mcp))}")
        servers_raw = mcp.get("servers", [])
        if not isinstance(servers_raw, list):
            raise SystemExit("Config error: mcp.servers must be an array of tables")
        names: set[str] = set()
        for i, srv in enumerate(servers_raw):
            if not isinstance(srv, dict):
                raise SystemExit(f"Config error: mcp.servers[{i}] must be a table")
            unknown_server = set(srv) - {
                "name",
                "transport",
                "command",
                "args",
                "env",
                "host",
                "port",
            }
            if unknown_server:
                raise SystemExit(f"Unknown MCP server keys: {', '.join(sorted(unknown_server))}")
            name = srv.get("name")
            if not isinstance(name, str) or not name:
                raise SystemExit(f"Config error: mcp.servers[{i}].name must be a non-empty string")
            if name in names:
                raise SystemExit(f"Config error: duplicate MCP server name: {name}")
            names.add(name)
            transport = srv.get("transport", "stdio")
            if transport not in ("stdio", "tcp"):
                raise SystemExit(f"mcp.servers[{i}].transport must be 'stdio' or 'tcp'")
            s = McpServerConfig(name=name, transport=transport)
            if "command" in srv:
                val = srv["command"]
                if not isinstance(val, str):
                    raise SystemExit(f"Config error: mcp.servers[{i}].command must be a string")
                s.command = val
            if "args" in srv:
                val = srv["args"]
                if not isinstance(val, list) or any(not isinstance(a, str) for a in val):
                    raise SystemExit(f"Config error: mcp.servers[{i}].args must be a string array")
                s.args = val
            if "env" in srv:
                val = srv["env"]
                if not isinstance(val, dict) or any(not isinstance(v, str) for v in val.values()):
                    raise SystemExit(f"Config error: mcp.servers[{i}].env values must be strings")
                s.env = val
            if "host" in srv:
                val = srv["host"]
                if not isinstance(val, str) or not val:
                    raise SystemExit(
                        f"Config error: mcp.servers[{i}].host must be a non-empty string"
                    )
                s.host = val
            if "port" in srv:
                val = srv["port"]
                if type(val) is not int or not 1 <= val <= 65535:
                    raise SystemExit(f"Config error: mcp.servers[{i}].port must be in 1..65535")
                s.port = val
            if s.transport == "stdio" and not s.command.strip():
                raise SystemExit(f"Config error: mcp.servers[{i}].command is required for stdio")
            # 本地同名配置替换全局定义，避免启动两个工具前缀相同的服务器。
            for index, existing in enumerate(config.mcp.servers):
                if existing.name == s.name:
                    config.mcp.servers[index] = s
                    break
            else:
                config.mcp.servers.append(s)


def _seconds(
    value: Any, name: str, *, allow_zero: bool = False, maximum: float | None = None
) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise SystemExit(f"Config error: {name} must be a finite number")
    if value < 0 or (value == 0 and not allow_zero) or (maximum is not None and value > maximum):
        bounds = f"0..{maximum:g}" if maximum is not None else (">= 0" if allow_zero else "> 0")
        raise SystemExit(f"Config error: {name} must be {bounds}")
    return float(value)


# 用 KAMA_* 环境变量覆盖 config 中对应字段（若变量已设置）
def _apply_env(config: KamaConfig) -> None:
    for key in ("max_concurrent", "max_total_tokens"):
        name = f"KAMA_SUBAGENT_{key.upper()}"
        raw = os.environ.get(name)
        if raw is not None:
            if (
                not raw.isascii() or not raw.isdecimal() or len(raw) > 19
                or int(raw) > 2**63 - 1
            ):
                raise SystemExit(f"Config error: {name} must be a nonnegative integer")
            setattr(config.subagent, key, int(raw))
    if "KAMA_DATABASE" in os.environ:
        config.storage.database = os.environ["KAMA_DATABASE"]
    for name, target, attribute, allow_zero, maximum in (
        ("KAMA_FINALIZE_TIMEOUT_S", config.agent, "finalize_timeout_s", False, None),
        ("KAMA_SUBAGENT_TIMEOUT_S", config.subagent, "run_timeout_s", False, None),
        ("KAMA_AGENT_RESULT_WAIT_S", config.subagent, "result_wait_s", True, 90.0),
    ):
        raw = os.environ.get(name)
        if raw is not None:
            try:
                value = float(raw)
            except ValueError:
                raise SystemExit(f"Config error: {name} must be a number") from None
            setattr(
                target, attribute, _seconds(value, name, allow_zero=allow_zero, maximum=maximum)
            )

    host = os.environ.get("KAMA_HOST")
    if host is not None:
        config.host = host

    port_str = os.environ.get("KAMA_PORT")
    if port_str is not None:
        try:
            config.port = int(port_str)
        except ValueError:
            raise SystemExit(f"Config error: KAMA_PORT must be an integer, got: {port_str!r}")

    log_level = os.environ.get("KAMA_LOG_LEVEL")
    if log_level is not None:
        config.logging.level = log_level

    log_file = os.environ.get("KAMA_LOG_FILE")
    if log_file is not None:
        config.logging.file = log_file

    log_format = os.environ.get("KAMA_LOG_FORMAT")
    if log_format is not None:
        config.logging.format = log_format

    max_steps_str = os.environ.get("KAMA_MAX_STEPS")
    if max_steps_str is not None:
        try:
            val = int(max_steps_str)
            if val <= 0:
                raise SystemExit(
                    "Config error: KAMA_MAX_STEPS must be a positive integer,"
                    f" got: {max_steps_str!r}"
                )
            config.agent.max_steps = val
        except ValueError:
            raise SystemExit(
                f"Config error: KAMA_MAX_STEPS must be an integer, got: {max_steps_str!r}"
            )

    default_model = os.environ.get("KAMA_LLM_DEFAULT_MODEL")
    if default_model is not None:
        config.llm.default_model = default_model

    fallback = os.environ.get("KAMA_MEMORY_INTENT_FALLBACK")
    if fallback is not None:
        if fallback.lower() not in {"1", "0", "true", "false", "yes", "no"}:
            raise SystemExit("Config error: KAMA_MEMORY_INTENT_FALLBACK must be a boolean")
        config.llm.memory_intent_fallback = fallback.lower() in {"1", "true", "yes"}

    trace_enabled = os.environ.get("KAMA_TRACE_ENABLED")
    if trace_enabled is not None:
        config.trace.enabled = trace_enabled.lower() not in ("0", "false", "no")

    trace_file = os.environ.get("KAMA_TRACE_FILE")
    if trace_file is not None:
        config.trace.file = trace_file

    trace_payload = os.environ.get("KAMA_TRACE_INCLUDE_LLM_PAYLOAD")
    if trace_payload is not None:
        config.trace.include_llm_payload = trace_payload.lower() not in ("0", "false", "no")

    perm_timeout = os.environ.get("KAMA_PERMISSION_TIMEOUT_S")
    if perm_timeout is not None:
        try:
            timeout_value = float(perm_timeout)
            if timeout_value < 0:
                raise SystemExit(
                    f"Config error: KAMA_PERMISSION_TIMEOUT_S must be >= 0, got: {perm_timeout!r}"
                )
            config.permission.timeout_s = timeout_value
        except ValueError:
            raise SystemExit(
                f"Config error: KAMA_PERMISSION_TIMEOUT_S must be a number, got: {perm_timeout!r}"
            )

    compact_threshold = os.environ.get("KAMA_COMPACT_THRESHOLD")
    if compact_threshold is not None:
        try:
            compact_threshold_val = float(compact_threshold)
            if not (0.0 <= compact_threshold_val <= 1.0):
                raise SystemExit(
                    f"KAMA_COMPACT_THRESHOLD must be between 0 and 1, got: {compact_threshold!r}"
                )
            config.compaction.auto_threshold = compact_threshold_val
        except ValueError:
            raise SystemExit(f"KAMA_COMPACT_THRESHOLD must be a number, got: {compact_threshold!r}")

    compact_tool_limit = os.environ.get("KAMA_COMPACT_TOOL_LIMIT")
    if compact_tool_limit is not None:
        try:
            compact_tool_limit_val = int(compact_tool_limit)
            if compact_tool_limit_val <= 0:
                raise SystemExit(
                    f"KAMA_COMPACT_TOOL_LIMIT must be positive, got: {compact_tool_limit!r}"
                )
            config.compaction.tool_result_limit = compact_tool_limit_val
        except ValueError:
            raise SystemExit(
                f"KAMA_COMPACT_TOOL_LIMIT must be an integer, got: {compact_tool_limit!r}"
            )

    compact_tool_keep = os.environ.get("KAMA_COMPACT_TOOL_KEEP")
    if compact_tool_keep is not None:
        try:
            compact_tool_keep_val = int(compact_tool_keep)
            if compact_tool_keep_val <= 0:
                raise SystemExit(
                    f"KAMA_COMPACT_TOOL_KEEP must be positive, got: {compact_tool_keep!r}"
                )
            config.compaction.tool_result_keep = compact_tool_keep_val
        except ValueError:
            raise SystemExit(
                f"KAMA_COMPACT_TOOL_KEEP must be an integer, got: {compact_tool_keep!r}"
            )
