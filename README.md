# KamaClaude · S8 开发说明

实现核对日期：2026-11-12；文档整理日期：2026-11-14。当前分支：`stage/s8`，从 `study` 的 `38156ce` 创建。

**S8 功能已接入当前分支。** 在 S0～S7 基线上补齐了多会话、SQLite、执行恢复和 Windows 进程管理。完整流程和操作命令见 [S8 学习指南](docs/archive/S8-学习指南.md)，调用关系和多轮追问见 [S8 问答回顾](docs/archive/S8-问答回顾.md)。文档整理没有发起真实模型请求。

## S8 要解决什么

S7 可以连续聊天、执行工具、压缩上下文、使用 Skill、派发子 Agent，并连接 MCP 工具。S8 针对以下原有限制补齐代码：

- Core 内部能创建多个 Session，但每个 TUI 窗口只持有一个会话，没有新建、列表和切换入口。
- 历史保存在 JSON/JSONL 文件中，但 Core 重启后没有加载旧会话继续聊天的完整入口。
- Run 的执行进度、工具去重缓存和后台子任务注册表主要在内存中，不能跨 Core 重启继续执行。
- 当前 Bash 工具依赖 Git Bash；正常取消时有进程树清理，但没有基于 Windows Job Object 的强杀清理机制。

S8 在这些基础上补齐以下能力：

| 目标 | 交付后的使用体验 | 当前状态 |
| --- | --- | --- |
| 多会话管理 | 同一 TUI 新建、列出、切换会话；CLI 指定旧会话聊天 | 已实现 |
| SQLite 持久化 | 会话、消息、Run、工具调用及恢复点可靠保存 | 已实现 |
| 会话跨重启使用 | Core 重启后重新打开会话，查看历史并继续聊天 | 已实现 |
| 中断 Run 恢复 | 继续原 Run 的确认步骤，复用已提交工具结果 | 已实现 |
| 未知副作用处理 | 对结果未知的操作提供 Pause / Abandon / Replay | 已实现 |
| Windows 进程管理 | 原生 shell、独立 Worker、Job Object 管理命令进程树 | 已实现 |
| 故障验收 | 覆盖中途退出、并发恢复、存储失败和进程树清理 | 保留独立进程故障测试，生成报告放在 `.artifacts/s8` |

“重新打开会话继续聊天”会创建新一轮 Run；“恢复中断任务”则继续原 Run，保留其步骤、工具结果和父子任务关系。这是两种不同操作。

## 当前程序怎样运行

