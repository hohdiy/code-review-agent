# CLAUDE.md — Code Review Agent

## 项目概述

本项目是一个 Code Review Agent，输入 GitHub PR 链接，经 7 节点 LangGraph 流水线处理后，输出带置信度分级与可追溯 trace 的 Markdown review 报告。

主要子目录：
- `code-review-agent/` — 核心 agent 实现
- `evaluation/` — 基于 Code-Review-Bench（50 PR）的评测框架
- `docs/` — PRD、设计文档、评测报告

---

## 快速上手

```bash
cd code-review-agent
uv sync
cp .env.example .env          # 填入 DEEPSEEK_API_KEY / GITHUB_TOKEN
uv run code-review-agent --pr-url https://github.com/owner/repo/pull/123
uv run code-review-agent --resume-latest --budget 20.0
uv run code-review-agent list-runs
```

运行测试（130 个用例，含 8 个 E2E PRD 场景）：

```bash
cd code-review-agent
uv run python -m pytest tests/ -v
```

---

## 环境变量

| 变量 | 用途 | 必填 |
|---|---|---|
| `DEEPSEEK_API_KEY` | primary + reflect + fallback 模型共用 | 是 |
| `GITHUB_TOKEN` | PR diff / 文件内容拉取 | 是 |
| `LANGCHAIN_API_KEY` | LangSmith 可观测（可选） | 否 |
| `LANGCHAIN_TRACING_V2` | 开启 LangSmith tracing | 否 |

---

## 关键路径

| 角色 | 文件 |
|---|---|
| CLI 入口 | `code-review-agent/src/code_review_agent/main.py` |
| LangGraph 主图（7节点） | `code-review-agent/src/code_review_agent/agent.py` |
| 配置加载 | `code-review-agent/src/code_review_agent/config.py` |
| 运行时配置 | `code-review-agent/config.yaml` |
| 模型档位（primary/reflect/fallback） | `code-review-agent/configs/models.yaml` |
| 数据模型 | `code-review-agent/src/code_review_agent/models.py` |
| SQLite 持久层 | `code-review-agent/src/code_review_agent/db.py` |
| Token 预算 | `code-review-agent/src/code_review_agent/budget.py` |
| Slim Context 构建 | `code-review-agent/src/code_review_agent/context_builder.py` |
| 置信度评分（确定性） | `code-review-agent/src/code_review_agent/confidence.py` |
| Secret 扫描 + 遮蔽 | `code-review-agent/src/code_review_agent/secret_scanner.py` |
| LLM 客户端（OpenAI 兼容） | `code-review-agent/src/code_review_agent/llm_client.py` |
| 报告渲染（Jinja2） | `code-review-agent/src/code_review_agent/report.py` |
| Trace 记录 | `code-review-agent/src/code_review_agent/trace.py` |
| 工具注册 | `code-review-agent/src/code_review_agent/tool_registry.py` |
| GitHub 客户端 | `code-review-agent/src/code_review_agent/github_client.py` |
| System Prompt | `code-review-agent/configs/prompts/system.txt` |
| Reflect Prompt | `code-review-agent/configs/prompts/reflect_system.txt` |

---

## 图节点流水线

```
fetch_pr → scan_secrets → build_context → run_tools → llm_review → reflect_review → render_report
```

每个节点对应 `agent.py` 中一个函数，通过 `ReviewState` TypedDict 传递状态。

---

## 模型配置

三档模型（`configs/models.yaml`），均使用 OpenAI 兼容接口：

| 档位 | 模型 | 用途 |
|---|---|---|
| `primary` | `deepseek-v4-pro` | 生成阶段：高风险文件 LLM review |
| `reflect` | `deepseek-v4-flash` | 复核阶段：reflect 打分 + PR 级语义去重 |
| `fallback` | `deepseek-v4-flash` | 预算降级时替换 primary |

---

## 数据库

两个 SQLite 文件，均位于 `code-review-agent/data/db/`：

- `review.db` — 业务数据（7 张表：`runs`, `pr_meta`, `file_diffs`, `tool_results`, `review_comments`, `file_reflection_status`, `traces`, `budget_ledger`）
- `review.db.langgraph.db` — LangGraph 节点级 checkpoint（`SqliteSaver`）

---

## 添加新工具

声明式注册，不改主流程：

```python
# code-review-agent/src/code_review_agent/tools/my_tool.py
from code_review_agent.tool_registry import register_tool
from code_review_agent.tools.base import ToolResult

@register_tool(
    name="my_tool",
    description="描述",
    file_extensions=["py", "go"],
)
def run_my_tool(file_diff) -> ToolResult:
    ...
```

在 `config.yaml` 的 `tools.disabled` 列表中可按名称禁用工具。

---

## 当前评测基准（Code-Review-Bench 50 PR）

| 指标 | 数值 |
|---|---|
| 整体 F1 | **45.6%** |
| Precision | 45.6% |
| Recall | 45.6% |
| 最强子集 | sentry：F1 62.5%，Precision 76.9% |
| 最弱子集 | keycloak：F1 28.6%（FN 17，Recall 22.7%） |

详细优化历程见 [docs/evaluation/IMPROVEMENTS.md](docs/evaluation/IMPROVEMENTS.md)。

---

## 注意事项

- **Secret 安全**：所有发往 LLM 的内容须经 `scan_and_redact()` 遮蔽，`llm_client` 发送前做最后一道断言检查。
- **不 clone 仓库**：上下文补全仅通过 GitHub contents API 只读拉取，不在用户环境执行任意代码。
- **幂等设计**：`tool_results` / `review_comments` 表按 `(run_id, file_id, tool_name)` 检查，断点续跑不重复执行。
- **裸 JSON 数组归一化**：`llm_client._chat_json` 将模型偶发的裸 list 归一化为 `{"comments": [...], "reflections": [...]}`，见 `tests/test_agent_graph.py:test_chat_json_normalizes_bare_array`。
