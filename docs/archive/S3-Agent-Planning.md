# KamaClaude S3：让 Agent 学会自主规划

> 一份面向 Agent 工程学习者的源码导读，重点解释 **Run 启动、TaskManager、任务依赖、Bash 工具、流式输出和 TUI 组件**，并记录 Windows 环境中的真实踩坑与解决方案。

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Asyncio](https://img.shields.io/badge/Async-asyncio-2E8B57)
![Textual](https://img.shields.io/badge/TUI-Textual-1E1E1E)
![Pydantic](https://img.shields.io/badge/Validation-Pydantic-E92063)

本文依据项目源码（`stage/s3` 分支）整理，适合作为学习笔记、组内分享材料或源码阅读入口。

> **修订说明（2026-11-03）：**保留原文的章节顺序、图示和排错案例；只核对当前实现并就地添加“白话”说明。按执行顺序入门请先看另行编写的 [S3 学习指南](S3-学习指南.md)，本文按模块查阅即可。

> [!NOTE]
> 本文聚焦本仓库当前 S3 的自主规划主线。原作者其他版本可能包含 SQLite、跨重启恢复或子 Agent，不能据此认定本仓库已实现或已安排这些能力。文中保留的改进建议会与“当前已实现”区分；代码节选以本仓库实际入口为准。

## 目录

- [KamaClaude S3：让 Agent 学会自主规划](#kamaclaude-s3让-agent-学会自主规划)
  - [目录](#目录)
  - [先看结论](#先看结论)
    - [术语不要混淆](#术语不要混淆)
  - [整体架构](#整体架构)
  - [一次 Run 是怎样启动的](#一次-run-是怎样启动的)
    - [执行时序](#执行时序)
    - [踩坑：立即返回 `run_id` 不等于不会丢事件](#踩坑立即返回-run_id-不等于不会丢事件)
  - [AgentRunner 怎样接入 TaskManager](#agentrunner-怎样接入-taskmanager)
    - [为什么必须共享同一个实例](#为什么必须共享同一个实例)
  - [文件 CRUD 层与数据分层](#文件-crud-层与数据分层)
    - [TaskManager 是什么](#taskmanager-是什么)
    - [可以从三层理解"文件"](#可以从三层理解文件)
    - [这种文件方案的边界](#这种文件方案的边界)
  - [`blocked_by` 自动级联](#blocked_by-自动级联)
    - [当前实现已补齐的约束](#当前实现已补齐的约束)
  - [LLM 怎样通过工具自主规划](#llm-怎样通过工具自主规划)
    - [八个基础工具](#八个基础工具)
    - [踩坑：注册任务工具不等于模型一定会规划](#踩坑注册任务工具不等于模型一定会规划)
  - [Bash 工具的实现与 Windows 踩坑](#bash-工具的实现与-windows-踩坑)
    - [Bash 工具做了什么](#bash-工具做了什么)
    - [实际错误：工具叫 Bash，底层却是 CMD](#实际错误工具叫-bash底层却是-cmd)
    - [Windows 解决方案：显式启动 Git Bash](#windows-解决方案显式启动-git-bash)
    - [中文输出乱码](#中文输出乱码)
    - [Shell 修好后，命令本身仍可能写错](#shell-修好后命令本身仍可能写错)
  - [LLM 流式输出的原地累积](#llm-流式输出的原地累积)
    - [还能怎样优化](#还能怎样优化)
  - [Widget 与工具调用块](#widget-与工具调用块)
  - [错误分层与排查路线](#错误分层与排查路线)
  - [验证清单](#验证清单)
    - [Run 与生命周期](#run-与生命周期)
    - [TaskManager 与依赖](#taskmanager-与依赖)
    - [Bash 与 Windows](#bash-与-windows)
    - [TUI](#tui)
  - [源码索引与学习路线](#源码索引与学习路线)
    - [推荐的分享顺序](#推荐的分享顺序)
  - [后续改进方向](#后续改进方向)

---

## 先看结论

S3 的"自主规划"不是另起一套调度系统，而是在原有 `AgentLoop` 中加入一组 **LLM 可以调用的任务工具**：

> **白话：**原来是“问模型下一步用什么工具”；现在模型还可以用工具维护一张待办清单，记住已经做了什么、下一件事还等谁。下一步的选择仍来自模型。

| 角色 | 负责什么 | 不负责什么 |
| --- | --- | --- |
| LLM | 决定是否拆任务、任务顺序以及下一步调用哪个工具 | 不直接读写磁盘，也不直接启动进程 |
| TaskManager | 保存任务、更新状态、维护 `blocked_by` | 不决定下一步做什么 |
| AgentLoop | 把模型调用、工具调用和工具结果串成循环 | 不替模型生成计划 |
| Tool | 校验参数并执行一个具体能力 | 不维护整场对话状态 |
| EventBus / TUI | 发布并展示执行过程 | 不改变任务执行结果 |

> [!IMPORTANT]
> 自主规划的关键闭环是：**LLM 提出计划 → 程序持久化并执行 → 工具结果回到上下文 → LLM 根据结果继续决策**。

> **白话：**“持久化”就是把任务卡写进 JSON 文件；“上下文”是下一轮模型会读到的 messages。模型说要创建任务，程序保存好，再把任务编号告诉模型。

### 术语不要混淆

| 术语 | 含义 | 典型载体 |
| --- | --- | --- |
| Run | 用户目标的一次完整执行 | `run_id`、`runs/<run_id>/` |
| asyncio Task | 事件循环调度的协程对象 | `asyncio.create_task()` 返回值 |
| Agent Task | LLM 拆出的计划条目 | `.tasks/task_1.json` |
| Tool | LLM 可调用的能力接口 | `input_schema`、`invoke()` |
| Widget | Textual 界面中的可复用组件 | `LLMStreamBlock`、`ToolCallBlock` |

> **白话：**Run 是整次目标；asyncio Task 是让程序安排协程执行的对象；计划 Task 是一张任务卡。创建任务卡不会自动启动另一个协程。`pending / in_progress / completed` 分别表示还没开始、正在做、已完成。

---

## 整体架构

```mermaid
flowchart LR
    U[用户目标] --> CLI[CLI / TUI]
    CLI --> IPC[SocketClient / IPC]
    IPC --> CORE[kama-core 守护进程]
    CORE --> RUNNER[AgentRunner]
    RUNNER --> LOOP[AgentLoop]
    LOOP --> LLM[LLM Provider]
    LLM -->|tool_use| LOOP
    LOOP --> CALL[invoke_tool]
    CALL --> REG[ToolRegistry]
    REG --> TASKS[任务工具]
    REG --> EXEC[执行工具]
    TASKS --> TM[TaskManager]
    TM --> FILES[(.tasks/*.json)]
    EXEC --> OS[文件系统 / 子进程]
    TASKS -->|tool_result| LOOP
    EXEC -->|tool_result| LOOP
    LOOP --> BUS[EventBus]
    BUS --> BC[IpcEventBroadcaster]
    BC -->|TCP event.push| IPC
    IPC --> TUI[Textual TUI]
```

S2 已经具备 daemon、IPC、EventBus 和 AgentLoop，以及 read_file。S3 增加任务工具和更多执行工具，并完善记录与展示：

- 🧠 **规划能力**：`task_create`、`task_update`、`task_list`、`task_get`
- 🛠️ **执行能力**：`read_file`、`list_dir`、`write_file`、`bash`
- 💾 **状态持久化**：每个 Run 使用独立的 `.tasks` 目录
- 👀 **过程可视化**：TUI 展示 token、工具状态、输出和耗时

<details>
<summary><strong>为什么任务列表也要做成 Tool？</strong></summary>

因为 Tool 同时解决了三件事：

1. 用 schema 告诉 LLM 这个能力怎样调用；
2. 把模型输出转换成可校验的结构化参数；
3. 把执行结果以 `tool_result` 放回对话上下文。

> **白话：**schema 是工具说明书，写着参数名和要求；tool_use 是模型提出的调用要求；tool_result 是程序执行完交回的结果。真正执行工具的仍是 Loop 经 invoke_tool 找到的 Python 对象。

如果只在程序内部维护任务列表，LLM 无法读取和更新它；如果只把任务写进提示词，又无法可靠地持久化和校验状态。

</details>

---

## 一次 Run 是怎样启动的

源码入口：[core/daemon.py:61](../../src/kama_claude/core/daemon.py#L61)。`core/app.py` 是兼容旧导入的转接文件。下面是当前处理函数：

```python
async def _agent_run_handler(self, params: dict[str, Any]) -> AgentRunResult:
    from kama_claude.core.runner import AgentRunner

    assert self._config is not None
    cmd = AgentRunCommand.model_validate(params)

    run_id = new_run_id()
    runner = AgentRunner(self._config, bus=self._bus, trace=self._trace)
    self._current_run_task = asyncio.create_task(runner.run(cmd.goal, run_id=run_id))
    self._running_runs.add(self._current_run_task)
    self._current_run_task.add_done_callback(lambda task: self._report_run_result(run_id, task))
    return AgentRunResult(run_id=run_id)
```

### 执行时序

```mermaid
sequenceDiagram
    autonumber
    participant C as CLI / TUI
    participant D as daemon
    participant E as asyncio Event Loop
    participant R as AgentRunner

    C->>D: agent.run(goal)
    D->>D: 校验参数并生成 run_id
    D->>E: create_task(runner.run(...))
    E-->>D: 返回 asyncio Task
    D-->>C: 立即返回 run_id
    E->>R: 异步执行 Run
    R-->>C: 通过 EventBus 持续发送事件
```

代码中每一步都有明确目的：

1. `model_validate()` 把 IPC 字典转为结构化命令，提前拦截缺失字段或错误类型。
2. `new_run_id()` 在执行前生成统一标识，让事件、日志、任务文件和最终结果能够关联。
3. `asyncio.create_task()` 把长时间运行的协程交给事件循环，handler 可以立即返回。
4. `_running_runs` 保留强引用，也为 daemon 关闭时统一取消任务提供入口。
5. `add_done_callback()` 登记完成回调；当前回调进入 `_report_run_result()`，它清理集合并读取结果，必要时补发失败结束事件。

> [!WARNING]
> `asyncio.create_task()` 不会创建新的操作系统进程。它只是在同一个事件循环中调度协程；协程遇到 `await` 时，循环才能处理其他工作。

> **白话：**handler 先“接单并安排工作”，返回的是运行编号；真正的文件读取、任务更新和事件记录，随后在 Runner/Loop 的后台执行中发生。await 等待未就绪结果时才会让出执行机会，并非每个 await 都切换任务。

### 踩坑：立即返回 `run_id` 不等于不会丢事件

如果客户端在收到 `run_id` 后才订阅，后台任务可能已经发布 `run.started`。这是要避开的时序问题；当前 CLI/TUI 已沿用 S2 的处理：

- 先发 `event.subscribe` 并等成功，再提交 `agent.run`；
- 回放可用 `replay_from_run / after_seq` 补看已保存事件；
- 回放期间先登记暂停的订阅，暂存实时事件，再接上历史。

> **白话：**先留下“进度发给我”的联系方式，再下单干活。响应和事件到达可能交错，CLI 在拿到 run_id 前会暂存事件。这里没有声称任意断线都绝不丢消息。

---

## AgentRunner 怎样接入 TaskManager

源码入口：[runner.py:89](../../src/kama_claude/core/runner.py#L89)。这些准备实际发生在 `run()` 中；`run_and_capture()` 调用 run 后，只提取状态和最终文字。下方 _build_registry 为等价整理，源码逐个登记同样的八个对象。

```python
# AgentRunner.run() 中的准备步骤节选；
# 为看清共享对象，将源码内联的 TaskManager(...) 展开成一个变量。
# run_path、context、provider、bus 已在该函数前面准备好。
task_manager = TaskManager(run_path / ".tasks")
registry = self._build_registry(task_manager)
loop = AgentLoop(provider, registry, bus)
await loop.run(context)
```

一个 Run 只创建一个 `TaskManager`，再通过构造函数把同一个实例传给所有任务工具：

```python
def _build_registry(self, task_manager: TaskManager) -> ToolRegistry:
    registry = ToolRegistry()

    for tool in [ReadFileTool(), BashTool(), WriteFileTool(), ListDirTool()]:
        registry.register(tool)

    for tool in [
        TaskCreateTool(task_manager),
        TaskUpdateTool(task_manager),
        TaskListTool(task_manager),
        TaskGetTool(task_manager),
    ]:
        registry.register(tool)

    return registry
```

### 为什么必须共享同一个实例

```mermaid
flowchart TB
    R[一个 Run] --> TM[唯一 TaskManager]
    TM --> C[task_create]
    TM --> U[task_update]
    TM --> L[task_list]
    TM --> G[task_get]
    TM --> D[(同一 .tasks 目录)]
```

`task_create` 写入的任务可以立即被 `task_list` 和 `task_get` 读取；`task_update` 也能基于同一份状态解除依赖。工具无需自行猜测存储目录，这就是依赖注入在这里的实际价值。

> **白话：**“依赖注入”就是 Runner 先建好一个 TaskManager，再把它作为参数交给四个工具。四个工具操作同一份清单；每次 Run 又有自己的目录。

> [!CAUTION]
> 如果四个工具各自创建 `TaskManager`，它们可能持有不同的 `_next_id`。并发创建时会发生编号冲突，内存状态也可能落后于磁盘。

建议的责任边界：

- `AgentRunner`：组装 Run 级依赖；
- `TaskManager`：保证任务存储一致性；
- Task Tool：转换参数和返回 `ToolResult`；
- LLM：决定调用哪个任务工具。

---

## 文件 CRUD 层与数据分层

### TaskManager 是什么

`TaskManager` 是一个同步的文件 CRUD 层，集中实现任务的创建、读取、更新、列表和保存。上层工具只关心业务参数，不需要知道文件名、JSON 格式和目录位置。

> **白话：**可以把它看成“任务卡保管员”。CRUD 是增、查、改、删的统称；本项目当前暴露创建、读取、更新、列表，没有 task_delete 工具。“同步”表示这些文件操作完成后才返回，不会因为工具函数写成 async 就自动交给别的线程。

```python
class TaskManager:
    def __init__(self, tasks_dir: Path) -> None:
        self._dir = tasks_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._next_id = self._max_id() + 1

    def create(
        self,
        subject: str,
        description: str = "",
        blocked_by: list[int] | None = None,
    ) -> Task:
        with self._lock:
            dependencies = self._validate_dependencies(self._next_id, blocked_by or [])
            now = _now()
            task = Task(
                id=self._next_id,
                subject=subject,
                description=description,
                status="pending",
                blocked_by=dependencies,
                created_at=now,
                updated_at=now,
            )
            self._save(task)
            self._next_id += 1
            return task
```

> **当前代码核对：**上面节选了当前构造函数和 create；依赖检查由 `_validate_dependencies()` 完成，保存由 `_save()` 完成，见 [manager.py](../../src/kama_claude/core/task/manager.py)。

### 可以从三层理解"文件"

| 层次 | 例子 | 解决的问题 |
| --- | --- | --- |
| 数据模型层 | `Task`、`TaskStatus` | 一个任务有哪些字段、允许哪些状态 |
| CRUD 层 | `TaskManager` | 怎样创建、读取、更新和保存任务 |
| 物理存储层 | `.tasks/task_1.json` | 数据最终写到哪里、以什么格式保存 |

> **白话：**Task 定义“一张卡长什么样”；TaskManager 负责读写它；task_1.json 是真正落在磁盘上的那张卡。任务目录在 `runs/<run_id>/.tasks/` 下。

任务文件示例：

```json
{
  "id": 1,
  "subject": "分析目录结构",
  "description": "找出项目核心模块",
  "status": "completed",
  "blocked_by": [],
  "created_at": "2026-05-19T10:00:01Z",
  "updated_at": "2026-05-19T10:00:45Z"
}
```

整数 ID 对 LLM 更友好。模型只需要复述 `task_id=1`，不必在后续工具调用中准确复制长 UUID；开发者也能直接打开 JSON 排查问题。

### 这种文件方案的边界

> [!TIP]
> S3 的任务通常只有个位数到十几个，简单文件 CRUD 足够直观，也便于教学和调试。

当前已加入同目录临时文件替换、同一个 TaskManager 的操作锁，以及坏文件诊断。任务文件会留在磁盘，重新打开同一目录能读取；这不等于重启后自动继续原来的 AgentLoop。

当任务数量和并发量增加时，还可考虑：

- 文件锁：当前锁只保护同一管理器实例，未覆盖多个进程同时写同一目录；
- 审计记录：可另加 tasks.jsonl；目前工具事件已经记录任务操作结果，未单独建该文件；
- 损坏恢复：目前保留坏文件并报告，未自动修复其内容；
- 数据库事务：单个文件替换不等于多文件事务。SQLite 等方案不属于当前 S3 已实现能力。

---

## `blocked_by` 自动级联

`blocked_by` 保存前置任务 ID。任务 2 的 `blocked_by=[1]` 表示计划上应先完成任务 1。

> **白话：**读成“任务 2 现在还等任务 1”。“自动级联”就是 1 完成后，把其他任务等待名单里的 1 一并划掉；如果还有 2，就继续等 2。

```mermaid
flowchart LR
    T1[任务 1：分析目录] --> T2[任务 2：阅读代码]
    T1 --> T3[任务 3：撰写报告]
    T2 --> T3
```

当任务 1 完成后，`TaskManager` 会从其他任务的依赖列表中删除 `1`：

```python
def _clear_dependency(self, completed_id: int) -> None:
    for task in self.list_all():
        if completed_id in task.blocked_by:
            task.blocked_by = [x for x in task.blocked_by if x != completed_id]
            task.updated_at = _now()
            self._save(task)
```

| 任务 | 初始依赖 | 任务 1 完成后 | 是否解除阻塞 |
| --- | --- | --- | --- |
| 任务 1：分析目录 | `[]` | `completed` | 不适用 |
| 任务 2：阅读代码 | `[1]` | `[]` | 是 |
| 任务 3：撰写报告 | `[1, 2]` | `[2]` | 否 |

> [!IMPORTANT]
> 自动级联只会**解除依赖**，不会自动把后续任务设为 `in_progress`，也不会自动执行任务。下一步仍由 LLM 决定。

### 当前实现已补齐的约束

- 创建和更新依赖时检查目标任务是否存在；
- 禁止任务依赖自己；
- 沿依赖关系检查循环，例如“1 等 2，2 又等 1”；
- `update()` 拒绝把仍有依赖的任务标记为 in_progress 或 completed；
- 同一个 TaskManager 的读写操作加锁，单文件采用替换写入。

`can_start(task_id)` 可以查询“还没开始且没有依赖了吗”；状态更新也会检查最终依赖。当前查询方法是：

```python
def can_start(self, task_id: int) -> bool:
    with self._lock:
        task = self._load(task_id)
        return task.status == "pending" and not task.blocked_by
```

---

> **当前范围：**这些约束检查任务卡状态。通用文件工具和 Bash 未绑定 task_id，程序不会据任务卡自动拦住所有实际操作；下一步仍由模型选择。

## LLM 怎样通过工具自主规划

AgentLoop 仍然是经典的 **plan → act → observe** 循环。S3 的变化主要发生在工具集合：模型现在既能维护计划，也能执行实际操作。

> **白话：**plan 是问模型“下一步做什么”，act 是程序执行工具，observe 是把结果交回下一轮模型。模型通过 task_create 维护计划，通过 read_file 等工具做实际工作。

```mermaid
sequenceDiagram
    participant L as AgentLoop
    participant M as LLM
    participant T as Task Tool
    participant E as Execute Tool

    L->>M: messages + tool_schemas
    M-->>L: task_create(...)
    L->>T: invoke
    T-->>L: tool_result(task JSON)
    L->>M: 原上下文 + tool_result
    M-->>L: task_update(in_progress)
    L->>T: invoke
    T-->>L: tool_result(updated task)
    L->>M: 原上下文 + tool_result
    M-->>L: read_file / bash / write_file
    L->>E: invoke
    E-->>L: tool_result(output)
    L->>M: 执行结果
    M-->>L: task_update(completed) 或调整方案
```

核心代码的结构如下：

```python
# 成功路径节选：省略事件发布、异常和取消收尾；完整实现见 loop.py。
while not context.is_done():
    context.step += 1
    response = await self._provider.chat(
        messages=context.messages,
        tool_schemas=self._registry.tool_schemas(),
        bus=self._bus,
        run_id=context.run_id,
        step=context.step,
    )

    blocks: list[dict[str, object]] = []
    if response.text:
        blocks.append({"type": "text", "text": response.text})
    for tc in response.tool_calls:
        blocks.append(
            {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.input}
        )
    context.add_assistant_message(blocks)

    if response.stop_reason == "tool_use":
        for tc in response.tool_calls:
            result = await invoke_tool(self._registry, tc, self._bus, context.run_id)
            context.add_tool_result(tc.id, result.content, is_error=result.is_error)

    if response.stop_reason == "end_turn":
        context.result = response.text or ""
        context.mark_success()
    elif context.step >= context.max_steps:
        context.mark_failed("exceeded_max_steps")
```

> **调用衔接：**`invoke_tool` 先按工具名从 Registry 取出对象，再调用它的 invoke。任务工具会调用 TaskManager；返回的 ToolResult 沿原路回到 Loop，再进入 messages。当前 LlmResponse 有 text 和 tool_calls，原稿的 response.content 写法已修正。参见 [loop.py:34](../../src/kama_claude/core/loop.py#L34)。

### 八个基础工具

| 工具 | 类型 | 作用 |
| --- | --- | --- |
| `task_create` | 任务 | 创建任务并声明依赖 |
| `task_update` | 任务 | 更新状态或依赖 |
| `task_list` | 任务 | 查看当前计划摘要 |
| `task_get` | 任务 | 读取单个任务详情 |
| `read_file` | 执行 | 读取文件内容 |
| `list_dir` | 执行 | 浏览目录结构 |
| `write_file` | 执行 | 创建或更新文件 |
| `bash` | 执行 | 运行非交互命令 |

### 踩坑：注册任务工具不等于模型一定会规划

模型仍可能：

- 完全不创建任务；
- 创建任务后不更新状态；
- 绕过计划直接调用执行工具；任务卡的受阻状态更新当前已被程序拒绝；
- 任务没有完成就直接返回最终答案。

当前提示词已加入多步目标规划、状态更新和失败修正建议，TaskManager 也已有依赖检查；模型是否按计划完成仍需观察。应同时关注三处：

1. **System prompt**：说明复杂目标何时需要规划，以及开始、完成、失败时怎样更新任务。
2. **Tool schema**：字段名称清楚，错误结果能够指导模型修正。
3. **程序约束**：不能只依赖提示词，关键规则由代码强制检查。

> [!TIP]
> 简单目标应允许直接执行。强制所有请求都创建任务，只会产生形式化计划和额外 token 消耗。

---

## Bash 工具的实现与 Windows 踩坑

源码入口：`src/kama_claude/core/tools/builtin/bash.py`

### Bash 工具做了什么

```python
proc = await self._start_process(command)  # 查找并启动真正的 Bash

try:
    stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
except TimeoutError:
    await self._stop_process(proc)  # 终止进程树并回收管道
    return ToolResult(
        content=f"[timeout after {timeout}s]",
        is_error=True,
        error_type="timeout",
    )
except asyncio.CancelledError:
    await self._stop_process(proc)
    raise
```

这里有四个关键点：

- `PIPE` 捕获标准输出；
- `STDOUT` 把标准错误合并进去，让 LLM 同时看到诊断信息；
- `wait_for()` 为非交互命令设置超时；
- 超时或取消时调用 `_stop_process()`，结束本工具的进程树，再回收输出管道。

> **白话：**“子进程”是工具启动的另一个程序；“管道”把它打印的文字交给 Core。Core 在 communicate() 等命令退出和输出，等完再把文本交回模型。

非零退出码必须作为工具错误返回：

```python
if proc.returncode != 0:
    return ToolResult(
        content=f"[exit {proc.returncode}]\n{output}",
        is_error=True,
        error_type="runtime_error",
    )

return ToolResult(content=output or "[no output]")
```

`[no output]` 很重要，因为"成功但没有输出"和"工具没有执行"是两种不同状态。

### 实际错误：工具叫 Bash，底层却是 CMD

> **历史案例：**保留下面的原始排错过程。当前 BashTool 已明确寻找 Git Bash 并用 create_subprocess_exec 启动；下面的 CMD 日志不表示当前实现仍使用 CMD。

```text
[tool] bash ✗ [exit 255]
拒绝访问 - .
找不到文件 - -NAME
找不到文件 - -TYPE
找不到文件 - F
'head' 不是内部或外部命令，也不是可运行的程序
```

模型生成的是：

```bash
find . -name "*.py" -type f | head -100
```

但 Windows 上的 `asyncio.create_subprocess_shell()` 默认使用 `cmd.exe`：

- `find` 被解释为 Windows 的文本搜索程序；
- `-name`、`-type` 被当作文件名；
- CMD 中没有 `head`；
- 随后模型尝试 `Get-ChildItem`，但底层仍是 CMD，因此再次失败。

```mermaid
flowchart TD
    A[工具名叫 bash] --> B{实际 shell 是什么}
    B -->|cmd.exe| C[find / head 失败]
    B -->|PowerShell| D[Bash 语法失败]
    B -->|Git Bash| E[Bash 语法可执行]
    C --> F[LLM 猜测 PowerShell 命令]
    F --> C
```

> [!CAUTION]
> 工具名称、schema 描述和真实执行环境必须一致。否则模型只能在 Bash、CMD 和 PowerShell 之间反复猜测。

### Windows 解决方案：显式启动 Git Bash

```python
async def _start_process(self, command: str) -> asyncio.subprocess.Process:
    bash = Path(self._find_bash())
    environment = os.environ.copy()
    paths = [Path(sys.executable).parent, bash.parent, bash.parent.parent / "usr/bin"]
    prefix = os.pathsep.join(str(path) for path in paths if path.is_dir())
    environment["PATH"] = prefix + os.pathsep + environment.get("PATH", "")
    if sys.platform == "win32":
        environment.update(LANG="C.UTF-8", LC_ALL="C.UTF-8", PYTHONUTF8="1")
    return await asyncio.create_subprocess_exec(
        str(bash), "--noprofile", "--norc", "-c", command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=environment,
        start_new_session=sys.platform != "win32",
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
```

实践中还要注意：

- 明确查找 Git for Windows 的 `bin/bash.exe`；
- 不要只从 `PATH` 取第一个 `bash.exe`，它可能是 WSL 启动器；
- schema 中明确写"命令运行于 Git Bash"；
- 要求模型使用 Bash 语法和正斜杠路径；
- 禁止在这个工具中生成 PowerShell cmdlet。

### 中文输出乱码

Windows 原生命令可能按 CP936 输出，固定用 UTF-8 解码会显示为 `�`。更稳妥的策略是先严格尝试 UTF-8，再回退到系统编码：

```python
def _decode_output(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(
            locale.getencoding(),
            errors="replace",
        )
```

当前 Windows 子进程同时设置以下环境变量；解码回退也已接入 invoke()：

```python
environment["LANG"] = "C.UTF-8"
environment["LC_ALL"] = "C.UTF-8"
environment["PYTHONUTF8"] = "1"
```

> [!WARNING]
> 直接把所有输出改成 GBK 会破坏原本就是 UTF-8 的内容；只保留 UTF-8 又无法覆盖部分 Windows 原生命令。编码策略需要有明确的优先级和回退。

### Shell 修好后，命令本身仍可能写错

下面这类错误属于**命令层**，不是 Shell 层：

```text
/usr/bin/bash: -c: line 1:
syntax error near unexpected token `$(cat /tmp/py_files.txt)'
```

原命令把 `done $(...)` 当成循环输入，而且多次使用 `cat $(cat file)`，遇到空格文件名也会拆分。更可靠的写法是：

```bash
total=0
count=0

while IFS= read -r -d '' file; do
  lines=$(wc -l < "$file") || exit 1
  total=$((total + lines))
  count=$((count + 1))
  printf '%s: %s\n' "$file" "$lines"
done < <(
  find . -type f -name '*.py' \
    -not -path './.venv/*' -print0 | sort -z
)

printf 'Python 文件总数: %s\n总行数: %s\n' "$count" "$total"
```

其中 `find -print0` 配合 `read -d ''`，可以正确处理带空格的文件名。

> [!TIP]
> 高频且结构固定的工作应该实现专用工具。例如"代码行数统计"用 Python 遍历目录，比每次让模型临时拼复杂 Bash 更可靠。

---

## LLM 流式输出的原地累积

如果每收到一个 token 就创建一个 widget，组件树会快速膨胀，Textual 也会频繁重算布局。S3 的做法是：**同一段回复始终更新同一个 `LLMStreamBlock`**。

```python
run_id = str(event.get("run_id", ""))
if t == "llm.token":
    token = event.get("token", "")
    block = self._llm_streams.get(run_id)
    if block is None:
        block = LLMStreamBlock()
        self._llm_streams[run_id] = block
        self._append(block)
    self._current_llm = block
    self._current_llm_run = run_id
    block.append_token(token)
    return

if t in {
    "run.started", "step.started", "tool.call_started", "tool.call_finished",
    "tool.call_failed", "llm.usage", "step.finished", "run.finished",
}:
    self._break_llm(run_id)
```

```python
class LLMStreamBlock:
    def __init__(self) -> None:
        super().__init__("", markup=False)
        self._text = ""
        self._finished = False

    def append_token(self, token: str) -> None:
        self._text += token
        self.update(self._text)

    def finish(self) -> None:
        if not self._finished:
            self._finished = True
            self.update(Markdown(self._text))
```

```mermaid
stateDiagram-v2
    [*] --> Waiting
    Waiting --> Streaming: 收到第一个 llm.token
    Streaming --> Streaming: append_token()
    Streaming --> Finalized: 同一 Run 收到结束文本块的事件
    Finalized --> Waiting: _current_llm = None
```

流式阶段显示普通文本，块结束后由 `finish()` 统一渲染 Markdown。这样可以避免不完整的代码围栏、列表和表格在每个 token 到达时反复解析和闪烁。

> **白话：**同一段话持续写进同一个显示框，写完再排版。“原地累积”就是这个意思。当前按 run_id 分开保存框；其他 Run 的事件或普通 log.line 不会结束本 Run 的文本块。

### 还能怎样优化

`self._text += token` 会不断复制字符串，超长回复时成本会升高。下面保留的是优化建议，当前尚未按定时批量刷新：可以把 token 放入列表，并每隔 20～50 ms 合并刷新一次：

```python
self._pending_tokens.append(token)

if should_flush():
    self._text += "".join(self._pending_tokens)
    self._pending_tokens.clear()
    self.update(self._text)
```

---

## Widget 与工具调用块

Widget 是 Textual 中可复用、可挂载、可更新、可响应事件的界面组件。可以把它理解为终端 UI 中的"组件对象"，而不是一段普通字符串。

> **白话：**就是界面里的一个显示块，比如一张工具卡片。“挂载”是把这个块放到界面上；“更新”是改它显示的内容。

工具调用块需要同时满足两种阅读需求：

- 默认只看工具名称、成败和耗时；
- 排错时展开参数、完整输出和耗时。

```python
def compose(self) -> ComposeResult:
    yield Static(self._summary(), classes="summary")
    yield Static("", classes="detail")
```

```css
ToolCallBlock > .detail {
    display: none;
}

ToolCallBlock.expanded > .detail {
    display: block;
}
```

```python
def on_click(self) -> None:
    if not self._finished:
        return
    if "expanded" in self.classes:
        self.remove_class("expanded")
    else:
        detail = self.query_one(".detail", Static)
        detail.update(
            f"[dim]params:[/dim]\n    {escape(self._params_full)}\n"
            f"[dim]output:[/dim]\n    {escape(self._output)}\n"
            f"[dim]elapsed:[/dim] {self._elapsed_ms}ms"
        )
        self.add_class("expanded")
```

```mermaid
flowchart LR
    S[折叠状态<br/>工具名 / 状态 / 耗时] -->|点击且已完成| D[展开状态<br/>参数 / 输出 / 耗时]
    D -->|再次点击| S
    R[工具仍在执行] -. 禁止展开 .-> S
```

`detail` widget 始终存在，点击只切换父组件的 `expanded` class。这种实现简单，也让摘要和详情共享同一份组件状态。

> [!WARNING]
> "默认折叠"不等于"没有内存成本"。当前 TUI 仍保存收到的工具输出。Bash 返回文本已有 64 KiB 上限，按 UTF-8 字节截断且不切断字符。界面只留前后片段、完整内容按需加载是可选改进，当前未实现。

---

## 错误分层与排查路线

日志中出现下面这行：

```text
HTTP Request: POST .../messages "HTTP/1.1 200 OK"
```

它只说明 **模型接口成功响应**，不能证明模型生成了正确工具调用，也不能证明工具执行成功，更不能证明用户目标完成。

```mermaid
flowchart TD
    A[请求是否返回 2xx] -->|否| N[网络层<br/>地址 / 密钥 / 超时 / 重试]
    A -->|是| B[tool_use 参数是否完整]
    B -->|否| M[模型层<br/>prompt / schema / 上下文]
    B -->|是| C[是否启动了预期 Shell]
    C -->|否| S[Shell 层<br/>CMD / PowerShell / Git Bash]
    C -->|是| D[退出码是否为 0]
    D -->|否| K[命令层<br/>语法 / 路径 / stderr]
    D -->|是| E[状态是否正确持久化]
    E -->|否| P[存储层<br/>并发 / 原子写入 / ID]
    E -->|是| F[界面是否正确显示]
    F -->|否| V[展示层<br/>编码 / 截断 / 重绘]
    F -->|是| OK[检查目标是否真正完成]
```

| 层次 | 典型现象 | 优先检查 | 解决方向 |
| --- | --- | --- | --- |
| 网络层 | 超时、认证失败、非 2xx | LLM Provider 日志 | 地址、密钥、重试策略 |
| 模型层 | 计划遗漏、参数不完整 | `messages`、`tool_calls` | prompt 和 schema |
| Shell 层 | 命令不存在、环境不符 | BashTool 启动参数 | 固定 shell 并描述环境 |
| 命令层 | `exit 2`、语法错误 | 完整 stderr | 修正命令或改用专用工具 |
| 存储层 | 任务丢失、ID 冲突 | `.tasks` 目录 | 原子写入、锁、事务 |
| 展示层 | 乱码、截断、卡顿 | 解码逻辑和 TUI | 编码回退、限流、批量刷新 |

> [!TIP]
> 排错时先确定"失败发生在哪一层"，再改代码。看到 HTTP 200 就去改 Bash，或看到退出码非零就去改模型地址，都会把问题越查越乱。

---

## 验证清单

### Run 与生命周期

- [ ] daemon 收到请求后能够立即返回 `run_id`；
- [ ] Run 完成后 `_running_runs` 中的引用被清理；
- [ ] 两个 Run 的任务目录互相隔离；
- [ ] daemon 关闭时能够取消仍在运行的协程。

### TaskManager 与依赖

- [ ] 四个任务工具共享同一个 `TaskManager`；
- [ ] 创建任务时会拒绝不存在的 `blocked_by`；
- [ ] 完成前置任务后，其他任务中的依赖会自动移除；
- [ ] 循环依赖和自依赖会被拒绝；
- [ ] 同一个 TaskManager 并发创建不会产生重复 ID，单文件替换失败时保留原 JSON；不把它理解为跨进程事务。

### Bash 与 Windows

- [ ] Windows 上实际启动的是预期的 Git Bash；
- [ ] `find`、`head` 和管道命令能够执行；
- [ ] 中文 stdout 和 stderr 可以正确显示；
- [ ] 带空格、中文的文件名不会被错误拆分；
- [ ] 超时后子进程被终止并回收；
- [ ] 非零退出码及返回文本上限内的错误内容会返回给 LLM。

### TUI

- [ ] 连续 token 更新同一个 `LLMStreamBlock`；
- [ ] 同一 Run 的轮次、工具、用量、结束事件会结束当前文本块并渲染 Markdown；
- [ ] 工具执行结束前不能展开详情；
- [ ] 工具块可以折叠和展开；
- [ ] Bash 的返回文本受到大小限制；不误认为 TUI 已有历史长度控制。

---

## 源码索引与学习路线

本文位于 docs/。可以按下面的顺序定位源码；首次学习的连续流程另见 [S3 学习指南](S3-学习指南.md)。

| 顺序 | 文件 | 重点 |
| --- | --- | --- |
| 1 | `src/kama_claude/core/daemon.py` | IPC handler 怎样启动 Run |
| 2 | `src/kama_claude/core/runner.py` | Run 环境、TaskManager 和工具注册表 |
| 3 | `src/kama_claude/core/loop.py` | plan → act → observe 循环 |
| 4 | `src/kama_claude/core/task/model.py` | Task 数据模型和状态 |
| 5 | `src/kama_claude/core/task/manager.py` | 文件 CRUD 和依赖级联 |
| 6 | `src/kama_claude/core/tools/builtin/task_*.py` | 任务工具的 schema 与 invoke |
| 7 | `src/kama_claude/core/tools/builtin/bash.py` | 子进程、超时、退出码和输出 |
| 8 | `src/kama_claude/tui/app.py` | 流式文本与可折叠工具块 |
| 9 | `tests/unit/test_task_manager.py` | 任务 CRUD 和依赖测试 |
| 10 | `tests/unit/test_tui_app.py` | TUI 事件与组件测试 |

### 推荐的分享顺序

1. 用一个复杂目标说明为什么需要任务规划；
2. 展示 daemon 怎样创建 Run 并立即返回 `run_id`；
3. 展示 AgentRunner 怎样创建 TaskManager 并注册工具；
4. 打开一个任务 JSON，解释状态、依赖和整数 ID；
5. 沿着 AgentLoop 展示 `task_create → tool_result → task_update`；
6. 演示一次成功调用和一次失败调用；
7. 用 Windows Bash 问题讲清错误分层；
8. 最后展示 TUI 的流式文字和工具折叠详情。

---

## 后续改进方向

| 方向 | 当前设计 | 建议改进 |
| --- | --- | --- |
| 任务调度 | 已检查依赖、环和任务状态；实际工具仍由模型选择 | 如有需要，再设计执行工具与 task_id 的绑定 |
| 并发安全 | 已有同实例锁、单文件替换写入 | 跨进程文件锁或多文件事务仍需另行设计 |
| 执行安全 | Bash 能运行任意命令 | 沙箱、工作目录边界、命令策略和审计 |
| 工具可靠性 | 复杂工作依赖临时 Bash | 为高频任务提供结构化专用工具 |
| 可观测性 | 已有统一 Trace；任务编号在工具参数和结果中 | 按 run、step、tool 调用编号查看，见 [S3-Trace](S3-Trace-System.md) |
| 界面性能 | 每个 token 都触发更新 | 合并 token 并定时刷新 |

S3 最值得掌握的不是某一个类，而是这条可观察的执行闭环：用户给出目标，LLM 维护计划并选择工具，程序执行并返回结构化结果，模型根据结果继续行动，TUI 同步展示全过程。理解这条主线后，再增加并行调度、数据库存储或执行沙箱，都会有清晰的落点。