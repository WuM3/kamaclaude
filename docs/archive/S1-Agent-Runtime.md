# S1：从命令入口跟完一次真实的工具调用

本文按本仓库 `stage/s1`（基于 `6ef78b4`，包含本次未提交修复）的实际源码讲解。先运行，再补基础，最后跟踪成功路径与异常路径。每个小节可以单独读。

这里的行号已按当前源码核实，源码继续变动后应重新核实。第 4 节先说明组件职责，再按时序图解释每次交接，关键源码位置集中在节尾供定位。

## 1. S1 相对自己的 S0 增加了什么

对比对象是本地真实存在的 `stage/s0`，通过 `git diff stage/s0..stage/s1` 阅读，没有切换分支。

S0 已有配置、日志、Typer 命令行，以及 `kama-core` 与 `kama ping` 之间的 TCP 探活。S1 保留这条路径，新增 `kama run --goal "..."`。这个命令直接在自己的进程里运行 Agent：调用远程模型，根据模型返回的工具请求执行本地工具，把结果送回模型，直到模型回答完成或达到限制。

| 原先遇到的问题 | S1 增加的实现 | 解决方式 |
| --- | --- | --- |
| 探活只能知道服务在不在，不能完成用户目标 | `cli/main.py:38` 的 `run`、`runner.py:43` 的 `AgentRunner.run` | 把一次目标组装为一次完整运行 |
| 模型不能直接读取你电脑里的文件 | `tools/registry.py:6`、`tools/builtin/read_file.py:21` | 告诉模型有哪些工具，再由本地程序执行工具 |
| 模型下一次请求不知道上次发生了什么 | `context.py:8` 的 `ExecutionContext` | 保存用户目标、模型请求和工具结果，每轮重新带上历史 |
| 一次模型回复不一定完成任务 | `loop.py:34` 的 `AgentLoop.run` | 工具结果回填后继续调用模型；`end_turn` 才标记成功 |
| 看不到执行到哪一步、事后也难排查 | `events/bus.py:10`、`events/writer.py:14`、`cli/commands/run.py:24` | 同一事件依次交给终端打印器和文件记录器 |
| 模型持续要求工具时可能无限循环 | `config.py:17`、`loop.py:76` | 默认最多 20 轮模型决策 |

上表中的源码路径均相对于 `src/kama_claude/core/`，CLI 路径除外。

### README 与实际代码的核对

本次按 README 描述的 S1 功能目标补齐实现；没有只依据标题认定代码已经完成。

| README 描述 | 核对结果与本次处理 | 当前源码依据 |
| --- | --- | --- |
| 模型 → 工具 → 消息回填 → 再次模型调用 | 原先已存在；真实运行再次验证 | `loop.py:44`、`:63`、`:68`、`:71` |
| 模型异常也由 `finally` 发布 `step.finished` | 原先模型报错会直接 `break`，漏掉事件；现已补齐 | `loop.py:81` |
| 异常收尾、事件落盘 | 新增未预期循环异常的运行收尾；取消也保留结束事件 | `runner.py:68` |
| 相对路径读取与路径安全处理 | 原先接受绝对路径，只检查 `..`；现增加绝对/带盘符路径拒绝和解析后目录检查 | `read_file.py:11`、`:40` |
| asyncio 驱动工具调用 | 原先在异步函数里同步读取整个文件；现在线程中最多读取 512 KiB + 1 字节，再返回前 512 KiB 文本 | `read_file.py:18`、`:50` |
| Prompt Caching 接入 | 已发送缓存标记，并记录服务端返回的两个缓存统计字段；本次统计均为 0，不能据此说缓存命中 | `llm/provider.py:49`、`:76` |
| 表格把 `invoke_tool()` 写在 `registry.py` | 实际函数在 `tools/invocation.py`；注册表负责保存和查找工具 | `tools/invocation.py:49` |
| Python 3.11+ 徽章 | 当前项目配置要求 `>=3.12,<3.13`，本机 `.venv` 为 3.12.3；运行按项目配置 | `pyproject.toml:12` |
| 示意图把双进程放在 S2 | 自己的 S0 已有双进程 TCP 探活，且 S1 没有删除它；新增 Agent 运行路径仍是单进程 | `core/app.py`、`cli/commands/ping.py` 与 S0 无分支差异；`cli/main.py:47` 直调本地函数 |
| “八事件链路” | 不能把标题当成事件数量约束；当前 S1 路径定义了 10 种相关事件类型，成功运行不会触发失败类型 | `core/bus/events.py:16` 起 |
| 深度指南链接 | 原先文件不存在，本文补齐此链接 | 当前文件 |

