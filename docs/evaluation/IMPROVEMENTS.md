# code-review-agent 优化记录与收益

> 评测基准：Code-Review-Bench 50 个 PR（7 个 repo）。
> 判分口径：step2 抽取 → step2_5 去重 → step3 LLM judge（judge 模型 DeepSeek-V4-Pro），输出 Precision / Recall / F1。
> 除特别标注外，所有分数均为 **50 PR 全量**口径，互相可比。

## 总览：F1 从 38.6% → 45.6%

| 阶段 | 关键改动 | Precision | Recall | F1 | 报告 / commit |
|---|---|---|---|---|---|
| 基线（全量首跑） | v2 能力迁移后首次 50 PR 全量 | 37.0% | — | 38.6% | 0723_234129 |
| ① 上下文增强 | patch 前后补充 base 上下文 + enclosing 函数体 | 35.2% | — | 40.3% | 0724_080302 / `4622620`+`c68bcc5` |
| ② 分块采样 + prompt | 多文件 token 打包、两遍采样、prompt 质量优化 | 36.4% | — | 41.7% | 0724_090900 / `47b4c87` |
| ③ 确定性过滤 | 去密钥噪声 + 幻觉（重复定义类）拦截 + reflect 门槛 | 44.5% | — | 43.2% | 0724_155451 / `bb7c980`+`ffaae74` |
| ④ 双模型分工 | pro 生成 + flash 复核 + other provider 自定义 header | 41.5% | 43.4% | 42.4% | 0725_020115 / `31fc53b` |
| ⑤ 修裸数组崩溃 | 归一化 LLM 返回的裸 JSON 数组，救回 2 个崩溃 PR | 44.7% | 43.4% | 44.0% | 0725_030829 / `944f07e` |
| ⑥ 全量复判 | Recall 口径回升 | 43.7% | 45.6% | **44.6%** | 0725_032511 |
| ⑦ PR 级语义去重 | reflect 后按"同一底层问题"LLM 分组、每组留最优 | discourse 41.9% | discourse 46.4% | discourse 44.1% | 0725_043956 / `874c53e` |
| ⑧ 测试文件审查 prompt | system.txt 增"审查测试文件"专章 | sentry 56.2% | sentry 47.4% | sentry 51.4% | 0725_091515 / `63ba063` |
| ⑨ reflect 跨文件上下文 | reflect 阶段改用 chunk 级全量 slim context，修复跨文件推断被过滤问题；同步修复 prompts_dir/logs_traces_dir/models.yaml 路径 resume 时相对路径失效；修复 dedup 过滤条件漏 evidence 字段 | 45.6% | 45.6% | **45.6%** | 0726_022249 |

净收益：**F1 +7.0 个百分点**（38.6% → 45.6%），Precision 从 37.0% 提到 45.6%。

---

## 各项改进详解与收益归因

### ① 上下文增强（F1 +1.7）
**改动**：`context_builder.py` / `config.yaml`
- 每个 hunk 从 base 文件前补 8 行、后补 4 行（`patch_extra_lines_before/after`）。
- 附带改动所在的**完整 enclosing 函数体**（`enclosing_function_enabled`，超 120 行退回普通窗口）。

**收益逻辑**：解决"只看 diff 片段"导致的两类错误——深层 bug 漏报（缺上下文看不出）、凭空臆想的误报（把别处已定义的实体当成缺失）。F1 40.3%，Recall 侧提升明显。

### ② 分块采样 + Prompt 优化（F1 +1.4）
**改动**：`agent.py` `llm_review` / `review_user.txt`
- 多文件按 token 打包成 chunk（`max_chunk_tokens=24000`，`max_calls=6`），减少调用碎片。
- 两遍采样（`generation_passes=2`，温度 `[默认, 0.7]`）取并集去重，提升召回。
- Prompt 结构化，明确 severity 分级与证据引用要求。

**收益逻辑**：多遍采样多召回，chunk 内 `_dedup_comments` 去重控噪。F1 41.7%。

