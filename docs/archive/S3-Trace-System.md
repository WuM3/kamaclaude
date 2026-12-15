# S3 Trace 系统学习指南

> 从 Agent daemon 黑盒到可回放的系统时间线

> **白话：**“黑盒”指不知道程序里面走到了哪；“时间线”是把各处的经过按记录顺序放在一起；“回放”在本文指查看记录，不会重新执行 Agent。首次学习可先看独立的 [S3 学习指南](S3-学习指南.md)。

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Asyncio](https://img.shields.io/badge/asyncio-异步队列-2E6F9E)
![Format](https://img.shields.io/badge/Trace-JSONL-4C8C4A)
![Level](https://img.shields.io/badge/难度-入门到进阶-E6A23C)

这份指南解释如何为一个 Agent daemon 增加统一的 Trace 系统。它不仅介绍关键代码，还会说明代码背后的设计理由、常见误解，以及遇到问题时如何排查。

如果把 Agent 系统看成一家外卖平台，那么 Trace 就是一套覆盖接单、店内处理、通知推送和厨师沟通的完整监控记录。

> **白话：**本文保留原来的结构和外卖类比，针对当前代码就地修正。Trace 做的是“各处顺手记一笔”，接单、执行和发消息仍由原来的组件负责。

## 目录

- [S3 Trace 系统学习指南](#s3-trace-系统学习指南)
  - [目录](#目录)
  - [学习目标](#学习目标)
  - [为什么需要 Trace](#为什么需要-trace)
  - [用点外卖理解整个系统](#用点外卖理解整个系统)
  - [整体架构](#整体架构)
  - [TraceRecord 统一记录格式](#tracerecord-统一记录格式)
    - [字段解释](#字段解释)
  - [TraceWriter 队列与后台写入](#tracewriter-队列与后台写入)
    - [初始化和启动](#初始化和启动)
    - [提交记录](#提交记录)
    - [消费队列](#消费队列)
    - [正常关闭](#正常关闭)
    - [坑一 后台 task 不等于异步文件 IO](#坑一-后台-task-不等于异步文件-io)
    - [坑二 finally 不能保证 join 永远结束](#坑二-finally-不能保证-join-永远结束)
  - [四个埋点](#四个埋点)
    - [1 SocketServer 记录命令与响应](#1-socketserver-记录命令与响应)
    - [2 IpcEventBroadcaster 记录通知推送](#2-ipceventbroadcaster-记录通知推送)
    - [3 EventBus 订阅者记录内部事件](#3-eventbus-订阅者记录内部事件)
    - [4 TracingProvider 记录模型调用](#4-tracingprovider-记录模型调用)
  - [TracingProvider 与 Wrapper 模式](#tracingprovider-与-wrapper-模式)
    - [为什么需要 step](#为什么需要-step)
  - [CoreApp 如何串联组件](#coreapp-如何串联组件)
    - [正确的关闭顺序](#正确的关闭顺序)
  - [配置文件和环境变量](#配置文件和环境变量)
    - [Windows 中的实际路径](#windows-中的实际路径)
    - [include\_llm\_payload 的取舍](#include_llm_payload-的取舍)
  - [使用 kama trace 验证](#使用-kama-trace-验证)
    - [常用命令](#常用命令)
    - [使用 jq 分析](#使用-jq-分析)
    - [Windows 找不到 jq](#windows-找不到-jq)
  - [完整排查案例](#完整排查案例)
  - [已知限制和改进方向](#已知限制和改进方向)
    - [1 文件不会轮转](#1-文件不会轮转)
    - [2 查询需要全文扫描](#2-查询需要全文扫描)
    - [3 follow 使用文件轮询](#3-follow-使用文件轮询)
    - [4 队列没有容量限制](#4-队列没有容量限制)
  - [学习检查清单](#学习检查清单)
  - [总结](#总结)

## 学习目标

读完后，你应该能够：

- 区分 `events.jsonl` 和 `daemon.jsonl` 的职责；
- 理解 `TraceRecord`、`TraceWriter` 和 `asyncio.Queue`；
- 理解四个埋点分别观察系统的哪个位置；
- 理解 `TracingProvider` 为什么使用 Wrapper 模式；
- 理解 `CoreApp` 如何通过构造函数完成依赖注入；
- 使用 `kama trace`、`jq` 或 PowerShell 分析记录；
- 识别示例代码中同步文件 I/O、异常退出和隐私方面的风险。

## 为什么需要 Trace

上一阶段已经能够将任务事件写入：

```text
runs/<run_id>/events.jsonl
```

它能告诉我们：

- 任务什么时候开始和结束；
- 哪个工具被调用；
- 工具返回了什么；
- LLM 使用了多少 token。

但如果任务结果错误，它无法完整回答：

1. 客户端发送的 `agent.run` 参数是否被正确解析？
2. 工具结果是否真的进入下一轮 LLM `messages`？
3. LLM 返回的是 `tool_use`、`end_turn` 还是错误？
4. EventBus 产生事件后，是否匹配了订阅并完成本端的发送缓冲处理？

因此需要增加一条 daemon 全局时间线：

```text
~/.kama/traces/daemon.jsonl
```

| 文件 | 观察视角 | 适合回答的问题 |
| --- | --- | --- |
| `runs/<run_id>/events.jsonl` | 单次任务 | 这次任务做了什么？ |
| `~/.kama/traces/daemon.jsonl` | daemon 全局时间线 | 数据从哪里来，经过哪些层，最后去了哪里？ |

> [!IMPORTANT]
> `daemon.jsonl` 不是 `events.jsonl` 的替代品。两份文件通过 `run_id` 关联，组合起来才能提供完整证据。

## 用点外卖理解整个系统

假设顾客下单：

> 宫保鸡丁一份，不要辣。

系统组件可以对应为：

| 系统组件 | 外卖场景中的角色 |
| --- | --- |
| 客户端 | 顾客的外卖 App |
| `SocketServer` | 接单和回复窗口 |
| EventBus | 店内广播系统 |
| `IpcEventBroadcaster` | 给顾客发送进度通知的岗位 |
| LLM | 理解要求并决定下一步的厨师 |
| `AnthropicProvider` | 负责联系 Claude 厨师的工作人员 |
| `TracingProvider` | 记录平台和厨师沟通过程的观察员 |
| `TraceWriter` | 汇总所有记录的记录员 |
| `CoreApp` | 安排岗位和管理开店关店的店长 |

一份订单会经过以下链路：

```mermaid
flowchart LR
    A[顾客下单] --> B[接单窗口记录命令]
    B --> C[店内广播订单状态]
    C --> D[通知岗位推送进度]
    C --> E[平台将要求交给厨师]
    E --> F[厨师返回决定或结果]
    B --> G[统一流水账]
    C --> G
    D --> G
    E --> G
    F --> G
```

如果最终收到的菜仍然很辣，Trace 可以帮助确认"不加辣"究竟丢在了哪一段。

## 整体架构

系统记录五种数据流方向：

| Direction | Layer | 含义 |
| --- | --- | --- |
| `CLIENT→CORE` | `ipc` | 客户端发送 JSON-RPC 命令 |
| `CORE→CLIENT` | `ipc` | daemon 返回响应或主动推送事件 |
| `CORE` | `event` | EventBus 发布内部事件 |
| `CORE→LLM` | `llm` | daemon 发起模型调用 |
| `LLM→CORE` | `llm` | daemon 收到模型响应 |

```mermaid
flowchart TB
    Client[客户端]
    Socket[SocketServer]
    Bus[EventBus]
    Broadcaster[IpcEventBroadcaster]
    Wrapper[TracingProvider]
    Provider[AnthropicProvider]
    LLM[Claude API]
    Writer[TraceWriter]
    Queue[(asyncio.Queue)]
    File[(daemon.jsonl)]

    Client -->|CLIENT→CORE command| Socket
    Socket --> Runner[AgentRunner]
    Runner --> Loop[AgentLoop]
    Loop --> Bus
    Socket -->|CORE→CLIENT response| Client
    Bus -->|CORE event| Broadcaster
    Broadcaster -->|CORE→CLIENT push| Client
    Loop --> Wrapper
    Wrapper -->|CORE→LLM api_call| Provider
    Provider --> LLM
    LLM --> Provider
    Provider -->|LLM→CORE api_response| Wrapper

    Socket -. emit .-> Writer
    Bus -. emit .-> Writer
    Broadcaster -. emit .-> Writer
    Wrapper -. emit .-> Writer
    Writer --> Queue --> File
```

## TraceRecord 统一记录格式

每一行 Trace 都使用同一个数据模型：

> **白话：**TraceRecord 就是一张记录卡，下面这些字段是卡片上的栏目。它保存数据，不负责执行工具或选择接收客户端。

```python
from typing import Any, Literal

from pydantic import BaseModel


class TraceRecord(BaseModel):
    ts: str
    direction: Literal[
        "CLIENT→CORE",
        "CORE→CLIENT",
        "CORE",
        "CORE→LLM",
        "LLM→CORE",
    ]
    layer: Literal["ipc", "event", "llm"]
    kind: str
    run_id: str | None = None
    step: int | None = None
    client_id: str | None = None
    data: dict[str, Any]
```

### 字段解释

| 字段 | 作用 |
| --- | --- |
| `ts` | 记录发生时间，用于按时间查看经过 |
| `direction` | 数据流动方向 |
| `layer` | 所属的系统层 |
| `kind` | `command`、`response`、`push`、`event`、`api_call` 等细分类型 |
| `run_id` | 关联某次任务，可以为空 |
| `step` | 关联同一任务中的某个步骤 |
| `client_id` | 区分客户端连接 |
| `data` | 保存不同埋点各自需要的数据 |

> [!WARNING]
> 不要强制要求每条记录都有 `run_id`。收到 `agent.run` 时可能还没有创建任务；`core.ping` 和 `event.subscribe` 也不属于某次 run。

解决方法是把 `run_id` 设计成可选字段。能够关联到任务时填写，无法关联时仍然保留系统记录。

> **白话：**接单时还没有运行编号，command 可以为空；回复已经有 run_id 时会填写。最初的命令可用 data.id 与响应配对；按 run_id 筛选不会保留所有未关联命令。step 是模型调用轮次，client_id 当前表示连接地址，重连后可能改变。

## TraceWriter 队列与后台写入

`TraceWriter` 将"产生记录"和"写入文件"分开。

> **白话：**SocketServer 等提交记录的人先把卡片放进收件箱，后台 _drain 再逐张取出写文件。“消费者”就是这个取出并写入的 Task；它仍在 Core 进程中，不是新进程。

```mermaid
flowchart LR
    P1[SocketServer]
    P2[EventBus]
    P3[Broadcaster]
    P4[TracingProvider]
    Q[(asyncio.Queue)]
    D[_drain task]
    F[(daemon.jsonl)]

    P1 -->|emit| Q
    P2 -->|emit| Q
    P3 -->|emit| Q
    P4 -->|emit| Q
    Q --> D --> F
```

### 初始化和启动

```python
class TraceWriter:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._queue: asyncio.Queue[TraceRecord] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._file: TextIO | None = None
        self._error: BaseException | None = None
        self._stopped = False

    async def start(self) -> None:
        if self._task is not None:
            raise RuntimeError("TraceWriter already started")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._file = self._path.open("a", encoding="utf-8")
        except OSError as exc:
            self._error = exc
            raise
        self._error = None
        self._stopped = False
        self._task = asyncio.create_task(self._drain())
        self._task.add_done_callback(self._on_drain_done)
```

- 构造函数保存目标路径并创建队列；
- `start()` 创建目录并打开 UTF-8 追加文件；无法打开时在此处报错；
- `create_task()` 启动后台消费者 `_drain()`；完成回调 _on_drain_done 补齐意外取消时的资源清理。

### 提交记录

```python
def emit(self, record: TraceRecord) -> None:
    if not self._stopped and self._error is None:
        self._queue.put_nowait(record.model_copy(deep=True))
```

`emit()` 检查写入器状态，深拷贝记录，再放入队列后立即返回。IPC、EventBus 或 LLM 代码不需要等待记录写完。

> **白话：**先拍下“此刻的数据”再排队。后续 messages 继续增加，也不会改掉已经提交的那条历史记录；队列里的记录尚不代表已写入文件。

### 消费队列

```python
async def _drain(self) -> None:
    assert self._file is not None
    try:
        while True:
            record = await self._queue.get()
            try:
                self._file.write(record.model_dump_json() + "\n")
                self._file.flush()
            finally:
                self._queue.task_done()
    except Exception as exc:
        self._error = exc
        logger.exception("Trace write failed (%s); disabling further trace records", self._path)
    finally:
        self._discard_pending()
        self._close_file()
```

当队列为空时，`await self._queue.get()` 会暂停当前协程，把执行权交还事件循环。拿到记录后，它将 Pydantic 模型序列化为一行 JSON。

### 正常关闭

```python
async def stop(self) -> None:
    self._stopped = True
    task = self._task
    if task is None:
        self._discard_pending()
        return
    try:
        await self._queue.join()
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._close_file()
        self._task = None
```

Queue 内部维护未完成任务计数：

```text
put_nowait()  -> 未完成数 +1
get()         -> 取出记录，计数不变
task_done()   -> 未完成数 -1
join()        -> 等待未完成数变成 0
```

> [!CAUTION]
> 队列为空不代表最后一条记录已经写完。消费者可能已经 `get()` 了记录，但仍在执行 `write()`。

因此关闭时需要等待 `join()`，不能只检查 `queue.empty()`。

> **白话：**get 只是把卡片拿到手，task_done 才表示这一项处理结束；join 等“未处理完计数”归零。正常路径是写完后归零；失败时清理计数不能证明记录已经保存成功。

### 坑一 后台 task 不等于异步文件 IO

```python
f.write(...)
f.flush()
```

这两个调用仍然是同步文件操作。`create_task()` 不会自动把它们移动到其他线程。

低频课程项目可以接受这个权衡。高吞吐系统可以使用：

```python
await asyncio.to_thread(write_record, record)
```

也可以使用专门写线程或成熟的异步日志系统。

### 坑二 finally 不能保证 join 永远结束

`finally` 只能保证当前记录调用 `task_done()`。如果写文件抛出异常并导致 `_drain()` 任务退出，队列中的剩余记录将无人处理，`join()` 依然可能一直等待。

**当前已处理这个坑：**捕获写入异常，保存 error 并记录日志，停用后续记录，清理未处理项计数，使 stop 不再卡住；结束回调也处理 Task 第一次执行前就被取消的情况。

> **白话：**记录员坏了，要明确报告“记录没写全”，收拾队列再退出。业务仍可继续，但这段 Trace 可能缺失。当前不会自动重试、轮转或恢复丢掉的记录。

## 四个埋点

四个埋点相当于安装在不同位置的摄像头。

> **白话：**就是在四处各加一次 trace.emit。emit 把卡片交给同一个记录员，不会替原组件接单、调用模型或发送网络消息。

### 1 SocketServer 记录命令与响应

客户端命令解析成功后记录：

```python
if self._trace is not None:
    self._trace.emit(
        TraceRecord(
            ts=datetime.now(UTC).isoformat(),
            direction="CLIENT→CORE",
            layer="ipc",
            kind="command",
            client_id=str(writer.get_extra_info("peername", "<unknown>")),
            data={"method": req.method, "id": req.id, "params": req.params},
        )
    )
```

它能够回答：

> 顾客下单时是否真的提交了"不加辣"？

发送响应：

```python
async def _send(self, writer: asyncio.StreamWriter, msg: BaseModel) -> None:
    writer.write(msg.model_dump_json().encode() + b"\n")
    await writer.drain()
    if self._trace is not None:
        data = msg.model_dump()
        result = data.get("result")
        run_id = result.get("run_id") if isinstance(result, dict) else None
        self._trace.emit(
            TraceRecord(
                ts=datetime.now(UTC).isoformat(),
                direction="CORE→CLIENT",
                layer="ipc",
                kind="error" if isinstance(msg, JsonRpcError) else "response",
                run_id=run_id if isinstance(run_id, str) else None,
                client_id=str(writer.get_extra_info("peername", "<unknown>")),
                data=data,
            )
        )
```

> [!WARNING]
> `StreamWriter.drain()` 是发送缓冲区的背压控制，不代表客户端已经收到或处理了消息。

> **白话：**“背压”是在发送缓冲区积压较多时，先等它腾出空间再继续。通过 drain 说明本端缓冲处理到了这一步，客户端是否已显示结果还要看客户端。ACK 是对方另发一条“我收到了”的确认消息。

如果业务必须确认对方收到，需要在应用协议中增加 ACK。

### 2 IpcEventBroadcaster 记录通知推送

```python
self._trace.emit(
    TraceRecord(
        ts=datetime.now(UTC).isoformat(),
        direction="CORE→CLIENT",
        layer="ipc",
        kind="push",
        run_id=event.get("run_id"),
        client_id=str(
            sender.writer.get_extra_info("peername", "<unknown>")
        ),
        data={
            "sub_id": sub_id,
            "event_type": event.get("type"),
            "seq": event.get("seq"),
        },
    )
)
```

它能够回答：

> 平台有没有向这个顾客推送"订单已开始制作"？

Push 记录不保存完整事件正文。完整事件由 EventBus 的处理函数保存；Push 记录本端通过哪个订阅、给哪条连接写出了什么事件，并用 seq 对应事件序号。

> **白话：**Broadcaster 先把事件放进符合条件连接的队列；_send_loop 取出并 write/drain 后才记 push。sub_id 随队列项传入，同一连接多个订阅也能记对；它不是“界面已显示”的证明。

> [!TIP]
> 一个事件可能推送给多个订阅者。记录 `sub_id`、`event_type`、`seq` 可以避免重复保存大段事件内容。

### 3 EventBus 订阅者记录内部事件

```python
async def _trace_event_handler(self, event: BaseModel) -> None:
    assert self._trace is not None
    data = event.model_dump()
    self._trace.emit(
        TraceRecord(
            ts=datetime.datetime.now(datetime.UTC).isoformat(),
            direction="CORE",
            layer="event",
            kind="event",
            run_id=data.get("run_id"),
            step=data.get("step"),
            data=data,
        )
    )


# CoreApp.run() 启动时登记，和上方函数执行不是同一时刻。
self._bus.subscribe(self._trace_event_handler)
```

Trace 作为 EventBus 的普通订阅者工作，EventBus 本身不需要了解 `TraceWriter`。

> **白话：**subscribe 先存下 _trace_event_handler；以后 bus.publish 的循环取到它，await handler(event) 才执行。这个 handler 在 CoreApp 中，负责把事件转为记录并调用 trace.emit。

如果出现：

```text
CORE event
```

却没有对应的：

```text
CORE→CLIENT push
```

说明内部事件已经产生。先核对客户端是否订阅了该类型及运行范围；本来就没订阅时没有 push 是正常的。预期应收到时，再查连接和发送阶段。

### 4 TracingProvider 记录模型调用

```python
class TracingProvider:
    def __init__(
        self,
        inner: LLMProvider,
        trace: TraceWriter,
        *,
        include_payload: bool = True,
    ) -> None:
        self._inner = inner
        self._trace = trace
        self._include_payload = include_payload
```

调用模型前记录 `api_call`，正常返回后记录 `api_response`。下面是调用顺序示意，api_call_record / api_response_record 是说明用名字；实际源码在 chat() 中直接构造 TraceRecord，完整实现见 [trace/provider.py:34](../../src/kama_claude/core/trace/provider.py#L34)：

```python
async def chat(
    self,
    messages,
    tool_schemas,
    bus,
    run_id,
    *,
    step: int = 0,
) -> LlmResponse:
    self._trace.emit(api_call_record)

    started = time.monotonic()
    result = await self._inner.chat(
        messages,
        tool_schemas,
        bus,
        run_id,
        step=step,
    )
    latency_ms = int((time.monotonic() - started) * 1000)

    self._trace.emit(api_response_record)
    return result
```

它能够回答：

> 平台有没有把"不加辣"传给厨师？厨师返回了什么？用了多久？

> [!WARNING]
> 如果 `inner.chat()` 抛出异常，后面的 `api_response` 不会执行。

当前已补充错误和取消记录：api_error 表示模型调用异常，api_cancelled 表示等待被取消。记录后原异常继续抛给 Loop，下面是当前异常分支：

```python
try:
    result = await self._inner.chat(messages, tool_schemas, bus, run_id, step=step)
except (Exception, asyncio.CancelledError) as exc:
    kind = "api_cancelled" if isinstance(exc, asyncio.CancelledError) else "api_error"
    self._trace.emit(
        TraceRecord(
            ts=_now(),
            direction="LLM→CORE",
            layer="llm",
            kind=kind,
            run_id=run_id,
            step=step,
            data={
                "error_type": type(exc).__name__,
                "error_message": str(exc),
                "latency_ms": int((time.monotonic() - t0) * 1000),
            },
        )
    )
    raise
```

## TracingProvider 与 Wrapper 模式

不建议把 Trace 直接写入 `AnthropicProvider`：

```text
AnthropicProvider
├── 组织 Claude API 请求
├── 解析 Claude API 响应
├── 记录 Trace
└── 处理 Trace 配置
```

这样会让一个类承担过多职责。

Wrapper 模式把职责拆开：

> **白话：**Wrapper 就是在外面包一层同名 chat：Loop 先调记录员的 chat，记录员再调里面真正的 Provider.chat，结果回来后记一笔再返回 Loop。Trace 记录的是 Provider 参数和解析结果，不包含所有 HTTP 请求头或内层新增的 system/cache 参数。

```mermaid
sequenceDiagram
    participant AG as AgentLoop
    participant TR as TracingProvider
    participant PR as AnthropicProvider
    participant API as Claude API

    AG->>TR: chat messages step
    TR-->>TR: emit api_call
    TR->>PR: chat messages step
    PR->>API: HTTP request
    API-->>PR: model response
    PR-->>TR: LlmResponse
    TR-->>TR: emit api_response
    TR-->>AG: LlmResponse
```

这样做的结果是：

- `AnthropicProvider` 只关心如何调用 Claude；
- `TracingProvider` 只关心如何观察调用；
- `AgentLoop` 只依赖 `LLMProvider` 接口；
- 将来替换其他模型 Provider 时，Trace 包装仍然可以复用。

> [!NOTE]
> "解耦"不是完全没有关系。两者仍然依赖共同的 `LLMProvider` 接口；接口变化时，实现仍可能需要同步修改。

### 为什么需要 step

同一个任务可能多次调用模型：

```text
run=123 step=1  模型要求调用工具
run=123 step=2  模型读取工具结果
run=123 step=3  模型生成最终答案
```

因此接口增加：

```python
async def chat(self, messages, tool_schemas, bus, run_id, *, step: int = 0):
    ...  # 此处只展示 step 参数位置，完整实现见 Provider.chat
```

- `*` 表示 `step` 必须通过名称传入；
- `step: int` 表示预期为整数；
- `= 0` 为旧调用提供默认值。

调用时写成：

```python
response = await provider.chat(
    messages=context.messages,
    tool_schemas=tool_schemas,
    bus=bus,
    run_id=run_id,
    step=context.step,
)
```

## CoreApp 如何串联组件

`CoreApp` 相当于店长，负责创建唯一的 `TraceWriter`，再把它交给各组件。

```python
if self._config.trace.enabled:
    trace_path = Path(self._config.trace.file).expanduser()
    self._trace = TraceWriter(trace_path)
    await self._trace.start()
    self._bus.subscribe(self._trace_event_handler)

self._bus.unsubscribe(self._broadcaster.handle)
self._broadcaster = IpcEventBroadcaster(trace=self._trace)
self._bus.subscribe(self._broadcaster.handle)

server = SocketServer(
    self._config.host,
    self._config.port,
    self._broadcaster,
    trace=self._trace,
)

runner = AgentRunner(
    self._config,
    bus=self._bus,
    trace=self._trace,
)
```

这是一种构造函数注入：

```python
class SocketServer:
    def __init__(
        self,
        host: str,
        port: int,
        broadcaster: IpcEventBroadcaster | None = None,
        trace: TraceWriter | None = None,
    ) -> None:
        self._trace = trace
        # 其他字段省略；此处只展示 trace 对象怎样保存
```

所有组件拿到的是同一个对象引用，因此共用同一队列和同一个输出文件。

> **白话：**“构造函数注入”就是 Core 先创建一个 TraceWriter，再把它作为参数交给各组件。例子合在一起展示传参，实际发生在启动方法和接单方法中；不是再为每个组件创建一个记录员。

### 正确的关闭顺序

```mermaid
flowchart LR
    A[停止接收新请求] --> B[取消并等待运行 Task 及收尾 Task]
    B --> C[停止 server 和 broadcaster]
    C --> D[trace.stop 等待队列清空]
    D --> E[daemon 退出]
```

> [!CAUTION]
> 不要先停止 `TraceWriter`，再停止仍然可能调用 `emit()` 的组件。

## 配置文件和环境变量

默认配置路径：

```text
~/.kama/config.toml
```

配置示例：

```toml
[trace]
enabled = true
file = "~/.kama/traces/daemon.jsonl"
include_llm_payload = true
```

对应环境变量：

| TOML 配置 | 环境变量 | 含义 |
| --- | --- | --- |
| `trace.enabled` | `KAMA_TRACE_ENABLED` | 是否启用 Trace |
| `trace.file` | `KAMA_TRACE_FILE` | Trace 文件路径 |
| `trace.include_llm_payload` | `KAMA_TRACE_INCLUDE_LLM_PAYLOAD` | 是否保存完整 LLM 内容 |

当前配置取值优先级是：

```text
代码默认值 -> config.toml -> .env -> 系统环境变量
```

优先级高的值覆盖低的值。实际 get_config() 会先加载 .env，以便其中的 KAMA_CONFIG 决定 TOML 路径；load_dotenv(override=False) 不覆盖已存在的环境变量，随后再把最终环境变量应用到配置。

### Windows 中的实际路径

```text
~/.kama/config.toml
=> C:\Users\<用户名>\.kama\config.toml

~/.kama/traces/daemon.jsonl
=> C:\Users\<用户名>\.kama\traces\daemon.jsonl
```

如果设置：

```dotenv
KAMA_CONFIG=~/.kama/config.toml
```

它只指定程序去哪里读取配置，并不会自动创建文件。

> [!TIP]
> `config.toml` 通常需要手动创建；`daemon.jsonl` 会在启用 Trace 并启动 daemon 后生成。它们默认不在项目源码目录中。

### include_llm_payload 的取舍

默认开启，可以检查完整的 messages 和工具定义；关闭时模型请求只留消息数和工具数，响应只留停止原因、用量和耗时。

> **白话：**Payload 是这次通信携带的具体内容。这个开关只控制模型层记录；command 和内部 event 仍可能带有用户目标、工具参数和输出，因此不是整个 Trace 的脱敏开关。

建议：

- 本地调试按需开启；
- 生产环境默认只保存摘要；
- 对 Trace 文件设置访问权限；
- 建立过期清理或脱敏策略。

## 使用 kama trace 验证

### 常用命令

```powershell
# 新开的 PowerShell 终端先进入项目并单独激活
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
$env:PYTHONUTF8 = "1"

# Core 已启动且 Trace 已开启后：
kama trace
kama trace --layer llm
kama trace --raw
kama trace --follow

# 将示例值替换为实际 run_id
kama trace "20261103-073627-示意编号"
```

### 使用 jq 分析

可选：已安装 jq 时，沿用上节激活后的终端，筛选模型调用并统计消息数量。完整内容记录需开启；没装 jq 可以直接看下一节 PowerShell 写法：

```bash
kama trace --raw | jq 'select(.kind == "api_call") | .data.messages | length'
```

输出：

```text
1
1
1
```

它表示：

- 找到了三条 `api_call` 记录；
- 每条记录的 `messages` 数组都有一个元素；
- 不代表一个字或一个 token；
- 也不保证三次调用属于同一个 `run_id`。

### Windows 找不到 jq

安装：

```powershell
winget install --id jqlang.jq --exact
```

或者直接使用 PowerShell：

```powershell
kama trace --raw | ForEach-Object {
    $record = $_ | ConvertFrom-Json
    if ($record.kind -eq "api_call") {
        ($record.data.messages | Measure-Object).Count
    }
}
```

> [!WARNING]
> 从网页复制命令时，请使用英文直引号 `'` 和 `"`。不要使用中文弯引号，也不要把 `api_call` 写成 Markdown 转义形式 `api\_call`。

## 完整排查案例

假设顾客要求"不加辣"，最终得到的结果却仍然很辣。

```mermaid
flowchart TD
    A{command 中有不加辣吗}
    B[检查客户端请求和参数解析]
    C{api_call messages 中有不加辣吗}
    D[检查上下文构造和消息传递]
    E{api_response 是否符合预期}
    F[检查模型响应和 stop_reason]
    G{CORE event 是否存在}
    H[检查业务流程或 EventBus 发布]
    I{push 是否存在}
    J[检查订阅关系和广播连接]
    K[结合 events.jsonl 检查工具执行]

    A -->|否| B
    A -->|是| C
    C -->|否| D
    C -->|是| E
    E -->|否| F
    E -->|是| G
    G -->|否| H
    G -->|是| I
    I -->|否| J
    I -->|是| K
```

建议按以下顺序检查：

1. `CLIENT→CORE command`：`params` 是否包含"不加辣"；
2. `CORE event`：任务是否按预期开始和推进；
3. `CORE→LLM api_call`：`messages` 是否仍然包含要求；
4. `LLM→CORE api_response`：模型返回 `tool_use`、`end_turn` 还是错误；
5. `CORE→CLIENT push`：结果是否推送给正确订阅者；
6. 使用 `run_id` 关联 `events.jsonl`，确认工具调用和模型步骤互相印证。

这种方法可以逐层缩小排查范围，而不是在大量普通日志中猜测。

## 已知限制和改进方向

### 1 文件不会轮转

`daemon.jsonl` 会持续增长。

> **白话：**“轮转”是文件到一定大小后换一个新文件，旧文件另存。当前还没有自动做这件事。

改进方向：

- 根据文件大小进行轮转；
- 限制保留文件数量；
- 对旧记录压缩归档；
- 定期删除超过保留期的文件。

### 2 查询需要全文扫描

```bash
kama trace <run_id>
```

需要扫描整个文件。文件很大时，查询速度会下降。

> **白话：**没有按 run_id 建目录索引，查某次运行时仍要一行行看，再筛出对应编号。

改进方向：

- 按日期拆分文件；
- 为 `run_id` 建立索引；
- 将长期 Trace 导入 SQLite 或日志平台。

### 3 follow 使用文件轮询

`--follow` 每隔约 50 ms 检查追加内容；当前从同一个文件位置衔接历史和新内容，半行会等完整后再解析。它只是查看记录，不重新执行任务。课程项目通常可以接受，高频场景可考虑专门通道。

### 4 队列没有容量限制

默认 `asyncio.Queue()` 是无界队列。如果磁盘持续跟不上生产速度，内存会不断增长。

可考虑：

```python
self._queue = asyncio.Queue(maxsize=10_000)
```

但使用有界队列后，需要明确队列已满时是阻塞、丢弃、采样还是降级。

> **白话：**“有界”就是限定能排多少条；“阻塞”等空位，“丢弃”不保留某些记录，“采样”只留一部分，“降级”暂时少记细节。这些满队列策略当前未实现。

## 学习检查清单

- [ ] 能解释 `events.jsonl` 与 `daemon.jsonl` 的区别
- [ ] 能说出五种 `direction`
- [ ] 能解释 `put_nowait()`、`task_done()` 和 `join()` 的关系
- [ ] 知道 `_drain()` 是项目自己的消费者，不是 `StreamWriter.drain()`
- [ ] 知道网络 `drain()` 不代表客户端确认收到
- [ ] 能说出四个埋点分别记录什么
- [ ] 能解释为什么 `TracingProvider` 使用 Wrapper 模式
- [ ] 能解释 `*, step: int = 0` 的含义
- [ ] 能找到 Windows 中的 `config.toml` 和 `daemon.jsonl`
- [ ] 能使用 `kama trace --raw` 分析原始记录
- [ ] 知道完整 LLM Payload 带来的隐私和存储风险
- [ ] 知道示例 `TraceWriter` 仍有哪些工程限制

## 总结

Trace 系统的重点不是"多写一些日志"，而是把客户端、daemon 内部和模型调用放在同一条时间线上。

继续使用点外卖的比喻：

- `events.jsonl` 告诉我们订单做到了哪一步；
- `daemon.jsonl` 告诉我们顾客要求如何传到平台、如何传给厨师，以及结果如何返回顾客；
- `run_id` 将两份记录连接成完整的排查证据链。

当系统出现问题时，我们不再只能看到"订单失败"，而是能够准确判断问题发生在接单、店内广播、通知推送，还是厨师沟通环节。