本次还让失败运行显示 `reason` 并以退出码 1 结束。这样终端脚本能区分“程序结束了”和“目标成功了”。成功为 0，Ctrl+C 为 130。

## 2. 在项目 .venv 里亲手运行

已核实当前 `.venv` 存在、Python 是 3.12.3、项目和依赖已安装；`.env` 里已有 API key、服务地址和模型配置。不会在本文显示密钥，也不需要重建环境。

### 终端 1：执行一次目标

在 Windows PowerShell 中执行：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -c "import sys; print(sys.executable)"

# 使用 UTF-8；把本次普通日志也放在项目内。
$env:PYTHONUTF8 = "1"
$env:KAMA_LOG_FILE = "runs/s1-verification.log"

kama run --goal "请调用 read_file 读取 examples/s1/sample.txt，只报告文件中的 magic number，不要读取其他文件。"
$LASTEXITCODE
```

Python 路径应指向本项目 `.venv\Scripts\python.exe`。新增的 `examples/s1/sample.txt` 内容为：

```text
The magic number is 7391.
```

本次实际执行的输出如下；HTTP 日志已省略：

```text
[run] 20261029-185833-3792ba
[step 1] planning...
[tool] read_file {"path": "examples/s1/sample.txt"}
[tool] read_file ✓  0ms
[step 1] done
[step 2] planning...
文件中的 magic number 是 **7391**。
[step 2] done
[run] success  2 steps  3.9s
```

再运行时，run ID、文字分块、耗时、模型措辞和轮数可能变化；判断成功主要看工具确实被调用、答案为 7391、最终为 `success`，退出码为 0。

这条命令无需启动 `kama-core`。执行完会回到 PowerShell 提示符，无需保持服务运行。运行中按 Ctrl+C 可以请求取消。

### 终端 2：观察事件，可选

每个新终端都要分别进入目录、激活 `.venv`：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1

# 自动选最新一次已经创建事件文件的运行。
$eventFile = Get-ChildItem .\runs\*\events.jsonl |
    Sort-Object LastWriteTime -Descending |
    Select-Object -First 1

# 一行是一个独立的 JSON 对象，逐行解析。
$events = Get-Content -LiteralPath $eventFile.FullName -Encoding UTF8 |
    ForEach-Object { $_ | ConvertFrom-Json }
$events | Select-Object type, step, tool_name, status, reason | Format-Table
$events | Where-Object { $_.type -eq "llm.usage" } | Format-List
```

需要边运行边看时，可在该文件已经生成后执行：

```powershell
Get-Content -LiteralPath $eventFile.FullName -Encoding UTF8 -Wait
```

这里 Ctrl+C 只停止终端 2 的文件观察，不会取消终端 1 的 Agent。终端 1 不会因为终端 2 未启动而受影响。

要定位本文这次真实运行，直接使用：

```powershell
Get-Content .\runs\20261029-185833-3792ba\events.jsonl -Encoding UTF8
```

run ID 的时间部分由 `runs.py:21` 使用 UTC 生成，因此与本地北京时间的小时数不同。

### 配置是怎样被找到的

`core/config.py:49` 先创建默认配置，`:53` 读取当前目录 `.env`，`:55` 查找配置文件，最后 `:65` 用环境变量覆盖配置字段。系统环境变量已存在时，`.env` 不会覆盖它。

对 `KAMA_*` 配置字段，最终优先级是：系统环境变量 > `.env` 环境变量 > TOML > 默认值。TOML 默认位置是 `~/.kama/config.toml`，可由 `KAMA_CONFIG` 改变。

`ANTHROPIC_API_KEY` 由 Provider 读取；可选 `ANTHROPIC_BASE_URL` 由已安装的 SDK 读取；`KAMA_LLM_DEFAULT_MODEL` 进入 `config.llm.default_model`。SDK 使用 Anthropic 消息格式不等于本次模型必定是 Claude。本次事件中记录的实际模型是 `deepseek-v4-flash`。

## 3. 先补足这条路径必需的基础

### 3.1 本地函数调用与服务调用

平常写 `result = read_file(path)`，同一进程可以直接把参数交给函数，并拿到返回值。

远程模型运行在另一台机器上。本机只能把“用户说了什么、历史记录、可用工具说明”变成 HTTP 请求发过去，等待服务器的响应。项目中的 SDK（第三方库提供的 Python 接口）替我们处理连接、请求格式和响应读取。