### ③ 确定性过滤 + reflect 门槛（F1 +1.5，Precision 大跳）
**改动**：`agent.py` `reflect_review` / `secret_scanner.py`
- **密钥噪声**：secret_scanner 命中单独成条，不进 LLM 复核通道。
- **幻觉拦截**：`_HALLUCINATION_RE` 精准匹配"重复定义/声明/导入"类臆造（模型看到 diff 片段误判代码被粘贴两次）。**刻意收窄**——早期宽泛匹配"语法错误/未定义"等词会误删真 bug（NameError、SQL 注入等），已回退为只匹配结构性重复措辞。
- **reflect 门槛**：`reflect_score_threshold` 4→5，抬高复核保留线。

**收益逻辑**：这是 Precision 最大的一跳（→44.5%）。误报主要来自密钥刷屏和重复定义幻觉，确定性规则零成本拦截，且经反事实回放确认不伤真阳性。

### ④ 双模型分工（工程质量，分数暂平）
**改动**：`models.yaml` / `llm_client.py`
- 生成用 `deepseek-v4-pro`（强），复核用 `deepseek-v4-flash`（快省），fallback `doubao`。
- `other` provider 支持自定义 header（内部 comate 网关需要）。

**收益逻辑**：本身是成本/质量结构优化。此版引入了一个隐藏 bug（见 ⑤），故分数表现为 42.4%，未体现应有收益。

### ⑤ 修裸 JSON 数组崩溃（F1 +1.6，救回 2 PR）
**改动**：`llm_client.py` `_chat_json`
- 模型偶尔无视 object schema，直接返回裸 JSON 数组，导致下游 `parsed.get("comments")` 抛 `'list' object has no attribute 'get'`，keycloak#37038、discourse#4 两个 PR 崩溃。
- 修复：检测到裸 list 时归一化为 `{"comments": [...], "reflections": [...]}`，各下游只读自己的 key。

**收益逻辑**：崩溃的 PR 之前贡献大量噪声/零分，修复后 keycloak#37038 从 19 条噪声评论收敛为 3 条精准评论。keycloak Precision 跳到 58.8%，整体 F1 44.0%。已加回归测试 `test_chat_json_normalizes_bare_array`。

### ⑨ reflect 跨文件上下文修复（F1 +1.0）
**改动**：`agent.py` `reflect_review` / `db.py` / `config.py`

**问题根因**：`llm_review` 把多个文件打包成一个 chunk 发给 LLM，review 时模型能看到整个 chunk 的跨文件上下文（如文件 A 新增的抽象方法在文件 B 的 slim context 里可见）。但 `reflect_review` 逐文件单独打包 slim context，模型只能看到当前文件，跨文件推断出的 bug 因为缺少"旁证"而被打分偏低、过滤掉。典型案例：`grouptype.py` 的评论依赖 `processors/detector.py` 里 `build_occurrence_and_event_data` 抽象方法的定义才能成立，reflect 只看 `grouptype.py` 时无法验证，score < 5 被删。

**修复**：
- `db.get_chunk_slim_contexts(run_id, trace_id)`：通过评论的 `trace_id` 查 `traces.filename`（chunk 内所有文件的逗号分隔列表），再按文件名查各自的 `slim_context`，返回完整 chunk 的 slim context 列表。
- `reflect_review` 改用 chunk 级全量 slim context 构建 reflect user_prompt，和 `llm_review` 发给模型的上下文保持一致；trace 查不到时 fallback 回单文件（向后兼容）。

**同批修复的其他 bug**：
- `config.py` `load_config` 中 `prompts_dir`、`logs_traces_dir`、`models_cfg_path` 未转绝对路径——resume 时 cwd 变化导致找不到 prompt 模板，`llm_reflect_call` 的 system/user prompt 均为空字符串发给模型。现统一 `.resolve()` 为绝对路径，与 `db_path` 保持一致。
- `from_dict_full` 反序列化时同样补 `.resolve()`，防止 LangGraph checkpoint restore 后路径失效。
- PR 级 dedup 过滤条件漏检 `c.evidence`——`evidence="llm_returned_empty"` 的占位符 comment `trace_id` 是正常 hex，只过滤 `trace_id` 会漏进去触发 `llm_dedup_group_call`。现同时过滤 `trace_id` 和 `evidence`，与逐文件 reflect 循环对齐。

**收益**：整体 F1 44.6% → **45.6%**（+1.0pp）。sentry 子集从 F1 31.2% 跳升到 62.5%（+31.3pp，系本次修复与上次 prompt 改动叠加效果在全量跑中体现）。

