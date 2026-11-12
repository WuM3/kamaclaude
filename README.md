# KamaClaude S7 · Skills · Subagents · MCP

> 从一个 Agent 包办所有任务，走向可复用的工作流、明确的角色分工和可扩展的外部工具。

核对日期：2026-11-08。以下以当前 `stage/s7` 的源码及工作区改动为准；后台查询等待、子任务独立时限、文件分页和步数用尽后的总结已按本次运行排查补齐。

[![Stage](https://img.shields.io/badge/Stage-S7-2563eb)](#)
![Python](https://img.shields.io/badge/Python-3.12-3776ab)
![Asyncio](https://img.shields.io/badge/Async-asyncio-16803c)
![MCP](https://img.shields.io/badge/Tools-MCP-7c3aed)

---

## 架构总览

```mermaid
flowchart TD
    U["👤 用户"] --> S["SessionManager"]
    S --> SL["SkillLoader<br/>解析 .kama/skills/*.md"]
    SL -->|"/review"| SR["直接 AgentRunner"]
    SL -->|"/orchestrate"| SO["协调者 AgentRunner"]
    SO --> SPAWN["spawn_agent 工具"]
    SPAWN --> PL["planner 子 Agent"]
    SPAWN --> EX["executor 子 Agent"]
    SPAWN --> RV["reviewer 子 Agent"]
    PL --> BC["子 EventBus → 父 EventBus 桥接"]
    EX --> BC
    RV --> BC
    BC --> TUI["🖥️ TUI 实时进度"]
    
    subgraph MCP["MCP 工具层"]
        MM["McpServerManager<br/>启动 & tools/list"]
        MC["McpClient<br/>JSON-RPC"]
        MT["McpTool<br/>→ BaseTool 适配"]
        MM --> MC --> MT
    end
    
    SR --> MT
    SO --> MT
    
    classDef user fill:#fef3c7,stroke:#d97706,color:#78350f;
    classDef core fill:#eff6ff,stroke:#2563eb,color:#172554;
    classDef sub fill:#f0fdf4,stroke:#16a34a,color:#14532d;
    classDef mcp fill:#faf5ff,stroke:#9333ea,color:#4c1d95;
    class U user;
    class S,SL,SR,SO,SPAWN core;
    class PL,EX,RV,BC,TUI sub;
    class MM,MC,MT mcp;
```

MCP 箭头表示“发现后仍需白名单允许”的候选路径；内建 `/review`、`/orchestrate` 默认均不开放 MCP 工具。

## 三大能力

| 能力 | 组成 | 解决的问题 |
|------|------|-----------|
| **Skill** | Markdown frontmatter + 提示词模板 + 工具白名单 | 把审查、编排等常用流程封装成斜杠命令 |
| **Subagent** | 独立 ExecutionContext + 角色配置 + AgentLoop | 把明确的子任务交给专门角色 |
| **MCP** | 协议客户端 + BaseTool 适配器 | 使用外部服务器提供的工具 |

用白话说：Skill 是“保存好的任务说明和工具清单”；子 Agent 是“另开一份消息记录去完成子任务”；MCP 适配器把“别的程序提供的工具”接进现有调用流程。子 Agent 仍在同一个 Core 进程里运行。

## Skill 文件结构

```markdown
---
name: orchestrate
description: 使用规划、执行、审查流程完成复杂任务
allowed_tools:
  - spawn_agent
  - agent_result
  - task_create
  - task_update
  - task_list
---
你是多 Agent 协调者，请完成以下目标：

$ARGUMENTS

请先派生 planner，再派生 executor，最后派生 reviewer。
```

### Skill 查找顺序

```
项目本地 .kama/skills/     ← 最高优先级
    ↓ 未找到
用户全局 ~/.kama/skills/
    ↓ 未找到
内建 core/skills/builtin/  ← 兜底
```

支持 `<name>.md` 或 `<name>/SKILL.md` 两种命名。

内建命令有 `/review`（审查代码）、`/orchestrate`（安排角色分工）、`/init`（生成项目上下文文件）、`/summarize`（提炼会话要点并保存 notes）。`/summarize` 不等同于 S6 的 `/compact`，不会仅因调用这个 Skill 就替换会话历史。TUI 输入 `/` 可以查看命令补全。

参数会替换正文中的 `$ARGUMENTS`，展开后的正文参与本轮实际 system prompt；原始斜杠输入仍保存在会话历史中。正文引导模型选择工具，不是代码强制执行的阶段调度器。

## spawn_agent 参数

| 参数 | 作用 |
|------|------|
| `description` | 界面上显示的简短任务名称 |
| `prompt` | 子 Agent 所需的完整目标、背景、约束和交付要求 |
| `run_in_background` | 是否启动后立即返回，让任务后台运行 |
| `subagent_type` | 选择角色配置：planner / executor / reviewer |

### 隔离与共享

| 独立拥有 | 仍然共享 |
|---------|---------|
| messages、运行状态和结果 | provider 客户端实例 |
| 工具注册表（按角色重建） | 权限管理器、session ID |
| 子 run 日志与任务文件 | 当前工作目录和文件系统 |

> **子 Agent 不会自动继承父会话的 notes、项目上下文和历史。** prompt 必须自包含。

## 角色配置：planner · executor · reviewer

```mermaid
flowchart LR
    P["协调者<br/>无文件工具"] -->|"1. spawn_agent"| A["planner<br/>read_file ✅<br/>write_file ❌"]
    A -->|"计划"| P
    P -->|"2. spawn_agent，带上计划"| B["executor<br/>read_file ✅<br/>write_file ✅"]
    B -->|"执行结果"| P
    P -->|"3. spawn_agent，带上目标和结果"| C["reviewer<br/>read_file ✅<br/>write_file ❌"]
    C -->|"审查结论"| P
    
    style A fill:#dbeafe,stroke:#2563eb
    style B fill:#dcfce7,stroke:#16a34a
    style C fill:#fee2e2,stroke:#dc2626
```

三位角色均由父协调者创建；不是 planner 创建 executor、executor 再创建 reviewer。上述顺序由内建 Skill 的提示词要求，是否照做仍取决于模型响应。

| 角色 | 职责 | 内建白名单 |
|------|------|-----------|
| planner | 制定计划和成功标准 | `read_file` `list_dir` `task_create` `task_update` |
| executor | 按计划执行并报告产出 | `bash` `read_file` `write_file` `list_dir` `task_update` `task_list` |
| reviewer | 检查实际产出和遗漏 | `read_file` `list_dir` `bash` |

> ⚠️ reviewer 虽然提示词要求只读，但它仍拥有 `bash`。shell 命令可以修改文件，"只读角色"不是操作系统级保证。

## 事件桥与 TUI

子 Agent 有独立 EventBus，通过桥接函数转发到父 bus：

```python
async def _bridge(event):
    await self._parent_bus.publish(event)

child_bus.subscribe(_bridge)
```

```mermaid
sequenceDiagram
    participant P as 父 Agent
    participant SA as SpawnAgent
    participant C as 子 AgentLoop
    participant B as 父 EventBus
    participant T as TUI
    P->>SA: spawn_agent(prompt, role)
    SA->>B: subagent.started
    B-->>T: 显示子任务开始（缩进）
    SA->>C: 运行独立 Context
    loop 模型调用与工具执行
        C->>B: child_bus 经 bridge 转发事件
        B-->>T: token 与工具进度
    end
    C-->>SA: Context 保存最终结果
    SA->>B: subagent.finished
    B-->>T: 显示子任务结束
    SA-->>P: 前台模式返回 ToolResult
```

## 后台任务生命周期

```mermaid
flowchart TD
    A["create_task 启动协程"] --> B["登记 run_id → Task + Context"]
    B --> C["父 Agent 获得 run_id"]
    B --> D["后台 AgentLoop 持续运行"]
    D --> E["更新 Context 状态和结果"]
    C --> F["agent_result 查询"]
    F --> W["Core 内等待，默认最多 60 秒"]
    W --> G{"Task 已结束？"}
    G -- 否 --> H["返回 still running"]
    G -- 是 --> I["检查 cancelled + exception"]
    I --> J["检查 Context.status，再读取 result"]
    E -. 同一对象 .-> J
```

### 为什么同时保存 Task 和 ExecutionContext

| 对象 | 保存内容 | 查询用途 |
|------|---------|---------|
| `asyncio.Task[None]` | 协程执行状态 | 是否 done / cancelled / exception |
| `ExecutionContext` | Agent 业务状态 | result 文本、status、失败原因 |

`Task.result()` 正常返回 `None`，Agent 的业务结果在 `context.result` 中。

聊天模式的注册表由 Session 持有并传给每个新 Runner，因此同一 Session 的后续消息仍能查询旧后台任务。父 Run 正常结束时任务可继续；取消父 Run、关闭 Session、one-shot 退出或 Core 关闭会取消并等待相关任务。注册表仍只存在于内存中，重启不能恢复运行中的协程。

### 本次运行排查后的四项改进

| 问题 | 当前行为 |
|------|---------|
| 反复查询后台任务，消耗父 Agent 步数 | `agent_result` 默认在 Core 内等最多 60 秒；`wait_seconds=0` 才立即查询，单次最多 90 秒。等待到期或取消查询不会取消子任务 |
| 前台子任务被普通工具的 120 秒切断 | 前台、后台子 Loop 都有独立总时限，默认 600 秒，包含模型、工具、审批和收尾；外层 spawn 调用多留 10 秒写结束记录。普通工具仍默认 120 秒 |
| 文件后半截被截断，模型误以为读完了 | `read_file(path, offset=0, limit=3500)` 按字符分页，大文件返回 `next_offset` 与 `eof`；每页总输出适配当前截断阈值，短文件仍直接返回正文 |
| 用尽步数后没有可用报告 | 提前提醒剩余步数；耗尽正常工作步数后，最多再请求一次无工具总结，默认限时 60 秒。保存部分结论，状态仍是 `failed / exceeded_max_steps` |

例如第一页显示 `[read_file offset=0 next_offset=3500 eof=false]`，下一次就用 `offset=3500` 继续。位置按 Python 字符串中的字符计算，例如 `甲` 与 `🙂` 各占一个位置。`eof=false` 表示还没读完。分段读取没有原来的 512 KiB 总读取上限；S6 对其他过长工具结果的截断继续生效。

步数配置仍表示工作轮数：`max_steps=20` 最多执行 20 轮正常模型决策，耗尽后至多再有 1 次总结请求；最后一轮直接正常回答仍算成功。总结只整理已有证据，不执行新工具，也不保证未完成目标因此达成。内建编排提示词同时缩短默认计划，并建议有依赖的阶段前台等待。

可在项目 `.kama/config.toml` 或用户 `~/.kama/config.toml` 配置：

```toml
[agent]
max_steps = 20
finalize_timeout_s = 60

[subagent]
run_timeout_s = 600
result_wait_s = 60
```

环境变量覆盖项分别为 `KAMA_MAX_STEPS`、`KAMA_FINALIZE_TIMEOUT_S`、`KAMA_SUBAGENT_TIMEOUT_S` 和 `KAMA_AGENT_RESULT_WAIT_S`。两个执行时限必须大于 0，默认查询等待可设为 0～90 秒。修改后重启 Core。子任务总时限先耗尽时直接以 `timeout` 结束，不再启动额外总结。

## MCP 四层架构

```mermaid
flowchart LR
    A["AgentLoop"] --> B["invoke_tool<br/>权限·超时·事件"]
    B --> C["McpTool<br/>本地工具适配器"]
    C --> D["McpClient<br/>JSON-RPC"]
    D --> E["外部 MCP Server"]
    M["McpServerManager<br/>启动·发现·生命周期"] -. tools/list .-> C
    
    classDef core fill:#eff6ff,stroke:#2563eb;
    classDef adapt fill:#faf5ff,stroke:#9333ea;
    classDef remote fill:#f0fdf4,stroke:#16a34a;
    class A,B core;
    class C,D,M adapt;
    class E remote;
```

### 本地名称 vs 远端名称

```python
self.name = f"{server_name}__{tool_def.name}"
# 例如：filesystem__read_file

async def invoke(self, params):
    content = await self._client.call_tool(
        self._tool_def.name,  # 远端仍叫 read_file
        dict(params)
    )
```

### 三种传输方式

| 方式 | 适用场景 | 课程版本 |
|------|---------|---------|
| **stdio** | 客户端管理本地工具进程 | ✅ 已实现（标准传输） |
| **自定义裸 TCP** | 两端约定换行 JSON 的专用服务 | ✅ 已实现（非 HTTP） |
| **Streamable HTTP** | 独立部署的远程 MCP 服务 | ❌ 未实现 |

## 关键组件

| 文件 | 职责 |
|------|------|
| `core/session/manager.py` | 命令解析、Skill 配置传递、runner 创建 |
| `core/skills/loader.py` | 文件查找、frontmatter、参数替换 |
| `core/runner.py` | 白名单过滤、依赖组装、接收 Session 后台注册表 |
| `core/agents/loader.py` | 角色配置加载 |
| `core/agents/builtin/` | planner / executor / reviewer 内建定义 |
| `core/subagent/tool.py` | spawn_agent 工具实现 |
| `core/subagent/registry.py` | BackgroundTaskRegistry — run_id → Task + Context |
| `core/loop.py` | 模型与工具循环、剩余步数提醒、耗尽后的无工具总结 |
| `core/tools/builtin/read_file.py` | 文件分页、安全路径检查、按截断阈值控制页长 |
| `core/config.py` | 子任务总时限、查询等待与收尾时限配置 |
| `core/mcp/client.py` | MCP JSON-RPC 协议交互 |
| `core/mcp/server.py` | 连接管理与工具发现 |
| `core/mcp/tool.py` | McpTool → BaseTool 适配器 |

## 已知边界

| 边界 | 影响 |
|------|------|
| 空白名单的语义 | `[]` 和 `None` 都不额外限制候选工具；内建 `/review` 和 `/orchestrate` 均有明确白名单 |
| reviewer 拥有 `bash` | "只读角色"不是完整操作系统级只读保证 |
| TaskManager ≠ BackgroundTaskRegistry | planner 创建的 `task_create` 记录 ≠ 启动子 Agent |
| 后台任务只保存在内存 | 同一 Session 可跨轮查询，默认 600 秒总时限；没有重启恢复、同级并发上限或结果自动清理 |
| 角色 `model` 字段未使用 | SpawnAgent 仍复用父 provider，不自动切模型 |
| McpTool 的 `params_model = None` | 远端 JSON Schema 未变成本地 Pydantic 校验 |
| MCP 的支持范围 | 已识别 `result.isError` 并支持工具分页发现；仍未实现 Streamable HTTP 和完整多模态结果保留 |
| MCP 协议版本 | 当前初始化只接受 `2024-11-05`，不能保证兼容任意最新服务器 |

发现到的 MCP 工具也会传给子 Agent，但必须在相应角色白名单中获准。内建三个角色和 `/orchestrate` 默认没有加入这些外部工具名。

## 验证步骤

1. **启动程序**：两个 PowerShell 终端都从项目根目录激活 `.venv`，再分别运行下面的命令。
2. **验证 Skill**：在 TUI 输入 `/review src/kama_claude/core/loop.py`
3. **验证子 Agent**：输入 `/orchestrate 对 src/kama_claude/core/runner.py 做重构风险分析，不修改任何文件`
4. **验证 MCP**：配置 stdio 类型的 filesystem server，请求读取测试文件

终端一保持 Core 运行：

```powershell
.\.venv\Scripts\Activate.ps1
python -m kama_claude.core
```

终端二启动 TUI：

```powershell
.\.venv\Scripts\Activate.ps1
python -m kama_claude.tui
```

需先配置模型凭据。以上任务是使用真实 Provider 的手动观察步骤，本次源码核对未发起真实模型请求，也未安装或调用官方 MCP 文件服务器。退出 TUI 用 `Ctrl+Q`，停止 Core 用其终端中的 `Ctrl+C`。

## 深度指南

> 完整的设计说明、代码片段、排查案例与验收清单请阅读 → [`docs/S7-Skills-Subagents.md`](docs/S7-Skills-Subagents.md)

---

## 分支导航

| 分支 | 主题 |
|------|------|
| `stage/s1` | AgentLoop + EventBus + Run 闭环 |
| `stage/s2` | daemon + IPC + 多客户端 |
| `stage/s3` | 自主规划 + Trace + 八工具体系 |
| `stage/s4` | Session 会话 + thread.jsonl + TUI |
| `stage/s5` | 工具安全锁（Pydantic/审批/缓存/退避） |
| `stage/s6` | 上下文治理（三层 context / compact） |
| **`stage/s7`** | **← 你在这里** |
| `s8` ⭐ | Windows 二次开发：SQLite 持久化 |
| `s9` ⭐ | Windows 二次开发：统一摘要系统 |

表中 `s8`、`s9` 是原资料列出的他人改造主题，不代表当前仓库已经实现或确定要实施的后续阶段。
