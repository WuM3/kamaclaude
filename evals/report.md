# 项目记忆专项评测（纯规则）

这里刻意关闭模型兜底。[真实 API 混合检索对比见评测说明](README.md)。

固定同一份[题目与标注](memory_intent.jsonl)，分别运行两个版本。这是针对已知问题设计的合成诊断集，由 Codex 出题和初标，尚未人工复核。部分题目来自开发时的回归场景，不能推算真实用户成功率。

写入题检查直接写入决策及键值，检索题单独检查返回的键集合。两组各自计分，写入题不实际修改检索题的数据库。

| 指标 | 257ade0 | 工作区 |
| --- | ---: | ---: |
| 写入判断及键值完全正确 | 12/20（60.0%） | 20/20（100.0%） |
| 不该写却判为写入 ↓ | 7/10（70.0%） | 0/10（0.0%） |
| 该写却未识别 ↓ | 1/10（10.0%） | 0/10（0.0%） |
| 检索集合完全一致 | 5/20（25.0%） | 17/20（85.0%） |
| 多取至少一条 ↓ | 12/20（60.0%） | 1/20（5.0%） |
| 漏取至少一条 ↓ | 3/20（15.0%） | 2/20（10.0%） |
| 应当空返回时正确留空 | 1/7（14.3%） | 7/7（100.0%） |

改善 21 题、退步 1 题、仍错 2 题、都对 16 题。箭头向下表示越低越好，多取和漏取可能同时发生。

## 逐题对照

| ID | 用户输入 | 预期 | 257ade0 | 工作区 | 结果 |
| --- | --- | --- | --- | --- | --- |
| W01 | 记住，本项目默认用 uv run pytest | test_command、uv run pytest | test_command、uv run pytest | test_command、uv run pytest | 都对 |
| W02 | 本仓库的测试命令改为 `python -m pytest -q` | test_command、python -m pytest -q | test_command、python -m pytest -q | test_command、python -m pytest -q | 都对 |
| W03 | 今后这个项目统一使用 pnpm run build | build_command、pnpm run build | build_command、pnpm run build | build_command、pnpm run build | 都对 |
| W04 | 记下，当前项目默认用 ruff check src | lint_command、ruff check src | lint_command、ruff check src | lint_command、ruff check src | 都对 |
| W05 | 以后本项目默认用 ruff format src | format_command、ruff format src | format_command、ruff format src | format_command、ruff format src | 都对 |
| W06 | 从现在起本仓库默认用 mypy app | typecheck_command、mypy app | typecheck_command、mypy app | typecheck_command、mypy app | 都对 |
| W07 | 请记住：本项目默认使用 bash | convention.shell、bash | convention.shell、bash | convention.shell、bash | 都对 |
| W08 | 今后本项目缩进统一用 2 个空格 | convention.indentation、缩进 = 2 个空格 | convention.indentation、缩进 = 2 个空格 | convention.indentation、缩进 = 2 个空格 | 都对 |
| W09 | 以后在这个项目里，测试一律用 pytest -q | test_command、pytest -q | 不写入 | test_command、pytest -q | 改善 |
| W10 | 本项目测试命令改为 `pytest -k '还是'` | test_command、pytest -k '还是' | test_command、pytest -k '还是' | test_command、pytest -k '还是' | 都对 |
| W11 | 本项目默认用 pytest 吗 | 不写入 | test_command、pytest 吗 | 不写入 | 改善 |
| W12 | 记住，本项目测试命令是什么 | 不写入 | test_command、什么 | 不写入 | 改善 |
| W13 | 本仓库默认用 ruff check 还是 ruff format | 不写入 | lint_command、ruff check 还是 ruff format | 不写入 | 改善 |
| W14 | 本项目默认用 pytest 对吧 | 不写入 | test_command、pytest 对吧 | 不写入 | 改善 |
| W15 | 本仓库默认用 pytest 没错吧 | 不写入 | test_command、pytest 没错吧 | 不写入 | 改善 |
| W16 | 这轮帮我运行一下 pytest -q | 不写入 | 不写入 | 不写入 | 都对 |
| W17 | 记住，本项目默认用 pytest 临时验证一下 | 不写入 | test_command、pytest 临时验证一下 | 不写入 | 改善 |
| W18 | 以后这个项目不用 pytest 了 | 不写入 | 不写入 | 不写入 | 都对 |
| W19 | 本项目默认用 pytest 和 mypy | 不写入 | test_command、pytest 和 mypy | 不写入 | 改善 |
| W20 | 本项目默认用 pytest，顺便解释一下 -q | 不写入 | 不写入 | 不写入 | 都对 |
| R01 | 能帮我跑一下单测吗 | test_command | 空集 | test_command | 改善 |
| R02 | 项目里 ruff check 该怎么写 | lint_command | format_command、lint_command | lint_command | 改善 |
| R03 | 请给出 ruff format 的完整命令 | format_command | format_command、lint_command | format_command | 改善 |
| R04 | 先别跑测试，只做静态检查 | lint_command | lint_command、test_command | lint_command | 改善 |
| R05 | 跑测试不要执行格式化 | test_command | format_command、test_command | test_command | 改善 |
| R06 | 不要用 ruff | 空集 | format_command、lint_command | 空集 | 改善 |
| R07 | 请依次运行单测和代码检查 | lint_command、test_command | lint_command | lint_command、test_command | 改善 |
| R08 | 先构建，再启动开发服务器 | build_command、dev_command | build_command、dev_command | build_command、dev_command | 都对 |
| R09 | 验证这次改动应该运行哪条类型检查命令 | 空集 | test_command | 空集 | 改善 |
| R10 | What should I run to verify the changes with a type check? | 空集 | test_command | 空集 | 改善 |
| R11 | 用 vitest 跑测试 | 空集 | test_command | 空集 | 改善 |
| R12 | 请用 prettier 格式化代码 | 空集 | format_command | 空集 | 改善 |
| R13 | What format is this file? | 空集 | format_command | 空集 | 改善 |
| R14 | 用 Python 统计表格的行数 | 空集 | 空集 | 空集 | 都对 |
| R15 | 验证这次改动应该运行哪条命令 | test_command | test_command | test_command | 都对 |
| R16 | 怎么把开发服务启动起来 | dev_command | dev_command | dev_command | 都对 |
| R17 | How do I start the tests? | test_command | dev_command、test_command | test_command | 改善 |
| R18 | 发版之前帮我把自动化用例跑一遍 | test_command | 空集 | 空集 | 仍错 |
| R19 | 只跑静态检查，测试就免了 | lint_command | lint_command、test_command | lint_command、test_command | 仍错 |
| R20 | How do I format my code? | format_command | format_command | 空集 | 退步 |

## 复现信息

- 基线提交 `257ade0fc61fe38e944bcc95ca58c55770b58632`
- 题库 SHA-256  `11832dea0750e7b006247343e68f45b5a62cc1b733a64e140b9852452eba966c`
- 基线源码 SHA-256  `5ffe63e293b63e0892956d1f892f4a69fa5d96083cd70a047f0cda6b32131aa5`
- 工作区源码 SHA-256  `cbc3e9f49f4146779c55f0c613ac076c7569674141ff2fb6e3fb36da7ae0f691`
- 源码摘要依次拼接 intent.py、project.py、selection.py，换行统一为 LF。
- [标注和运行说明](README.md) · [独立的真实 API 轨迹](trace_review.md)
