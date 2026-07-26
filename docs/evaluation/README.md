# code-review-agent 评测驱动

将 `code-review-agent` 接入 [Code-Review-Bench](https://github.com/code-review-benchmark) 离线评测流水线，在 50 个 benchmark PR 上批量运行并输出 Precision / Recall / F1 报告。

**当前成绩（2026-07-26）**：F1 **45.6%**，Precision 45.6%，Recall 45.6%，50 PR 全量。完整优化历程见 [IMPROVEMENTS.md](IMPROVEMENTS.md)，最新评测报告见 [eval_report_latest.md](eval_report_latest.md)。

---

## 目录结构

```
evaluation/               # 评测驱动代码（根目录 evaluation/）
├── .env.example          # 环境变量模板
├── agent_adapter.py      # 适配器：封装 agent 的 run_review()
├── run_agent_eval.py     # 主驱动：批跑 + 注入 + 生成报告
└── output/agent/         # 运行时生成
    ├── progress.json     # 断点续跑状态（每 PR 完成后写入）
    └── eval_report_*.md  # 评测报告

docs/evaluation/          # 评测文档
├── README.md             # 本文件：如何运行评测
├── IMPROVEMENTS.md       # 优化历程与成绩分析
├── eval_report_latest.md # 最新一次完整评测报告（50 PR）
└── python-dataset-analysis.md  # Python 子集数据分析
```

---

## 前置条件

### 1. 克隆 benchmark 数据集

```bash
git clone https://github.com/code-review-benchmark/offline ~/code-review-benchmark
```

### 2. 安装 agent 依赖

```bash
cd ~/homework/code-review-agent
uv sync
```

### 3. 配置环境变量

```bash
cp evaluation/.env.example evaluation/.env
```

编辑 `.env`，填入以下变量：

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek API Key（agent 主模型） |
| `VOLCENGINE_API_KEY` | 火山引擎 API Key（agent 备用模型，可选） |
| `GITHUB_TOKEN` | GitHub Personal Access Token（agent 拉取 PR diff 用） |
| `LANGCHAIN_API_KEY` | LangSmith API Key（trace 上传，可选但推荐） |
| `LANGCHAIN_TRACING_V2` | 设为 `true` 以启用 LangSmith trace |
| `LANGCHAIN_PROJECT` | LangSmith 项目名，建议 `code-review-agent-eval` |
| `MARTIAN_API_KEY` | LLM judge API Key（step2/step3 打分用） |
| `MARTIAN_BASE_URL` | LLM judge 接口地址 |
| `MARTIAN_MODEL` | LLM judge 模型，如 `openai/gpt-4o-mini` |

---

## 使用步骤

### Step 1：验证（单 PR 快速测试）

```bash
cd ~/homework/evaluation
python run_agent_eval.py --limit 1 --env .env
```

预期输出：

```
开始批跑 1 个 PR | 工具：code-review-agent-v3
Benchmark: ~/code-review-benchmark/offline/results/benchmark_data.json

[1/1] keycloak/keycloak#37429
  Add HTML sanitizer for translated message resources
  ✓ 6 comments | 18.4s

────────────────────────────────────────────────────────────
批跑完成: 1 成功 / 0 跳过 / 0 失败 | 总耗时 0m18s | 累计 comments 6
已注入 benchmark_data.json: 1 条, 0 条跳过
批跑报告（无评分）: output/agent/eval_report_20260722_154300.md
```

检查点：
- `output/agent/progress.json` 中有 1 条记录
- `benchmark_data.json` 对应 PR 的 `reviews[]` 中有 `tool: "code-review-agent-v3"` 条目
- LangSmith 项目 `code-review-agent-eval` 下出现 1 条 trace

### Step 2：全量批跑（50 个 PR）

```bash
python run_agent_eval.py --env .env
```

- 中途可用 `Ctrl+C` 中断，进度自动保存到 `output/agent/progress.json`
- 重启后自动续跑，已完成的 PR 直接跳过
- 强制重跑所有 PR（忽略已有结果）：

  ```bash
  python run_agent_eval.py --env .env --force
  ```

### Step 3：LLM judge 打分

批跑完成后，按脚本末尾打印的命令执行（示例）：

```bash
cd ~/code-review-benchmark/offline

# 3a. 从 comment body 中提取独立 issue
uv run python -m code_review_benchmark.step2_extract_comments --tool code-review-agent-v3

# 3b. 去重（避免重复 issue 被计为 FP）
uv run python -m code_review_benchmark.step2_5_dedup_candidates --tool code-review-agent-v3

# 3c. 对比 golden comments 打分
uv run python -m code_review_benchmark.step3_judge_comments \
    --tool code-review-agent-v3 \
    --dedup-groups results/openai_gpt-4o-mini/dedup_groups.json
```

step3 结束时会直接打印该工具的 Precision / Recall / F1。

### Step 4：生成最终评测报告

```bash
cd ~/homework/evaluation
python run_agent_eval.py --report-only --env .env
```

生成 `output/agent/eval_report_<timestamp>.md`，包含：
- 批跑摘要（PR 数、成功/失败/跳过、总耗时、LLM 费用）
- 总体 Precision / Recall / F1
- 分 repo 细项表（keycloak / sentry / grafana / cal.com / discourse）
- 批跑明细（每 PR 的 comment 数和状态）
- LangSmith trace 项目链接

---

## CLI 参数

```
python run_agent_eval.py [OPTIONS]

Options:
  --benchmark DIR   benchmark offline/ 目录路径
                    （默认：~/code-review-benchmark/offline）
  --limit N         只跑前 N 个 PR（调试用）
  --force           忽略已有进度，全部重跑并覆盖注入
  --env FILE        .env 文件路径（默认：./evaluation/.env）
  --report-only     跳过批跑，仅从已有进度 + evaluations.json 生成报告
```

---

## 常见问题

**Q: `GITHUB_TOKEN` 报 rate limit？**
GitHub API 每小时限 5000 次请求。50 个 PR 每个约消耗 1–2 次，通常不会触发。如果触发，等一小时后用 `--limit` 续跑剩余的 PR。

**Q: LangSmith trace 没有上传？**
确认 `.env` 中 `LANGCHAIN_TRACING_V2=true`（字符串 `true`，不是布尔值），且 `LANGCHAIN_API_KEY` 有效。agent 目录的 `.env` 也可以设置这些变量（adapter 会自动加载）。

**Q: step3 打分结果为 NaN 或 0？**
先确认 step2 产出了 `candidates.json`，再确认 `--dedup-groups` 路径指向 step2_5 生成的 `dedup_groups.json`，路径中的模型名与 `MARTIAN_MODEL` 一致（`/` 替换为 `_`）。

**Q: 想对比其他工具的分数？**
```bash
cd ~/code-review-benchmark/offline
uv run python -m code_review_benchmark.summary_table
```
