# Code Review Agent

基于 LangGraph 的 AI 代码审查工具：输入 GitHub PR 链接，经 7 节点流水线处理，输出带置信度分级与可追溯 trace 的 Markdown review 报告。

**当前评测成绩（Code-Review-Bench offline 50 PR）：F1 45.6%，Precision 45.6%，Recall 45.6%，排第8。**
详见 [§7 评测](#7-评测) 与 [Martian 排行榜](https://codereview.withmartian.com/?mode=offline)。

---

## 目录

1. [项目需求](#1-项目需求)
2. [项目介绍](#2-项目介绍)
3. [需求实现与佐证](#3-需求实现与佐证)
4. [设计与实现](#4-设计与实现)
5. [使用方式](#5-使用方式)
6. [测试](#6-测试)
7. [评测](#7-评测)
8. [待完成事项（TODO）](#8-待完成事项todo)

---

## 1. 项目需求

完整原文见 [docs/PRD.md](docs/PRD.md)。核心要求如下：

| # | 要求 | 说明 |
|---|---|---|
| 1 | **输入** | 接受 GitHub / GitLab PR 链接作为输入（GitLab 为 Phase 2） |
| 2 | **输出** | 输出 review 评论，落地为 Markdown 报告（或直接回评到 PR） |
| 3 | **可恢复** | 断网/重启后可从断点续跑，不从头重跑 |
| 4 | **Token 预算** | 单次 review 设有预算上限，超预算自动降级或截断，不超支 |
| 5 | **可观测** | 每条评论关联可追溯的 trace，含模型 prompt、输出、token/耗时 |
| 6 | **置信度分级** | 评论分 HIGH（可直接采纳）与 REFERENCE（仅供参考）两档 |
| 7 | **安全** | 敏感信息（secret）不上传 LLM；不 clone 仓库、不执行被审代码 |
| 8 | **可扩展** | 新增工具用声明式注册即可接入，不改主流程代码 |

---

## 2. 项目介绍

Code Review Agent 以 **LangGraph StateGraph** 编排一条 7 节点流水线，在拉取 PR diff 后依次完成 secret 遮蔽、slim context 构建、确定性工具分析、LLM 多遍采样生成评论、reflect 复核与语义去重、最终渲染 Markdown 报告。

**关键特性：**

- **7 节点 LangGraph 图编排** — 状态通过 `ReviewState` TypedDict 传递，节点间解耦，便于单独测试
- **可恢复** — LangGraph `SqliteSaver` 节点级 checkpoint + 业务 DB 文件级幂等，断点续跑不重复已完成工作
- **Token 预算** — `BudgetManager` 实现原子预留、DB 恢复、fallback 降级与预算截断，账本永不超支
- **可观测** — `RunTracer` JSONL 事件流 + `summary_{run_id}.md` + CLI 实时进度 + 报告内 chunk 锚点链接，可选接入 LangSmith
- **置信度分级** — 确定性 4 维打分（行号对齐 + verbatim 引用 + 工具佐证），HIGH / REFERENCE 两档
- **安全** — diff 与完整文件内容双重 secret 遮蔽；全程只读 GitHub API，不 clone 仓库
- **可扩展** — `@register_tool` 装饰器 + `tools/` 目录自动扫描，零改动主流程接入新工具

---

## 3. 需求实现与佐证

### #1 输入：GitHub PR 链接

`make_git_client(url)` 工厂函数解析 PR 链接，路由到 `GitHubClient`；`fetch_pr` 节点拉取 diff、元数据、文件内容。GitLab 为 Phase 2 桩（`gitlab_client.py`），接口已定义但未实现。

**佐证：**
- 实现：[`code-review-agent/src/code_review_agent/git_client.py`](code-review-agent/src/code_review_agent/git_client.py) | [`github_client.py`](code-review-agent/src/code_review_agent/github_client.py)
- 测试：`test_prd1_github_pr_url_parsed_and_reviewed` / `test_prd1_gitlab_is_phase2_stub`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

### #2 输出：Markdown 报告

`render_report` 节点用 Jinja2 模板将 DB 中的评论聚合渲染为 `output/review_<ts>_<run_id>.md`，包含 PR 概要、token 统计、分文件评论与置信度/trace 链接。

**佐证：**
- 实现：[`code-review-agent/src/code_review_agent/report.py`](code-review-agent/src/code_review_agent/report.py)
- 测试：`test_prd2_markdown_report_written`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

### #3 可恢复：断点续跑

双层可恢复：LangGraph `SqliteSaver` 在每个节点完成后保存 checkpoint；业务 DB 对已完成文件的工具结果和评论做幂等检查。相同 `thread_id`（`run_id`）续跑时，已完成节点不重复执行。

**佐证：**
- 设计：[docs/design/设计文档.md §4.3](docs/design/设计文档.md)
- 测试：`test_prd3_resume_after_interruption_is_idempotent`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

### #4 Token 预算：自动降级与截断

`BudgetManager` 在每次 LLM 调用前原子预留估算成本；剩余 < 10% 时自动路由到 fallback 模型；预算耗尽时落 `skipped — budget exhausted` 标记，run 保持可续跑状态；启动时从 DB 恢复已用额度，续跑不重计费。

**佐证：**
- 设计：[docs/design/设计文档.md §4.2](docs/design/设计文档.md)
- 实现：[`code-review-agent/src/code_review_agent/budget.py`](code-review-agent/src/code_review_agent/budget.py)
- 测试：`test_budget.py`（9 个用例）、`test_prd4_over_budget_truncates_and_ledger_capped` / `test_prd4_degradation_routes_to_fallback`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

### #5 可观测：trace 可追溯

每条 LLM 评论关联唯一 `trace_id`，写入 DB `traces` 表（含完整 prompt 和模型原始回复）和 `RunTracer` JSONL 事件流。`write_summary()` 生成 `summary_{run_id}.md`，报告中每条评论有直达对应 chunk 的锚点链接。

**佐证：**
- 设计：[docs/design/设计文档.md §7.1](docs/design/设计文档.md)
- 实现：[`code-review-agent/src/code_review_agent/trace.py`](code-review-agent/src/code_review_agent/trace.py)
- 测试：`test_prd5_every_comment_has_a_trace_with_context`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

### #6 置信度分级：HIGH / REFERENCE

确定性 4 维加分算法（`confidence.py`）：基础分 0.3 + 行号在 diff 内 +0.3 + verbatim 引用命中 +0.2 + 工具佐证 +0.3。score ≥ 0.8 且有工具佐证 → HIGH；其余 → REFERENCE。无额外 LLM 调用。

**佐证：**
- 实现：[`code-review-agent/src/code_review_agent/confidence.py`](code-review-agent/src/code_review_agent/confidence.py)
- 测试：`test_confidence.py`（5 个用例）、`test_prd6_comments_are_confidence_classified`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

### #7 安全：secret 不上传 + 不执行代码

`scan_secrets` 节点对 diff 文本运行 `scan_and_redact()`；`build_context` 节点在将完整文件内容送 LLM 前再次过同一入口遮蔽，堵住 diff 未改动但函数体中存在的 secret 泄漏。`llm_client` 发送前做最后一道断言检查。全程通过 GitHub REST API 只读拉取，不 clone 仓库，不起子进程。

**佐证：**
- 设计：[docs/design/设计文档.md §8](docs/design/设计文档.md)
- 测试：`test_prd7_diff_secret_redacted_before_reaching_llm` / `test_prd7_no_arbitrary_code_execution` / `test_build_context_redacts_secrets_in_fetched_content`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）
- 安全缺口修复说明：[docs/testing/test_report.md](docs/testing/test_report.md)

### #8 可扩展：声明式工具注册

`@register_tool` 装饰器 + 启动时 `pkgutil.iter_modules` 扫描 `tools/` 目录自动注册；`run_tools` 节点执行所有已注册工具，结果双用途（直接生成 HIGH 评论 / 作为 LLM prompt 上下文）。`config.yaml` 的 `tools.disabled` 可按名禁用。

**佐证：**
- 实现：[`code-review-agent/src/code_review_agent/tool_registry.py`](code-review-agent/src/code_review_agent/tool_registry.py)
- 使用说明：[docs/usage/使用手册.md](docs/usage/使用手册.md)
- 测试：`test_prd8_declarative_custom_tool_runs_without_touching_main_flow`（[`tests/test_e2e_prd.py`](code-review-agent/tests/test_e2e_prd.py)）

---

## 4. 设计与实现

### 7 节点流水线

```
PR Link
  │
  ▼
[1] fetch_pr          拉取 PR 数据 + 文件过滤 + 大 PR 裁剪
  │
  ▼
[2] scan_secrets      Secret 遮蔽 + 直接生成 HIGH 评论（不进 LLM）
  │
  ▼
[3] build_context     Slim Context：hunk + base 上下文 + enclosing 函数体
  │
  ▼
[4] run_tools         确定性工具（diff_analyzer, secret_tool）
  │
  ▼
[5] llm_review        两遍采样 + token 打包 + 风险路由
  │
  ▼
[6] reflect_review    幻觉过滤 + reflect 打分 + PR 级语义去重
  │
  ▼
[7] render_report     Jinja2 渲染 Markdown 报告到 output/
```

### 核心机制

| 机制 | 说明 | 详细 |
|---|---|---|
| 可恢复 | `SqliteSaver` 节点 checkpoint + DB 文件级幂等 | [设计文档 §4.3](docs/design/设计文档.md) |
| Token 预算 | 原子预留 + DB 恢复 + fallback 降级 + 预算截断 | [设计文档 §4.2](docs/design/设计文档.md) |
| LLM 结果缓存 | `llm_call_cache` 表按输入哈希，断点续跑零重复计费 | [设计文档 §4.5](docs/design/设计文档.md) |
| 异常处理 | 致命错误不重试；瞬时错误指数退避；截断 JSON 自动恢复 | [设计文档 §4.6](docs/design/设计文档.md) |
| Slim Context | hunk + base 上下文 + tree-sitter enclosing 函数体 | [设计文档 §3.3](docs/design/设计文档.md) |
| 置信度评分 | 4 维确定性规则，无额外 LLM 调用 | [设计文档 §4.1](docs/design/设计文档.md) |
| 工具自动发现 | `pkgutil.iter_modules` 扫描 `tools/`，失败模块 warning 不抛出 | [设计文档 §4.4](docs/design/设计文档.md) |
| 可观测体系 | JSONL 事件流 + summary.md + CLI 进度 + chunk 锚点链接 | [设计文档 §7.1](docs/design/设计文档.md) |

详细设计见 [docs/design/设计文档.md](docs/design/设计文档.md)。

---

## 5. 使用方式

### 快速上手

```bash
# 1. 安装依赖
cd code-review-agent && uv sync

# 2. 配置环境变量
cp .env.example .env
# 填入 DEEPSEEK_API_KEY / GITHUB_TOKEN

# 3. 运行 review
uv run code-review-agent --pr-url https://github.com/owner/repo/pull/123

# 4. 续跑（预算追加）
uv run code-review-agent --resume-latest --budget 20.0
```

控制台输出示例：

```
Starting review: https://github.com/owner/repo/pull/123
  Config: config.yaml | Budget: 10.0 RMB

  Run ID:      87e472b355c746db  (用于断点续跑: --resume 87e472b355c746db)

  ✓ 拉取 PR 信息           (2.3s)
  ✓ 安全扫描               (0.1s)
  ✓ 构建代码上下文          (4.1s)
  ✓ 静态分析工具            (0.8s)
  ✓ LLM Review             (45.2s)
  ✓ Reflect & 去重          (12.1s)
  ✓ 生成报告                (0.1s)

✓ Review complete
  Report:      output/review_20260725_112401_87e472b355c746db.md
  Summary:     logs/summaries/2026-07-25/summary_87e472b355c746db.md
```

详细使用说明（参数、续跑、配置、添加自定义工具、常见问题）见 [docs/usage/使用手册.md](docs/usage/使用手册.md)。

---

## 6. 测试

### 测试套件

| 文件 | 用例数 | 覆盖功能 |
|---|---|---|
| `test_agent_graph.py` | ~35 | 7 节点图逻辑、裸 JSON 数组归一化、`build_context` secret 遮蔽 |
| `test_budget.py` | 9 | 预算恢复、降级路由、账本不超预算、原子预留 |
| `test_confidence.py` | 5 | 置信度打分规则（4 维加分、HIGH/REFERENCE 分级） |
| `test_context_builder.py` | ~28 | hunk 增强、enclosing 函数体、token 打包 |
| `test_db.py` | ~12 | SQLite schema、幂等写入、`llm_call_cache`、`_migrate_add_columns` |
| `test_diff_analyzer.py` | ~19 | diff 分析工具各类 hunk 场景 |
| `test_e2e_prd.py` | 12 | PRD 8 项端到端合规（全 mock，含安全边界验证） |
| `test_secret_scanner.py` | 6 | 7 类 secret pattern 扫描与遮蔽 |
| **合计** | **130** | — |

### 运行

```bash
cd code-review-agent
uv run python -m pytest tests/ -v
```

所有 130 个测试通过（2026-07-25，Python 3.13.5 / pytest 9.1.1，耗时 2.69s）。

- 测试说明（如何运行、套件结构）：[docs/testing/testing.md](docs/testing/testing.md)
- 测试报告（PRD 合规、执行结果、安全缺口修复）：[docs/testing/test_report.md](docs/testing/test_report.md)

---

## 7. 评测

### 7.1 数据准备与启动评测

```bash
# 1. 克隆 benchmark 数据集
git clone https://github.com/code-review-benchmark/offline ~/code-review-benchmark

# 2. 配置环境变量（在 evaluation/.env 中补充 MARTIAN_API_KEY 等）
cp evaluation/.env.example evaluation/.env

# 3. 验证（单 PR 快速测试）
cd ~/homework/evaluation
python run_agent_eval.py --limit 1 --env .env

# 4. 全量批跑（50 PR，支持 Ctrl+C 中断 + 断点续跑）
python run_agent_eval.py --env .env

# 5. LLM judge 打分（step2 → step2_5 → step3）
cd ~/code-review-benchmark/offline
uv run python -m code_review_benchmark.step2_extract_comments --tool code-review-agent-v3
uv run python -m code_review_benchmark.step2_5_dedup_candidates --tool code-review-agent-v3
uv run python -m code_review_benchmark.step3_judge_comments \
    --tool code-review-agent-v3 \
    --dedup-groups results/openai_gpt-4o-mini/dedup_groups.json
```

详细评测运行说明见 [docs/evaluation/README.md](docs/evaluation/README.md)。

### 7.2 改进过程（F1 38.6% → 45.6%）

| 阶段 | 关键改动 | F1 | 净增 |
|---|---|---|---|
| 基线 | v2 能力迁移后首次全量 | 38.6% | — |
| ① 上下文增强 | hunk + base 上下文 + enclosing 函数体 | 40.3% | +1.7 |
| ② 分块采样 + Prompt | token 打包 + 两遍采样 + prompt 结构化 | 41.7% | +1.4 |
| ③ 确定性过滤 | 幻觉拦截 + secret 噪声过滤 + reflect 门槛↑ | 43.2% | +1.5 |
| ④ 双模型分工 | pro 生成 + flash 复核（含隐藏 bug） | 42.4% | — |
| ⑤ 裸 JSON 数组修复 | 归一化裸 list，救回 2 个崩溃 PR | 44.0% | +1.6 |
| ⑥ 全量复判 | Recall 口径回升 | 44.6% | +0.6 |
| ⑦ PR 级语义去重 | reflect 后 LLM 分组，每组留最优 | discourse 44.1% | — |
| ⑧ 测试文件审查 prompt | system.txt 增"审查测试文件"专章 | sentry 51.4% | — |
| ⑨ reflect 跨文件上下文 | reflect 改用 chunk 级全量 slim context | **45.6%** | +1.0 |

净收益：**F1 +7.0 pp**（38.6% → 45.6%），Precision 从 37.0% 提升至 45.6%。

详细改进记录与归因分析见 [docs/evaluation/IMPROVEMENTS.md](docs/evaluation/IMPROVEMENTS.md)。

### 7.3 当前水平

**截至 2026-07-26，Code-Review-Bench（50 PR，7 repo）**：

| repo | PR 数 | Precision | Recall | F1 |
|---|---|---|---|---|
| cal.com | 10 | 56.7% | 54.8% | 55.7% |
| discourse-graphite | 10 | 32.4% | 39.3% | 35.5% |
| grafana | 10 | 35.7% | 45.5% | 40.0% |
| keycloak | 9 | 38.5% | 22.7% | 28.6% |
| keycloak-greptile | 1 | 100.0% | 100.0% | 100.0% |
| sentry | 6 | 76.9% | 52.6% | 62.5% |
| sentry-greptile | 4 | 43.8% | 58.3% | 50.0% |
| **总体** | **50** | **45.6%** | **45.6%** | **45.6%** |

排行榜位置见 [Martian Code Review Bench](https://codereview.withmartian.com/?mode=offline)（截至 2026-07-26，F1 45.6%，实际排名以排行榜实时数据为准）。

最新完整评测报告：[docs/evaluation/eval_report_latest.md](docs/evaluation/eval_report_latest.md)（50 PR 全量批跑，156m57s，总花费 7.236 RMB）。

---

## 8. 待完成事项（TODO）

### 功能补足

- **GitHub API 评论写回**：`post_review_comments()` 接口已预留（Phase 2），需实现"绝对行号 → diff position"映射并处理映射失败降级逻辑
- **GitLab MR 支持**：`gitlab_client.py` 为 Phase 2 桩，接口已定义，未实现
- **Secret 专业工具接入**：trufflehog / gitleaks 本地沙箱运行，替代纯正则覆盖的熵值高随机 token（当前正则漏检）

### 性能优化

当前 F1 45.6%，距离 60% 目标还需 +14.4pp。主要瓶颈：keycloak Recall 22.7%（FN 17）、discourse F1 35.5%，以及全局 FP 63 vs TP 55 导致 Precision 被压制。根据评测报告与顶尖参赛方案（Qodo Extended 64.3%、RMCode 74%）的技术路径，优先尝试以下四个方向：

- **keycloak Recall 专项**：当前 Recall 22.7%（FN 17）是整体得分最大拖累；需逐条回看被 reflect 过滤或 LLM 未生成的评论，定位是上下文不足、prompt 对 Java/类型系统理解不足，还是 reflect 门槛过严导致误杀
- **Scout-Critic 两阶段架构**：这是 Qodo Extended（48% → 64.3%）最核心的改动。Pass 1 宽松 Scout 拉满召回，Pass 2 Critic 以"三不原则"（执行流不成立、纯风格建议、无证据推测）逐条过滤；当前 FP 63 过多，单靠 reflect 打分不够，需要专职 Critic Agent 强拉 Precision
- **跨文件 Call Graph 上下文**：基于 Tree-sitter 从 diff 中提取被调函数的声明定义并拼入 Prompt；当前仅有 Python import 追踪，Go/Java 跨文件依赖盲区是 keycloak / grafana 高 FN 的重要原因，补全此上下文预计对 Recall 有显著收益
- **Prompt 对齐 Martian Judge 评分偏好**：Judge 对"精准指出具体行 + 清晰错误原因 + 给出修复代码"格式给分更高；强制输出结构 `[Bug 类型] + [受影响位置与原因] + [具体修复代码]`，并显式要求"不确定则不输出"，可同时提升 Precision 与 Judge 命中率

---

## License
[Apache 2.0](LICENSE) © 2026 [hohdiy@gmail.com]