# Code Review Agent — 测试说明

## 环境要求

```bash
cd code-review-agent
uv sync
```

Python 3.11+，pytest 9.x。所有测试均为纯 mock，无需真实 API key。

---

## 运行测试

```bash
# 全部测试（130 个用例）
cd code-review-agent
uv run python -m pytest tests/ -v

# 带覆盖率
uv run python -m pytest tests/ -v --cov=src/code_review_agent --cov-report=term-missing

# 只跑某个模块
uv run python -m pytest tests/test_budget.py -v

# 只跑 PRD 合规 E2E 场景
uv run python -m pytest tests/test_e2e_prd.py -v

# 只跑图节点逻辑
uv run python -m pytest tests/test_agent_graph.py -v
```

---

## 测试套件结构

| 文件 | 用例数 | 覆盖功能 |
|---|---|---|
| `test_agent_graph.py` | ~35 | 7 节点图逻辑、裸 JSON 数组归一化回归、`build_context` secret 遮蔽（安全缺口修复） |
| `test_budget.py` | 9 | `BudgetManager`：预算恢复、降级路由、账本不超预算、原子预留 |
| `test_confidence.py` | 5 | 置信度打分规则（4 维加分、HIGH/REFERENCE 分级） |
| `test_context_builder.py` | ~28 | hunk 前后补行、enclosing 函数体、token 打包（`chunk_by_tokens`）、幻觉证据校验 |
| `test_cross_file_resolver.py` | — | 跨文件 Python import AST 解析（`cross_file_context_enabled`） |
| `test_db.py` | ~12 | SQLite schema、幂等写入、`llm_call_cache` 表、`_migrate_add_columns` 兼容旧库 |
| `test_diff_analyzer.py` | ~19 | diff 分析工具各类 hunk 场景 |
| `test_e2e_prd.py` | 12 | PRD 8 项端到端合规（全 mock，含安全边界验证） |
| `test_secret_scanner.py` | 6 | 7 类 secret pattern 扫描与遮蔽 |
| `test_test_file_filter.py` | — | 测试文件过滤逻辑 |

---

## E2E PRD 合规场景

`test_e2e_prd.py` 包含 12 个场景，覆盖 PRD 全部 8 项要求：

| 场景 | PRD 项 | 验证内容 |
|---|---|---|
| `test_prd1_github_pr_url_parsed_and_reviewed` | #1 输入 | GitHub PR 链接解析正常，产出评论 |
| `test_prd1_gitlab_is_phase2_stub` | #1 输入 | GitLab 为 Phase 2 桩，正确抛 NotImplementedError |
| `test_prd2_markdown_report_written` | #2 输出 | 报告落地，含 `# Code Review Report` 标题和预算统计 |
| `test_prd3_resume_after_interruption_is_idempotent` | #3 可恢复 | Run 1 中断后 `get_pr` 调用不再增加（checkpoint 生效），resume_count 递增 |
| `test_prd4_over_budget_truncates_and_ledger_capped` | #4 预算 | 近零预算时评论体含 `budget exhausted`，账本不超预算 |
| `test_prd4_degradation_routes_to_fallback` | #4 预算 | 剩余 < 10% 时 `check_and_route()` 返回 fallback，`is_degraded()=True` |
| `test_prd5_every_comment_has_a_trace_with_context` | #5 可观测 | 每条评论有 `trace_id`，trace 文件存在且含完整上下文段 |
| `test_prd6_comments_are_confidence_classified` | #6 置信度 | 所有评论 `confidence_class ∈ {HIGH, REFERENCE}`，SQL 注入评论落 HIGH |
| `test_prd7_diff_secret_redacted_before_reaching_llm` | #7 安全 | diff 内 secret 不进入任何 LLM prompt，入库 diff 已替换为 `[REDACTED:...]` |
| `test_prd7_no_arbitrary_code_execution` | #7 安全 | 全程无子进程（`subprocess.Popen/run` patch 为断言失败） |
| `test_build_context_redacts_secrets_in_fetched_content` | #7 安全 | 完整文件内容（enclosing 函数体里）的 secret 也被遮蔽后才进 prompt |
| `test_prd8_declarative_custom_tool_runs_without_touching_main_flow` | #8 可扩展 | `@register_tool` 声明后无需改 `agent.py`，工具结果自动入库 |

最新执行结果见 [docs/testing/test_report.md](test_report.md)。
