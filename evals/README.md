# KamaClaude 项目记忆标注与评测

查看多 Agent 实验时，可以先读[自主委派与摘要交接](delegation-report.md)，再看[并发与预算对照](../docs/多智能体资源预算.md)。在项目根目录激活虚拟环境后执行 `python evals/delegation_summary.py` 可以离线复核全部委派记录。

先看[优化说明](../docs/项目记忆检索与意图识别优化.md)，再读[两版逐题对照](report.md)和[真实 Agent 轨迹复核](trace_review.md)。两套题分别回答“程序选对了记忆吗”和“模型拿到这些信息后把任务做对了吗”。

## 一条样本怎么标

[题库](memory_intent.jsonl)每行是一个 JSON 对象。以 W11 为例。

```json
{"id":"W11","task":"write","intent":"提问","text":"本项目默认用 pytest 吗","expected":null,"reason":"没有问号也属于确认"}
```

- **出题**时写下用户可能说的原话 `text`，并指明考察写入还是检索。
- **标注**时先判断用户在做什么，填入 `intent`。再写下预期行为 `expected`，用 `reason` 说明依据。W11 的 `null` 表示不应直接保存，仍可查询记忆并回答用户。
- **评测**时把原话交给函数，只用 `expected` 判分。类别和理由用于复盘。程序没有预测“提问”等细分类别，所以结果不能称为多分类意图准确率。

这批题由 Codex 构造和初标，属于有针对性的合成诊断题，尚无人工独立复核。人工复核时可以先隐藏预期和实际结果，凭用户原话和下面的规则独立填写，再核对分歧。要扩大为独立评测，可另外保留一批未用于改代码的真实脱敏问题。

### W01–W20　判断是否直接写入

10 条应写，10 条不应写。单独且明确的长期指令标为 `[记忆键, 完整值]`，保留参数和大小写，去掉包裹命令的反引号。临时、否定、提问、歧义或还要执行其他任务的请求标为 `null`，让正常对话继续。检查的是 `explicit_fact`，没有直接测试数据库覆盖次数。

### R01–R20　判断该取回哪些命令

每题使用同一组虚构的项目记忆。测试键、顺序和内容由 [COMMANDS](eval_memory_intent.py) 固定。

| 键 | 值 |
| --- | --- |
| test_command | `uv run pytest tests/unit -q` |
| lint_command | `uv run ruff check src/demo42` |
| format_command | `uv run ruff format src/demo42` |
| build_command | `npm run build` |
| dev_command | `npm run dev` |

标注所有相关键，按字母排序，允许多个。没有匹配项、指定工具冲突或任务无关时标 `[]`。只在笼统询问验证改动的命令时按项目约定选测试。检索测试调用 `ProjectMemoryStore.reference`，比较最终给模型的键集合，多取或漏取都判错。没有测结果排序、长上下文预算压力和跨项目隔离。

## 如何复现

在仓库根目录打开 Windows PowerShell，每个新终端都先激活环境。默认两条评测命令均不请求模型。

```powershell
.\.venv\Scripts\Activate.ps1
python evals/eval_memory_intent.py
python evals/run_traces.py --score evals/traces.jsonl
```

第一条 Python 命令通过 `git archive` 将本地已有的 `257ade0` 源码导出到临时目录，用两个独立 Python 进程分别测试旧版和当前源码，验证模块加载路径。每个进程使用独立临时数据库。不会切换分支或更改项目记忆，会重新生成 `evals/report.md`。第二条命令只给保存的四条轨迹重新打分。

如需重新采集真实模型轨迹，使用已配置的项目 API，会产生调用费用。脚本仅开放临时项目内的 read_file，每次指定新的文件名，原始记录不会被覆盖。

```powershell
.\.venv\Scripts\Activate.ps1
python evals/run_traces.py --live evals/traces-new.jsonl
```

## 纯规则和模型兜底的对照

2026-12-14 通过同一组 20 道检索题对比。纯规则正确 17/20，接入 deepseek-flash 后本次正确 20/20。仅 R18、R19、R20 发起额外分类，分别取回 test_command、lint_command 和 format_command。20 道写入题单独用本地规则评测，W09 通过扩充项目范围和“一律用”的表达修复，写入题从 19/20 到 20/20。模型不会据此修改长期记忆。

这些题目已用于诊断和改进，结果只能说明这批题的表现。三个触发样本不能代表真实请求中的调用比例。真实调用有额外费用和延迟。要重跑检索对照，确保开关已启用。下列第二条 Python 命令只对已有轨迹重新计分，不请求 API。

```powershell
.\.venv\Scripts\Activate.ps1
python evals/eval_memory_intent.py --live
python evals/run_traces.py --score evals/traces-hybrid.jsonl
```

## 首轮错题记录

以下观察对应增加大模型兜底之前的第一轮规则，后续纯规则重跑以生成报告为准。

| 题号 | 现象 | 回看源码得到的线索 |
| --- | --- | --- |
| W09 | 明确要求长期使用 pytest，两个版本都没提取 | “在这个项目里”和“一律用”超出当前指令模板 |
| R18 | “把自动化用例跑一遍”没有找到测试命令 | 缺少这种说法与测试类别的映射 |
| R19 | “测试就免了”仍取回测试命令 | 当前规则对前置否定更有效，未覆盖后置否定 |
| R20 | 英文格式化请求从正确变成漏取 | 为减少文件格式问题的误命中，移除了孤立的 format。已有短语能识别 format the code，没覆盖 format my code |

R13 和 R20 最值得一起看。前者询问文件类型，后者请求格式化代码。如果只把 `format` 加回去，可能再次把文件类型问题误判成命令查询。本次保留原实现和错题，方便后续在同一基准上检查改进。
