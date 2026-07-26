研发流程里 Code Review 是高价值但易疲劳的环节。请你做一个 Code Review Agent。
# 输入
一个 GitLab / GitHub MR（PR）链接。
# 输出
产出 review 评论（直接回评到 PR，或落地为 markdown 报告）。要求：
* 可恢复：断网 / 重启不从头跑，有 checkpoint；
* token 预算：总预算可设（如 10 元/MR），超预算自动降级模型或截断；
* 可观测：每条评论关联一条 trace（用了哪些工具、原始 diff、prompt、模型回复）；
* 置信度分级：评论分"高置信度可直接采纳"（来源可指向规则/测试）与"仅供参考"两类；
* 安全：不能把 secret 上传 LLM；不能在用户仓库跑任意代码；
* 可扩展：新增一个工具（如 typecheck）是声明式注册，不改主流程。