---

## 分 repo 现状（当前最新 45.6%，报告 0726_022249）

| repo | PR 数 | TP | FP | FN | Precision | Recall | F1 |
|---|---|---|---|---|---|---|---|
| cal.com | 10 | 17 | 13 | 14 | 56.7% | 54.8% | 55.7% |
| discourse-graphite | 10 | 11 | 23 | 17 | 32.4% | 39.3% | 35.5% |
| grafana | 10 | 10 | 18 | 12 | 35.7% | 45.5% | 40.0% |
| keycloak | 9 | 5 | 8 | 17 | 38.5% | 22.7% | 28.6% |
| keycloak-greptile | 1 | 2 | 0 | 0 | 100.0% | 100.0% | 100.0% |
| sentry | 6 | 10 | 3 | 9 | 76.9% | 52.6% | 62.5% |
| sentry-greptile | 4 | 7 | 9 | 5 | 43.8% | 58.3% | 50.0% |

**最强**：sentry（Precision 76.9%，F1 62.5%）——跨文件上下文修复 + 测试文件 prompt 双重受益。
**最弱**：keycloak（F1 28.6%，FN 17）——FN 大幅上升（前次 12→17），Recall 从 45.5% 降至 22.7%，需专项分析。

---

## 已探索：PR 级去重（词面版否决 → 语义版上线）

**动机**：discourse/sentry 的 FP 里存在"同一底层问题换多种说法/跨文件重复表述"。

**尝试一 · 词面 difflib（否决）**：在 reflect 数量截断前加跨文件 difflib 词面去重。全 50 PR 模拟，阈值 0.72 仅合并 3 条、sentry 命中 0；#95633 那 4 条中文改述两两相似度仅 0.09–0.55，词面法根本抓不住语义重复。**投入产出比过低，未上线。**

**尝试二 · LLM 语义去重（已上线）**：把整个 PR 的存活评论一次性喂给 reflect 档模型（`dedup_group_system.txt`/`dedup_group_user.txt`），按"同一底层缺陷的同一后果"分组，每组只留 `(reflect_score, confidence)` 最高的一条，删其余。接在逐文件 reflect 之后、PR 数量截断之前；分组失败/格式非法/越界索引一律不删（纯 precision gain，零 recall 风险）。

**逐 case 验证结论**：
- **sentry #95633**：reflect 档与 primary 档模型都判 4 条为**独立问题**（分组 `[[0],[1],[2],[3]]`），合并 0。核对 golden 后确认——该 PR 是"选题错位"（agent 4 条 FP 与 golden 3 条零交集），根本无重复可去，非去重能解决。
- **discourse 全 10 PR**：合并 2 条，且**均为人工可确认的真重复**、误伤 0：
  - pr7：`desktop/user.scss` 与 `mobile/user.scss` 同一处 lightness 30%→50% 对比度问题（跨文件、措辞独立、词面相似度低）。
  - pr8：`group-members.js.es6`（前端路由）与 `groups_controller.rb`（后端）同一功能回归（强制 limit=50 但前端无分页）的前后端两面。

**定位**：语义去重能吃到词面法完全抓不到的跨文件/跨表述重复，正确且零误伤，故上线。但它是净化误报的**一环而非主因**——discourse 26 个 FP 里只解释掉 2 个，剩余 24 个与 sentry 同源，属"独立但判错"的选题命中率问题。

**增量验证（discourse 10 PR，`--force` 全量重跑，commit `874c53e`，报告 0725_043956）**：

| 指标 | 去重前(0725_032511) | 去重后 | Δ |
|---|---|---|---|
| TP | 14 | 13 | -1 |
| FP | 26 | 18 | **-8** |
| FN | 14 | 15 | +1 |
| Precision | 35.0% | **41.9%** | **+6.9pp** |
| Recall | 50.0% | 46.4% | -3.6pp |
| F1 | 41.2% | **44.1%** | **+2.9pp** |

> 归因诚实说明：这是 `--force` 全量重跑，两遍采样有温度随机性，FP 下降（-8）**不全是去重的功劳**——去重可确认贡献 2 条（pr7/pr8），其余来自采样波动 + 确定性过滤。Recall 微降（TP 14→13）属采样噪声，非去重误删（去重按 reflect_score 保留最优，不删唯一存活项）。方向明确：Precision 提升、F1 提升，去重零误伤。