本次边界是：

```text
本机 kama 进程：CLI、Runner、AgentLoop、Provider、工具、事件处理器
       │
       └── HTTP 请求与响应 ── 远程模型服务

本机 kama 进程中的读盘工作线程：只负责读文件字节，再把字节交回事件循环
```

没有 CLI → 常驻 Core 的 TCP 请求。Provider 是本机的 Python 对象；真正跨机器的是 Provider 内部 SDK 发出的模型请求。

### 3.2 模型请求调用工具，不等于模型已经执行工具

模型返回：

```python
{"name": "read_file", "input": {"path": "examples/s1/sample.txt"}}
```

这只是一份“希望执行什么”的数据。本地程序必须查找 `read_file` 对应的对象、检查参数、运行它，再把结果作为下一次模型请求的消息内容。否则远程模型拿不到你电脑里的文件。

Schema 是“工具的名字、说明和参数格式”。发给模型的是这个说明字典，不是 Python 函数本身。

### 3.3 coroutine、Task 和事件循环

协程是可以在等待处暂停、稍后从原位置继续的函数执行过程。调用 `async def` 定义的函数，先得到协程对象；仅仅调用不会立即跑完函数体。

```python
coro = runner.run(goal)  # 先得到协程对象
context = asyncio.run(coro)  # 建立事件循环，把协程作为主任务运行，并等待结果
```

Task 是事件循环追踪和调度一个协程的单位。事件循环负责让就绪的任务继续运行；某个任务等网络时，它可以先处理其他已就绪任务。

`async def` 不会自动创建进程或线程。项目的主逻辑在同一个进程中运行；`read_file.py:50` 的 `asyncio.to_thread()` 才明确把读盘工作交给同一进程的另一个线程。

### 3.4 await 是当前调用链的等待点

```python
response = await provider.chat(...)
context.add_assistant_message(...)
```

当前 Agent 任务必须等 `chat()` 返回，才能保存完整回复。等网络结果尚未就绪时，它可以暂停，把运行机会交给事件循环。`await` 后面的保存动作不会提前执行。

有两件不同的事：

| 判断对象 | 判断依据 |
| --- | --- |
| 程序为什么采用异步 | 经常等网络，并希望等待期间仍能处理取消等其他工作 |
| 某一行为什么写 `await` | 被调用接口返回可等待对象，并且这里需要它的结果或完成状态 |

`await bus.publish(...)` 也必须写 `await`，因为它是异步接口；但当前两个事件订阅者处理事件时没有内部等待步骤，可能马上完成，未必真的发生任务切换。

连续的 `await a()`、`await b()` 通常依次执行。这里多个工具也逐个执行，没有使用 `gather()` 并发执行。S1 的异步接口主要建立正确的等待和取消链路，并不代表已经存在多目标并发调度。

### 3.5 注册、调用与通知

```python
bus.subscribe(printer.handle)  # 保存方法引用，此时没有打印事件
await bus.publish(event)       # 取出引用，用这个事件调用方法
```

`printer.handle` 是绑定到这个打印器对象的方法引用，`printer.handle(event)` 才是调用。

`EventBus` 是保存订阅函数并依次调用它们的小类，没有额外的服务进程，也没有后台队列。它让“推进任务”的代码不必知道终端如何打印、JSONL 如何写。

`ToolRegistry.register(ReadFileTool())` 则保存一个工具对象；稍后通过名字取出对象，再调用其 `invoke()`。工具注册也没有立即读取文件。

### 3.6 async with 与 async for

`async with` 在进入时等待对象的 `__aenter__()`，离开时等待 `__aexit__()`，用于配对打开和释放资源。本项目用它管理事件文件，也用它管理每次模型响应流。

`async for text in stream.text_stream` 是逐块等待远程文本。每拿到一块就可以打印；整条回复可能还没有结束。事件名虽然是 `llm.token`，实际 `token` 字段保存的是 SDK 给出的文本块，未必正好对应模型的一个 token。

## 4. 跟着时序图，看一次任务怎样被接力完成

沿用前面已经实际跑通的任务：**读取 examples/s1/sample.txt，告诉用户里面的 magic number。** 文件内容是 The magic number is 7391.

先围绕这件事理解职责和交接。变量初始化、序列化和异步接口的逐行细节放到需要时再查。

### 4.1 README 中的五个核心组件，各自管什么

