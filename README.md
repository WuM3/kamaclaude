# 🔒 KamaClaude · Stage S5

> 给 Agent 的工具调用链加上安全锁 —— 参数校验 / 静态策略 / 异步审批 / 缓存 / 错误分类 五道关卡

<div align="center">

[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Pydantic](https://img.shields.io/badge/Validation-v2-E92063)](https://docs.pydantic.dev/)
[![Safety](https://img.shields.io/badge/Tool-Safety-2563eb)]()
[![Retry](https://img.shields.io/badge/Retry-Exponential-F97316)]()
[![Stage](https://img.shields.io/badge/Stage-s5-1F4B7A)](./docs/S5-Tool-Safety.md)

**调用去重 → 参数校验 → 权限策略与缓存 → 必要时异步审批 → 受控执行与重试**

</div>

---

## 📌 本分支：`stage/s5`

S4 之后 Agent 能持续对话，也能调 Bash、写文件等工具。但新风险随之出现：模型可能漏传参数、理解错路径、执行有副作用的命令，或失败后盲目重试。

**S5 为工具调用补上五道关卡**：参数校验 / 权限策略 / 异步审批 / 决策缓存 / 分类重试。

本文已于 2026-11-06 对照 `stage/s5` 当前工作区核对，包含已有未提交改动。下面的代码是教学节选，`...` 表示省略内容；完整主线和实现边界见 [S5 阅读笔记](./docs/S5-Tool-Safety.md)。

```
S3 自主规划 → S4 Session 会话 → S5 工具安全（← 本分支）
```

---

## 🎯 S5 核心一句话

> 模型提出工具请求后，Core 先去重并校验参数，再按策略和已记住的决定判定 ALLOW／DENY／ASK；需要询问时等待用户审批，批准后才执行。失败只有同时满足工具声明可安全重试、错误可重试和次数未耗尽，才会自动重做。

---

## 🛡️ 完整五关执行链

```mermaid
flowchart TD
    A[AgentLoop 收到 ToolCall] --> B[invoke_tool]
    B --> B1{同一 Run 和调用 ID 已登记?}
    B1 -- 同名同参数 --> B2[共用执行任务或结果]
    B1 -- 名称或参数冲突 --> B3[schema_error]
    B1 -- 首次调用 --> C{工具存在?}
    C -- 否 --> C1[runtime_error]
    C -- 是 --> D{必填参数与 Pydantic 校验通过?}
    D -- 否 --> D1[schema_error]
    D -- 是 --> E[PermissionManager.check_and_wait]
    E --> F{静态策略 + 缓存}
    F -- DENY --> F1[permission_denied]
    F -- ASK --> G[发布 permission.requested]
    G --> H[TUI 收集用户决定]
    H --> I[permission.respond]
    I --> J[Future 恢复]
    J --> K{用户允许?}
    K -- 否 --> F1
    G -- 审批等待超时 --> G1[timeout，工具未执行]
    F -- ALLOW --> L[tool.invoke]
    K -- 是 --> L
    L --> M{执行结果}
    M -- 成功 --> N[ToolResult 返回 Loop，加入消息]
    N --> N1[下一轮 Provider 请求交给模型]
    M -- 工具与错误可重试且仍有次数 --> O[2s / 4s 指数退避]
    O --> L
    M -- 不再重试 --> P[失败结果返回 Loop，加入消息]
    P --> N1
```

Runner 先创建工具对象并放进注册表，Loop 收到模型请求后才按名称取回执行；同一次模型响应里的工具依次执行，中间不会再次调用模型。事件负责展示和记录，给模型的结果由 Loop 写进历史消息后，在下一轮网络请求中发送。

---

## 🧠 五道关卡详解

### 1️⃣ Pydantic 参数校验（审批之前）

```python
class BashParams(BaseModel):
    model_config = ConfigDict(extra="ignore")
    command: str                                    # 必填
    timeout: int = Field(default=60, ge=1, le=120)  # 1~120

class BashTool(BaseTool):
    params_model = BashParams                      # 让统一入口知道用哪个模型

# invoke_tool 的内部执行链：校验结果交给审批和工具执行。
params = tool.params_model.model_validate(dict(tool_call.input)).model_dump()
```

> ✅ **校验在审批之前**：参数错误不应该让用户判断"是否允许一个本来就无法执行的调用"。

当前八个基础工具和聊天会话的 `note_save` 都声明了参数模型。默认值、合法类型转换及忽略额外字段后的参数用于审批和实际执行；缺少必填项或校验失败返回 `schema_error`。例如 Bash 省略 timeout 时会补成 60。

### 2️⃣ 静态权限策略（按顺序匹配）

```python
# 默认策略
DEFAULT_POLICIES = {
    "bash":       ToolPolicy(default=PermissionDecision.ASK),
    "write_file": ToolPolicy(default=PermissionDecision.ASK),
    "read_file":  ToolPolicy(default=PermissionDecision.ALLOW),
    "list_dir":   ToolPolicy(default=PermissionDecision.ALLOW),
    "note_save":  ToolPolicy(default=PermissionDecision.ALLOW),
}
```

静态 `evaluate()` 的顺序为拒绝规则 → Bash 疑似越界强制 ASK → 允许规则 → 默认策略。实际执行调用 `check_and_wait()`，在越界检查之后、允许规则之前依次查询 session 和 persistent 缓存。

四个 `task_*` 工具没有单独登记策略，默认询问；未注册的工具会在审批前返回 `runtime_error`。默认正则列表为空，当前 `policy.toml` 仅加载 `[always]` 决定，没有从 TOML 加载允许、拒绝正则规则的入口。

> 🔐 **越界检查在 allow 之前**：即使配置 `allow_patterns = [".*"]`，`cd ../` 这种命令仍会触发 ASK。

越界规则只分析 Bash 命令文本，包括部分绝对路径、Windows 盘符、`..`、目录变量和 `cd` 写法，不能提供操作系统沙箱隔离。文件工具另有各自的路径检查，当前尚未统一限制所有绝对路径和符号链接越界。

### 3️⃣ Future 异步审批

```python
future = asyncio.get_running_loop().create_future()
request = _PendingRequest(future=future, session_id=session_id, tool_name=tool_name)
self._pending[tool_use_id] = request

try:
    await event_emitter({
        "type": "permission.requested",
        "tool_use_id": tool_use_id,
        "tool_name": tool_name,
        "params": params,
        "param_preview": param_preview(tool_name, params),
        "session_id": session_id,
        "ts": _now(),
    })
    try:
        if self._timeout_s > 0:
            raw = await asyncio.wait_for(future, timeout=self._timeout_s)
        else:
            raw = await future
    except TimeoutError:
        return False, "timeout"
    allowed = self._apply_response(raw, session_id, tool_name)
    return allowed, raw
finally:
    if self._pending.get(tool_use_id) is request:
        self._pending.pop(tool_use_id)
    if not future.done():
        future.cancel()
```

用户在 TUI 里按 y/a/n/d 后：

```python
def respond(self, tool_use_id, decision):
    if decision not in {"allow_once", "always_allow", "deny_once", "always_deny"}:
        raise ValueError(f"invalid permission decision: {decision}")
    req = self._pending.pop(tool_use_id, None)
    if req is None:
        return
    if not req.future.done():
        req.future.set_result(decision)   # 唤醒对应的工具调用
```

Future 只暂停本次工具调用。IPC 会为每条请求安排独立任务，因此长会话请求未结束时仍能处理审批；TUI 聊天提交使用 `asyncio.create_task()` 等待长请求，审批提交使用 `run_worker()`，让界面继续处理按键。审批默认等待 60 秒，可用 `[permission].timeout_s` 或 `KAMA_PERMISSION_TIMEOUT_S` 设置，0 表示不超时。

正常回复、超时、取消和事件发送异常都会清理待审批项。`cancel_session()` 已有方法定义，但当前没有在客户端断连时调用它；Core 托管的 Run 不会因连接断开直接取消。

### 4️⃣ always 缓存（session + persistent 两层）

| 按键 | 决定 | 是否记忆 |
|------|------|---------|
| `y` | allow_once | ❌ |
| `a` | always_allow | ✅ session + persistent |
| `n` | deny_once | ❌ |
| `d` | always_deny | ✅ session + persistent |

> 缓存粒度是**工具名**不是完整命令：`always_allow bash` 会影响所有 Bash 参数，但越高优先级的 deny/越界规则仍生效。

Core 默认保存到 `~/.kama/policy.toml`，可用 `KAMA_POLICY_FILE` 指定路径。保存仅更新 `[always]` 节，保留其他配置节，先写临时文件再原子替换；保存失败会记日志，当前内存决定可能已生效，不能据此认定重启后仍有效。

### 5️⃣ 错误分类 + 指数退避

```python
_RETRYABLE = {"runtime_error", "rate_limited"}
_MAX_RETRIES = 2

# 执行失败并确定 error_class 后，判断是否再执行一次。
if tool.retry_safe and error_class in _RETRYABLE and attempt <= _MAX_RETRIES:
    await bus.publish(ToolCallFailedEvent(..., attempt=attempt, will_retry=True))
    await asyncio.sleep(2.0 * 2 ** (attempt - 1))   # 2s, 4s
```

入口最多执行三次，每次默认限时 120 秒，内部重试继续使用已批准的参数。审批超时和工具超时都归类为 `timeout`，不自动重试；Bash 内部默认限时 60 秒，超时或取消时会进入进程清理路径。

| 错误类型 | 自动重试? |
|---------|----------|
| `schema_error` | ❌ |
| `permission_denied` | ❌ |
| `timeout` | ❌ |
| `runtime_error` | 执行阶段且 `retry_safe=True` 时，最多再试 2 次 |
| `rate_limited` | `retry_safe=True` 时，最多再试 2 次 |

`read_file`、`list_dir`、`task_get`、`task_list` 和覆盖式 `write_file` 声明可安全重试；`bash`、`note_save`、`task_create`、`task_update` 当前不自动重试。重试针对工具执行；模型请求失败由 Loop 标为 `llm_error`。

另外，注册表按 `(run_id, tool_use_id)` 去重，同名同参数的重复请求共用执行任务或结果，同一键换了名称或参数则返回 `schema_error`。去重记录在内存中，不提供进程崩溃后的恢复。已成功的工具也不会因为完成事件发布失败而被自动重做。

---

## 🗂️ S5 新增/修改的关键文件

| 文件 | 职责 |
|------|------|
| `src/kama_claude/core/runner.py` | 创建和注册工具、把依赖交给 Loop |
| `src/kama_claude/core/loop.py` | 推进模型轮次、回填工具结果 |
| `src/kama_claude/core/tools/registry.py` | 保存工具对象、按 Run 和调用 ID 去重 |
| `src/kama_claude/core/tools/invocation.py` | **统一入口** — 规范化参数 / 权限接入 / 受控重试 |
| `src/kama_claude/core/permissions/policy.py` | **静态策略 + 越界启发式** |
| `src/kama_claude/core/permissions/manager.py` | **PermissionManager** — 缓存 / Future / respond / 超时 |
| `src/kama_claude/core/permissions/storage.py` | **always 策略文件读写** |
| `src/kama_claude/core/tools/builtin/bash.py` | **BashParams + 子进程执行 + 内部超时** |
| `src/kama_claude/core/daemon.py` | 初始化权限管理器、注册 IPC 命令 |
| `src/kama_claude/core/ipc/` | 处理 IPC 命令和事件推送 |
| `src/kama_claude/tui/app.py` | **审批控件 + run_worker + 状态联动** |
| `src/kama_claude/cli/commands/chat.py` | CLI 聊天中的审批输入和回应 |

---

## 🧪 手动验证

先在项目 `.env` 配置有效的 `ANTHROPIC_API_KEY`，Windows 需要可被定位到的 Git Bash。分别打开两个 PowerShell 终端，每个终端都激活环境。

```powershell
# 终端 1：Core，保持运行
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -m kama_claude.core
```

```powershell
# 终端 2：TUI，输入目标并审批
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -m kama_claude.tui
```

1. 输入“请用 Bash 执行 `echo hello`，告诉我输出”，在审批控件按 `y`；下一次普通请求可按 `n` 观察拒绝。
2. 对 Bash 选择 `a` 后，再请求执行 `cd .. && pwd`，疑似越界规则仍会询问。
3. 对照审批卡、工具执行摘要和随后模型的回答；默认记录位于 `~/.kama/sessions/<session_id>/runs/<run_id>/events.jsonl`。

以上是预期交互流程，模型具体请求以实际响应为准。自然语言里输入非法参数，不保证模型原样调用；参数校验要以实际工具请求为准。已有 always 决定可能使普通请求直接命中缓存。

审批也可通过 `kama chat` 交互完成；当前 `kama run` 没有对应审批输入。TUI 用 `Ctrl+Q` 退出，Core 在终端 1 用 `Ctrl+C` 停止。

---

## 🐛 常见坑速查

| 问题 | 当前处理 | 边界或观察方式 |
|------|------|---------|
| 长请求期间仍要处理审批按键 | 聊天提交用 `create_task()`，审批提交用 `run_worker()` | 当前界面消息处理函数尽快返回；不自动创建线程 |
| always allow 后命令疑似越界 | 越界检查先于缓存，仍强制询问 | Bash 文本启发式不等于系统沙箱 |
| 审批等待超时 | 事件保留 `decision="timeout"`，工具结果归类 `timeout` | 工具未执行，不自动重试 |
| Bash 超时或取消 | `finally` 中检查存活进程并尝试终止、回收 | Windows 使用 `taskkill` 进程树清理，其他平台使用进程组 |
| 重试可能重复副作用 | 要求 `retry_safe=True`，同一逻辑调用按 ID 去重 | 新调用 ID 或进程重启不受旧去重记录保护 |
| 待审批项需要清理 | `finally` 覆盖正常、超时、取消和发送异常 | 当前断连未调用 `cancel_session()`，仍依赖回应、超时或服务取消 |
| always 在本次有效，重启后失效 | 检查持久化路径和保存错误日志 | 保存失败时内存决定可能已经更新 |

---

## 📚 深度阅读

| 文档 | 内容 |
|------|------|
| [🔒 S5 工具安全深度指南](./docs/S5-Tool-Safety.md) | Pydantic 校验 / Future 审批 / always 缓存 / IPC 往返 / TUI worker / 指数退避 / 三类超时 / Windows 踩坑 |
| [S5 问答回顾](./docs/S5-问答回顾.md) | 合并同类追问：启动命令 / 完整调用链 / 缓存与越界 / 事件发布 / Textual 消息分发 / 审批往返 |

---

## 🤝 分支说明

下表保留原资料的阶段定位；本次核对的是 `stage/s5` 及其已有 S3/S4 能力。S6、S7、s8、s9 的条目不表示当前分支已实现，也不作为本项目已确定的后续计划。

| 分支 | 定位 |
|------|------|
| `stage/s3` | 自主规划 + Trace + 八工具 |
| `stage/s4` | Session 会话 + 分层记忆 + TUI 交互 |
| **`stage/s5`** | **当前分支 — 工具安全锁 + 异步审批 + 指数退避** |
| `stage/s6` | Context 压缩 + Compactor |
| `stage/s7` | MCP + Skills + 子 Agent |
| `s8` | Windows 二次开发：SQLite 持久化 + 跨重启恢复 |
| `s9` | Windows 二次开发：统一摘要 + Tool Result 截断 |
