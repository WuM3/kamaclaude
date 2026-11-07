# KamaClaude S6 · 上下文治理

> 给模型保留必要背景，少发冗长工具输出，历史太长时整理成摘要，再接着完成任务。

[![Stage](https://img.shields.io/badge/Stage-S6-2563eb)](#)
![Python](https://img.shields.io/badge/Python-3.12-3776ab)
![Storage](https://img.shields.io/badge/Storage-JSONL%20%2B%20Markdown-7c3aed)
![TUI](https://img.shields.io/badge/TUI-Textual-0f766e)

---

## 架构总览

```mermaid
flowchart TD
    BG["🧠 三层背景<br/>global / project / notes"] --> SYS["system prompt"]
    DISK[("💾 thread.jsonl<br/>磁盘会话历史")] --> READ["读取历史<br/>跳过未配对的工具交互<br/>保留原始输出"]
    READ --> MSG["当前 run 的 messages"]
    SYS --> LLM["provider.chat"]
    MSG --> VIEW["每次模型请求前<br/>截断长工具结果的副本"]
    VIEW --> LLM
    LLM --> EVT["llm.usage 事件"]
    EVT --> UI["📊 TUI 显示水位"]
    LLM --> LOOP["AgentLoop<br/>读取 response.usage<br/>执行工具后判断压缩"]
    LOOP -->|"context_pct ≥ threshold"| COMPACT["Compactor<br/>生成交接摘要"]
    COMPACT -->|"替换内存历史"| MSG
    COMPACT --> DONE["context.compacted 事件"]
    DONE --> UI

    classDef memory fill:#eff6ff,stroke:#2563eb,color:#172554;
    classDef action fill:#fff7ed,stroke:#ea580c,color:#431407;
    classDef display fill:#f0fdf4,stroke:#16a34a,color:#14532d;
    class BG,SYS,DISK,READ,MSG memory;
    class LLM,LOOP,COMPACT action;
    class EVT,UI,DONE display;
```

## 核心机制

### 三层 context：稳定背景进入 system prompt

| 层级 | 默认路径 | 维护方式 |
|------|----------|----------|
| Global | `~/.kama/context.md` | 用户编辑 — 长期偏好 |
| Project | `<project>/.kama/context.md` | 用户编辑 — 项目约定 |
| Session | `~/.kama/sessions/<sid>/notes.md` | Agent 通过 `note_save` 保存 |

> 三层背景**不追加到对话历史**，而是拼进 system prompt。下一轮用户只说"补一下测试"，模型仍能从背景中找到测试目录。

### tool_result 截断：只改内存，不改磁盘

```python
TOOL_RESULT_LIMIT = 8_000   # 超过此长度才截断
TOOL_RESULT_KEEP  = 4_000   # 保留前 4,000 字符
```

- `AgentLoop` 每次正常模型请求前调用 `truncate_tool_results()`，当前 Run 新产生的工具结果也会处理
- 摘要请求同样先截断工具结果；`tool_result_limit/keep` 已从运行配置传入调用点
- 截断作用于深拷贝后的模型输入，内存原消息及磁盘记录保留工具实际返回的内容
- 磁盘上的 `thread.jsonl` **保留原始长输出**
- 截断的是字符数（`len(text)`），不是 token 数

### context_pct：水位可见

```python
context_pct = min(1.0, max(0.0, usage.input_tokens / context_window))
```

- 取值范围 `[0.0, 1.0]`，0.80 表示 80%
- 一次模型响应完成后发布 `llm.usage`，TUI 显示 `tokens in=X out=Y cache=Z ctx:XX.X%`
- 这是上一次请求的输入占用参考值；本步随后追加的工具结果尚未计入

### 自动 compact：当前 run 内续航

| 条件 | 说明 |
|------|------|
| `auto_threshold > 0` | 默认关闭，需配置 `[compaction] auto_threshold = 0.80` |
| `response.stop_reason == "tool_use"` | 工具循环仍在继续 |
| `context_pct ≥ threshold` | 水位达到阈值 |
| `not context.is_done()` | run 尚未结束 |

**关键时机**：在本步 `tool_use` → `tool_result` 都完成**之后**才检查。这样摘要能包含刚产生的工具结果。

### 自动 vs 手动 compact

| 对比项 | 自动 compact | 手动 compact (`/compact`) |
|--------|-------------|--------------------------|
| 触发方式 | 水位达标 | 用户在 TUI 输入 `/compact`（精确匹配） |
| 摘要来源 | 当前 run 的内存消息 | 读取并清理未配对工具交互后的会话历史 |
| 更新位置 | 当前 `context.messages`（内存） | 磁盘 `thread.jsonl`，下次读取生效 |
| 改写既有 thread | ❌ 不直接改写 | ✅ 备份为 `thread_<时间>.jsonl.bak`，写摘要版 |
| 另存摘要文件 | 尝试写 `summary_<时间>.md` | 不单独写摘要 Markdown，正文保存在新 thread |
| 发布事件 | `context.compacted` | TUI 显示成功提示 |

### auto compact 执行时序

```mermaid
sequenceDiagram
    participant L as AgentLoop
    participant P as Provider
    participant T as Tools
    participant C as Compactor
    participant U as TUI

    L->>P: chat(messages, system, tools)
    P-->>U: llm.usage 经事件总线转发
    P-->>L: response 与 usage
    L->>L: 追加 assistant 消息
    L->>T: 执行本步 tool_use
    T-->>L: tool_result
    L->>L: 追加工具结果，检查终止条件
    opt 仍需继续，且满足自动压缩条件
        L->>C: compact(context, provider)
        C->>P: 摘要请求（无工具）
        P-->>C: 摘要
        C->>C: 替换内存历史，尝试保存摘要
        C-->>U: context.compacted 经事件总线转发
    end
    L->>P: 下一步使用当前 messages
```

## 关键组件

| 文件 | 职责 |
|------|------|
| `core/memory/loader.py` | `load_context_file()` — 加载三层 Markdown 背景 |
| `core/context.py` | `ExecutionContext`、`system_prompt()`、消息追加 |
| `core/runner.py` | 恢复历史与背景，创建 Compactor，把新增消息写入函数交给 Loop |
| `core/compact/budget.py` | `truncate_tool_results()` — 字符截断 |
| `core/compact/compactor.py` | 摘要 prompt、文本转换、压缩结果与副作用 |
| `core/llm/provider.py` | usage、窗口映射、事件发布与响应返回 |
| `core/loop.py` | 工具执行顺序与自动压缩触发 |
| `core/session/store.py` | `read_messages()`、`write_compacted()` |
| `core/session/manager.py` | 会话锁、手动 compact |
| `tui/app.py` | 输入解析、水位显示、`/compact` 精确匹配 |

## 已知边界

以下旧说明中的问题，当前工作区已经处理：

| 原问题 | 当前行为 |
|------|----------|
| 截断配置没有接入 | 正常请求和摘要请求均使用配置中的 limit/keep |
| 当前 run 新输出未截断 | 每次正常模型请求前统一处理工具结果副本 |
| 压缩后固定下标失效，可能漏存消息 | Loop 在 assistant/工具结果形成时增量写入，不依赖结束时切片 |
| 摘要可能更长、备份后直接写 thread | 拒绝不完整或不更短的摘要；手动写回使用临时文件、备份和原子替换 |

| 边界 | 影响 |
|------|------|
| 只保留输出开头 | 可能遗漏末尾错误或测试结论 |
| 水位公式只用 `input_tokens` | 缓存 token 未计入分子，可能低估 |
| 摘要收益按字符长度检查 | 不等于精确节省了多少 token，也不保证所有事实都保留下来 |
| 自动压缩不改写既有 thread | 当前 Run 能继续使用摘要，下一轮仍会读取磁盘原历史 |

## 验证步骤

1. **准备背景**：在项目根目录创建 `.kama/context.md`
2. **启动程序**：两个 PowerShell 终端分别进入项目根目录并执行 `.\.venv\Scripts\Activate.ps1`；终端 1 执行 `python -m kama_claude.core`，终端 2 执行 `python -m kama_claude.tui`。需要可用的模型配置与 `ANTHROPIC_API_KEY`；TUI 用 Ctrl+Q 退出，Core 用 Ctrl+C 停止
3. **验证背景生效**：让 Agent 只凭 system prompt 回答测试目录位置
4. **制造长输出**：让 Agent 读取大文件，观察水位变化
5. **手动压缩**：在 TUI **单独输入** `/compact`（不带参数）
6. **检查结果**：确认 `thread.jsonl.bak` 备份存在，新 thread 为两条摘要消息

## 深度指南

> 完整的设计说明、代码片段、工程边界与排查案例请阅读 → [`docs/S6-Compact.md`](docs/S6-Compact.md)

> 合并多轮追问的学习记录 → [`docs/S6-问答回顾.md`](docs/S6-问答回顾.md)，涵盖截断实例、水位、Session/Run、创建会话请求与摘要文件用途。

---

## 分支导航

| 分支 | 主题 |
|------|------|
| `stage/s1` | AgentLoop + EventBus + Run 闭环 |
| `stage/s2` | daemon + IPC + 多客户端 |
| `stage/s3` | 自主规划 + Trace + 八工具体系 |
| `stage/s4` | Session 会话 + thread.jsonl + TUI |
| `stage/s5` | 工具安全锁（Pydantic/审批/缓存/退避） |
| **`stage/s6`** | **← 你在这里** |
| `stage/s7` | Skills / subagent / MCP |
| `s8` ⭐ | Windows 二次开发：SQLite 持久化 |
| `s9` ⭐ | Windows 二次开发：统一摘要系统 |

S7/S8/S9 的主题沿用原资料，本次没有核实这些分支的实现，不作为当前项目的后续计划承诺。
