# KamaClaude S5：给 Agent 的工具调用加上安全锁

> 从"模型找到工具就执行"，升级到"参数可校验、操作可审批、失败可分类、过程可追踪"的工具执行链。

![Python](https://img.shields.io/badge/Python-3.12-3776ab)
![Pydantic](https://img.shields.io/badge/Pydantic-v2-e92063)
![Textual](https://img.shields.io/badge/TUI-Textual-111827)

这是一份面向学习和分享的 S5 阅读笔记。内容围绕一条真实的工具调用链展开，包含关键代码、设计原因、常见问题、解决方案和验证方式。

> [!NOTE]
> 核对日期：2026-11-06。本文以 `stage/s5` 当前工作区源码为准，包含已有未提交改动，不仅限于分支 HEAD 提交。代码均为教学节选，`...` 表示省略内容；标为"改进建议"的代码仍是设计示意。


---

## 🎯 S5 核心一句话

> 工具调用不再是"LLM 找到就执行"——而是经过 Pydantic 校验参数 → 静态权限策略（ALLOW/DENY/ASK）→ 需要用户决定时暂停 Future 等审批 → 审批结果可缓存（always_allow）→ 执行失败按错误类型分类重试，五道关卡层层把关。

---


## 目录

- [这一阶段解决什么问题](#这一阶段解决什么问题)
- [完整执行链](#完整执行链)
- [1. Pydantic 参数校验](#1-pydantic-参数校验)
- [2. 静态权限策略](#2-静态权限策略)
- [3. Future 异步审批](#3-future-异步审批)
- [4. always 缓存与持久化](#4-always-缓存与持久化)
- [5. IPC 与 TUI 审批往返](#5-ipc-与-tui-审批往返)
- [6. TUI 消息泵与 run_worker](#6-tui-消息泵与-run_worker)
- [7. 错误分类与指数退避](#7-错误分类与指数退避)
- [8. 三类 timeout 的区别](#8-三类-timeout-的区别)
- [9. Windows 学习环境踩坑](#9-windows-学习环境踩坑)
- [10. 验证清单](#10-验证清单)
- [源码导航](#源码导航)
- [分享建议](#分享建议)

---

## 这一阶段解决什么问题

S4 之后，Agent 已经能持续对话，也能调用 Bash、文件读写等工具。新的风险随之出现：模型可能漏传参数、理解错路径、执行有副作用的命令，或者在失败后重复执行不该重试的操作。

S5 为工具调用补上四道能力：

| 能力 | 解决的问题 |
|---|---|
| 参数校验 | LLM 给出的参数能否执行 |
| 权限策略 | 这次操作是否允许执行 |
| 异步审批 | 需要用户决定时，怎样暂停并恢复调用 |
| 错误分类与重试 | 执行失败后是否值得再次尝试 |

三个主要角色：

```mermaid
flowchart LR
    L[LLM<br/>提出工具调用] --> D[Daemon<br/>校验、审批、执行]
    D --> T[TUI<br/>展示请求、收集决定]
    T --> D
    D --> L
```

| Core 内的组件 | 本轮负责什么 |
|---|---|
| `AgentLoop` | 请求模型决策，安排工具调用，把结果放入历史消息 |
| `ToolRegistry` | 保存工具对象；按调用 ID 复用执行任务或结果，防止重复执行 |
| `invoke_tool()` | 校验参数、检查权限、限时执行，再判断是否允许重试 |
| `PermissionManager` | 评估策略和缓存；需要询问时等待用户决定 |
| `BashTool` 等实际工具 | 执行命令或读写文件，返回 `ToolResult` |

上图把这些组件合并在 Daemon 中。它们通常是同一 Core 进程内的对象；TUI 是另一个进程，经本机 TCP 连接接收事件、提交审批，Bash 工具还会启动命令子进程。

## 完整执行链

```mermaid
flowchart TD
    A[AgentLoop 收到 ToolCall] --> B[invoke_tool]
    B --> B1{同一 Run 和调用 ID 已登记?}
    B1 -- 同名同参数 --> B2[等待原任务或复用原结果]
    B1 -- 名称或参数冲突 --> B3[schema_error]
    B1 -- 首次调用 --> C{工具存在?}
    C -- 否 --> C1[runtime_error]
    C -- 是 --> D{必填参数与 Pydantic 校验通过?}
    D -- 否 --> D1[schema_error]
    D -- 是 --> E[PermissionManager.check_and_wait]
    E --> F{权限决定}
    F -- DENY --> F1[permission_denied]
    F -- ASK --> G[发布 permission.requested]
    G --> H[TUI 收集用户决定]
    H --> I[permission.respond]
    I --> J[Future 恢复]
    J --> K{允许?}
    K -- 否 --> F1
    G -- 审批等待超时 --> G1[timeout，工具未执行]
    F -- ALLOW --> L[tool.invoke]
    K -- 是 --> L
    L --> M{执行结果}
    M -- 成功 --> N[ToolResult 返回 Loop，加入消息]
    N --> N1[下一轮 Provider 请求才交给模型]
    M -- 工具与错误可重试且仍有次数 --> O[2s / 4s 指数退避]
    O --> L
    M -- 不再重试 --> P[失败结果返回 Loop，加入消息]
    P --> N1
```

用同一个目标串起来：用户在 TUI 输入“请用 Bash 执行 `echo hello`，告诉我输出”。下面按源码说明预期成功路径，不是一次真实模型运行记录。

1. TUI 发送 `session.send_message`；Core 的会话管理器创建本轮 Runner。Runner 创建并注册 `BashTool`，把注册表和同一个权限管理器交给 Loop，再由 Provider 将目标、历史和工具说明发给模型。
2. 假设模型返回 `name="bash"`、`id="tool-1"`、`input={"command": "echo hello"}`。模型只提出请求；Loop 调用 `invoke_tool()`，统一入口按名字取回刚才登记的 `BashTool`。
3. 入口先检查参数，并补出默认值 `timeout=60`。没有缓存时，Bash 默认需要询问；权限管理器登记 `tool-1` 对应的 Future，再发布审批事件，TUI 显示命令摘要和选项。
4. 用户按 `y` 后，TUI 发送 `permission.respond`。Core 命令处理器调用权限管理器的 `respond()`，填入同一个 Future；等待结束后，入口才调用 `BashTool.invoke()` 启动命令。
5. 命令成功后返回 `ToolResult(content="hello\n")`，先回到统一入口，再回到 Loop 的 `result`。Loop 按 `tool-1` 将结果追加为 `tool_result`，下一轮 Provider 请求才把它交给模型。模型返回 `end_turn` 后，本次 Run 结束，会话收尾后才重新允许输入。

同一次模型响应里的多个工具依次执行，中间不会再调用模型。审批被拒绝或工具失败时，错误也会作为工具结果回到 Loop，让模型有机会调整做法。

> [!IMPORTANT]
> 安全性不只取决于"有没有审批弹窗"，还取决于检查顺序。参数校验、强制拒绝、越界询问、缓存和默认策略的先后关系都会改变最终行为。

---

## 1. Pydantic 参数校验

权限审批之前，先判断参数是否符合工具接口。参数错误应反馈给 LLM 修正，不应该让用户判断"是否允许一个本来就无法执行的调用"。

### 核心代码

```python
class BashParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    command: str
    timeout: int = Field(default=60, ge=1, le=120)


class BashTool(BaseTool):
    params_model = BashParams
```

- `command` 没有默认值，是必填参数。
- `timeout` 默认 60 秒，范围为 1～120。
- `extra="ignore"` 表示构造模型时忽略未声明字段。
- `params_model` 让统一调用入口知道该使用哪个模型校验。

统一入口在权限判断前执行：

```python
params = dict(tool_call.input)
if tool.params_model is not None:
    try:
        params = tool.params_model.model_validate(params).model_dump()
    except ValidationError as exc:
        return await _fail(
            bus,
            run_id,
            tool_call,
            "schema_error",
            str(exc),
            elapsed(),
        )
```

例如下面的调用会直接返回 `schema_error`，不会弹出审批卡片：

```json
{
  "name": "bash",
  "input": {
    "timeout": -1
  }
}
```

### 校验通过后，审批和执行使用同一份参数

`model_validate()` 返回模型对象，`model_dump()` 再将它导出为字典。当前统一入口保存这份字典，交给 `check_and_wait(params=params)`；批准后再调用 `tool.invoke(dict(params))`。默认值、允许的类型转换以及忽略额外字段的结果，都会反映在审批参数和实际执行参数中。

例如模型只传 `{"command": "echo hello"}`，审批事件和工具实际收到的都是 `{"command": "echo hello", "timeout": 60}`。`BashTool.invoke()` 内部还会再次校验并读取模型字段：

```python
validated = BashParams.model_validate(params)
command = validated.command
timeout = validated.timeout
```

当前八个基础工具及聊天会话额外提供的 `note_save` 都声明了 `params_model`，四个任务工具也会检查参数类型和状态值。

`tool.call_started` 发生在校验之前，仍记录模型给出的原始参数；`permission.requested` 中的 `params` 则是校验后的参数，两者代表不同处理时刻。

### ✅ 验证点

- 缺少 `command` 返回 `schema_error`。
- `timeout=-1` 返回 `schema_error`。
- 参数错误时不发布 `permission.requested`。
- 省略 timeout 时，Bash 实际使用默认值 60。
- 审批和执行使用同一份规范化参数，额外字段被忽略。

---

## 2. 静态权限策略

静态策略返回三个结果：

| 决定 | 含义 |
|---|---|
| `ALLOW` | 自动放行 |
| `DENY` | 自动拒绝 |
| `ASK` | 请求用户决定 |

### 核心代码

```python
def evaluate(tool_name, params, policy=None):
    if policy is None:
        policy = DEFAULT_POLICIES.get(tool_name)

    if policy is None:
        return PermissionDecision.ASK

    command = (
        str(params.get("command", ""))
        if tool_name == "bash"
        else ""
    )

    for pattern in policy.deny_patterns:
        if re.search(pattern, command):
            return PermissionDecision.DENY

    if command and matches_outside_cwd(command):
        return PermissionDecision.ASK

    for pattern in policy.allow_patterns:
        if re.search(pattern, command):
            return PermissionDecision.ALLOW

    return policy.default
```

静态顺序是：

```text
deny_patterns
    ↓
outside-cwd 强制 ASK
    ↓
allow_patterns
    ↓
工具默认策略
```

默认策略大致为：

```python
DEFAULT_POLICIES = {
    "bash":       ToolPolicy(default=PermissionDecision.ASK),
    "write_file": ToolPolicy(default=PermissionDecision.ASK),
    "read_file":  ToolPolicy(default=PermissionDecision.ALLOW),
    "list_dir":   ToolPolicy(default=PermissionDecision.ALLOW),
    "note_save":  ToolPolicy(default=PermissionDecision.ALLOW),
}
```

四个 `task_*` 工具没有在此表中登记，实际调用时走兜底 ASK；不存在于注册表的工具则会更早返回 `runtime_error`，不会进入审批。

默认的 `allow_patterns` 和 `deny_patterns` 都是空列表。当前 Core 没有从 TOML 加载这些正则规则的入口；`policy.toml` 只加载工具级 `[always]` 决定。上面的规则对象可通过 Python 构造或注入。

### 🔐 为什么越界命令必须再次询问

绝对路径（包括部分引号、重定向写法及 Windows 盘符）、`~`、`../`、`$HOME`、`$PWD`、`$USERPROFILE` 等变量和部分 `cd` 写法会触发越界启发式检查。它们不一定危险，但意味着命令可能离开当前工作目录，所以需要再次询问。

即使配置了：

```python
allow_patterns = [".*"]
```

越界检查仍位于允许规则之前，不能被这条宽泛规则静默绕过。

> [!WARNING]
> 这是命令文本的启发式检测，并非完整 Shell 解析器或操作系统沙箱。它可能误报，也无法证明所有路径写法都被识别。需要严格隔离时，应增加路径解析、能力限制或操作系统级隔离。

这层检查只分析 `bash` 的命令文本。文件工具还各有检查：`read_file` 会拒绝绝对路径、`..` 及解析后逃出当前目录的路径；`write_file` 和 `list_dir` 当前主要检查 `..`，尚未统一限制绝对路径和符号链接越界。工具描述中的“相对路径”要求不能代替实际检查。

### ⚠️ 坑：为什么 `check_and_wait()` 没有直接调用 `evaluate()`？

关键不是同步函数和异步函数的区别，而是缓存需要插入静态规则的中间：

| 优先级 | `evaluate()` | `check_and_wait()` |
|---:|---|---|
| 1 | 拒绝规则 | 拒绝规则 |
| 2 | 越界强制 ASK | 越界强制 ASK |
| 3 | 允许规则 | session 缓存 |
| 4 | 默认策略 | persistent 缓存 |
| 5 | — | 允许规则 |
| 6 | — | 默认策略 |

`echo hello` 可能因为 Bash 的默认策略得到 ASK；`cat /etc/hostname` 则因为越界得到 ASK。已有 `always_allow` 时，前者可以命中缓存，后者仍必须再次询问。但 `evaluate()` 最终只返回同一个 ASK，调用方无法知道它来自哪里。

先查缓存会绕过拒绝和越界规则；把 `evaluate()` 的最终结果直接返回，则会让普通 ASK 无法使用缓存。于是当前实现重新展开了规则。

### 💡 改进建议：拆成两个静态阶段

```python
# 设计示意，不是当前源码
decision = evaluate_mandatory(tool_name, params, policy)

if decision is None:
    decision = lookup_cached_decision(session_id, tool_name)

if decision is None:
    decision = evaluate_fallback(tool_name, params, policy)

if decision == PermissionDecision.ASK:
    return await request_and_wait(...)
```

`None` 表示"这个阶段没有作出决定"；`ASK` 表示"已经决定询问"，两者不能混用。

---

## 3. Future 异步审批

ASK 路径要暂停当前工具调用，但不能卡住整个 daemon。`asyncio.Future` 表示一个稍后才会得到的审批结果。

### 核心代码

```python
loop = asyncio.get_running_loop()
future = loop.create_future()

request = _PendingRequest(
    future=future,
    session_id=session_id,
    tool_name=tool_name,
)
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

先保存 Future，再发送事件，能够避免回应很快到达时找不到等待对象。用户提交决定后：

```python
def respond(self, tool_use_id: str, decision: str) -> None:
    if decision not in {"allow_once", "always_allow", "deny_once", "always_deny"}:
        raise ValueError(f"invalid permission decision: {decision}")
    req = self._pending.pop(tool_use_id, None)
    if req is None:
        return

    if not req.future.done():
        req.future.set_result(decision)
```

`set_result()` 唤醒等待同一个 Future 的工具调用。

### pending 清理与断连处理的边界

当前源码已用 `finally` 覆盖正常回应、审批超时、等待任务被取消和事件发送失败等退出路径。清理时还会确认 `_pending` 中保存的仍是本次请求，避免误删其他请求。任务取消会继续向上传播。

登记 Future 前还会检查相同 `tool_use_id` 是否已经待审批；如果冲突，拒绝新请求，不覆盖旧 Future。`respond()` 会先校验决定值，迟到或未知 ID 的回应只记录日志，不恢复旧调用。

`cancel_session()` 可以显式拒绝并清理某个会话的待审批项，但目前未发现客户端断连时调用它的路径。Core 用 `shield()` 保护会话 Run，连接断开不会直接取消该 Run；待审批操作通常继续等回应或审批超时。若将超时设为 0，则会一直等到回应或服务取消，不能将该方法的存在理解为“断连自动拒绝”。

### ✅ 验证点

- 正常回应后 pending 被移除。
- 审批超时后 pending 被移除。
- 迟到回应只产生未知 ID 日志，不恢复旧调用。
- 事件发送异常、调用取消后不存在 pending 泄漏。
- 相同 `tool_use_id` 不会覆盖尚未结束的旧请求。
- 非法决定不会移除仍在等待的审批项。

---

## 4. always 缓存与持久化

TUI 提供四种决定：

| 按键 | 决定 | 是否记忆 |
|---|---|---|
| `y` | `allow_once` | 否 |
| `a` | `always_allow` | 是 |
| `n` | `deny_once` | 否 |
| `d` | `always_deny` | 是 |

### 核心代码

```python
allow = decision in ("allow_once", "always_allow")

if decision == "always_allow":
    self._session_always[(session_id, tool_name)] = "allow"
    self._persistent_always[tool_name] = "allow"

    if self._policy_file is not None:
        save_policy_file(
            self._persistent_always,
            self._policy_file,
        )
```

缓存粒度是工具名，不是完整命令：

| 缓存 | 键 | 影响范围 |
|---|---|---|
| session | `(session_id, tool_name)` | 当前会话中的该工具 |
| persistent | `tool_name` | 使用同一策略文件的后续会话 |

> [!IMPORTANT]
> `always_allow bash` 不等于只记住刚才那条命令。它会影响其他 Bash 参数，但更高优先级的拒绝规则和越界 ASK 仍然生效。

### ⚠️ 坑：内存生效，不等于文件保存成功

只有初始化时传入 `policy_file`，manager 才会加载和保存文件。保存失败时，内存缓存已经更新，因此可能表现为"当前进程有效，重启后失效"。

真实 Core 在启动时传入策略文件，默认是 `~/.kama/policy.toml`，可用 `KAMA_POLICY_FILE` 指定其他路径；该路径与运行配置 `~/.kama/config.toml` 分开。

当前保存函数只替换 `[always]` 节，保留其他配置节；工具名按带引号的 TOML 键写入。它先校验已有内容，再在同目录写完临时文件，通过 `os.replace()` 原子替换。读取时兼容 UTF-8 BOM，缺文件时返回空决定，读取或解析错误时记录日志并返回空决定；已有文件损坏时，保存会拒绝覆盖。

保留其他节不代表这些节会参与权限判断：当前加载函数仅读取 `[always]` 中值为 `allow` 或 `deny` 的工具决定。

### ✅ 验证点

- session 缓存优先于 persistent 缓存。
- 不同参数仍共享同一个工具级缓存。
- 重启 daemon 后，长期选择是否从目标文件恢复。
- 已选 always allow 后，`cd .. && pwd` 仍触发审批。
- 保存 always 决定后，其他配置节仍保留；保存失败不会留下写到一半的目标文件。

---

## 5. IPC 与 TUI 审批往返

权限请求通过事件从 daemon 推向 TUI；用户决定通过命令从 TUI 返回 daemon。

```mermaid
sequenceDiagram
    participant I as invoke_tool
    participant P as PermissionManager
    participant B as EventBus / IPC
    participant T as TUI

    I->>P: check_and_wait()
    P->>P: 创建并登记 Future
    P-->>B: permission.requested 事件
    B-->>T: 推送审批请求
    Note over I,P: 工具调用暂停，事件循环仍可工作
    T->>B: permission.respond 命令
    B->>P: respond(tool_use_id, decision)
    P->>P: future.set_result(decision)
    P-->>I: 返回审批结果
```

### 核心代码

`invoke_tool()` 将权限字典包装成事件：

```python
async def _emit_permission(raw):
    await bus.publish(
        PermissionRequestedEvent(**raw, run_id=run_id)
    )
```

后台接收回应命令：

```python
async def _permission_respond_handler(self, params):
    cmd = PermissionRespondCommand.model_validate(params)
    if self._permission_manager is None:
        raise HandlerError(-32603, "permission manager not initialized")
    self._permission_manager.respond(
        cmd.tool_use_id,
        cmd.decision,
    )
    return PermissionRespondResult()
```

`PermissionRespondResult` 只是确认"审批命令已处理"，不是 Bash 的执行结果。

TUI 审批卡主要展示工具名和 `param_preview`，其中关键参数值最多取 60 个字符后加省略号；完整的规范化参数另在事件 `params` 中。当前 `kama chat` 也会接收权限事件并读取 `y/a/n/d`；`kama run` 没有相应的交互审批输入，演示审批应使用 TUI 或 chat。

### ⚠️ 坑：长请求不能堵住后续审批命令

`session.send_message` 可能一直等到 Agent run 结束，而 Agent 又可能等待 `permission.respond`。如果 socket 服务端按顺序等待每条请求处理完成，就会形成死锁式等待。

S5 的 socket 读取循环为每条命令创建独立任务：

```python
task = asyncio.create_task(dispatch(line))
pending.add(task)
task.add_done_callback(pending.discard)
```

其中 `dispatch()` 再调用 `_handle_line(line, writer)`。因此长请求尚未返回时，后续审批命令仍可以被读取和处理。连接退出时会取消连接侧的这些等待任务，Core 中被 `shield()` 保护的 Run 仍独立托管。

> [!CAUTION]
> IPC 请求 ID 与 `tool_use_id` 不是同一个概念。前者匹配一条命令及其响应，后者匹配一次工具调用及其审批 Future。

---

## 6. TUI 消息泵与 `run_worker`

TUI 收到权限事件后，创建展示卡片和交互控件：

```python
perm_block = PermissionBlock(
    tool_use_id,
    tool_name,
    param_preview,
)
self._pending_permission_blocks[tool_use_id] = perm_block
self._append(perm_block)

select = PermissionSelect(tool_use_id)
self._permission_selects[tool_use_id] = select
self._mount_permission_select(select)
```

### ⚠️ 踩坑：卡片出现了，按键却没有反应

如果输入提交处理器直接等待整次 Agent 运行：

```python
await self._client.send_command(
    "session.send_message",
    ...,
)
```

就可能出现：

```text
消息处理函数等待 Agent 完成
        ↓
Agent 等待用户审批
        ↓
审批控件等待消息处理和焦点调度
```

当前聊天提交处理器使用 `asyncio.create_task()` 单独等待长请求：

```python
async def on_chat_text_area_submitted(self, event):
    content = event.value.strip()
    # 前面还会检查连接、会话与 busy 状态，并暂时禁用聊天输入框。
    self._send_task = asyncio.create_task(
        self._send_message(content, self._client, self._session_id)
    )
```

这样消息处理器可以尽快返回，Textual 能继续处理焦点和键盘事件。`_send_message()` 等待 `session.send_message` 的响应，独立的 socket 接收任务持续处理事件；待审批时切换到审批控件，聊天输入框仍保持禁用。

审批决定的提交则使用 Textual worker，避免网络回应慢时占住界面消息处理函数：

```python
def on_permission_select_decided(self, msg):
    # 前面还会检查审批项和客户端是否存在。
    self.run_worker(
        self._send_permission_decision(msg),
        exclusive=False,
        group="permission",
    )
```

`_send_permission_decision()` 通过同一连接发送 `permission.respond`。失败时恢复控件可提交状态并显示错误；成功时只清理仍属于本次控件的审批项，避免迟到响应影响后来显示的请求。服务器的 `permission.granted` 或 `permission.denied` 事件也会同步卡片状态。

审批卡收起后，工具和下一轮模型仍可能在运行；聊天框要等当前会话的 `session.waiting_for_input` 事件收尾后才重新开放。工具是否执行成功由工具事件显示，不能由“已批准”推断。

> [!NOTE]
> `create_task()` 和这里接收协程的 `run_worker()` 通常仍使用 TUI 的同一个 asyncio 事件循环，不自动创建线程。问题在于让当前界面消息处理函数尽快返回，而不是把所有 `await` 都说成阻塞整个事件循环。同步阻塞 I/O 或大量 CPU 工作仍需按实际情况使用线程、进程或真正的异步实现。

### ✅ 验证点

- 审批控件挂载后获得焦点。
- `y/a/n/d`、上下键和回车均能提交决定。
- TUI 状态变化与 daemon 中的最终决定一致。
- 审批命令失败时，界面不会错误显示已成功执行。

---

## 7. 错误分类与指数退避

| 错误类型 | 含义 | 是否自动重试 |
|---|---|---|
| `schema_error` | 参数不合法 | 否 |
| `permission_denied` | 审批未通过 | 否 |
| `timeout` | 审批等待或工具执行超时 | 否 |
| `runtime_error` | 执行阶段错误 | 仅当工具声明 `retry_safe=True` |
| `rate_limited` | 工具调用中的限速错误 | 仅当工具声明 `retry_safe=True` |

### 核心代码

```python
_MAX_RETRIES = 2
_RETRY_BASE_S = 2.0
_RETRYABLE = {"runtime_error", "rate_limited"}

for attempt in range(1, _MAX_RETRIES + 2):
    error_class = None
    error_message = None
    try:
        result = await asyncio.wait_for(
            tool.invoke(dict(params)),
            timeout=timeout,
        )
    except RateLimitedError as exc:
        error_class = "rate_limited"
        error_message = str(exc)
    except TimeoutError:
        return await _fail(..., "timeout", ...)
    except Exception as exc:
        error_class = "runtime_error"
        error_message = str(exc)
    else:
        if result.is_error:
            error_class = result.error_type or "runtime_error"
            error_message = result.content
        else:
            # 完成事件发布放在执行异常的捕获范围之外，通知失败不会导致重做工具。
            await bus.publish(ToolCallFinishedEvent(...))
            return result

    if tool.retry_safe and error_class in _RETRYABLE and attempt <= _MAX_RETRIES:
        await bus.publish(
            ToolCallFailedEvent(..., attempt=attempt, will_retry=True)
        )
        await asyncio.sleep(
            _RETRY_BASE_S * 2 ** (attempt - 1)
        )
        continue

    return await _fail(
        ...,
        error_class,
        error_message,
        attempt=attempt,
    )
```

只有同时满足工具可安全重试、错误可重试、尚有重试次数这三个条件，才会进入下一次执行。满足条件时最多执行三次：

```mermaid
flowchart LR
    A[第 1 次执行] -->|失败后等待 2 秒| B[第 2 次执行]
    B -->|失败后等待 4 秒| C[第 3 次执行]
    C -->|成功| D[返回结果]
    C -->|失败| E[返回最终错误]
```

退避等待总计最多 6 秒，但总耗时还包括审批、三次工具执行和事件处理。权限检查在重试循环之前，同一次逻辑调用的内部重试会继续使用已批准参数，不重新弹出审批。

这里重试的是 `tool.invoke()`，不是模型 API 请求。Loop 的模型请求失败会将本次 Run 标为 `llm_error`。

### ⚠️ 坑：`runtime_error` 不一定适合重试

运行错误可能来自暂时故障，也可能来自无效命令、缺少程序或脚本逻辑问题。更危险的是，工具可能已经产生部分副作用，然后才返回错误。自动重试会重复前面的操作。

当前 `BaseTool.retry_safe` 默认是 `False`，由具体工具显式声明能否安全重复执行：

| 工具 | 当前 `retry_safe` | 原因 |
|---|---|---|
| `read_file`、`list_dir`、`task_get`、`task_list` | `True` | 读取或查询，不主动新增内容 |
| `write_file` | `True` | 同一参数覆盖同一个文件，按当前实现视为可重复操作 |
| `bash`、`note_save`、`task_create`、`task_update` | `False` | 命令或状态修改可能已有部分效果，不自动重做 |

这些声明限制的是自动重试，不代表所有运行错误都能靠重试解决。例如文件不存在或内容超限仍可能连续失败。

### 同一工具请求的去重

在进入校验和审批链之前，`ToolRegistry.invoke_once()` 先用 `(run_id, tool_use_id)` 登记执行任务。相同名称、相同原始参数的重复请求共用正在执行的 Task 或已完成结果；同一键换了工具名或参数，则返回 `schema_error`。这也避免重复审批、写文件或创建任务。

Runner 每个 Run 新建注册表，去重记录只在当前进程内保留；它不提供崩溃后恢复，也不阻止模型使用新调用 ID 再提出一次相似操作。工具成功后的完成事件发布失败会向上传播，不进入工具重试，重复请求也不会因此再次执行已成功的操作。

### ✅ 验证点

- 声明可安全重试的工具，连续可重试错误最多调用三次。
- 退避顺序为 2 秒、4 秒。
- 参数错误、拒绝和超时不重试。
- 模拟"已产生部分效果后失败"，确认策略不会造成不可接受的重复操作。
- 同一 Run 的重复调用共用结果；同一 ID 偷换参数会被拒绝。
- 工具成功后，即使完成事件的观察者失败，也不重做工具。

---

## 8. 三类 timeout 的区别

| 超时对象 | 位置 | 当前结果 |
|---|---|---|
| 用户审批 Future | `PermissionManager` | 默认等待 60 秒；超时返回 `(False, "timeout")`，工具未执行 |
| 一次工具协程 | `invoke_tool()` | 每次执行默认限时 120 秒；超时取消工具协程，返回 `timeout` |
| Bash 子进程 | `BashTool.invoke()` | 参数默认 60 秒、范围 1～120；超时返回 `timeout`，清理由 `finally` 完成 |

### 审批超时保留真实原因

当前统一入口会发布 `permission.denied` 且 `decision="timeout"`，供 TUI 收起卡片并显示 timed out；随后返回 `error_type="timeout"` 的 `ToolResult`，文字明确说明等待审批超时、工具未执行，不自动重试。

审批时长可在运行配置 `[permission]` 的 `timeout_s` 或环境变量 `KAMA_PERMISSION_TIMEOUT_S` 中设置；0 表示不超时，负数和非有限值会被拒绝。审批等待和重试退避不计入单次工具协程的 120 秒执行限时，因此这些时间不是整次 Run 的总期限。

错误类型保存在 `ToolResult` 和失败事件中。Loop 回填模型消息时使用的是结果文字和 `is_error` 标记，不会额外把 `error_type` 作为模型消息字段发送。

### Bash 的超时和取消共用清理路径

当前 Bash 在 `finally` 中检查命令进程是否仍在运行；内层通信超时、外层工具限时引发取消，以及其他通信异常都会经过这里：

```python
try:
    stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
except TimeoutError:
    return ToolResult(
        content=f"[timeout after {timeout}s]",
        is_error=True,
        error_type="timeout",
    )
finally:
    if proc.returncode is None:
        await self._stop_process(proc)
```

`_stop_process()` 在 Windows 使用 `taskkill /PID ... /T /F` 尝试终止进程树，必要时再 `proc.kill()`；其他平台在启动时创建新进程会话，再使用 `os.killpg()`。最后等待 `proc.communicate()` 回收。取消信号继续向上传播；这项清理针对工具启动且仍在运行的进程，不等于对任意后台脱离进程提供完整隔离。

---

## 9. Windows 学习环境踩坑

### 9.1 Git 切换分支时提示本地修改会被覆盖

典型提示：

```text
Your local changes would be overwritten by checkout.
Please commit your changes or stash them before you switch branches.
```

先只读检查当前分支、未暂存修改和暂存区，确认修改属于哪个阶段：

```powershell
git status --short
git branch --show-current
git branch -a
git diff
git diff --cached
```

> [!TIP]
> 本文不把提交或切换分支列为运行 S5 的前置步骤。需要保存或迁移修改时，先确认处理目标；只有用户明确要求提交时才执行 `git commit`。临时文件如 `.env.swp` 不应随代码提交。

保存到 S4 的新提交不会自动出现在已经存在的 S5 分支。S5 也需要这项修改时，应有意识地合并或挑选，并处理 S5 对同一文件新增的参数模型代码。

### 9.2 uv 提示无法 hardlink，退回复制

```text
Failed to hardlink files; falling back to full copy.
```

缓存和项目位于不同磁盘时，硬链接可能不可用。uv 会自动复制文件，通常不影响正确性，但安装可能更慢、占用更多空间。

PowerShell 当前会话中可以显式选择复制模式：

```powershell
$env:UV_LINK_MODE = "copy"
```

> [!NOTE]
> 提示中的 `export UV_LINK_MODE=copy` 是 Bash 写法。PowerShell 应使用 `$env:...`。该设置只影响当前终端及其子进程。

### 9.3 工具叫 Bash，不代表 Windows 自动使用 Bash

Shell 类型由实际启动代码决定。当前 `BashTool._find_bash()` 会优先定位 Windows 的 Git Bash，`_start_process()` 明确用 `create_subprocess_exec()` 启动它，不依赖平台默认 Shell：

```python
bash = Path(self._find_bash())
# 前面已准备包含当前 Python 环境、Bash 目录和 usr/bin 的 environment。

proc = await asyncio.create_subprocess_exec(
    str(bash),
    "--noprofile",
    "--norc",
    "-c",
    command,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.STDOUT,
    env=environment,
    start_new_session=sys.platform != "win32",
    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
)
```

配套处理还包括：

- 工具描述明确要求模型使用 Bash/POSIX 语法。
- 当前 Python 可执行文件所在目录、Bash 所在目录及对应 `usr/bin` 依次放在 PATH 前部，保留项目 Python 环境并减少 Windows 同名程序冲突。
- 设置 UTF-8 相关环境变量。
- UTF-8 解码失败时，再用本地编码兜底。

> [!IMPORTANT]
> 当前工作区已保留 S4 的 Bash 兼容处理，并与 S5 的 `BashParams`、审批和清理链路共同使用；不应把旧示例中的辅助函数名当作当前源码入口。

---

## 10. 验证清单

### 自动化检查建议

- [ ] 非法参数返回 `schema_error`，且没有权限事件。
- [ ] deny pattern 不能被 allow 缓存绕过。
- [ ] outside-cwd 不能被 allow 缓存绕过。
- [ ] session 缓存优先于 persistent 缓存。
- [ ] 不同参数共享同一个工具级 always 缓存。
- [ ] `respond()` 只唤醒相同 `tool_use_id` 的 Future。
- [ ] 审批超时清理 pending，迟到回应无效。
- [ ] 事件发送失败和任务取消不会泄漏 pending。
- [ ] 只有 `retry_safe=True` 的工具才对可重试错误重试，最多执行三次，退避 2 秒、4 秒。
- [ ] schema、permission、timeout 不进入重试循环。
- [ ] 外层取消 Bash 工具后没有残留子进程。
- [ ] 同一调用 ID 的重复请求共用一次执行，名称或参数冲突返回 `schema_error`。
- [ ] 保存 always 决定保留其他配置节，损坏文件不被覆盖。
- [ ] 审批命令响应变慢时，界面仍能处理下一张审批卡的按键。

### 手动演示

先确保项目 `.env` 中已配置有效的 `ANTHROPIC_API_KEY`，Windows 已安装可被定位到的 Git Bash。以下通过真实 Provider 请求模型；模型是否选择工具、具体参数和最终措辞以实际响应为准，不是固定输出脚本。

分别启动两个 PowerShell 终端，每个终端都单独激活项目虚拟环境。终端 1 保持 Core 运行，默认监听 `127.0.0.1:7437`：

```powershell
# 终端 1：后台核心
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -m kama_claude.core
```

终端 2 启动界面，用于输入目标和提交审批：

```powershell
# 终端 2：终端界面
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -m kama_claude.tui
```

建议使用只读命令演示：

1. 输入“请用 Bash 执行 `echo hello`，告诉我输出”；出现审批后按 `y`，观察工具输出和随后模型的回答。下一次普通 Bash 请求可按 `n`，确认被拒绝的这次工具没有执行。
2. 对 Bash 选择 always allow。
3. 再执行 `cd .. && pwd`，确认越界规则仍会询问。
4. 在界面观察审批卡和工具执行状态；默认事件记录在 `~/.kama/sessions/<session_id>/runs/<run_id>/events.jsonl`，对照 `permission.requested`、`permission.granted`／`permission.denied`、`tool.call_finished`／`tool.call_failed`。这些事件记录用于观察过程，不是执行指令。

自然语言里要求一个非法 timeout，不保证模型会原样生成非法参数；参数校验行为应以实际工具请求为准，不能把直接输入 JSON 当作本项目已有的工具调试命令。

TUI 用 `Ctrl+Q` 退出，Core 在终端 1 用 `Ctrl+C` 停止。运行中的会话由 Core 托管，退出 TUI 不等于停止 Core。

> [!CAUTION]
> 演示前检查已有策略文件，避免先前保存的 always 决定改变演示结果。不要用删除目录、覆盖文件等高风险命令验证审批界面。

---

## 源码导航

| 路径 | 关注内容 |
|---|---|
| `src/kama_claude/core/runner.py` | 创建实际工具对象和注册表，把权限管理器交给 Loop |
| `src/kama_claude/core/loop.py` | 接收模型工具请求，执行后把结果放入历史，再请求模型 |
| `src/kama_claude/core/tools/registry.py` | 保存工具对象、按 Run 与工具调用 ID 去重 |
| `src/kama_claude/core/tools/invocation.py` | 统一入口、规范化参数、权限接入、受控重试 |
| `src/kama_claude/core/tools/builtin/bash.py` | BashParams、子进程执行、内部超时 |
| `src/kama_claude/core/permissions/policy.py` | 静态规则与越界启发式 |
| `src/kama_claude/core/permissions/manager.py` | 缓存、Future、回应、审批超时 |
| `src/kama_claude/core/permissions/storage.py` | always 策略文件读写 |
| `src/kama_claude/core/daemon.py` | 权限管理器初始化、IPC 命令注册；`core/app.py` 是兼容导入 |
| `src/kama_claude/core/ipc/` | socket 请求处理与事件广播；`core/transport/` 是兼容导入 |
| `src/kama_claude/tui/app.py` | 审批控件、按键、worker 和状态更新 |
| `src/kama_claude/cli/commands/chat.py` | CLI 聊天中的审批输入与同连接回应 |

## 分享建议

如果用这份阅读笔记做一次 20～30 分钟的分享，可以按下面顺序：

1. 用完整流程图说明 S5 补上了哪些环节。
2. 用非法参数解释为什么参数检查先于审批。
3. 对比"默认 ASK"和"越界 ASK"，讲清 `check_and_wait()` 的规则顺序。
4. 用时序图串起 Future、事件、IPC 命令和 TUI。
5. 演示普通允许、拒绝、always allow 后的越界再询问。
6. 最后讨论重试的副作用、三类超时和 Windows 环境问题。

---

如果这份笔记用于自己的项目，请优先带走三个原则：**校验在审批之前，强制安全规则在缓存之前，自动重试必须考虑副作用。**