以下命令对应当前 S8 源码。详细操作见 [S8 学习指南的实际运行部分](docs/archive/S8-学习指南.md#run)。

项目声明支持 Python 3.11 及以上。下面使用项目已有的 `.venv`，每个新 PowerShell 终端都要分别激活。先在项目 `.env` 中配置有效的 `ANTHROPIC_API_KEY`；需要选择模型时使用 `KAMA_LLM_DEFAULT_MODEL`。不要把密钥提交到 Git。

终端一启动 Core，并保持运行：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -c "import sys; print(sys.executable)"
python -m kama_claude.core
```

终端二启动 TUI：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -c "import sys; print(sys.executable)"
python -m kama_claude.tui
```

Core 默认监听 `127.0.0.1:7437`。TUI 通过本地 TCP 连接它；TUI 和 Core 是两个进程，子 Agent 则在 Core 进程内部运行。

在 TUI 输入“读取 README.md，说明当前 S8 的实施范围”，可以观察文本输出和工具调用。现有的 `/review`、`/orchestrate` 等 Skill 命令，以及 `/compact` 上下文压缩入口继续保留。

也可以在另一个 PowerShell 终端使用 CLI：

```powershell
cd "E:\Desktop\研究生文件\GitHub\KamaClaude"
.\.venv\Scripts\Activate.ps1
python -c "import sys; print(sys.executable)"
kama ping
kama chat
```

`kama ping` 用于检查 Core 连接；`kama chat` 启动当前交互式聊天。一次性任务使用现有命令 `kama run --goal "你的任务"`。

TUI 使用 `Ctrl+N` 新建会话、`Ctrl+L` 打开会话列表；运行中也能使用这两个快捷键。还支持 `/new`、`/sessions`、`/switch <session_id>`。切换会话不取消原会话的任务；窗口启动时优先打开最近未关闭的聊天会话。

`Ctrl+Q` 只退出窗口，会话和 Core 任务继续保留；`/close` 才显式关闭空闲会话。停止 Core 使用其终端中的 `Ctrl+C`，这是主动取消，会将正在执行的 Run 终结。意外退出留下的中断 Run 才通过恢复命令继续。

```powershell
# 在已激活 .venv 的客户端终端执行；Core 终端保持运行
kama session list
kama session create --title "学习会话"
kama chat --session <session_id>
kama resume
kama resume <run_id>
kama resume <run_id> --decision pause
kama resume <run_id> --decision abandon
kama resume <run_id> --decision replay --tool-use-id <tool_use_id>
```

尖括号表示需要替换的 ID。TUI 的对应恢复入口是 `/resume`、`/resume <run_id>`、`/pause <run_id>`、`/abandon <run_id>` 和 `/replay <run_id> <tool_use_id>`。Replay 只授权该次未知调用的重放，仍会重新检查工具参数和执行权限。

以上是根据源码核实的运行方法与预期操作，本轮未发起真实模型请求。

## 当前组件与一次任务的交接

| 组件 | 职责 | 本例接收与交出什么 |
| --- | --- | --- |
| TUI / CLI | 接收输入、发送请求、展示事件 | 把“读取 README.md……”发送给 Core，显示流式文本和工具进度 |
| IPC Server / SessionManager | 接收请求、管理会话和当前一轮 | 根据 Session 找到历史，创建本次 Run |
| AgentRunner | 组装本轮运行依赖 | 准备 Context、Provider、工具注册表及上下文处理 |
| AgentLoop | 反复推进模型决策与工具执行 | 把消息交给 Provider，再处理模型返回的工具请求或最终回答 |
| Provider | 与真实模型通信 | 发送 system、消息和工具说明，返回完整响应 |
| 工具调用层 | 校验参数、权限、时限和调用身份 | 按工具名称找到本地实现，执行后返回 ToolResult |
| SessionStore / RunJournal / 事件 | 保存历史和恢复点，通知界面 | 将消息、逐工具结果及游标提交到 SQLite，再推送已确认的事件 |

以“读取 README.md，说明当前 S8 的实施范围”为例：

1. TUI 创建会话后，把输入交给 Core。SessionManager 找到该会话，准备历史和本轮 Run。
2. AgentRunner 创建运行上下文；AgentLoop 需要模型决定下一步，因此通过 Provider 发送当前消息及可用工具说明。
3. 模型如果请求 `read_file`，Loop 把工具名与参数交给本地工具调用层。模型本身不直接读取本地文件。
4. 本地读取完成后，ToolResult 返回 Loop，作为工具结果加入消息。若同一响应包含多个工具，Loop 按源码顺序处理，再把结果交给下一次模型调用。
5. 每个工具结果、有效上下文、批次游标及完成事件在一个 SQLite 事务中提交。模型得到这些结果后继续回答；Run 和会话各自完成收尾，再通知 TUI 可以输入。

完整模型响应先提交，随后才执行工具。重启时从这些交接处的恢复点重建新的执行协程，继续原 Run ID 和步骤计数。JSONL 事件文件用于观察；有效上下文和执行进度以 SQLite 为准。具体路径见 [S8 学习指南](docs/archive/S8-学习指南.md)。

## S8 实施顺序

下面按当前实现列出 S8 的几块工作；开发验证入口是 `scripts/s8/verify.py`。

| 阶段 | 主要工作 | 完成条件 |
| --- | --- | --- |
| S8.1 | SQLite schema、存储适配、旧 JSON/JSONL 迁移 | 历史无损；迁移可重复；失败可回滚且保留源资料 |
| S8.2 | 会话接口、TUI 新建/列表/切换、CLI 指定会话 | 会话不串线；重启后能打开旧会话继续聊天 |
| S8.3 | 运行记录、逐工具恢复点、持久化去重和事件顺序 | 已提交结果不重复执行；步骤预算与上下文一致 |
| S8.4 | 原生 shell、Shell Worker、Windows Job Object | 超时、取消和强杀 Core 后，受管测试进程树退出 |
| S8.5 | Run 接管、父子任务恢复、人工恢复决策 | 同一 Run 只有一个恢复者；未知副作用暂停处理 |
| S8.6 | 故障注入、S0～S7 回归、协议及学习文档 | 验证脚本覆盖 24 类故障场景，学习资料集中为指南和问答 |

实施时保留 `bash` 的 Bash 语义，新增 Windows 原生 `shell` 入口，二者共用进程管理。现有 S6 的上下文压缩和截断继续工作；S9 的独立策略改造不在本次范围内。

恢复有一个必须明确的边界：工具可能已经写入文件或向外部服务发出操作，但结果还没提交到数据库，此时不能证明它是否完成。S8 将这类调用标记为结果未知并暂停，让用户决定是否重放；不能承诺任意外部操作在崩溃前后恰好执行一次。已确认结果直接复用，明确只读的调用可按恢复规则重试。

## 数据与兼容范围

会话目录由 `KAMA_SESSIONS_DIR` 指定，默认是 `~/.kama/sessions`。SQLite 默认位于其中的 `state.sqlite3`，可用 `KAMA_DATABASE` 或 TOML 的 `[storage].database` 指定。数据库启用外键、WAL、FULL 同步和专用串行线程；Core 对同一数据库持有进程所有权锁并记录实例代次和心跳。

SQLite 是会话与执行状态的主存储；`notes.md`、项目 context Markdown、任务卡、运行产物和事件 JSONL 保留原路径。自动/手动 compact 都保留数据库历史归档；旧文件后端继续用于兼容读取和回归，实际 Core 使用数据库后端。

Core 首次启动会备份并导入旧会话的 `meta.json`、`thread.jsonl` 和事件；可重复执行，并输出 `migration-report.json`。源文件保留，损坏行在报告中列出，已导入源发生变化时报告冲突。没有可靠恢复点的旧 Run 只导入历史，不伪造可继续执行的状态。显式迁移和 JSONL 导出入口见运行手册。

Skill、角色、前后台子 Agent、MCP stdio 和自定义裸 TCP 支持继续保留。父子 Run 和完成结果现在持久保存，运行中的 Python Task 仍由 Core 内存管理。当前没有 Streamable HTTP；角色工具白名单不能代替操作系统隔离。Windows 原生 `shell` 使用系统 `cmd.exe`，`bash` 保留 Bash 语义；没有 Git Bash 时仍可使用原生 `shell`。

## 文档导航

- [S8 学习指南](docs/archive/S8-学习指南.md)：按执行顺序串起 SQLite、Loop、Worker 与恢复，包含启动、会话和迁移命令。
- [S8 问答回顾](docs/archive/S8-问答回顾.md)：合并重复追问，解释收发时机、Loop、消息压缩、恢复和 Worker。
- [S7 Skills / Subagents / MCP](docs/archive/S7-Skills-Subagents.md)：现有角色、子任务和外部工具的设计资料。
- [S7 问答回顾](docs/archive/S7-问答回顾.md)：源码阅读中的关键交接与排查说明。
- [S6 上下文压缩](docs/archive/S6-Compact.md)：现有 context、截断和 compact 机制。
- [S5 工具安全](docs/archive/S5-Tool-Safety.md)：参数校验、审批、超时和重试机制。
- [S4 学习指南](docs/archive/S4-学习指南.md)：会话与多轮聊天的现有执行路径。
- [WIRE_PROTOCOL.md](WIRE_PROTOCOL.md)：当前 Core 与客户端的通信协议。
- [分支学习讲解规范](分支学习讲解规范.md)：本项目的源码核实和讲解约定。

故障测试使用确定性 Provider 驱动真实 Core、TCP、SQLite、本地工具和 MCP stdio，用于内部验收；它们不代表真实模型任务已经验证。真实模型运行仍使用上面的 Core/TUI/CLI 正式入口。