| 核心组件 | 放到这次任务里，它负责什么 | 怎样记住它 |
| --- | --- | --- |
| ExecutionContext | 保存目标、消息历史、步数和状态。例如记录“模型要求读文件”和“文件返回了什么” | 本次任务的记录本，代码中通常叫 context |
| AgentLoop | 一轮轮问模型；根据回复执行工具或结束；把过程写进记录本 | 负责把任务往下推进，后文简称 Loop |
| LLMProvider | 把历史和工具说明交给远程模型，再把回复整理为本地程序能用的结果 | 负责模型通信，后文简称 Provider |
| ToolRegistry / invoke_tool | 注册表登记工具、提供工具说明、按名字查找；invoke_tool 负责检查必填参数、限制执行时间并调用工具 | 负责接下模型的工具请求，安排本地执行 |
| EventBus | 把“步骤开始”“工具完成”等消息依次交给终端打印器和事件文件写入器 | 负责通知执行进度 |

还有两个时序图中的角色：**CLI 接收用户命令；AgentRunner 负责整次运行的准备和收尾，后文简称 Runner。** Runner 准备好后，才调用 Loop 推进每一轮。

这里 LLMProvider 是接口约定；当前真正执行模型通信的类叫 AnthropicProvider。时序图沿用 README 的 LLMProvider 名称，后文说 Provider 时，就是指这个实际对象。

这些组件大多是同一个本机进程中的 Python 对象；远程模型服务才在网络另一端。一个组件不等于一个独立进程。

### 4.2 先读时序图：横向找接手者，纵向看先后

参考 README 的图，把本次操作明确展开为两轮。图中“工具执行”合并了 invoke_tool、注册表和文件工具，4.5 再展开它们各自的工作；进度通知放在 4.8 集中说明。

实线箭头表示调用，虚线箭头表示返回。往右调用后，结果通常还要回到左边的调用者，调用者才继续自己的工作。

```mermaid
sequenceDiagram
    participant C as CLI：接收命令
    participant R as Runner：准备与收尾
    participant L as Loop：推进每轮
    participant P as Provider：模型通信
    participant T as 工具执行：查找并读文件

    C->>R: 开始运行：读取 sample.txt 中的数字
    R->>R: 准备模型接口、工具、context 和事件记录
    R->>L: run(context)，开始推进任务
    Note over R,L: Runner 等待整个 Loop 结束

    L->>P: 第一轮：目标 + 工具说明
    Note over L,P: Loop 等待完整模型回复
    P-->>L: tool_use：请用 read_file 读取该文件
    L->>L: 把模型的工具请求记入 context
    L->>T: invoke_tool：执行这次读取请求
    Note over L,T: Loop 等待工具结果
    T-->>L: ToolResult：文件内容包含 7391
    L->>L: 把工具结果记入 context

    L->>P: 第二轮：目标 + 工具请求 + 工具结果
    P-->>L: end_turn：最终答案是 7391
    L->>L: 记录回答，状态改为 success
    L-->>R: 循环结束
    R->>R: 发布运行结束事件，关闭事件文件
    R-->>C: 返回最终 context
```

**两轮的原因：第一轮模型提出“我要读文件”，本地读完以后，第二轮模型才得到文件内容。**

下面按图中的交接走，每到一个角色，都重新说明它当下的职责。

### 4.3 接收目标，交给负责整次运行的 Runner

**当前接手者：CLI，负责把命令变成程序能使用的目标。**

你执行 kama run --goal ...，命令行解析器把 --goal 后面的中文交给 cli/main.py 中的 run()。它加载配置和日志，再调用 cmd_run()，由后者启动 Runner.run(goal)。

交给 Runner 的主要信息是：**“这一次要读取 examples/s1/sample.txt，并报告数字。”**

**接下来接手的是 Runner，负责让这一次运行具备可执行的条件。** 它准备模型通信对象，登记 read_file 工具，建立运行目录、事件记录，以及 ExecutionContext 这个任务记录本。

刚准备好时，记录本里只有用户目标：步数为 0，状态为 running。登记工具只是让程序知道“read_file 对应哪个工具对象”，此时还没读取文件。

准备完成后，Runner 调用 AgentLoop.run(context)。**接下来的接手者 Loop 负责推进每轮工作。Runner 暂停在这次调用处，等待整个循环完成，再回来收尾。**

为什么需要这一层交接：整次运行的资源管理由 Runner 负责，多轮模型与工具交互由 Loop 负责，两部分可以分别理解和复用。

### 4.4 Loop 第一次问模型，Provider 把模型的工具请求带回来

**当前接手者：Loop，负责根据当前记录推进一轮。**

