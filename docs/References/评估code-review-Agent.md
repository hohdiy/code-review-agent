Code Review Agent **存在公开的评估集与 Benchmark**。

虽然以往大部分评估集中在“代码生成”（如 HumanEval、MBPP、SWE-bench），但随着 AI Reviewer 普及，学界与开源社区专门针对 Code Review 任务构建了一系列评估基准。

---

## 主流公开 Code Review 评估集

### 1. `c-CRAB` (Code Review Agent Benchmark)

* **发布者**：学术界/开源社区 (arXiv: 2603.23448)
* **特点**：专门针对 PR/MR 级别的 AI Code Review Agent 设计的动态测试集。
* **评估机制**：它打破了传统的文本相似度计算，将真实 Pull Request 中**人类专家提出的 Review 意见转换成了可执行的自动化单元测试（Executable Tests）**。如果 Agent 发现了潜在问题并提出的修改建议能通过这些单元测试校验，则算作有效打中，评估手段非常真实且硬核。
* **覆盖工具**：已用于评估 PR-Agent, Devin Review, Claude Code, Codex 等。

### 2. `Code-Review-Bench` (by Martian)

* **开源地址**：`[github.com/withmartian/code-review-benchmark](https://github.com/withmartian/code-review-benchmark)`
* **特点**：目前开源界非常知名的全流程 Evaluation Pipeline。
* **核心内容**：包含了真实的 GitHub PR 数据集、Golden Comments（专家标定评论）、LLM-as-a-Judge 评测 Prompt 及评估流水线。同时针对数据集污染（Contamination）设计了持续更新机制。

### 3. `SWR-Bench` (Software Review Benchmark)

* **特点**：关注实际软件工程中的多源 Review 质量。
* **评估机制**：采用基于 Ground Truth 结构化报告的 LLM 校验方案，通过匹配 Agent 提到的 Issue 与已知缺陷库的重合度，评估**准确率 (Precision)、召回率 (Recall) 和误报率 (False Positive Rate)**。

---

## 评估 Agent 时使用的核心指标 (Metrics)

学术集与工程落地对 Review Agent 的评价维度通常分为四类：

```
                    ┌─────────────────────────┐
                    │ Code Review Evaluation  │
                    └────────────┬────────────┘
                                 │
   ┌────────────────┬────────────┴───────────┬────────────────┐
   ▼                ▼                        ▼                ▼
[缺陷召回率]    [噪音/误报率]            [改动建议有效率]     [覆盖深度]
Recall          Precision/Noise Ratio    Actionability       Coverage

```

| 维度 | 衡量目标 | 常用计算方式 |
| --- | --- | --- |
| **缺陷召回率 (Recall / Detection Rate)** | 真实的 Bug/安全隐患被 Agent 成功指出的比例 | $\frac{\text{Agent 认出的真实问题数}}{\text{PR 中实际存在的缺陷总数}}$ |
| **误报率 / 废话率 (Precision / Noise Ratio)** | 提出的意见中有多少是“胡说八道”或“无意义的赞美” | $\frac{\text{有价值且正确的 Comment 数}}{\text{Agent 产生的总 Comment 数}}$ |
| **可采纳度 (Actionability)** | 建议是否包含正确的 Diff Fix/Code Suggestion，开发者能否一键 Accept | 测量 Code Suggestion 的语法正确率与实际被采纳率 |
| **Hallucination Rate** | 幻觉率（如引用了不存在的函数或不成立的上下文语法错误） | 基于 LLM-Judge 或 AST 校验进行幻觉标注 |

---

## 如果企业内部自建评估集，推荐的设计范式

如果外部开源评估集无法完全贴合企业内部的代码栈，建议在内部构建 **“100-PR 黄金测试集”**：

1. **构造三类典型 PR 数据**：
* **Injected Bug PR**：人工在安全/逻辑/性能敏感模块插入 30 个常见隐患（SQL 注入、内存泄漏、未捕获异常、N+1 查询）。
* **Clean/Refactor PR**：50 个完全正常且经过 Lint 校验的改动（**测试 Agent 是否会胡乱报错**）。
* **Boundary PR**：20 个大改动/复杂重构 PR（测试 Agent 在 Token 超限或上下文复杂时的处理能力）。


2. **自动化 Eval 流水线**：
* **前置判决**：运行 Agent -> 收集输出的 JSON 结构。
* **后置 LLM-as-a-Judge 匹配**：将 Agent 输出的建议与 Golden Issue 匹配，计算 Precision/Recall 评分，作为 CI/CD 中评估 Review Prompt / Agent 升级的门禁。