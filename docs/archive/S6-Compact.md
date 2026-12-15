# KamaClaude S6：让上下文可控、可压缩、可续航

> 从完整回放到上下文治理：读懂三层记忆、工具结果截断、上下文水位，以及自动与手动 compact 的执行边界。

[![Stage](https://img.shields.io/badge/Stage-S6-2563eb)](#)
![Python](https://img.shields.io/badge/Python-3.12-3776ab)
![Storage](https://img.shields.io/badge/Storage-JSONL%20%2B%20Markdown-7c3aed)
![TUI](https://img.shields.io/badge/TUI-Textual-0f766e)

这是一份可以用于自学、源码导读和技术分享的 S6 学习笔记。正文按课程的十个小节展开，同时提供执行流程图、关键代码说明、Windows 实操和常见问题排查。

读完之后，你应该能够解释：

- 为什么对话历史越来越长，工具输出尤其容易占满上下文？
- `context.md`、`notes.md`、`thread.jsonl` 和 `summary_*.md` 分别有什么用途？
- 工具结果截断与 LLM 摘要压缩有什么区别？
- 自动 compact 为什么只能帮助当前 run，手动 compact 又会改变什么？
- 为什么输入 `/compact 保留当前任务目标……` 后，水位反而可能升高？

> [!NOTE]
> **核对基准**：2026-11-07，`stage/s6` 当前工作区，包含 HEAD `9c3f031` 之后已有的未提交改动。以当前源码为准；旧版中截断配置未接入、压缩后漏存消息、摘要可能更长等描述已就地修正。代码片段为教学节选，省略部分导入和日志。本文的操作步骤及示例输出是预期流程，本次没有调用真实模型执行演示。

## 目录

- [先建立整体认识](#overview)
- [1. 本阶段要做什么](#stage-goal)
- [2. 三层 context：把稳定背景放进 system prompt](#layered-context)
- [3. tool_result 截断：只改内存，不改历史](#truncate)
- [4. context_pct：先让水位可见](#usage)
- [5. 自动 compact：当前 run 内续航](#auto-compact)
- [6. Compactor：把历史压成交接摘要](#compactor)
- [7. 手动 compact：持久化改写 thread](#manual-compact)
- [8. TUI：把上下文水位显示出来](#tui)
- [9. 验证：从项目背景到手动压缩](#verification)
- [10. 小结与展望](#next)
- [常见问题与排查](#faq)
- [工程边界与改进方向](#engineering)
- [学习验收清单](#checklist)
- [源码导航与参考](#source-map)

**阅读路线**：首次学习按正文顺序阅读；想先跑通效果，可以跳到[验证步骤](#verification)；遇到水位升高、命令无效或审批卡住，可以先查[常见问题](#faq)。

---

<a id="overview"></a>

## 🧭 先建立整体认识

本章重点管理一次模型请求中的两类内容：**system 背景**与**messages 对话历史**。工具名称、说明和参数格式也会随请求发送。S6 组织背景、缩短长工具输出，再利用模型返回的 usage 决定是否压缩历史。

先把几个书面说法换成白话：

| 说法 | 在这里具体指什么 |
| --- | --- |
| 上下文治理 | 决定这一次要把哪些已有信息发给模型，避免每次都带一大堆重复输出 |
| 上下文窗口 | 一次模型请求能容纳的信息量上限；本项目用本地窗口表估算占用比例 |
| 截断 | 不请模型总结，直接只保留长工具输出的开头，再加一条省略提示 |
| compact / 交接摘要 | 额外请模型写一份“目标、已做什么、还要做什么”的说明，后面从这份说明接着做 |
| 当前 Run 续航 | 同一次用户任务还没结束，先缩短当前内存历史，再进入下一次模型调用 |

这里的 Runner、Loop、Compactor 和 Store 都在 Core 进程内配合；TUI 是另一个进程，模型服务则通过网络调用。类之间的函数调用不等于又启动了一个进程。

```mermaid
flowchart TD
    BG["三层背景<br/>global / project / notes"] --> SYS["system prompt"]
    DISK[("thread.jsonl<br/>磁盘会话历史")] --> READ["读取历史<br/>跳过未配对工具交互<br/>保留原始输出"]
    READ --> MSG["当前 run 的 messages"]
    SYS --> LLM["provider.chat"]
    MSG --> VIEW["每次请求前<br/>截断工具结果副本"]
    VIEW --> LLM
    LLM --> EVT["llm.usage 事件"]
    EVT --> UI["TUI 显示水位"]
    LLM --> LOOP["AgentLoop<br/>读取 response.usage<br/>执行工具后判断压缩"]
    LOOP -->|"满足自动压缩条件"| COMPACT["Compactor<br/>生成交接摘要"]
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

*图 1：S6 的上下文治理链。TUI 接收事件；AgentLoop 直接读取模型响应中的 usage，两条路径共享同一份用量事实。*

| 名称 | 生命周期与用途 |
| --- | --- |
| **Session** | 持续会话，包含多次用户输入和多个 run |
| **Run** | 一次用户任务的执行过程，内部可以多次调用模型与工具 |
| **Step** | run 中的一轮模型调用及其可能触发的工具执行 |
| **`context.messages`** | 当前 run 使用的内存消息列表 |
| **`thread.jsonl`** | 磁盘上保存的会话消息，每行一个 JSON 记录 |
| **system prompt** | 基础规则、全局背景、项目约定和会话笔记 |

先知道主线里每个接手者负责什么：

| 接手者 | 本例负责什么 |
| --- | --- |
| TUI | 收集用户输入，显示回复、水位和压缩结果 |
| SessionManager | 管理同一会话的执行顺序，先保存本次用户输入，再安排 Runner |
| AgentRunner | 读会话历史与背景，准备工具、Provider、Compactor，再启动 Loop |
| AgentLoop | 反复询问模型、执行工具，保存新消息，并判断是否自动压缩 |
| AnthropicProvider | 把请求发给模型服务，把完整响应和用量交回 Loop |
| Compactor | 另请模型写交接摘要，检查通过后由调用方决定替换哪里 |
| SessionStore | 读写 thread、notes 和备份文件，本身不推进模型任务 |

例如，在一个已经聊了很久的会话中输入“阅读 `docs/archive/S6-Compact.md`，说明 S6 新增了哪些功能”。下面是沿真实源码推导的路径，是否发出这个工具调用仍由模型决定：

负责会话的 Manager 先写入本次问题，再调用 Runner。负责准备本轮依赖的 Runner 读取历史和三层背景，创建 `ExecutionContext`，把 Provider、工具注册表、Compactor 和新消息保存回调交给 Loop。此时只是准备对象，尚未读文档或生成摘要。

负责推进任务的 Loop 把截断后的消息副本、system 和工具说明交给 Provider。Provider 等待模型服务返回；假设回复要求 `read_file`，Loop 先保存这条工具请求，再沿 S5 的 `invoke_tool()` 校验、审批、执行。工具结果回到 Loop 后加入上下文并写入 thread，下一次模型请求才会带上它。

假设已开启 80% 自动压缩，本次响应报告水位为 82%，而任务还没结束，Loop 此时才把包含工具结果的当前历史交给 Compactor。Compactor 截断材料中的长输出、请模型总结；摘要通过检查后，用两条摘要消息替换当前 `context.messages`，保存摘要副本并发事件。返回 Loop 后，仍由同一个循环进入下一次正常模型调用；system 背景、工具对象和当前 step 都还在。

本例磁盘 thread 中保留的是之前写入的原问题、工具请求和结果；内存中后续使用的是摘要。等 Run 完成后，用户在 TUI 单独输入 `/compact`，才会走另一条“锁住会话 → 读取磁盘历史 → 生成摘要 → 备份并改写 thread → 返回 TUI”的手动路径。

> [!IMPORTANT]
> **截断与自动 compact 不直接改写既有 thread；手动 compact 会备份并重写 thread。** 自动压缩还会尝试另存摘要文件，因此"只改内存"专指会话消息的替换位置，并不表示完全没有磁盘写入。

<a id="stage-goal"></a>

## 1. 🎯 本阶段要做什么

### 问题：完整回放带来连续性，也带来持续增长

S4 会在新一轮用户任务开始时读取会话历史。这样模型知道之前做过什么，也能保留 `tool_use` 与 `tool_result` 的对应关系。

但一个真实任务可能是：

```text
分析这个项目，跑测试，修复失败，再总结改动。
```

Agent 为此读取文件、执行测试、搜索代码。几万字符的测试输出进入历史后，后续请求会反复携带它，导致 token 成本、延迟和窗口压力增长。

S6 在完整回放基础上增加三道处理：

| 时机 | 能力 | 解决的问题 |
| --- | --- | --- |
| 每次请求模型前 | 截断超长工具结果副本 | 旧历史与本 Run 新输出都不必反复完整发送 |
| 模型响应后 | 发布上下文水位 | 让上下文使用情况可观察 |
| 达到阈值或用户主动请求时 | 生成交接摘要 | 缩短历史，支持继续执行 |

另外，三层 context 把稳定背景独立组织起来，避免用户每轮重复说明项目约定。

**依赖关系**：S4 提供 Session、thread 和 notes；S5 提供工具权限与失败处理；S2 的事件流负责把用量和状态送到界面。

<a id="layered-context"></a>

## 2. 🧠 三层 context：把稳定背景放进 system prompt

### 2.1 三层分别保存什么

| 层级 | 默认路径 | 典型内容 | 维护方式 |
| --- | --- | --- | --- |
| Global | `~/.kama/context.md` | 用户长期偏好、通用要求 | 用户编辑 |
| Project | `<project>/.kama/context.md` | 源码目录、测试目录、开发约定 | 用户编辑 |
| Session | `~/.kama/sessions/<sid>/notes.md` | 当前会话中值得保留的事实 | Agent 通过 `note_save` 保存 |

它们都是普通 Markdown 文件。这个阶段没有引入向量数据库或检索系统，读取时直接获取整个文件内容。

### 2.2 加载函数

```python
# core/memory/loader.py
def load_context_file(path: Path) -> str:
    p = path.expanduser()
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8").strip()
```

- `expanduser()` 将 `~` 展开为用户主目录。
- 文件不存在时返回空字符串，背景文件因此是可选项。
- `read_text()` 按 UTF-8 读取，`strip()` 去掉首尾空白。
- 这里只处理"文件不存在"，其他读取异常并没有统一转为空字符串。

### 2.3 Runner 分开读取历史与背景

```python
# core/runner.py，节选
if session is not None and store is not None:
    history = store.read_messages(
        session.id,
        limit=self._config.compaction.tool_result_limit,
        keep=self._config.compaction.tool_result_keep,
        truncate=False,
    )
    notes = store.read_notes(session.id)
else:
    history = []
    notes = ""

global_ctx = load_context_file(Path(
    os.environ.get("KAMA_GLOBAL_CONTEXT_FILE", "~/.kama/context.md")
))
project_ctx = load_context_file(Path(".kama/context.md"))

context = ExecutionContext(
    run_id=run_id,
    goal=goal,
    max_steps=self._config.agent.max_steps,
    prefill_messages=history,
    session_notes=notes,
    global_context=global_ctx,
    project_context=project_ctx,
)
```

有 Session 时，Manager 已先把本次用户问题写入 thread，Runner 读到的 `history` 已包含它。`truncate=False` 让本轮上下文保留工具原输出；真正发给模型前再构造截断副本。没有 Session 时，`ExecutionContext.__post_init__()` 用 `goal` 创建初始用户消息。

`prefill_messages` 用于初始化历史；另外三个 context 字段供 `system_prompt()` 拼接，形成下面的结构：

```text
基础 system prompt
  ├── Global Context：全局偏好
  ├── Project Context：项目约定
  └── Session Notes：会话重要事实

messages
  └── user / assistant / tool_use / tool_result 历史
```

背景没有作为新的用户消息追加到 thread。下一次用户只说"补一下相关测试"，模型仍能从背景中找到测试目录。

本轮开始时读一次背景与 notes，形成当前 Run 使用的内容；文件中途改变，不会自动刷新这个已创建的上下文。`KAMA_GLOBAL_CONTEXT_FILE` 可以覆盖全局背景文件位置。

> [!TIP]
> 如果当前项目根目录就是 `KamaClaude`，项目背景可以写 `Tests live in tests/`。不要机械复制成 `KamaClaude/tests/`，应让路径与实际工作目录一致。

### 2.4 三个需要分清的边界

1. **system 也占 token**：把背景放入 system 不会让它免费，也不会让它脱离上下文窗口。
2. **拼接顺序不是覆盖算法**：代码依次拼接 global、project、session，没有实现规则冲突的自动消解。
3. **相对路径取决于 core 工作目录**：当前实现读取 `Path(".kama/context.md")`，所以应从目标项目根目录启动 core；它不负责自动向上寻找仓库根目录。

<a id="truncate"></a>

## 3. ✂️ tool_result 截断：只改内存，不改历史

### 3.1 阈值的单位是字符

```python
TOOL_RESULT_LIMIT = 8_000
TOOL_RESULT_KEEP = 4_000
```

含义是：单个字符串形式的工具结果超过 8,000 字符时，保留前 4,000 字符，再追加省略提示。

| 原结果长度 | 处理结果 |
| --- | --- |
| 6,000 字符 | 原样保留 |
| 8,000 字符 | 原样保留，因为判断是 `>` |
| 12,000 字符 | 前 4,000 字符 + "省略 8,000 字符"的提示 |

**Python 的 `len(text)` 计算字符数，不等于 token 数，也不等于 UTF-8 字节数。** 输出还会包含提示语，所以处理后的长度不严格等于 4,000。

### 3.2 核心代码

```python
from copy import deepcopy


def truncate_tool_results(messages, limit=8_000, keep=4_000):
    if type(limit) is not int or type(keep) is not int or not (0 < keep <= limit):
        raise ValueError("tool_result_keep must be positive and <= tool_result_limit")
    result = []
    for msg in deepcopy(messages):
        if msg.get("role") != "user":
            result.append(msg)
            continue

        content = msg.get("content")
        if not isinstance(content, list):
            result.append(msg)
            continue

        new_blocks = []
        for block in content:
            if block.get("type") == "tool_result" and isinstance(block.get("content"), str):
                text = block["content"]
                if len(text) > limit:
                    omitted = len(text) - keep
                    block = dict(block)
                    block["content"] = (
                        text[:keep]
                        + f"\n[... {omitted} chars omitted. Full output in run events.]"
                    )
            new_blocks.append(block)
        result.append({**msg, "content": new_blocks})
    return result
```

沿着条件读这段代码：

1. 只检查 `role="user"` 的消息。
2. 只检查 `content` 为列表的消息。
3. 只处理类型为 `tool_result`、内容为字符串的 block。
4. 开始时深拷贝整个消息结构；超过阈值时替换副本中 block 的 `content`。
5. 返回新消息列表，调用方原消息与文件都不被这个函数改写。

### 3.3 工具结果为什么在 user 消息里

本项目采用的 Anthropic 消息结构是：

```text
assistant 消息
  └── tool_use：模型要求调用工具，带 id

user 消息
  └── tool_result：程序回传执行结果，带 tool_use_id
```

这里的 `user` 是协议角色，既可以承载人的输入，也可以承载工具结果。截断只替换结果文本，保留 `tool_use_id` 等字段。

### 3.4 为什么先清理未配对调用

```python
# SessionStore.read_messages() 末尾，truncate 默认为 True
clean = self._trim_orphan_tool_use(messages)
return truncate_tool_results(clean, limit=limit, keep=keep) if truncate else clean
```

先跳过未完整配对的整组工具交互及孤立结果，再按调用方需要缩短结果文本：前者让工具请求与结果能正确对上，后者减少文本长度。当前清理会检查整个读出列表，保留后续新问题；被跳过的原记录仍在磁盘。

> [!IMPORTANT]
> 截断是字符串处理，不调用 LLM，也不生成摘要。它保留既有磁盘原文，但会让模型暂时看不到被省略的部分。当前实现使用 `deepcopy(messages)`，返回副本的嵌套内容也与原消息隔离。

**当前调用位置**：Runner 与手动压缩路径用 `truncate=False` 读取经过配对清理的原历史。`AgentLoop.run()` 每次正常模型调用前，执行 `truncate_tool_results(context.messages, limit=..., keep=...)`；`Compactor.compact_messages()` 构造摘要请求前也截断一次。因此当前 Run 刚产生的长工具结果，同样会在下一次发送时处理，内存与 thread 中保留工具实际返回的内容。

**工程取舍**：只保留开头可能丢掉日志末尾的错误结论。保留头尾、分段摘要或按需读取完整事件记录，都是可以继续讨论的改进方向。

<a id="usage"></a>

## 4. 📊 context_pct：先让水位可见

### 4.1 计算方式

```python
context_pct = min(1.0, max(0.0, usage.input_tokens / _context_window(self._model)))
```

假设代码为某模型配置的窗口是 200,000 token，本次请求报告输入 160,000 token：

```text
160,000 / 200,000 = 0.80 → 界面显示 80.0%
```

`context_pct` 存的是比例，`0.80` 才是 80%，不是 `80`。

### 4.2 通过事件发送给 TUI

```python
await bus.publish(
    LlmUsageEvent(
        run_id=run_id,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_create,
        context_pct=context_pct,
        ts=_now(),
    )
)
```

| 字段 | 用途 |
| --- | --- |
| `run_id`、`ts` | 标识所属任务和时间 |
| `input_tokens`、`output_tokens` | 本次请求与响应的用量 |
| 两个 cache 字段 | 缓存读取与缓存创建用量 |
| `context_pct` | 按当前算法得到的水位 |

Provider 同时把这些数据放进返回值 `LlmResponse.usage`。因此：

- **TUI** 从 `llm.usage` 事件更新显示。
- **AgentLoop** 从 `response.usage.context_pct` 判断自动压缩。

### 4.3 水位能说明什么，不能说明什么

水位是上一次已完成调用的输入统计。随后新增的模型回答和工具结果，可能让下一次请求变得更长。

> [!WARNING]
> 当前公式仍只使用 `input_tokens`，没有把两个 cache 字段加入分子。如果使用的接口把缓存 token 单独计数，就可能低估完整输入长度。模型窗口来自本地映射，未知模型回退到 200,000；这只是代码采用的数值，不代表实际接入模型一定有这么大的窗口。比例被限制在 0～1，界面达到 100% 后也不能看出究竟超出了多少。

水位不能直接当作"整个 session 累计花费"，也不能保证下一次请求一定不会溢出。

<a id="auto-compact"></a>

## 5. 🔄 自动 compact：当前 run 内续航

### 5.1 判断条件

```python
if (
    not context.is_done()
    and response.stop_reason == "tool_use"
    and self._compactor is not None
    and self._compact_threshold > 0
    and response.usage is not None
    and response.usage.context_pct >= self._compact_threshold
):
    await self._compactor.compact(context, self._provider)
```

| 条件 | 为什么需要 |
| --- | --- |
| run 尚未结束 | 已结束的任务不需要为下一步压缩 |
| `stop_reason == "tool_use"` | 当前仍处于需要继续执行的工具循环 |
| 存在 compactor | 具备实际压缩能力 |
| 阈值大于 0 | 明确开启了自动压缩 |
| 有 usage 且达到阈值 | 有依据判断历史是否过长 |

### 5.2 时机：本步工具执行完成以后

```mermaid
sequenceDiagram
    participant L as AgentLoop
    participant P as Provider
    participant T as Tools
    participant C as Compactor
    participant U as TUI

    L->>P: chat(截断副本, system, tools)
    P-->>U: llm.usage 经 Bus 和 IPC 转发
    P-->>L: response 与 usage
    L->>L: 追加并保存 assistant 消息
    L->>T: 执行本步 tool_use
    T-->>L: tool_result
    L->>L: 追加并保存工具结果，检查终止条件
    opt 仍需继续，且满足自动压缩条件
        L->>C: compact(context, provider)
        C->>P: 摘要请求，不提供工具
        P-->>C: 摘要
        C->>C: 替换内存历史，尝试保存摘要
        C-->>U: context.compacted 经 Bus 和 IPC 转发
    end
    L->>P: 下一步使用当前 messages
```

*图 2：自动 compact 的时机。图中的摘要替换路径假定摘要生成成功；失败时保留原消息继续。*

图中合并了 `invoke_tool()` 内部的 S5 安全执行链和 Bus → Broadcaster → SocketClient 的事件转发；模型请求跨网络，TUI 通知跨 IPC，Loop 与 Compactor 的交接是 Core 内部的函数调用。

这样压缩能看到刚产生的工具结果，不会在本步 `tool_use` 与 `tool_result` 之间切断历史。

### 5.3 默认关闭，显式配置后开启

```python
@dataclass
class CompactionConfig:
    auto_threshold: float = 0.0
    tool_result_limit: int = 8_000
    tool_result_keep: int = 4_000
```

在实际使用的配置文件中加入或修改下面的配置，并重启 core：

```toml
[compaction]
auto_threshold = 0.80
tool_result_limit = 8000
tool_result_keep = 4000
```

默认配置路径为 `~/.kama/config.toml`；使用 `KAMA_CONFIG` 时以指定文件为准，环境变量也可能覆盖配置。已有 `[compaction]` 时编辑该表，不要重复声明。

默认关闭是因为摘要有损，且增加一次模型调用。80% 是一个启发式触发点：用于判断的水位来自刚完成的模型请求，尚未重新计量本步追加的工具结果，因此不能保证还剩多少空间。很大的工具输出仍可能让摘要请求或下一次正常请求超限。

> [!NOTE]
> 当前配置已经接入正常请求及摘要请求。环境变量 `KAMA_COMPACT_THRESHOLD`、`KAMA_COMPACT_TOOL_LIMIT`、`KAMA_COMPACT_TOOL_KEEP` 可分别覆盖这三个值；`keep` 与 `limit` 必须满足 `0 < keep <= limit`。比如设置 limit=10000、keep=3000，就是超过 10000 字符才缩短，缩短时保留开头 3000 字符。

<a id="compactor"></a>

## 6. 📝 Compactor：把历史压成交接摘要

### 6.1 两个方法承担不同职责

```python
compactor = Compactor(
    bus, session_dir, session_id_str,
    tool_result_limit=8000, tool_result_keep=4000,
)
```

`bus` 用于发布事件，`session_dir` 用于保存摘要，`session_id_str` 用于关联会话。无 session 时，Runner 使用当前 run 目录保存摘要。

| 方法 | 主要职责 |
| --- | --- |
| `compact_messages(messages, provider, focus)` | 把输入历史转换成摘要结果，不替换调用方的消息列表 |
| `compact(context, provider, focus)` | 调用前者；成功后替换内存历史、保存摘要并发布事件 |

### 6.2 摘要为什么必须包含六部分

摘要的目标是让后续执行能够接上任务，因此要求明确保留：

| 摘要部分 | 需要交接的信息 | 示例 |
| --- | --- | --- |
| Original Goal | 原始目标 | 修复登录校验并补测试 |
| Completed Steps | 已完成步骤 | 已定位校验分支，已修改输入检查 |
| Key Constraints & Discoveries | 约束与发现 | 不改公开 API；问题只在空输入出现 |
| Current File State | 当前文件状态 | 哪些文件已改、修改了什么 |
| Remaining TODOs | 剩余工作 | 补边界测试，运行相关用例 |
| Critical Data | 必须准确保留的值 | 精确错误信息、配置键、关联 ID |

"修了一些代码，还要继续测试"不足以交接任务；文件路径、命令、结果和下一步应尽量具体。

### 6.3 摘要请求怎样构造

本地实现先截断历史副本中的长工具结果，再用 `_messages_to_text()` 把历史转成带角色和工具标签的文本，拼入摘要要求。非空 `focus` 会作为额外关注点追加到摘要 prompt。白话说，就是把聊天、调用过什么工具和工具结果整理成一份材料，再请模型写交接说明。

```python
response = await provider.chat(
    messages=compress_request,
    tool_schemas=[],
    bus=silent_bus,
    run_id="compact",
    step=0,
    system="You are a helpful assistant that summarizes conversations.",
)
```

- `tool_schemas=[]`：这次调用只做摘要，不给模型提供工具。
- `silent_bus`：用独立事件总线，不把摘要 token 流当作普通任务输出广播。
- `run_id="compact"`、`step=0`：为这次辅助调用提供标识。

"静默"不代表没有模型成本；摘要调用仍然会消耗时间和 token。

### 6.4 成功后替换什么

```python
context.messages = [
    {"role": "user", "content": result.summary_text},
    {
        "role": "assistant",
        "content": "Understood, I'll continue from this summary.",
    },
]
self._write_summary(result.summary_text)
await self._bus.publish(ContextCompactedEvent(...))
```

第一条保存摘要，第二条是程序构造的确认消息，并没有额外调用模型来生成这句确认。

```text
压缩前：user → assistant/tool_use → user/tool_result → ……
压缩后：user/交接摘要 → assistant/确认
```

替换只作用于 `messages`。`step`、任务状态和三层背景字段没有被重置；system prompt 仍会在后续调用中使用。

`summary_<时间>.md` 是便于检查的摘要副本。它不会自动变成 `notes.md`，也没有作为第四层背景被自动加载。

### 6.5 失败与收益边界

Provider 抛异常，或返回空白、未结束、仍要求调用工具的摘要时，`compact_messages()` 返回 `None`。程序还比较文本长度：把摘要及固定确认消息转换成文本后，必须比这次用于摘要的历史文本更短，否则同样返回 `None`。自动路径保留原消息继续；手动路径向客户端返回压缩失败或没有收益。

原历史 token 使用下面的粗略估算：

```python
original_estimate = sum(
    len(str(m.get("content", ""))) for m in messages
) // 4
```

摘要长度优先使用 `response.usage.output_tokens`，没有 usage 时才用字符数除以 4。这两个数字的统计口径并不完全一致。

> [!WARNING]
> 当前已拒绝不更短的摘要，但比较的是字符长度，不是精确 token 数。六段结构仍只是提示词要求，代码没有逐段校验。成功只代表摘要通过当前检查，不保证所有关键事实完整保留；界面的 `saved≈` 也只是估计值。

<a id="manual-compact"></a>

## 7. 💾 手动 compact：持久化改写 thread

### 7.1 IPC 命令

```python
class SessionCompactCommand(ProtocolModel):
    type: Literal["session.compact"] = "session.compact"
    session_id: str
    focus: str = ""
```

`type` 固定命令类型，`session_id` 指定会话，`focus` 提供额外摘要重点。后端能接收 `focus`，并不代表每个前端都实现了相应输入语法。

### 7.2 会话锁与写回

SessionManager 发现会话锁已被占用时返回 `session busy`。这把锁的意思是：同一会话在做任务或整理历史时，其他操作不能插进来读写一半的状态。取得锁后，整个“读历史 → 等模型摘要 → 备份并写回”都持有它；其他会话使用自己的锁。

```python
# provider 由注入对象或 provider_factory 提供；正常 Core 在这里才创建摘要客户端。
provider = self._provider
if provider is None and self._provider_factory is not None:
    provider = self._provider_factory()
if provider is None:
    raise HandlerError(-32020, "provider not available for compaction")

result = await compactor.compact_messages(messages, provider, focus=focus)
if result is None:
    raise HandlerError(-32021, "compaction failed or not beneficial")

self._store.write_compacted(sid, [
    {"role": "user", "content": result.summary_text},
    {
        "role": "assistant",
        "content": "Understood, I'll continue from this summary.",
    },
])
```

`messages` 由 `read_messages(..., truncate=False)` 读取；Compactor 在构造摘要请求时使用已配置的截断参数。成功后还更新会话的 `updated_at` 与 meta，再把 `summary_tokens`、`saved_tokens` 返回 TUI。

`write_compacted()` 的当前写法是：先把新内容完整写到同目录临时文件并刷新，复制原 thread 留作备份，再用 `os.replace()` 替换当前文件。“原子替换”的白话是：切换这一步让读者看到旧完整文件或新完整文件，避免先清空 thread 再写一半。它没有实现整个磁盘目录和 meta 的事务。备份名包含微秒与随机标识，连续压缩不会仅因同一秒发生而互相覆盖；失败时清理临时文件。

### 7.3 自动与手动的副作用

这里的“副作用”就是函数除了返回摘要，还具体改了哪些内存、文件，或发出了什么通知。

```mermaid
flowchart TD
    A["自动：阈值触发"] --> AC["Compactor.compact"]
    M["手动：session.compact"] --> SM["SessionManager.compact"]
    AC --> GEN["compact_messages<br/>生成摘要"]
    SM --> GEN
    GEN -->|"自动路径成功"| MEM["替换当前 context.messages"]
    MEM --> FILE["尝试保存 summary 文件<br/>发布 context.compacted"]
    GEN -->|"手动路径成功"| STORE["write_compacted"]
    STORE --> BAK["临时文件写完<br/>复制原 thread 备份<br/>原子替换为摘要版 thread"]
    BAK --> RESULT["返回命令结果<br/>TUI 直接显示成功提示"]
```

*图 3：两条路径复用摘要生成，但写入位置与通知方式不同。图中仅展示成功路径。*

| 对比项 | 自动 compact | 手动 compact |
| --- | --- | --- |
| 发起位置 | AgentLoop | TUI → IPC → SessionManager |
| 摘要来源 | 当前 run 的内存消息 | 清理未配对工具交互后的会话历史 |
| 更新位置 | 当前 `context.messages` | 磁盘 `thread.jsonl`，下次读取生效 |
| 改写既有 thread | 不直接改写 | 是 |
| 备份旧 thread | 否 | `thread_<时间>.jsonl.bak` |
| 另存摘要文件 | 尝试写 `summary_<时间>.md` | 不单独写，摘要正文在新 thread 中 |
| 发布压缩事件 | `context.compacted` | 不发布该事件，TUI 根据命令结果展示 |
| 默认状态 | 关闭，需配置阈值 | 用户主动发起 |

> [!IMPORTANT]
> **在本文对应的 TUI 中，只输入 `/compact`。** 它使用 `content == "/compact"` 做精确匹配，并向后端发送空 `focus`。带说明文字的 `/compact 保留当前任务目标、已修改文件和剩余 TODO` 会被当成普通聊天消息。

旧 thread 的备份不是自动恢复流程。手动压缩后，后续 run 使用新的摘要历史；需要恢复时，应在停止相关写入后明确选择正确备份。

<a id="tui"></a>

## 8. 🖥️ TUI：把上下文水位显示出来

### 8.1 显示用量

```python
if t == "llm.usage":
    pct = float(event.get("context_pct") or 0.0)
    self._last_context_pct = pct
    ctx_bar = self._render_ctx_bar(pct)
```

上面是事件处理分支的节选。界面随后追加 input、output、cache 和进度条，例如：

```text
tokens in=160000 out=520 cache=0    ctx:80.0%
```

*数字仅用于说明显示格式，不是实际运行测量。*

其中 `cache` 只显示 `cache_read_input_tokens`；界面这一行没有单独展示 `cache_creation_input_tokens`。

当前进度条按水位改变样式：低于 70% 使用 `dim` 弱化显示，70% 起为黄色，85% 起为加粗红色。**显示阈值与自动压缩阈值是两套设置**；出现黄色或红色，并不意味着默认关闭的自动压缩已开启。

### 8.2 压缩后为什么会重置水位

自动路径收到 `context.compacted` 后，将 `_last_context_pct` 设为 `0.0` 并追加日志；手动路径则在命令成功返回后做类似处理。

```text
自动提示：Context compacted original≈... tokens → summary=... tokens
手动提示：Context compacted summary=... tokens saved≈... tokens
```

重置的是界面缓存状态，旧的日志行也不会因此成为新的测量结果。摘要、system prompt 和工具定义仍占上下文；下一次正常模型调用返回 usage 后，才有新的统计。

### 8.3 选择哪个客户端

| 能力 | 激活环境后 `kama chat` | 激活环境后 `python -m kama_claude.tui` |
| --- | --- | --- |
| 连接同一个 core | 支持 | 支持 |
| 普通聊天与工具调用 | 支持 | 支持 |
| S6 水位显示 | 未实现 | 支持 |
| 解析 `/compact` | 未实现 | 支持单独输入 |
| 工具审批 | `_send_turn()` 等待 Run 时也能读取并发送审批决定 | 独立审批 worker 保持界面响应 |

学习本章的水位和压缩功能，使用 TUI。更换客户端通常会创建另一个 session，不会自动接续原客户端刚才的历史。

<a id="verification"></a>

## 9. 🧪 验证：从项目背景到手动压缩

以下步骤是供学习者使用真实 Core、TUI 与 Provider 的操作说明，不代表本次已对真实模型会话执行过压缩。在包含 `pyproject.toml`、`src/`、`tests/` 的项目根目录操作，使用项目 `.venv`；模型配置与 `ANTHROPIC_API_KEY` 需要可用。程序会读取项目 `.env`，不要在日志或文档里粘贴密钥。

### 步骤 1：准备项目背景

**在操作系统终端中执行，不要输入到 Agent 的聊天框。** 两种 shell 的命令任选对应的一种。

**Windows PowerShell（先替换示例路径）：**

```powershell
Set-Location 'E:\Desktop\研究生文件\GitHub\KamaClaude'
New-Item -ItemType Directory -Path .kama -Force | Out-Null

if (-not (Test-Path -LiteralPath .kama/context.md)) {
@'
# Project Context

- Tests live in tests/
- Prefer focused unit tests for changed behavior.
'@ | Set-Content -LiteralPath .kama/context.md -Encoding utf8
}

Get-Content -LiteralPath .kama/context.md
```

**Bash / Git Bash / WSL（先替换示例路径）：**

```bash
cd /path/to/KamaClaude # 替换为当前 shell 可访问的源码根目录
mkdir -p .kama

if [ ! -e .kama/context.md ]; then
cat > .kama/context.md <<'EOF'
# Project Context

- Tests live in tests/
- Prefer focused unit tests for changed behavior.
EOF
fi

cat .kama/context.md
```

两段脚本都只在文件不存在时写入示例。若文件已有内容，请检查并编辑相关约定。PowerShell 的 `'@` 和这里 Bash 的 `EOF` 结束标记都应顶格写。

### 步骤 2：在两个终端中启动程序

两个 PowerShell 终端都要单独进入项目根目录、激活 `.venv`。终端 1 运行 Core，保持它监听请求：

```powershell
Set-Location 'E:\Desktop\研究生文件\GitHub\KamaClaude'
.\.venv\Scripts\Activate.ps1
# 如需体验自动压缩，可在启动前设置；不设置时默认关闭：
# $env:KAMA_COMPACT_THRESHOLD = '0.80'
python -m kama_claude.core
```

终端 2 运行 TUI，在它的输入框内聊天：

```powershell
Set-Location 'E:\Desktop\研究生文件\GitHub\KamaClaude'
.\.venv\Scripts\Activate.ps1
python -m kama_claude.tui
```

已有 core 运行时，先确认其工作目录与配置；不要再启动一个占用相同端口的 core。

预期终端 1 显示监听地址，终端 2 显示已连接状态和 Session ID。TUI 用 Ctrl+Q 退出，Core 用 Ctrl+C 停止。虚拟环境中的 `kama-core`、`kama-tui` 也指向相同项目入口。

### 步骤 3：在 TUI 中验证背景

```text
请复述已经提供的 Project Context 中有哪些项目约定。
不要调用工具搜索文件，也不要修改文件。
```

预期回答与步骤 1 读出的实际文件一致：当前仓库已有的约定是“新建文件放在 `./workspace`”；如果你使用了上面的测试目录示例，则应回答 `tests/` 等对应内容。回答正确是初步证据；更直接的证据是实际请求 Trace 的 `system` 字段中包含 Project Context。

### 步骤 4：读取一个较大的文件

```text
请使用 read_file 读取 docs/archive/S6-Compact.md，
说明文档前面列出的 S6 功能、目标和组件分工。不要修改文件。
```

观察 `tokens ... ctx:...%` 行。水位很低也正常，不需要达到 80% 才能手动压缩。

然后再发送一条追问：

```text
请简要概括刚才读到的 S6 新增功能。
```

当前实现每次正常模型请求前都会截断工具结果副本，同一 Run 内的下一步就可能生效；新 Run 会重新读取磁盘原历史，再按同样参数准备模型输入。仅看水位下降，不能证明发生了哪一种处理。

<details>
<summary>🔍 可选：用本次真实请求的 Trace 核对截断</summary>

开启 Trace 且 `include_llm_payload=true` 时，默认文件为 `~/.kama/traces/daemon.jsonl`，也可能被配置覆盖。按本次 Run ID 找到 `layer="llm"`、`kind="api_call"` 的记录，查看 `data.messages`：超过限制的工具结果应出现 `chars omitted`，`tool_use_id` 仍保留。

再对照当前 Session 的 `thread.jsonl` 或对应 `runs/<run_id>/events.jsonl`，检查工具实际返回的输出仍完整保留。前者证明“模型实际收到什么”，后者证明“磁盘保存了什么”；不能只看到工具完成日志就认定模型收到的是截断副本。

</details>

### 步骤 5：等待任务结束，执行手动压缩

在 TUI 中**单独**输入：

```text
/compact
```

有足够可整理的历史且摘要通过检查时，预期看到 `Context compacted` 成功提示。太短的历史、空摘要、未完成或不更短的摘要会提示 `compact error` 并保留原历史。此操作会改写当前 session 的 thread；选择用于学习的会话进行验证。等待期间输入框暂时禁用，命令结束后恢复，防止另一条消息插入正在整理的历史。

### 步骤 6：在终端检查对应 session

PowerShell 列出所有 session 的 thread 和备份：

```powershell
Get-ChildItem -Path "$env:USERPROFILE\.kama\sessions\sess-*\thread*"
```

Bash：

```bash
ls ~/.kama/sessions/sess-*/thread*
```

按 TUI 显示的 session ID 核对正确目录，不要拿其他会话以前的备份作为本次成功证据。

```text
~/.kama/sessions/<当前 sid>/
├── meta.json
├── thread.jsonl                    # 当前摘要历史；后续聊天会继续追加
├── thread_<时间>.jsonl.bak          # 手动压缩前的历史
├── notes.md                        # 调用 note_save 后才可能存在
├── summary_<时间>.md               # 自动压缩尝试保存，手动路径不单独写
└── runs/
    └── <run_id>/events.jsonl        # 各 run 的事件记录
```

检查新 thread 是否包含目标、文件状态和剩余工作；在没有继续聊天的情况下，手动压缩刚完成的 thread 应由摘要和确认两条消息组成。

> [!TIP]
> **没有 `summary_*.md` 不等于手动压缩失败。** 当前手动路径不单独保存摘要文件，摘要正文就在新的 `thread.jsonl` 中。设置了 `KAMA_SESSIONS_DIR` 时，应检查指定的会话根目录。

### 步骤 7：确认还能接着完成任务

```text
请根据当前上下文，复述原始任务目标、已经完成的工作和剩余 TODO。
```

压缩质量要用"能否继续任务"检验，同时对照备份检查关键信息；水位数字只是观察指标之一。

<a id="next"></a>

## 10. 🚀 小结与展望

| S6 能力 | 保留下来的工程原则 |
| --- | --- |
| 三层 context | 稳定背景与对话历史分开组织 |
| tool_result 截断 | 在模型可见副本上减负，保留既有原文 |
| context_pct | 用可观察的数据支持治理决策 |
| 自动 compact | 为当前任务提供继续执行的机会 |
| 手动 compact | 让用户明确决定持久化压缩会话 |

原资料把 skills、subagents 和 MCP 列为 S7 主题；本次只核对 S6，不把这些描述当作当前仓库已经实现的能力或既定计划。讨论后续能力时，仍需要逐个核实对应分支源码。

---

<a id="faq"></a>

## 🛠️ 常见问题与排查

### 为什么输入带说明的 compact 后，水位升高了 0.1 个百分点

先检查是否真的进入压缩分支。当前 TUI 的精确匹配逻辑是：

```python
if content == "/compact":
    # 此处省略已连接、会话空闲、没有审批等条件。
    self._compacting = True
    self._refresh_prompt()
    self._compact_task = asyncio.create_task(
        self._do_compact(self._client, self._session_id)
    )
```

带说明的输入不会匹配，整句会作为普通消息发送给模型，连同新回复一起增加上下文。

```mermaid
flowchart TD
    A["输入 compact 后水位升高"] --> B{"已提示压缩成功<br/>且有本次 thread 备份？"}
    B -->|"没有"| C["检查是否使用 TUI<br/>是否只输入 /compact<br/>任务是否空闲"]
    B -->|"有"| D["核对摘要长度与保留内容"]
    D --> E["当前已拒绝不更短摘要<br/>但字符长度不等于 token 数"]
    D --> F["下一次 usage 才是新测量<br/>检查新增消息与统计口径"]
```

*图 4：手动 compact 的排查路径。0.1 个百分点本身不能证明压缩是否执行或是否有效。*

### 水位重置为 0，是否代表上下文被清空

不是实际 token 测量。TUI 清除了旧状态，摘要和 system 仍在。下一次模型调用的 usage 才会更新占用显示。

### 工具结果被截断后，原始输出还在吗

截断函数本身不写磁盘，既有 thread 原文不因此改变。手动压缩后，可查看对应 `.bak`；工具输出也可在相应 run 的事件记录中排查。不要把"有事件记录"理解为"模型会自动重新读取完整记录"。

### CLI 等待本轮任务时还能审批吗

当前 `kama chat` 的 `_send_turn()` 同时等待任务结果与审批事件；收到审批后，通过线程池读取 `permission>` 输入，再发送 `permission.respond`。所以当前 CLI 能在本轮任务尚未完成时审批。它仍没有 S6 水位显示和 `/compact` 命令解析，学习这些功能时使用 TUI。

### 回复显示到一半断流，会怎样处理

Provider 对传输错误及 SDK 包装的连接错误最多尝试 3 次，程序两次重试前分别等待 1 秒、2 秒。重试前发布 `llm.stream_reset`，TUI 清空这次回复已显示的半截文字，再显示重试后的完整流，避免把两次回答拼起来。取消不会作为网络错误重试。这是模型通信的重试，与 S5 的工具执行重试分别处理。

### Bash、PowerShell、聊天输入框有什么区别

| 输入位置 | 谁解释输入 | 适合输入什么 |
| --- | --- | --- |
| PowerShell 的 `PS ...>` | PowerShell | `New-Item`、`Get-Content`、启动程序 |
| Bash 的 shell 提示符 | Bash | `mkdir -p`、Bash heredoc、启动程序 |
| `kama chat` 的 `>` | KamaClaude 客户端 | 发给 Agent 的自然语言任务 |
| TUI 输入框 | KamaClaude TUI | 任务，以及它实现的 `/compact` 命令 |

在聊天框输入 `mkdir -p .kama`，Agent 可能尝试调用工具代为执行，从而出现权限审批。初始化项目文件时，在正确的操作系统 shell 中执行即可。

当前 `bash` 工具在 Windows 查找 Git Bash，通过 `asyncio.create_subprocess_exec()` 运行 `bash --noprofile --norc -c <command>`。从 PowerShell 启动 Core，不会改变工具内部选用的 shell。旧说明中“内部是 cmd.exe”的结论不适用于当前分支。

### compact 会重置 max_steps 吗

不会。压缩替换 `messages`，没有重置 `step`。上下文还有空间与执行步数还有预算，是两件不同的事。

<a id="engineering"></a>

## 🔧 工程边界与改进方向

先区分已处理的旧问题和当前仍保留的取舍，避免把旧版缺陷当成当前实现。

| 当前仍存在的边界 | 影响 | 可考虑的改进 |
| --- | --- | --- |
| 只保留输出开头 | 可能遗漏末尾错误或测试结论 | 结合输出类型保留头尾，提供按需读取方式 |
| 水位使用简化 usage 公式和窗口映射 | 缓存、其他模型或接口适配可能导致低估 | 按 provider 实际语义统一输入统计，并配置正确窗口 |
| 收益按字符检查，六段只靠提示词约束 | 更短也可能遗漏继续执行需要的信息 | 按 token 预算判断收益，检查关键信息保留情况 |
| `focus` 后端存在、TUI 未解析 | 带说明的 `/compact` 变成普通消息 | 明确命令语法并把附加文字传给 `focus` |
| 手动路径缺少摘要文件与事件 | 两种压缩的可观察性不一致 | 统一明确的副作用与通知约定 |
| 自动压缩不改写既有 thread | 下次 Run 仍读原历史，摘要文件不会自动加载 | 是否持久化摘要需单独设计，不混淆自动与手动语义 |

当前已接入截断配置，并在每次普通请求和摘要请求前处理工具输出副本；已拒绝不更短的摘要。手动写回已采用临时文件、备份和原子替换。另需注意，大量普通用户文本、模型文本和 system 背景没有统一预算控制，仍可能使普通请求或摘要请求超出实际模型窗口。

### 特别关注：自动 compact 后，新增消息怎样落盘

当前 Runner 用 `partial(store.append_messages, session.id, run_id=run_id)` 准备一个写入函数，交给 Loop 的 `on_messages`。Loop 在消息形成时保存它们，时机先于自动摘要替换：

```python
context.add_assistant_message(blocks)
self._persist_messages([context.messages[-1]])
# 接着依次执行工具，把结果追加到 context。
# result_start 是本步工具结果开始的位置，在压缩之前使用。
self._persist_messages(context.messages[result_start:])
# 全部结果追加并保存后，满足条件才调用：
await self._compactor.compact(context, self._provider)
```

例如旧历史 30 条，本步 assistant 和工具结果先写入 thread；随后内存即使变成两条摘要，磁盘里的本步原消息也已经保存。后续新回答同样在形成时继续追加。

旧说明中的“Run 开始记住 `prefill_len`，结束时取 `messages[prefill_len:]`”不是当前保存方式。当前不依赖这个固定下标，因此不能继续把它列为待修复问题。自动摘要本身不作为摘要消息对写回 thread，下一轮仍从原会话历史读取；这是当前明确的行为边界。

<a id="checklist"></a>

## ✅ 学习验收清单

- [ ] 能区分 Session、Run、Step 与模型请求。
- [ ] 能说明三层背景怎样进入 system，而不是追加为对话历史。
- [ ] 知道 system 内容和缓存内容仍占上下文。
- [ ] 能解释为什么工具结果出现在 `user` 消息里。
- [ ] 能区分字符截断、token 水位与 LLM 摘要。
- [ ] 知道自动 compact 在本步工具结果追加后检查，且默认关闭。
- [ ] 能指出自动与手动压缩的磁盘副作用和通知差异。
- [ ] 能在 TUI 中执行单独的 `/compact`，找到当前 session 的备份。
- [ ] 能解释水位升高 0.1 个百分点的几种可能原因。
- [ ] 能在压缩后复述目标、已完成工作与剩余 TODO。
- [ ] 能说明当前 Loop 在何时增量保存新消息，以及为什么不依赖旧 `prefill_len`。

<a id="source-map"></a>

## 📚 源码导航与参考

下表路径以 **KamaClaude 源码根目录**为基准，可直接在编辑器中搜索。本文可单独保存为学习仓库的 `README.md`，Mermaid 图、目录锚点和 GitHub 提示框均保留在同一个 Markdown 文件里。

| 文件 | 阅读入口 |
| --- | --- |
| `src/kama_claude/core/memory/loader.py` | `load_context_file`：加载 Markdown 背景 |
| `src/kama_claude/core/context.py` | `ExecutionContext`、`system_prompt`、消息追加 |
| `src/kama_claude/core/runner.py` | 恢复历史与背景，创建 Compactor，挂接增量保存回调 |
| `src/kama_claude/core/compact/budget.py` | `truncate_tool_results`：字符截断 |
| `src/kama_claude/core/compact/compactor.py` | 摘要 prompt、文本转换、压缩结果与副作用 |
| `src/kama_claude/core/llm/provider.py` | usage、窗口映射、事件发布与响应返回 |
| `src/kama_claude/core/loop.py` | 工具执行顺序与自动压缩触发 |
| `src/kama_claude/core/session/store.py` | `read_messages`、`write_compacted` |
| `src/kama_claude/core/session/manager.py` | 会话锁、手动 compact |
| `src/kama_claude/core/config.py` | `CompactionConfig` 与配置加载 |
| `src/kama_claude/core/bus/commands.py` | `SessionCompactCommand` |
| `src/kama_claude/core/bus/events.py` | `LlmUsageEvent`、`ContextCompactedEvent` |
| `src/kama_claude/tui/app.py` | 输入解析、水位显示、压缩提示 |
| `src/kama_claude/cli/commands/chat.py` | 简化 CLI 输入与等待流程 |

**源码学习基线**：`stage/s6`

本文保留原说明结构，已按顶部日期核对当前工作区。项目实际行为仍以所使用版本的代码与运行结果为准；本次 31 项 S6 专项测试通过，不代替真实模型的摘要质量验证。