Loop 看到任务仍在 running，于是把步数改为 1。现在只有用户目标，还缺少如何完成目标的模型回复，所以 Loop 调用 Provider.chat()。

**接下来接手的是 Provider，负责与远程模型通信。** Loop 交给它两类信息：用户目标，以及“本地有 read_file 工具，它需要 path 参数”的说明。

Provider 把这些信息通过模型服务请求发出去，等待并整理回复。本次第一轮得到的核心意思是：

> 我需要调用 read_file，参数 path 是 examples/s1/sample.txt。

回复里的 stop_reason 是 tool_use，意思是“这一轮要求调用工具”。这还是一份请求数据，文件内容尚未读取。

**Provider 返回以后，回到 Loop。Loop 仍负责决定下一步走哪个代码分支。** 它看到 tool_use，就先把模型的工具请求记入 context，再调用 invoke_tool()，把读取请求交给本地工具执行流程。

这里的决定分工是：模型提出要使用哪个工具，Loop 根据回复组织本地执行。

### 4.5 工具请求怎样变成一次真实读取，结果又回到哪里

**当前接手者：invoke_tool()，负责统一安排一次工具调用。**

Loop 交给它的是工具名 read_file，以及参数 path = examples/s1/sample.txt。它先通过 ToolRegistry 查名字。

**这时用到的 ToolRegistry 是工具注册表，职责是“按名字取出先前登记的工具对象”。** 它查到 read_file 对应 ReadFileTool 对象，把对象返回给 invoke_tool()；注册表本身没有读取文件。

invoke_tool() 检查必填参数后，用默认 10 秒的等待上限调用这个对象的 invoke() 方法。

**现在真正接手读取的是 ReadFileTool.invoke()，负责路径检查和取得文件内容。** 这次路径检查通过，读盘工作交给同一本机进程的工作线程，最终得到文本：

> The magic number is 7391.

文件工具把文本放入 ToolResult，标记 is_error=False，然后返回。这个返回要走两段：

1. **先回到 invoke_tool()。** 这个函数还要发布“工具调用完成”事件，然后返回结果。
2. **再回到等待它的 Loop。** Loop 拿到 ToolResult，下一步才能处理读取结果。

此刻任务的进展是：**本机程序已经拿到包含 7391 的文件内容，远程模型还没有收到这份内容。** 读文件的函数返回，只是在本机函数之间传递结果。

这一段保留的关键代码位置是 invoke_tool() 中“注册表查找”和“等待工具调用”，以及 ReadFileTool.invoke() 中“取得文件内容”。

### 4.6 Loop 把结果写进记录本，再请 Provider 发给模型

**当前重新接手的是 Loop，负责把工具结果接入下一轮。**

Loop 调用 context.add_tool_result()。

**这时使用的 context 是 ExecutionContext 任务记录本。add_tool_result() 负责保存结果，让它能出现在后续模型输入里。** 它把刚读到的文本与原先的工具请求 ID 对应起来。

历史现在相当于三条对话：

```text
用户目标：读取 examples/s1/sample.txt，报告数字。
模型请求：我要调用 read_file 读取这个文件。
工具结果：这次读取返回 The magic number is 7391.
```

第三条在实际消息协议中使用 user 角色承载 tool_result，这是程序自动加入的工具结果，不需要用户再输入。

保存后，本轮结束。任务尚未标记完成，Loop 进入第二轮，步数变为 2，再次调用 Provider.chat()，把上面的完整历史交过去。

**第二次接手的 Provider 仍然负责模型通信。** 它这次发出的历史里有真实文件内容，因此远程模型现在才知道文件中写了 7391。

这就是“消息回填”存在的原因：本地工具得到的事实，必须变成模型下一次能看见的输入。

### 4.7 模型给出答案，Loop 结束，再交回 Runner 收尾

**当前是 Provider 在处理第二次模型通信。** 这次模型已经读到了工具结果，回答“文件中的 magic number 是 7391”，并返回 stop_reason=end_turn，表示本轮正常结束。

Provider 把完整回复返回给 Loop。

**重新接手的 Loop 负责判断是否还要继续。** 它先把最终回答写入 context，再根据 end_turn 设置 status=success。下一次检查时发现任务已经结束，于是退出循环。

Loop 修改的是与 Runner 共享的同一个 context。循环结束后，控制权回到先前等待它的 Runner。

**重新接手的 Runner 负责整次运行的收尾。** 它从 context 读到 success 和步数 2，发布 run.finished，关闭事件文件，最后把最终 context 返回给 CLI。

