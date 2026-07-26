# Code Review Agent — 测试报告

**日期**: 2026-07-25
**环境**: Python 3.13.5 / pytest 9.1.1 / uv
**验证对象**: [docs/PRD.md](../PRD.md) 8 项要求
**运行命令**: `cd code-review-agent && uv run python -m pytest tests/`

---

## 执行结果

| 指标 | 结果 |
|---|---|
| 测试用例总数 | **130** |
| 通过 | **130** |
| 失败 | 0 |
| 总耗时 | 2.69s |

```
$ cd code-review-agent && uv run python -m pytest tests/
collected 130 items

tests/test_agent_graph.py ...................................            [ 26%]
tests/test_budget.py .........                                           [ 33%]
tests/test_confidence.py .....                                           [ 37%]
tests/test_context_builder.py ................................           [ 62%]
tests/test_db.py ............                                            [ 71%]
tests/test_diff_analyzer.py ...................                          [ 86%]
tests/test_e2e_prd.py ............                                       [ 95%]
tests/test_secret_scanner.py ......                                      [100%]

============================= 130 passed in 2.69s ==============================
```

---

## PRD 8 项要求对照

| # | PRD 要求 | 实现位置 | 关键测试用例 | 结论 |
|---|---|---|---|---|
| 1 | 输入 GitHub / GitLab PR 链接 | `git_client.make_git_client` + `github_client.py` | `test_prd1_github_pr_url_parsed_and_reviewed` / `test_prd1_gitlab_is_phase2_stub` | ✅ GitHub 完整；⚠️ GitLab 为 Phase 2 桩 |
| 2 | 输出 review 评论（markdown 报告） | `report.py` `render_report` | `test_prd2_markdown_report_written` | ✅ 落地 markdown；⚠️ 回评 PR 为 Phase 2 |
| 3 | 可恢复：断网/重启不从头跑 | LangGraph SqliteSaver + DB 幂等检查 | `test_prd3_resume_after_interruption_is_idempotent` | ✅ |
| 4 | token 预算：超预算自动降级/截断 | `budget.py` `BudgetManager` | `test_prd4_over_budget_truncates_and_ledger_capped` / `test_prd4_degradation_routes_to_fallback` | ✅ |
| 5 | 可观测：每条评论关联 trace | `trace.py` `RunTracer` | `test_prd5_every_comment_has_a_trace_with_context` | ✅ |
| 6 | 置信度分级 HIGH / REFERENCE | `confidence.py` `score_comment` | `test_prd6_comments_are_confidence_classified` | ✅ |
| 7 | 安全：secret 不上传 LLM + 不跑任意代码 | `secret_scanner.py` + `build_context` 遮蔽 | `test_prd7_diff_secret_redacted_before_reaching_llm` / `test_prd7_no_arbitrary_code_execution` / `test_build_context_redacts_secrets_in_fetched_content` | ✅（含缺口修复） |
| 8 | 可扩展：声明式注册新工具 | `tool_registry.register_tool` | `test_prd8_declarative_custom_tool_runs_without_touching_main_flow` / `test_prd8_disabled_tool_not_registered` | ✅ |

---

## 各项关键断言说明

### #1 输入
- **GitHub**：mock GitHub PR 链接驱动 `run_review`，断言解析出的 `PRMeta.title` 正确落库。
- **GitLab（Phase 2 边界）**：`GitLabClient` 未实现抽象方法，`make_git_client` 抛 `TypeError`；具体方法也抛 `NotImplementedError`。

### #2 输出
断言报告文件存在，含 `# Code Review Report` 标题、被审文件名、`预算使用` 统计块。回评 PR（`post_review_comments`）为 Phase 2，PRD 允许"二选一"。

### #3 可恢复
两段式验证：Run 1 在 `llm_review` 抛异常中断，断言 `runs.status != complete` 且 `get_pr` 调用 1 次；Run 2 `resume=True` 重跑，断言 `get_pr` 调用次数不再增加（已完成节点不重复）、`resume_count` 递增、最终 `status == complete`。

