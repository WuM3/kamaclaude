# KamaClaude S4：从一次性 Run 到可持续会话

> 一份面向 Agent 工程学习者的源码导读，重点解释 **SessionManager、上下文恢复、分层记忆、Prompt Cache、TUI 输入和 Windows 排错**。

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Asyncio](https://img.shields.io/badge/Async-asyncio-2E8B57)
![Textual](https://img.shields.io/badge/TUI-Textual-1E1E1E)
![Storage](https://img.shields.io/badge/Storage-JSONL%20%2B%20Markdown-7A3E9D)

本文围绕 KamaClaude S4 的完整会话链路展开，适合作为学习笔记、源码阅读入口或组内分享材料。读完后，你应该能够回答：

- 一条用户消息怎样进入 Session 并启动新的 Run？
- `thread.jsonl` 与 `notes.md` 分别保存什么？
- 为什么第二轮能理解上文，却不一定生成 `notes.md`？
- Prompt Cache 为什么能降低成本，却不能充当记忆？
- TUI 怎样在"执行中"和"等待输入"之间切换？

> [!NOTE]
> 核对日期：2026-11-04；分支：`stage/s4`，包含当前工作区的未提交实现。文中的代码摘录省略了部分日志和事件，完整代码见各节链接。项目最低要求由 `pyproject.toml` 的 `requires-python = ">=3.11"` 决定，`.python-version` 指定的开发版本为 3.12。

第一次学习建议先读 [S4-学习指南.md](S4-学习指南.md)：它沿两条连续消息讲清“谁接手、数据交给谁”。本文保留技术说明的章节结构，适合查存储、状态、输入和排错细节。

本次核对需要澄清的几处区别如下。它们有对应的 S4 实现，说明应跟上当前代码。

| 原说明容易产生的理解 | 当前代码的实际行为 | 源码依据 |
| --- | --- | --- |
| `run_and_capture()` 自己读取历史 | 它调用 `run()`；读取历史、准备工具和执行 Loop 都在 `run()` 中 | [runner.py:97](../../src/kama_claude/core/runner.py#L97) |
| 有 Session 就有 `note_save` | 仅 `mode="chat"` 注册；`kama run` 的 `one_shot` 不注册 | [runner.py:71](../../src/kama_claude/core/runner.py#L71) |
| 每次模型请求前都重新读笔记文件 | 每轮 Run 开始时读取一次；本轮新保存的笔记在下一轮 Run 的 system prompt 中生效 | [runner.py:106](../../src/kama_claude/core/runner.py#L106) |
| Run 一结束，界面就开放输入 | `run.finished` 负责展示结果；`session.waiting_for_input` 才恢复聊天输入 | [app.py:429](../../src/kama_claude/tui/app.py#L429) |
| S4 会裁剪历史，或重启后自动接回旧会话 | 当前完整读取历史，只跳过损坏行和不完整工具交互；旧会话的内存索引不会跨 Core 重启恢复 | [store.py:87](../../src/kama_claude/core/session/store.py#L87)、[manager.py:155](../../src/kama_claude/core/session/manager.py#L155) |

## 目录

- [先看结论](#overview)
- [整体架构](#architecture)
- [Session Run Step 的层次](#hierarchy)
- [会话数据怎样落盘](#storage)
- [kama chat 怎样建立会话](#kama-chat)
- [SessionManager 怎样管理生命周期](#session-manager)
- [为什么第一条消息必须先写 thread](#append-first)
- [AgentRunner 怎样恢复上下文](#context-restore)
- [thread 和 notes 的分层记忆](#memory)
- [note_save 和 system prompt](#notes)
- [Prompt Cache 到底缓存什么](#prompt-cache)
- [TUI 怎样从只读变成可输入](#tui)
- [one shot 兼容模式](#one-shot)
- [实际踩坑与解决方案](#pitfalls)
- [验证流程](#verification)
- [验收清单](#checklist)
- [源码索引](#source-map)
- [技术栈与后续演进](#next)

---

<a id="overview"></a>

## 🧭 先看结论

S3 的核心单位是一次 `Run`：用户提交目标，Agent 完成执行，然后结束。S4 把核心单位提升为 `Session`，让多个 Run 能够共享完整历史和关键笔记。

| 概念 | 生命周期 | 主要职责 |
| --- | --- | --- |
| Session | 包含多轮用户输入 | 记住这场对话的状态、历史和笔记 |
| Run | 对应一条用户请求 | 完成一次完整 Agent 执行 |
| Step | 属于某个 Run | 完成一次模型推理及可能的工具调用 |

> [!IMPORTANT]
> S4 会把用户说的话、模型的回答、模型要求调用什么工具（`tool_use`）、工具执行后返回什么（`tool_result`）一起保存。下一条消息到来时，把这些历史重新交给模型，所以模型能看到“上一轮说了什么、实际查到了什么”。

最核心的职责分工如下：

| 组件 | 负责什么 |
| --- | --- |
| `SessionManager` | 创建 Session，保证同一会话一次只执行一条消息，维护状态并启动 Run |
| `SessionStore` | 读写 `meta.json`、`thread.jsonl`、`notes.md` 和 Run 目录 |
| `AgentRunner` | 读取已有消息和笔记，为这次 Run 准备模型、工具和运行中的数据 |
| `note_save` | 由模型主动保存值得长期保留的事实 |
| system prompt | 向模型提供规则和当前 Session Notes |
| Prompt Cache | 复用重复输入前缀的处理结果，降低费用和延迟 |
| TUI / `kama chat` | 发送 Session 命令并展示 daemon 推送的事件 |

---

<a id="architecture"></a>

## 🏗️ 整体架构

```mermaid
flowchart LR
    U[用户] --> UI[kama chat / Textual TUI]
    UI -->|TCP JSON RPC| D[daemon]
    D --> SM[SessionManager]
    SM --> SS[SessionStore]
    SM --> AR[AgentRunner]
    AR --> LOOP[AgentLoop]
    LOOP --> LLM[LLM Provider]
    LOOP --> TOOLS[ToolRegistry]
    TOOLS --> NS[note_save]
    SS --> DISK[(Session 文件)]
    NS --> DISK
    LOOP --> BUS[EventBus]
    SM --> BUS
    BUS -->|事件推送| UI
```

一条消息的主链路是：

```text
用户输入
  -> session.send_message
  -> Core 创建 run_id，安排后台协程
  -> SessionManager 写入当前 user 消息，更新 meta
  -> AgentRunner 读取 history 和 notes
  -> AgentLoop 调用模型与工具
  -> 新消息增量写回 thread
  -> Session 进入 waiting_for_input
```

### 一次消息的时序

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant T as TUI
    participant D as CoreApp
    participant S as SessionManager
    participant F as SessionStore
    participant R as AgentRunner
    participant L as AgentLoop

    U->>T: 输入消息并按 Enter
    T->>D: 通过 TCP 发送 session.send_message
    D->>S: 在 Core 的后台 Task 中调用 send_message
    S->>S: 获取该 Session 的锁
    S->>F: append_message(user, content)
    S->>F: 更新 meta.json 中的 run_ids
    S->>R: run_and_capture(...)
    R->>F: read_messages() + read_notes()
    R->>L: await loop.run(context)
    L->>F: 经 Runner 提供的回调增量写回新消息
    L-->>R: 返回本轮结果
    R-->>S: Run 完成，或上抛取消等异常
    S-->>T: 经 EventBus 和 IPC 推送 session.waiting_for_input
    T-->>U: 重新启用输入框
```

---

<a id="hierarchy"></a>

## 🧩 Session Run Step 的层次

```text
Session
├── Run 1：处理第一条用户消息
│   ├── Step 1：模型决定调用 read_file
│   └── Step 2：模型根据工具结果回答
└── Run 2：处理下一条用户消息
    └── Step 1：模型使用已有上下文继续执行
```

假设在同一个 `kama chat` 或 TUI 窗口中连续输入：

```text
第 1 条：请读取 pyproject.toml，确认项目最低支持哪个 Python 版本。
第 2 条：沿用刚才的最低版本要求，给出兼容该版本的代码例子。
```

“该版本”依赖第一轮查到的内容。这两条输入会创建两个 Run，但使用同一个 Session。连续执行两次 `kama run --goal ...` 则会创建两个独立的 `one_shot` Session，不共享这份历史。

> [!TIP]
> 可以把 Session 看成这场对话的档案夹，把 Run 看成处理其中一条用户请求的全过程，把 Step 看成这个过程中问模型一次。这里的“一次处理”与 Git 提交无关。一条模型回复也可能要求执行多个工具；Loop 会依次执行这些工具，收齐结果后才再次问模型。

---

<a id="storage"></a>

## 💾 会话数据怎样落盘

```text
~/.kama/sessions/sess-9f3a2c1b8d04/
├── meta.json
├── thread.jsonl
├── notes.md
└── runs/
    └── 20260519-103012-a1b2c3/
        ├── events.jsonl
        └── .tasks/
```

| 文件或目录 | 作用 | 所属范围 |
| --- | --- | --- |
| `meta.json` | Session ID、模式、状态、时间和 Run 列表 | Session |
| `thread.jsonl` | 完整 API 消息流，包括工具调用和结果 | Session |
| `notes.md` | Agent 主动保存的事实、决策和约束 | Session |
| `runs/<run_id>/` | 某一轮执行的事件和任务数据 | Run |
| `events.jsonl` | 该轮执行产生的事件流 | Run |

这种结构把"跨轮共享的数据"和"单轮执行的数据"分开：

- Session 层回答"这场会话到目前为止发生了什么"；
- Run 层回答"这一轮具体怎样执行"；
- `events.jsonl` 适合排错和回放事件；
- `thread.jsonl` 适合重新构造模型输入。

文件按需创建：`session.create` 先写 `meta.json`；第一次发送消息才写 `thread.jsonl`；模型成功调用 `note_save` 后才出现 `notes.md`。`.tasks/` 属于某个 Run，每轮会创建新的 TaskManager，S4 没有让不同 Run 共用一套任务卡。

默认目录来自 [CoreApp 初始化](../../src/kama_claude/core/daemon.py#L52)，也可以在启动 Core 的 PowerShell 中设置 `$env:KAMA_SESSIONS_DIR`。`run_id` 中的日期时间由 UTC 生成，文件中的 ISO 时间也使用 UTC；它可能与北京时间的钟点不同。

**文件保存了，不代表重启后会话自动接上。** 当前 `SessionManager._sessions` 和 `_locks` 是 Core 内存中的字典。Core 重启后，S4 不会扫描 `meta.json` 重建它们。TUI 在同一个 Core 上断线重连可以接着工作；Core 已重启时，旧 ID 会返回 `session not found`，TUI 随后创建新会话。

---

<a id="kama-chat"></a>

## 💬 kama chat 怎样建立会话

`kama chat` 是 Session 协议的命令行参考实现。它负责读取输入、发送命令和打印事件；真正的 Session 状态、历史和执行调度都在 daemon 中。

```python
async def _chat_async(config: KamaConfig) -> int:
    client = SocketClient(config.host, config.port, request_timeout=None)
    await client.connect()

    printer = ChatPrinter()
    client.on_event(printer.handle)
    loop_task = asyncio.create_task(client.run_event_loop())

    await client.send_command("event.subscribe", {
        "topics": ["session.*", "run.*", "tool.*", "llm.token"],
        "scope": "global",
    })

    created = await client.send_command(
        "session.create", {"mode": "chat"}
    )
    session_id = str(created["session_id"])
    printer.session_id = session_id

    while True:
        line = await _readline("> ")
        content = line.strip()
        if not content:
            continue
        await client.send_command("session.send_message", {
            "session_id": session_id,
            "content": content,
        })
```

代码中有四个关键顺序：

1. 连接 daemon 后，先启动长期运行的事件接收循环。
2. 先订阅事件，再创建 Session，让后续的进度接收先准备好。实际使用的会话 ID 来自 `session.create` 的响应；ChatPrinter 在拿到这个 ID 后才开始显示属于它的事件。
3. Session 只创建一次，后续输入复用相同的 `session_id`。
4. 每条输入调用 `session.send_message`，由 daemon 决定怎样启动 Run。

`request_timeout=None` 表示这条聊天连接不会因为默认的 30 秒请求等待而提前退出。当前 `session.send_message` 的 RPC 响应要等整轮 Run 处理结束才返回 `{ "run_id": "..." }`，中间的文字和工具进度走独立的 `event.push` 通知。`agent.run` 则立即返回编号，两者不能混为一谈。

源文件还处理 EOF、异常和连接关闭，这里只摘录成功路径。Windows PowerShell 中，`kama chat` 等待输入时可用 **Ctrl+Z，再按 Enter** 发送 EOF，触发 `session.close`；TUI 使用 Ctrl+Q 退出。

### 为什么不能直接在异步函数中调用 `input()`

```python
async def _readline(prompt: str) -> str:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, input, prompt)
```

`input()` 会停在原地等键盘。直接在负责收网络消息的那个线程调用它，等待输入期间就无法接收其他事件。`run_in_executor()` 让线程池中的线程等键盘，原来的事件循环继续处理连接。`kama chat` 仍然等本轮 RPC 结束后才读取下一条输入，并没有因此增加消息排队功能。

> [!WARNING]
> `asyncio.create_task()` 和 `run_in_executor()` 的作用不同：前者调度协程，后者把阻塞函数交给线程池。不要把阻塞的 `input()` 仅仅包进 `create_task()`。

---

<a id="session-manager"></a>

## 🔐 SessionManager 怎样管理生命周期

### 创建 Session

```python
async def create(self, mode: SessionMode, title: str = "") -> Session:
    sid = f"sess-{uuid.uuid4().hex[:12]}"
    ts = _now()
    session = Session(
        id=sid,
        mode=mode,
        status="active",
        title=title,
        created_at=ts,
        updated_at=ts,
        run_ids=[],
    )
    self._sessions[sid] = session
    self._locks[sid] = asyncio.Lock()
    self._store.write_meta(session)
    await self._bus.publish(SessionCreatedEvent(session_id=sid, mode=mode, ts=ts))
    return session
```

创建时同时完成四件事：

- 在内存中登记 Session；
- 为该 Session 创建独立的 `asyncio.Lock`；
- 把元数据写入 `meta.json`；
- 发布 `session.created` 事件。

创建 Session 本身不会启动 AgentRunner，此时 `run_ids` 仍为空。真正的执行从 `session.send_message` 开始。

`Session` 是 Pydantic 数据模型，负责检查字段；`SessionManager` 才负责“现在能不能发消息”。例如 `running` 是合法状态值，但是否允许开始下一轮，要看这条会话的锁是否已被占用。

### 为什么忙时直接拒绝

当新的 `send_message()` 调用进入 Manager，而同一 Session 的锁还被前一轮占用时，会返回 `session busy`。锁一直持有到这轮 Run 收尾结束，关闭正在运行的会话也会被拒绝。不同 Session 使用不同的锁，可以各自执行。

```mermaid
stateDiagram-v2
    [*] --> Active: session.create
    Active --> Running: send_message
    Running --> Waiting: Run 完成
    Waiting --> Running: 下一条消息
    Running --> Closed: one_shot 完成
    Waiting --> Closed: session.close
    Active --> Closed: 尚未发消息时关闭
```

状态与 `meta.json` 中的对应关系是：Active = `active`（刚创建），Running = `running`（正在处理），Waiting = `waiting_for_input`（可以继续输入），Closed = `closed`（已关闭）。Run 成功、失败或取消后都会走 `finally`：聊天会话回到等待输入，`one_shot` 关闭；是否成功完成目标要另看 `run.finished.status`。

白话说，第二条输入应该等第一条处理完、历史写回后再开始。否则两轮都只看到同一份旧消息，就接不上话。S4 对已进入 Manager 的并发调用采取“忙时拒绝”，没有实现会话消息队列。

忙碌检查位于 Manager，不是收取 TCP 字节的那一刻。[SocketServer._read_loop()](../../src/kama_claude/core/ipc/server.py#L140) 在一条连接内逐个等待 handler；验证并发拒绝时应使用两条连接访问同一 `session_id`。TUI 正常使用时会禁用输入，不会主动发出第二条。

> [!CAUTION]
> 只在写文件的那一小会儿加锁不够。例如第一轮读到项目版本后还没回答，第二轮已经开始解释“刚才那个版本”，它就拿不到完整的第一轮结果。锁需要覆盖读取历史、问模型、执行工具和写回消息这一整段。

---

<a id="append-first"></a>

## 🧷 为什么第一条消息必须先写 thread

```python
async def send_message(self, sid: str, content: str, *, run_id=None):
    session = self._get_session(sid)
    lock = self._locks[sid]

    if lock.locked():
        raise HandlerError(SESSION_BUSY, "session busy")

    async with lock:
        if session.status == "closed":
            raise HandlerError(SESSION_CLOSED, "session already closed")

        session.status = "running"
        run_id = run_id or new_run_id()
        self._store.append_message(sid, "user", content, run_id=run_id)
        session.run_ids.append(run_id)
        self._store.write_meta(session)

        # 完整实现还会更新标题和时间、发布事件，并在 finally 中设置下一状态。
        runner = self._runner_factory()
        await runner.run_and_capture(
            content,
            run_id=run_id,
            session=session,
            store=self._store,
        )
```

> [!IMPORTANT]
> `append_message()` 必须发生在 `run_and_capture()` 之前。

会话模式中的 AgentRunner 会从 `thread.jsonl` 读取已有消息，其中也应该包含当前这条问题。例如文件原有“第一轮提问、第一轮回答”，第二轮先追加“沿用刚才的版本……”后，Runner 才能一次读到这三部分。

AgentRunner 读完后也不能再添加同一条问题，否则模型会收到两遍。职责分工是：**SessionManager 写当前 user 消息；AgentLoop 在新回复和工具结果形成后，经 Runner 提供的回调追加到文件。**

---

<a id="context-restore"></a>

## 🔄 AgentRunner 怎样恢复上下文

入口仍是 `run_and_capture()`，它调用 `run()` 后，把返回的 ExecutionContext 中的 `status / result / reason` 包成 RunOutcome。下面摘录的是实际读取文件的 **`run()`**，见 [runner.py:106](../../src/kama_claude/core/runner.py#L106)。

```python
async def run(
    self, goal, *, run_id=None, session=None, store=None
):
    run_id = run_id or new_run_id()

    if session is not None and store is not None:
        run_path = store.runs_dir(session.id) / run_id
        history = store.read_messages(session.id)
        notes = store.read_notes(session.id)
    else:
        run_path = self._runs_dir / run_id
        history, notes = [], ""

    context = ExecutionContext(
        run_id=run_id,
        goal=goal,
        max_steps=self._config.agent.max_steps,
        prefill_messages=history,
        session_notes=notes,
    )
```

| 数据 | 读取来源 | 进入模型的方式 |
| --- | --- | --- |
| history | `thread.jsonl` | 作为 `messages` 的前缀 |
| notes | `notes.md` | 拼接到 system prompt |

这段代码同时保留了两个入口：

- 有 `session + store`：读取该会话的历史和笔记；聊天及 `one_shot` 都经过这里；
- 两者都不提供：用于直接调用 Runner 的单次执行，由 ExecutionContext 用当前 `goal` 创建第一条 user 消息；
- 只传其中一个：立即抛出 ValueError，避免使用不完整的会话参数。

`ExecutionContext` 可以看成“这一轮运行手里的资料”：`messages` 放要发给模型的消息，`session_notes` 放本轮读到的笔记，`step/status/result` 记录本轮进度。`prefill_messages` 是启动时装进去的已有消息；它非空时，`__post_init__()` 就直接使用这份历史，不再添加 `goal`。这不是对历史生成摘要。

### 新消息在哪一刻写回

Runner 为当前会话准备了一个回调，也就是“先把一个函数交给 Loop，等有新消息时再调用”：

```python
on_messages = partial(store.append_messages, session.id, run_id=run_id)
loop = AgentLoop(provider, registry, bus, on_messages=on_messages)
await loop.run(context)
```

例如 `session.id="sess-a1b2c3d4e5f6"`，这就相当于先填好会话 ID 和 Run ID，只剩 `messages` 等 Loop 提供。Loop 的 `_persist_messages()` 调用回调时，才真正执行 `store.append_messages(...)`。

| 时刻 | 内存和文件怎样变化 |
| --- | --- |
| 模型的完整响应返回 | 先把 assistant 消息加入 `context.messages`，再立即追加到 `thread.jsonl` |
| 一次响应中的工具依次执行完 | 结果在内存中合并成一条 user 消息，然后整批追加到文件 |
| 执行到一半被取消 | `finally` 尽力保存已经返回的工具结果；未完整配对的交互在下次读取时跳过 |
| Run 结束 | 发布 `run.finished`；不会把整份历史再追加一遍 |

这说明“增量写回”是每次只写新形成的消息，既不逐 token 写 `thread.jsonl`，也不等整轮 Run 结束才统一写。逐 token 的显示进度来自 `llm.token` 事件。

---

<a id="memory"></a>

## 🧠 thread 和 notes 的分层记忆

```mermaid
flowchart TB
    subgraph Evidence[完整消息记录：发生过什么]
        T[thread.jsonl]
        T1[用户消息]
        T2[模型回答]
        T3[tool_use]
        T4[tool_result]
        T --> T1
        T --> T2
        T --> T3
        T --> T4
    end

    subgraph Durable[会话笔记：哪些事实需要单独记住]
        N[notes.md]
        N1[事实]
        N2[决策]
        N3[约束]
        N --> N1
        N --> N2
        N --> N3
    end

    T -->|messages 前缀| L[模型请求]
    N -->|system prompt| L
```

| 维度 | `thread.jsonl` | `notes.md` |
| --- | --- | --- |
| 回答的问题 | 上一轮发生过什么 | 以后应该记住什么 |
| 内容 | 用户消息、回答、工具调用、工具结果 | 事实、决策、约束 |
| 写入方式 | 运行链路自动追加 | Agent 主动调用 `note_save` |
| 模型输入位置 | `messages` | system prompt |
| 用途 | 下轮恢复完整消息过程 | 把关键事实单独保存；S4 尚未实现自动历史压缩 |

`thread.jsonl` 中每一行都是一条完整 JSON，还包含 `ts` 和 `run_id` 以便定位。`read_messages()` 去掉这两个本地记录字段，只向模型返回 `role` 和 `content`。下面展示去掉记录字段后的三行示例；版本要求来自当前 `pyproject.toml`，不是开发版本文件：

```jsonl
{"role":"user","content":"项目用什么 Python 版本？"}
{"role":"assistant","content":[{"type":"tool_use","id":"toolu_01","name":"read_file","input":{"path":"pyproject.toml"}}]}
{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_01","content":"requires-python = \">=3.11\""}]}
```

示例只截取工具输出中的版本一行，真实 `read_file` 结果会保留它读到的文本。`tool_result` 使用 `role="user"` 是模型 API 的消息格式，并不表示用户又输入了一次。

> [!WARNING]
> 工具调用与结果靠 `id / tool_use_id` 对上号。当前 Store 会检查 assistant 消息中的整批调用，是否与紧随其后的 user 消息中的整批结果一一对应。缺结果、重复结果或结果编号不对时，读取时跳过这组不完整交互，同时保留后面的新问题。原始文件不会被删除或改写。跳过记录也不会撤销工具已经造成的文件修改。

Store 也会跳过损坏的 JSON 行；追加新消息前若发现上一行没有结束换行，会先补一个换行，避免把新问题拼进残缺 JSON。这里处理的是损坏或中断的记录，不是为了节省 token 而删除较早历史。

### 为什么滑动窗口会破坏连续性

**这一节解释可选的后续设计，不描述当前已启用的功能。** S4 当前没有“只保留最近 N 条”的滑动窗口，也没有自动摘要或向量检索。

按"最后 N 条消息"机械裁剪时，窗口边界可能落在一个工具交互中间：

```text
若只保留最后一条：user -> tool_result(tool_use_id=42)
其前一条已丢失：assistant -> tool_use(id=42)
```

也可能丢掉解释后续指代所需的早期决策。实际工程中更稳妥的方案通常组合使用：

1. 保留最近的完整对话块，而不是固定消息条数；
2. 把同一次工具请求和对应结果当成一整组，一起保留或一起移出模型输入；
3. 把长期事实提炼到结构化状态或 notes；
4. 对更早历史生成摘要，并保留摘要依据的消息范围；
5. 在需要时通过检索恢复相关历史，而不是完整回放所有内容。

---

<a id="notes"></a>

## 📝 note_save 和 system prompt

### `note_save` 负责写入

```python
class NoteSaveTool(BaseTool):
    name = "note_save"

    async def invoke(self, params):
        content = str(params.get("content", "")).strip()
        if not content:
            return ToolResult(content="empty content", is_error=True)
        self._store.append_note(
            self._session_id, content, self._run_id
        )
        return ToolResult(content="saved")
```

`note_save` 只在 **`mode="chat"`** 的会话中注册。`kama chat` 和默认 TUI 创建这种会话；`kama run` 虽然也有 `one_shot` Session，但保留原来的八个工具，不注册 `note_save`。判断条件在 Runner 的 `_build_registry()`，不能仅根据“有无 session_id”推断工具是否存在。

模型提出 `note_save` 的名称和参数后，Loop 调用 `invoke_tool()`，它从 Registry 找到 Runner 提前创建的 NoteSaveTool 对象。这个对象的 `_store / _session_id / _run_id` 已在构造时保存，所以 `self._store.append_note(...)` 能写入正确会话的 `notes.md`。返回的 `"saved"` 先回到 Loop，再成为给模型看的 `tool_result`。它不会在每轮结束后自动总结，是否调用仍由模型决定。

### system prompt 负责把已读到的笔记交给模型

```python
def system_prompt(self, base: str) -> str:
    if not self.session_notes.strip():
        return base
    return (
        base
        + "\n\n## Session Notes\n"
        + self.session_notes.strip()
        + "\n\nRemember important durable facts "
          "by calling note_save."
    )
```

system prompt 是这次模型请求中的总体规则和背景。Runner 在每轮 Run 开始时读取 `notes.md`，存入 `context.session_notes`；Loop 每次问模型时，再调用上面的 `system_prompt()` 把它接在公共提示词后面。公共提示词来自 `llm/base.py` 的 `DEFAULT_SYSTEM_PROMPT`，包含 S3 的任务规划规则。

因此，本轮第一次保存的新笔记**不会立即改写本轮的 `context.session_notes`**；本轮模型能看到的是工具结果和自己的保存请求。下一条用户消息启动新的 Run 时，Runner 才重新读取最新文件，新的 system prompt 才含这些笔记。这里说的“当前笔记”是本轮启动时读取的那份。

> [!NOTE]
> 当 `session_notes` 为空时，这段实现直接返回 `base`，首次会话不会收到"记住重要事实"的额外提醒。工具仍然可用，但首次保存更依赖模型理解工具描述或用户明确要求调用。

---

<a id="prompt-cache"></a>

## ⚡ Prompt Cache 到底缓存什么

多次请求会重复发送工具说明和总体规则。Prompt Cache 可以理解成“让模型服务复用之前处理过的那部分开头内容”，有机会减少重复处理的成本和等待时间。应用仍需构造并发送本次请求，是否命中以服务端返回的统计为准。

当前 [AnthropicProvider.chat()](../../src/kama_claude/core/llm/provider.py#L33) 把 `cache_control={"type":"ephemeral"}` 加在 system 文本块和最后一个工具 schema 上；没有给 `messages` 中的历史内容设置缓存标记。因此不能把“较早 history 已经整体缓存”当作本分支的实现结论。

```mermaid
flowchart LR
    A[System Prompt 上的缓存标记] --> P[请求复用已处理的开头内容]
    B[工具说明末尾的缓存标记] --> P
    P --> C[Prompt Cache]
    C --> R[降低前缀处理成本]
    D[完整 messages 仍随请求发送] --> M[继续执行模型推理]
    C --> M
```

| 机制 | 解决的问题 | 不能解决的问题 |
| --- | --- | --- |
| `thread.jsonl` | 持久保存完整历史 | 不能自动控制上下文长度 |
| `notes.md` | 保存长期事实和决策 | 不会自动记录所有事实 |
| system prompt | 向模型提供规则和会话背景 | 自身不是持久存储 |
| Prompt Cache | 降低重复前缀的处理成本 | 不能替代存储、检索或上下文压缩 |

> [!IMPORTANT]
> 下一轮能接话，是程序重新发送了历史。缓存只是帮助复用重复输入的处理工作。即使缓存读取数为 0，只要历史成功进入 `messages`，会话恢复仍可以正常工作。

当下一轮加载了变化后的 notes，system 内容随之变化，相应缓存可能无法复用。可以在 `llm.usage` 事件中查看 `cache_read_input_tokens` 和 `cache_creation_input_tokens`；S4 没有根据这些统计省略历史、调整预算或切换模型。

---

<a id="tui"></a>

## ⌨️ TUI 怎样从只读变成可输入

```python
class ChatTextArea(TextArea):
    class Submitted(Message):
        def __init__(self, area):
            self.text_area = area
            self.value = area.text
            super().__init__()

    async def _on_key(self, event):
        key = event.key

        if key == "enter":
            event.stop()
            event.prevent_default()
            if self.text.strip() and not self.read_only and not self.disabled:
                self.post_message(self.Submitted(self))
            return

        if key in (
            "alt+enter", "shift+enter", "ctrl+j", "super+enter"
        ):
            event.stop()
            event.prevent_default()
            if not self.read_only and not self.disabled:
                self.insert("\n")
            return

        await super()._on_key(event)
```

| 按键 | 行为 | 实现要点 |
| --- | --- | --- |
| Enter | 提交整条消息 | 阻止默认换行并发布 `Submitted` |
| Shift / Alt / Super + Enter，或 Ctrl+J | 插入换行 | 输入可编辑时调用 `insert("\n")`；具体组合键能否传到程序取决于终端 |
| 其他按键 | 保留编辑能力 | 交给父类 `TextArea` 处理 |

`Submitted` 是 Textual 的界面消息，不是模型的 `messages`。TUI 收到它以后，才发送 `session.send_message`。

```mermaid
stateDiagram-v2
    [*] --> Editable: Session 等待输入
    Editable --> ReadOnly: 提交消息
    ReadOnly --> ReadOnly: 接收 llm.token / tool 事件
    ReadOnly --> Editable: session.waiting_for_input
    ReadOnly --> Disabled: session.closed
```

输入框在 Run 执行期间进入只读状态，可以避免用户误以为消息已经被安全排队。收到 `session.waiting_for_input` 后再重新启用，界面状态与后端 Session 状态保持一致。

具体接手的是 `KamaTuiApp.on_chat_text_area_submitted()`：它清空输入框、设置 `_busy=True`，再用 `asyncio.create_task(self._send_message(...))` 等待本轮 RPC。这里额外创建 Task，是为了让 Textual 的按键和界面消息循环能继续处理 Ctrl+Q、流式文字和工具状态；它不会创建新的 Python 进程。

`_refresh_prompt()` 同时控制 `disabled` 和 `read_only`。`run.finished` 只显示成功或失败及步数，不抢先解锁输入；当前会话的 `session.waiting_for_input` 才清除忙碌状态，别的会话的等待事件不会解锁它。

断线期间先禁用输入；重连先补发缺失的 Run 事件，再调用 `session.get_history`。这个响应现在包含 `messages` 和 `status`：`running` 时继续锁定，`waiting_for_input` 时重新开放，`closed` 时保持禁用。Session 事件不写入单个 Run 的 `events.jsonl`，所以不能只靠回放 `run.finished` 决定输入状态。

当前 TUI 仍以 `scope="global"` 订阅 Run 进度，所以可能显示其他客户端的 Run；输入状态按 `session_id` 区分。`--replay RUN_ID` 用于查看过去的运行事件，不会把那个 Run 的旧 Session 重新打开。

---

<a id="one-shot"></a>

## 🎯 one shot 兼容模式

S4 没有删除原来的 `kama run`。daemon 会为一次性命令创建 `one_shot` Session，再复用同一条 `send_message` 路径。

```python
if session.mode == "one_shot":
    session.status = "closed"
    await self._bus.publish(SessionClosedEvent(...))
else:
    session.status = "waiting_for_input"
    await self._bus.publish(SessionWaitingForInputEvent(...))
```

两种模式共用 Manager、Runner 和存储路径，主要区别如下。

| 项目 | `chat` | `one_shot` |
| --- | --- | --- |
| 用户入口 | `kama chat`、默认 TUI | `kama run --goal ...` |
| 完成一轮后 | `waiting_for_input`，可以继续输入 | `closed` |
| 工具 | S3 八工具，加 `note_save` | S3 八工具 |
| 下一条问题 | 复用同一 Session 的历史 | 下一次 `kama run` 创建新 Session |

Run 失败或取消时也会执行上述状态收尾。关闭 Session、断开客户端连接、停止 Core 是三件不同的事：TUI 空闲时 Ctrl+Q 会尽力关闭会话；运行中退出 TUI 会断开连接，Core 中的 Run 仍由 Core 托管。在 Core 的终端按 Ctrl+C 会停止服务，并取消仍在执行的 Run。

---

<a id="pitfalls"></a>

## 🧯 实际踩坑与解决方案

### 1. 第二轮成功，但没有生成 `notes.md`

**现象：** 第一轮询问 Python 版本，第二轮要求写 demo。第二轮理解了"该版本"，`thread.jsonl` 也存在，但 Session 目录中没有 `notes.md`。

**原因：** `notes.md` 只有在模型实际调用 `note_save` 后才会创建。第二轮可以直接从 thread 读取第一轮的工具结果，模型不一定认为还需要保存笔记。

测试时使用更明确的提示：

```text
请读取 pyproject.toml，确认项目要求的 Python 版本，
然后调用 note_save，把这个版本要求保存到当前会话笔记。
```

| 验收目标 | 需要观察的证据 |
| --- | --- |
| thread 生效 | 第二轮能使用第一轮消息和工具结果 |
| notes 生效 | 发生 `note_save` 调用并生成 `notes.md` |
| notes 被恢复 | 下一轮 system prompt 包含已有 Session Notes |

> [!WARNING]
> “第二轮没有再次读文件”只能作为观察线索，不能单独证明模型使用了 history 或 notes。它也可能从别的输入或已有知识得出答案。应在第二轮第一次 `api_call` 的 Trace 中同时检查 `data.messages` 和 `data.system`，确认程序确实传入了第一轮记录和会话笔记。

### 2. PowerShell 中的用户目录写错

错误写法在 `~` 前增加了反斜杠，PowerShell 不会将其解析为用户主目录：

```powershell
cat \~/.kama/sessions/sess-*/notes.md
```

正确写法：

```powershell
Get-Content "$HOME\.kama\sessions\sess-*\notes.md" -Encoding UTF8
```

调试时最好填写准确的 `session_id`。通配符会读取多个 Session，输出混在一起后很难判断记录来自哪一轮。

### 3. Windows PowerShell 显示中文乱码

如果看到"椤圭洰""鐗堟湰"等文本，原始文件可能仍是正确的 UTF-8。Windows PowerShell 5.1 常按系统 ANSI 编码读取无 BOM 文件。

临时解决：

```powershell
Get-Content "$HOME\.kama\sessions\sess-xxx\notes.md" -Encoding UTF8
```

为当前 PowerShell 环境设置默认值：

```powershell
$PSDefaultParameterValues['Get-Content:Encoding'] = 'UTF8'
```

> [!TIP]
> `chcp 65001` 主要改变控制台代码页，不能替代 `Get-Content -Encoding UTF8` 对文件解码方式的指定。

### 4. 网页复制代码后出现弯引号

错误：

```python
msg[‘role’]
```

正确：

```python
msg['role']
```

报错中的 `U+2018` 表示复制进来的是弯引号。PowerShell 的续行提示符 `>>`、网页实体 `&#x20;` 和代码块行号也不应该复制进终端。

### 5. PowerShell 管道、BOM 和 Python 标准输入

下面的命令同时处理控制台输出编码、文件读取编码和 Python 标准输入中的 BOM：

先按“验证流程”进入项目并激活本终端的 `.venv`；然后把 `sess-xxx` 换成准确的会话 ID。

```powershell
$OutputEncoding = [Console]::OutputEncoding =
    [System.Text.UTF8Encoding]::new($false)

Get-Content "$HOME\.kama\sessions\sess-xxx\thread.jsonl" `
  -Encoding UTF8 |
python -X utf8 -c "
import json, sys
sys.stdin.reconfigure(encoding='utf-8-sig')

for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    print(msg['role'], '|', str(msg['content'])[:120])
"
```

末尾的 `[:120]` 只限制终端显示长度，不会修改 `thread.jsonl`，也不会影响下一轮发送给模型的上下文。

### 6. 把 Prompt Cache 当成记忆

```text
thread.jsonl  保存完整历史
notes.md      保存关键事实
system prompt 把笔记交给模型
prompt cache  降低重复输入的处理成本
```

Prompt Cache 不会替应用保存 thread，不会自动找回事实，也不会让历史不占上下文窗口。

---

<a id="verification"></a>

## 🧪 验证流程

下面使用真实 Provider 和真实 Core 通信；模型回答、工具选择及步数属于预期观察项，不是本文声称已经执行得到的线上结果。项目根目录 `.env` 或启动 Core 的环境中需要配置有效的 `ANTHROPIC_API_KEY`；模型名来自 `KAMA_LLM_DEFAULT_MODEL` 或配置文件。配置有误时应查看失败记录，不能把输入框恢复可用当作模型调用成功。

终端 A，启动 Core 并保持运行。已有旧 Core 时先在它的终端按 Ctrl+C 退出，再启动当前代码：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -c "import sys; print(sys.executable)"
kama-core
```

Python 路径应指向本项目的 `.venv\Scripts\python.exe`；Core 正常启动后应显示监听地址。工具的相对路径从 Core 的工作目录出发，因此在项目根目录启动它。

终端 B 单独激活环境，然后启动 TUI：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
kama ping
kama-tui
```

也可在同一位置运行 `kama chat`，两条消息都在同一个窗口中输入：

```text
第 1 条：请读取 pyproject.toml，确认 requires-python 的要求，再调用 note_save 保存这个要求，并告诉我结果。
第 2 条：沿用刚才的最低版本要求，给出兼容该版本的代码例子，只在回复中展示。
```

第一条结束、输入框重新可编辑后再发第二条。预期查到最低版本要求为 `>=3.11`，不要把 `.python-version` 中的开发版本 3.12 当成最低版本。模型不一定按固定步数或固定工具顺序执行，需实际检查是否发生了 `note_save`。

随后核查文件和模型入参。可以观察第二轮是否重新读文件，但即使重读，也可能只是模型选择再确认；先看 Trace 中是否恢复了历史。

### PowerShell 检查命令

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1

# 从 TUI 顶部或 kama chat 的 [session: ...] 中复制准确 ID。
$sessionId = "sess-替换为你的会话ID"
$sessionRoot = Join-Path $HOME ".kama\sessions"
$sessionDir = Join-Path $sessionRoot $sessionId
# Core 使用 KAMA_SESSIONS_DIR 时，将 sessionRoot 改成它实际使用的目录。
$meta = Get-Content (Join-Path $sessionDir "meta.json") -Raw -Encoding UTF8 | ConvertFrom-Json
$meta | Select-Object id, mode, status, run_ids
Get-Content (Join-Path $sessionDir "notes.md") -Encoding UTF8
Get-Content (Join-Path $sessionDir "thread.jsonl") -Encoding UTF8

$secondRun = $meta.run_ids[1]
Get-Content (Join-Path $sessionDir "runs\$secondRun\events.jsonl") -Encoding UTF8
kama trace $secondRun --layer llm --raw
```

在第二轮 `step=1`、`kind="api_call"` 的记录里，`data.messages` 应含第一轮工具结果及第二条问题，`data.system` 应含 `## Session Notes` 和保存过的事实。此检查需要 Core 的 Trace 已开启，且 `include_llm_payload=true`；否则只能看到消息数量等摘要，不能据此断言正文已注入。Trace 的默认文件是 `~/.kama/traces/daemon.jsonl`，它是观察入参的记录，不负责恢复会话；恢复时读取的仍是 thread 和 notes。

完成后，TUI 用 Ctrl+Q 退出；`kama chat` 可在等待输入时用 Ctrl+Z、Enter 结束输入。终端 A 的 Core 会继续监听，按 Ctrl+C 才停止服务。

### 应该形成的证据链

```mermaid
flowchart LR
    A[meta.json 有两个 run_id] --> B[thread 有两轮消息]
    B --> C[events 出现 note_save]
    C --> D[磁盘生成 notes.md]
    D --> E[下一轮加载 Session Notes]
    E --> F[模型正确使用旧信息]
```

不要只看最终回答是否正确。回答可能来自 thread、notes、模型先验或重新读取文件。只有同时检查事件、磁盘文件和下一轮行为，才能判断具体是哪层能力生效。

---

<a id="checklist"></a>

## ✅ 最终验收清单

- [ ] 创建 Session 后生成 `sess-` 前缀 ID 和 `meta.json`
- [ ] 同一 Session 的 `run_ids` 至少包含两轮
- [ ] `thread.jsonl` 包含 `user`、`assistant`、`tool_use` 和 `tool_result`
- [ ] 第二轮能够理解第一轮的信息
- [ ] Run 执行期间再次发送消息会返回 `session busy`
- [ ] `note_save` 成功后生成 `notes.md`
- [ ] 下一轮读取 notes 并注入 system prompt
- [ ] TUI 在执行中禁用输入，在等待状态重新启用
- [ ] `kama run` 能通过 `one_shot` Session 正常完成
- [ ] Windows 下使用 UTF-8 读取文件时中文显示正常
- [ ] 第二轮第一次模型请求的 `messages` 包含第一轮记录，`system` 包含已保存笔记
- [ ] `run.finished.status` 确认为 `success`；输入可用本身不代表目标成功
- [ ] TUI 在同一个 Core 上重连后，能按会话当前状态恢复输入

---

<a id="source-map"></a>

## 🗺️ 源码索引

| 阅读目标 | 入口文件 |
| --- | --- |
| `kama chat` 命令和异步输入 | `src/kama_claude/cli/commands/chat.py` |
| Session 模型 | `src/kama_claude/core/session/model.py` |
| Session 文件读写 | `src/kama_claude/core/session/store.py` |
| 生命周期、锁和消息调度 | `src/kama_claude/core/session/manager.py` |
| IPC handler 注册、后台 Run 托管 | [daemon.py:239](../../src/kama_claude/core/daemon.py#L239)；`core/app.py` 只是兼容旧导入路径 |
| history 与 notes 恢复 | `src/kama_claude/core/runner.py` |
| system prompt 拼接 | `src/kama_claude/core/context.py` |
| `note_save` 工具 | `src/kama_claude/core/tools/builtin/note_save.py` |
| TUI 输入框和状态联动 | `src/kama_claude/tui/app.py` |
| 增量写回回调的实际调用者 | [loop.py:39](../../src/kama_claude/core/loop.py#L39) |
| 缓存标记及真实模型调用 | [llm/provider.py:33](../../src/kama_claude/core/llm/provider.py#L33) |

配套测试建议按下面的顺序阅读：

1. `tests/unit/test_session_store.py`
2. `tests/unit/test_note_save_tool.py`
3. `tests/unit/test_session_manager.py`
4. `tests/unit/test_runner.py`
5. `tests/unit/test_tui_app.py`
6. `tests/integration/test_s4_session_ipc.py`
7. `tests/integration/test_s4_merge_contract.py`：补充两轮历史与笔记、busy、one_shot、退出与重连链路

这些测试分别检查存储、工具、Runner、界面和 IPC 的协作行为。自动化测试可用于验证程序逻辑，不能替代真实 API 的接入结果；实际学习按上面的真实运行步骤进行。遇到差异时回到源码和调用路径确认，不只凭测试名称判断能力。

---

<a id="next"></a>

## 🚀 技术栈与后续演进

| 技术 | 在 S4 中的作用 |
| --- | --- |
| Python `asyncio` | 事件循环、并发任务、线程池和 Session 锁 |
| Textual | TUI 输入框、界面消息和状态联动 |
| Pydantic | Session、IPC 命令和返回值的数据校验 |
| TCP / JSON-RPC / NDJSON | CLI、TUI 与 daemon 的双向通信 |
| Anthropic API | 流式输出、工具调用和 Prompt Cache |
| JSON / JSONL / Markdown | 元数据、消息历史和长期笔记 |
| pytest / pytest-asyncio | 存储、工具、Runner 和异步链路验证 |

S4 会重新发送已有消息，历史越长，下一次请求携带的内容也越多。以下是可以研究的扩展方向，不是本分支已经完成的能力，也不据此指定其他分支的计划：

- 根据上下文预算保留最近的完整对话块；当前只做损坏记录和工具配对检查，没有预算裁剪；
- 对早期 history 生成可追溯摘要；
- 把任务、用户偏好和项目事实保存为结构化状态；
- 通过关键词或向量检索按需恢复旧历史；
- 记录 token 预算，在请求前决定保留、摘要或检索哪些内容；
- 增加显式的消息排队、用户取消和重试协议，以及跨 Core 重启的会话恢复。

> [!IMPORTANT]
> 先记清楚四件事：Session 管整场对话，Run 处理一条问题，thread 记经过，notes 记关键事实。下一轮先读对文件、再把内容交给模型，后面的压缩或检索才有可靠依据。

---

## 📚 推荐学习顺序

1. 先看整体架构图，明确 TUI、daemon、SessionManager 和 AgentRunner 的边界。
2. 跟踪 `session.send_message`，确认当前 user 消息在哪里写入。
3. 从 `run_and_capture` 进入 `run()`，观察 history 与 notes 怎样进入 `ExecutionContext`。
4. 对照 `thread.jsonl` 和 `notes.md`，理解完整证据与长期事实的区别。
5. 用 TUI 完成两轮对话，再按验证流程检查磁盘文件和事件。
6. 最后研究上下文增长问题，设计适合自己项目的摘要、检索和裁剪策略。

学完后，尝试不看本文解释下面这条链路：

```text
Submitted
  -> session.send_message
  -> append_message
  -> run_and_capture
  -> prefill_messages + session_notes
  -> AgentLoop
  -> 增量写回 thread
  -> waiting_for_input
```

如果能说明每一步的输入、输出、持久化位置和失败影响，就已经掌握了 S4 的核心。