**最后接手的 CLI 负责结束命令。** 它检查到成功，以退出码 0 结束，PowerShell 提示符重新出现。

答案的文字在 Provider 接收模型文本块时就能逐块显示；Loop 等到完整回复后才标记成功。显示的接线见下一小节。

### 4.8 Context 和 EventBus 在主线中怎样起作用

Context 这个记录本一直由本次运行持有。Loop 会在关键节点写入它：

| 时刻 | context 中新增了什么 | 当前任务进展 |
| --- | --- | --- |
| Runner 刚准备好 | 用户目标 | 知道要读哪个文件 |
| 第一轮模型回复后 | 模型的工具请求 | 知道模型要求本地读文件 |
| 工具返回后 | 工具结果 | 本机拿到了文件内容，等待下一轮发送 |
| 第二轮模型回复后 | 最终回答、success 状态 | 模型已看到工具结果，本次循环完成 |

**EventBus 则负责把进展通知给观察者。** Runner、Loop、Provider 和 invoke_tool() 在工作过程中发布相应事件，例如 run.started、step.started、llm.token、tool.call_finished。

EventBus 收到一个事件，就按注册顺序交给两个处理者：

- **StdoutPrinter：负责终端展示。** 它把步骤事件打印成进度，把模型文本块逐块打印成回答。
- **EventWriter：负责事件记录。** 它把同一事件写成 events.jsonl 的一行。

事件处理完，返回发布事件的那个函数，该函数继续原来的工作。例如 Provider 收到一块文字，发布事件、完成打印与写入之后，再继续接收模型回复。

所以，context 保存的是“下一步工作需要的任务状态和历史”；EventBus 传递的是“这一步发生了什么，供展示和记录”。模型调用后进入工具流程，是 Loop 根据回复推进的，EventBus 不负责这个分支选择。

### 4.9 带着职责定位关键代码

先能复述上面的交接，再按需要打开以下位置。每个位置只抓住一个关键动作：

| 源码位置 | 只关注这个动作 |
| --- | --- |
| [CLI main.py](../../src/kama_claude/cli/main.py) 第 40 行；[CLI run.py](../../src/kama_claude/cli/commands/run.py) 第 74 行 | 接收目标，启动一次运行 |
| [Runner](../../src/kama_claude/core/runner.py) 第 43 行，重点第 69 行 | 准备运行，再把 context 交给 Loop |
| [Loop](../../src/kama_claude/core/loop.py) 第 44 行 | 把当前历史交给 Provider，等待模型回复 |
| [Provider](../../src/kama_claude/core/llm/provider.py) 第 70 行 | 请求模型服务，接收回复 |
| [invoke_tool](../../src/kama_claude/core/tools/invocation.py) 第 71、87 行 | 查到工具对象，等待其执行 |
| [ReadFileTool](../../src/kama_claude/core/tools/builtin/read_file.py) 第 40 行 | 实际取得文件内容并返回 ToolResult |
| [Loop](../../src/kama_claude/core/loop.py) 第 71 行；[ExecutionContext](../../src/kama_claude/core/context.py) 第 27 行 | 把工具结果保存为下一轮输入 |
| [Loop](../../src/kama_claude/core/loop.py) 第 74 行；[Runner](../../src/kama_claude/core/runner.py) 第 77 行 | 根据 end_turn 结束循环，随后完成运行收尾 |
| [EventBus](../../src/kama_claude/core/events/bus.py) 第 19 行 | 把每个事件交给打印器和写入器，处理后返回发布者 |

可以用这段话串起整次操作：**CLI 接下读文件的目标；Runner 准备好这次运行；Loop 通过 Provider 问模型；模型要求读文件，Loop 安排本地工具执行；结果返回 Loop，写入 context，再通过 Provider 发给模型；模型给出最终答案，Loop 结束，Runner 收尾，CLI 退出。**

其中反复出现的两次交接是：**Loop 请 Provider 问模型，回复回到 Loop；Loop 请 invoke_tool 执行工具，结果也回到 Loop。**

## 5. 成功路径理解后，再看错误怎样走

以下说明以代码与相关异常测试为依据，不冒充本次真实成功运行触发过这些错误。

### 5.1 文件不存在：工具失败可以成为下一轮的输入

例如把目标换成“读取 `examples/s1/missing.txt`，若不存在就如实说明”。假设模型确实发出了这次读取请求：