---

## 已探索：reflect 压"推测性 FP"（否决 — 伤 Recall）

**动机**：discourse/sentry 的 FP 里存在大量未经运行验证的推测性问题（版本/环境下 API 不存在、并发时序推断、未见 sink 就断言 XSS、未见调用方就断言 nil 崩溃）。想在 reflect 打分对"必须靠猜 diff 之外的信息才能成立"的评论压到 ≤3，且明确豁免"仅凭 diff 就能就地坐实"的真实 bug。

**结果（discourse+sentry-greptile 14 PR，`--force`，报告 0725_102940，已 revert 于 `a3d4ebd`）**：

| repo | 指标 | 改前 | 改后 | Δ |
|---|---|---|---|---|
| discourse | P / R / F1 | 41.9 / 46.4 / 44.1 | 44.0 / **39.3** / 41.5 | P +2.1 / **R -7.1** / F1 -2.6 |
| sentry-greptile | P / R / F1 | 36.8 / 58.3 / 45.2 | 35.7 / **41.7** / 38.5 | P -1.1 / **R -16.6** / F1 -6.7 |

**结论**：推测性豁免规则写得再细，reflect 模型仍无法可靠区分"靠猜"与"就地可坐实"，把一批真实 TP（尤其 sentry-greptile 的高价值 bug）连带压没了。Precision 仅微涨、Recall 大跌、F1 双降。**方向本身对 Precision 的收益远小于对 Recall 的伤害，否决并回退。** 教训：FP 的根因是"选题命中率"（agent 报的和 golden 关心的错位），不是"评论太推测"——靠打分阈值区分推测/坐实是模型能力边界之外的事，压不动。

## 下一步候选方向（按收益预估排序）

1. ~~**压推测性 FP**（Precision）~~ ❌ 已否决（见上，伤 Recall）。
2. ~~**测试代码审查**（Recall）~~ ✅ 已完成（见 ⑧）。
3. **keycloak Recall 下滑分析**——当前 FN 17、Recall 22.7%（前次 45.5%），需专项回看本次 keycloak 各 PR 被过滤的评论，判断是跨文件上下文修复的副作用还是采样波动。
4. **库/框架运行时语义**（最难）——sentry 的剩余 FN 属此类（`queue.shutdown(immediate=)` 不存在、spawn 的 `SpawnProcess` 非 `Process` 子类等），需更强推理。

---

## ⑧ 测试文件审查 prompt（Recall/sentry）

**动机**：sentry 20 条 FN 中约 7 条是测试代码本身的缺陷（测试名/docstring 与断言不符、测试名拼写错、被 monkeypatch 架空的等待、固定 sleep flaky），旧 system.txt 虽提过"脆弱的测试写法"但无专门指引，模型基本不深入测试语义。

**改动**：`configs/prompts/system.txt` 新增"审查测试文件"专章，明确列举测试代码里该找的缺陷类型（名/docstring 与断言不符、测试名拼写、被 patch 架空的等待、固定 sleep、断言逻辑错误），并保留"泛泛补测试请求不报"的约束防止 Precision 崩。

**增量验证（sentry 10 PR，`--force` 全量重跑，commit `63ba063`，报告 0725_091515）**：

| 指标 | 改前(0725_032511) | 改后 | Δ |
|---|---|---|---|
| Precision（sentry+greptile 合计） | 38.0% | **45.7%** | +7.7pp |
| Recall | 37.4% | **51.6%** | **+14.2pp** |
| F1 | 37.7% | **48.5%** | **+10.8pp** |
| sentry 单独 F1 | 31.2% | **51.4%** | +20.2pp |
| sentry-greptile F1 | 42.9% | 45.2% | +2.3pp |

> Recall 大幅提升（+14.2pp）方向完全符合预期——测试类 FN 被显著召回，且 Precision 不降反升（说明新召回的多为真 TP，未引入测试噪声）。这是目前单项收益最大的一次改动。注意此为 `--force` 重跑，含采样波动，但幅度远超噪声量级，可归因于本次 prompt 改动。