### #4 Token 预算
- **截断**：设 `budget=1e-6`（近零），断言评论体含 `budget exhausted`，账本累计 `<= total_rmb`。
- **降级**：剩余预算 < 10% 时 `check_and_route()` 返回 fallback 模型，`is_degraded()=True`。

### #5 可观测
断言每条 LLM 评论带 `trace_id`，JSONL 事件流文件存在，且 summary 文件已生成（含节点耗时和 LLM 调用明细）。

### #6 置信度分级
断言所有评论 `confidence_class ∈ {HIGH, REFERENCE}`；构造一条四维全中（行在 diff 内 + 逐字引用命中 + 工具佐证）的 SQL 注入评论，验证其落 `HIGH`。

### #7 安全
- **diff 内 secret**：断言送入 mock LLM 的任何 prompt 里不含原始 AWS key，入库 diff 已替换为 `[REDACTED:aws_access_key]`。
- **完整文件内容 secret（缺口修复）**：fake `get_file_content` 返回函数体里的 AWS key，断言入库 `slim_context` 和所有 prompt 中不含原始 secret。
- **无任意代码执行**：全程 patch `subprocess.Popen`/`subprocess.run` 为断言失败，流水线跑通证明无子进程/无 clone。

### #8 可扩展
`@register_tool` 声明式注册 `typecheck_demo`，不改 `agent.py`，断言其结果被 `run_tools` 执行并入库；另断言 `init_registry(disabled=[...])` 能按配置禁用工具。

---

## 发现并修复的安全缺口（#7）

**缺口**：`scan_secrets` 节点只遮蔽 `fd.patch`（diff 文本）；但 `build_context` 经 GitHub contents API 拉取的完整文件内容（enclosing 函数体/上下文窗口）未经遮蔽就进入 prompt，diff 未改动但函数体里存在的 secret 会泄漏给 LLM。

**修复**（`agent.py` `build_context` 节点）：在拉取内容后、传入 `build_slim_context` 前，用同一个 `scan_and_redact` 入口遮蔽：

```python
if file_content is not None:
    file_content, _ = scan_and_redact(file_content)
if base_content is not None:
    base_content, _ = scan_and_redact(base_content)
```

**回归**：新增 `test_build_context_redacts_secrets_in_fetched_content`，mock `get_file_content` 返回含 AWS key + GitHub token 的文件内容，断言 `slim_context` 中不含原始 secret、含 `[REDACTED:...]`。

---

## MVP 边界（如实声明，非缺口）

- **GitLab 接入**：`gitlab_client.py` 为 Phase 2 桩。PRD #1 的 GitHub 侧完整可用。
- **回评到 PR**：`post_review_comments` 为 Phase 2。PRD #2 的"落地 markdown 报告"路径完整可用。

---

## 真实 PR 实跑

**目标 PR**: [psf/requests#7571](https://github.com/psf/requests/pull/7571) — Decode bytes credentials in HTTPDigestAuth as UTF-8（3 文件，+37/-2）

**命令**: `uv run code-review-agent --pr-url https://github.com/psf/requests/pull/7571 --budget 2.0`

**结果**（Run ID `87e472b355c746db`）：

```
✓ Review complete
  Run ID:      87e472b355c746db
  Report:      output/review_20260725_112401_87e472b355c746db.md
```

报告统计：
```
Token 消耗: 8180 prompt + 9262 completion
预算使用: 0.0984 / 2.0 RMB (4.9%)
是否触发降级: 否
总耗时: 130.3s
```

产出一条 **HIGH** 置信度评论：`src/requests/auth.py:175` — 解码 bytes 凭据未处理 `UnicodeDecodeError`，置信度 0.80，证据 `line 175 verified in diff; verbatim quote found`。

> 说明：mock 层确定性覆盖 8 项要求的完整链路，真实 PR 佐证端到端在真实 GitHub + DeepSeek 环境下同样跑通。50 PR 评测结果见 [docs/evaluation/IMPROVEMENTS.md](../evaluation/IMPROVEMENTS.md)。