1. 到 `read_file.py:17` 时打开文件失败，抛 `FileNotFoundError`；异常通过 `to_thread()` 与 `wait_for()` 回到调用方。
2. `invocation.py:109` 捕获这个普通异常，`:110` 进入 `_fail()`。
3. `_fail()` 在 `:34` 发布 `ToolCallFailedEvent`；打印器向 stderr 显示错误，写入器记录事件。`:45` 返回 `ToolResult(content=错误信息, is_error=True, error_type="runtime_error")`。
4. 结果仍回到 `loop.py:68`；`:71` 调用 `context.add_tool_result()`。这次 `context.py:35` 条件成立，第 36 行添加 `"is_error": True`。
5. 下一轮模型看到错误内容，可以明确回答文件不存在。如果最终返回 `end_turn`，整次运行仍可以是 `success`：用户要求“确认文件不存在”已经得到处理。

工具失败与整次目标失败是两件事。Loop 给模型看错误结果，但不会保证模型一定恢复成功。

### 5.2 工具查找、参数与超时

| 条件 | 进入的位置 | 返回给 Loop 的结果 |
| --- | --- | --- |
| 未注册的工具名 | `invocation.py:72` | `_fail(..., "runtime_error", "unknown tool: ...")` |
| 缺少必填 `path` | `invocation.py:80` | `_fail(..., "schema_error", "missing required parameters: path")` |
| `path` 不是字符串 | `read_file.py:42` → `invocation.py:109` | `is_error=True`、`error_type="runtime_error"` |
| 绝对/带盘符路径、含 `..`、解析后越界 | `read_file.py:45`、`:47` 或 `:14` → `invocation.py:109` | `is_error=True`、`error_type="runtime_error"` |
| 工具执行超过默认 10 秒 | `invocation.py:104` | `_fail(..., "timeout", ...)` |
| 工具主动返回 `is_error=True` | `invocation.py:89` | 统一发布失败事件，再返回失败 ToolResult |

这些结果都会经过 `loop.py:71` 回填。实际取消不被 `except Exception` 吞掉，而是继续向上传播。

`wait_for()` 的超时通过取消工具 Task 实现。对于已开始执行的 `to_thread()` 工作，取消等待不能强制中止操作系统线程；线程可能稍后才结束。当前文件读取已经限制读取字节量，但它不是可强杀的读盘服务。

路径检查是此工具的基本规则，不是完整的操作系统权限隔离。当前还没有完整的通用 JSON Schema 校验器。

### 5.3 模型调用失败：结束循环，补齐结束事件

若 SDK 的错误最终从 `provider.chat()` 抛出，返回到 `loop.py:44`：

```text
loop.py:50 捕获普通异常
→ :51 记录错误日志
→ :52 context.status = failed，reason = llm_error
→ :53 准备 break
→ :81 finally 先发布 step.finished
→ 才真正退出 while，回到 Runner
→ runner.py:77 发布 run.finished(failed, llm_error)
→ EventWriter 关闭文件
→ 最终上下文返回 cmd_run
→ CLI run.py:82 退出码 1
```

`break` 不会跳过 `finally`。补这个 `finally`，正是为了让“步骤已开始但没有结束”的记录缺口消失。

### 5.4 Ctrl+C：取消向上传播，文件先收尾

Ctrl+C 触发 asyncio 主任务取消时，等待链会收到 `CancelledError`：

```text
loop.py:78 捕获取消
→ :79 标记 failed / cancelled
→ :80 准备重新抛出
→ :81 finally 先发布 step.finished
→ Runner :70 捕获取消，设置 cancelled=True
→ Runner :77 发布 run.finished
→ 离开 async with，关闭事件文件
→ Runner :89 重新抛取消
→ asyncio.run 的 Ctrl+C 处理向同步入口抛 KeyboardInterrupt
→ cmd_run :80 退出码 130
```

第一次取消后的正常清理路径已用真实 Task 取消测试验证；强制结束进程或再次打断清理，不保证能完整写完事件。

### 5.5 其他未预期错误与初始化错误

Loop 里除模型调用外的普通异常会先经过它的 `finally`，再到 `runner.py:74`，被标记为 `runtime_error`；Runner 的 `finally` 尝试发布运行结束事件，CLI 返回非零退出码。

配置解析失败、缺少 API key、事件文件打不开等属于启动阶段失败。例如 Provider 在 `runner.py:52` 创建，而事件文件在 `:63` 才打开，所以缺少 key 时不会有完整运行事件链。这不应伪装成已经开始并完成过一次运行。

`EventWriter.handle()` 在 `writer.py:38` 捕获写入异常后记录日志、让业务继续，因此磁盘写入失败时不能保证事件文件完整。当前 EventBus 也没有订阅者异常隔离。这些是实际运行边界，不能把“异常收尾”理解成任何故障下都能保证落盘。

## 为什么默认最大步数是 20

来源是 `core/config.py:17` 的 `_DEFAULT_MAX_STEPS=20`；当前源码没有提供实验数据证明 20 是最优值。它是防止模型持续要求工具而无限运行的默认上限，可以用 `KAMA_MAX_STEPS` 或 TOML 的 `[agent].max_steps` 修改。

一轮 step 对应一次模型调用，不等于一次工具调用。一轮可以请求多个工具，当前会依次执行，再把同轮结果放进同一条结果消息。对于后续工具结果，`context.py:39` 的合并条件成立时会在第 46 行追加到上一条 user 消息的 content 列表。

`loop.py:74` 先检查 `end_turn`，`:76` 才检查步数，所以第 20 轮恰好给最终答案时仍算成功。达到上限但仍要求继续工具时，状态为 `failed`、原因为 `exceeded_max_steps`，之后发布步骤和运行结束事件。

## 6. Prompt Caching 与当前能力边界

Prompt Caching 是让服务端有机会复用重复输入前缀的机制，目的是减少重复处理；不是把本地工具结果保存在磁盘的功能。

本项目在系统提示与最后一个工具定义上附加 `cache_control={"type":"ephemeral"}`，并把响应里的 `cache_read_input_tokens`、`cache_creation_input_tokens` 写进 `llm.usage`。本次两轮的两个字段都为 0，只能说明本次记录没有报告缓存创建或读取，不能证明服务商支持或命中了缓存，也不能用 README 的某个服务商门槛替代实际响应。

还需要区分：

- `LLMProvider` 是 Python `Protocol`（约定对象需要哪些方法的接口描述），运行时真正执行的是 `AnthropicProvider.chat()`；测试可以传入实现同样接口的替代对象。
- 当前只有一个内置文件读取工具；没有执行任意终端命令、写文件等工具。
- `context.messages` 保存在内存中；`events.jsonl` 保存事件，不是完整会话快照。当前没有从事件文件恢复会话并继续运行的实现。
- `config.llm.router` 虽有字段，当前 Provider 仍使用静态模型名；不能据字段和注释认定已实现动态选模。
- `max_tokens=4096` 是每次模型请求的输出上限，`max_steps=20` 是整个运行的轮数上限，两者不同。
- 当前没有多目标调度器；单个运行的工具依次执行。本文只解释当前 S1，没有把 README 中其他版本的能力视为本分支后续承诺。

## 7. 本次验证与复习方法

本次实际验证：

| 验证范围 | 实际结果 |
| --- | --- |
| 全部单元测试 + S0 TCP 探活集成测试 | 113 通过、1 跳过 |
| `tests/integration/test_run_e2e.py`，真实模型服务 | 1 通过 |
| 本文展示的 `kama run`，真实模型服务 | 读取示例文件，两轮成功，23 条事件，答案 7391 |
| 本次涉及的源码与测试 Ruff 检查 | 通过 |
| `python -m mypy src/kama_claude` | 39 个源码文件通过 |

跳过的是创建越界符号链接的测试：当前 Windows 权限无法创建测试链接。因此这项在本机没有通过真实链接完成验证。原有 pytest-asyncio 配置还会打印 fixture loop scope 的弃用提示，与上述测试通过结果分别看待。

后续自行验证时，也先激活虚拟环境。只跑本地验证：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
$env:PYTHONUTF8 = "1"
python -m pytest tests/unit tests/integration/test_ping_roundtrip.py -q
```

下面的测试会调用已配置的真实模型服务，按需要单独执行：

```powershell
python -m pytest tests/integration/test_run_e2e.py -q
```

复习时可以分四次阅读：

1. 第一次只运行第 2 节，确认两轮成功，观察事件顺序。
2. 第二次读 4.1 的职责表与 4.2 的时序图，记住每个接手者负责什么。
3. 第三次读 4.3～4.7，跟完两轮操作；需要定位代码时看 4.9，需要补基础时看第 3 节。
4. 第四次读 4.8 的记录与通知，再补第 5 节的错误分支。

检查是否真正串起流程，可以自己回答：为什么工具函数返回后模型还不知道文件内容？因为返回只经过本进程的调用链；直到第二轮 Provider 把含 tool_result 的历史发送出去，远程模型才得到内容。
