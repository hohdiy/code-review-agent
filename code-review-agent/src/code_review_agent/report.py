from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from jinja2 import Template

from .db import DB
from .models import PRMeta, ReviewComment


_REPORT_TEMPLATE = """\
# Code Review Report: {{ pr_title }}

## PR 概要
- **作者**: {{ author }}
- **分支**: `{{ head_branch }}` → `{{ base_branch }}`
- **文件数**: {{ files_changed }} | **增加**: +{{ additions }} | **删除**: -{{ deletions }}

## 统计
- **Token 消耗**: {{ tokens_prompt }} prompt + {{ tokens_completion }} completion
- **预算使用**: {{ spent_rmb | round(4) }} / {{ total_rmb }} RMB ({{ usage_pct }}%)
- **是否触发降级**: {{ "是" if degraded else "否" }}
- **总耗时**: {{ elapsed_s }}s
{% if summary_rel %}
- **Trace Summary**: [{{ summary_rel }}]({{ summary_rel }})
{% endif %}

## Review 评论（按文件）

{% for filename, comments in comments_by_file.items() %}
### {{ filename }}
{% if comments %}
{% for c in comments %}
#### [{{ c.confidence_class }}] {% if c.line_number %}第 {{ c.line_number }} 行 — {% endif %}{{ c.comment_body.split('\n')[0] | truncate(80) }}

{{ c.comment_body }}

**置信度**: {{ c.confidence_class }} ({{ "%.2f" | format(c.confidence_score) }}) | **证据**: {{ c.evidence }}{% set cidx = chunk_index_map.get(c.trace_id) %}{% if summary_rel and cidx %} | **Trace**: [chunk-{{ cidx }}]({{ summary_rel }}#chunk-{{ cidx }}){% endif %}

---
{% endfor %}
{% else %}
_无 Review 评论_
{% endif %}
{% endfor %}

{% if skipped_files %}
## 未处理文件（预算耗尽）

{% for fn in skipped_files %}
- {{ fn }}: _skipped — budget exhausted_
{% endfor %}
{% endif %}
"""

_EXCLUDED_TRACE_IDS = frozenset({"budget_exhausted", "llm_error", "chunk_overflow", "llm_returned_empty"})


def render_report(
    db: DB,
    run_id: str,
    pr_meta: PRMeta,
    output_path: str,
    total_rmb: float,
    elapsed_s: float,
    degraded: bool = False,
    summary_path: str = "",
) -> str:
    import os
    comments = db.get_comments(run_id)
    file_diffs = db.get_file_diffs(run_id)

    # Aggregate token/cost stats from budget_ledger
    rows = db._conn.execute(
        "SELECT SUM(tokens_prompt_uncached + tokens_prompt_cached), SUM(tokens_completion), "
        "MAX(cumulative_cost_rmb) FROM budget_ledger WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    tokens_prompt = int(rows[0] or 0)
    tokens_completion = int(rows[1] or 0)
    spent_rmb = float(rows[2] or 0.0)
    usage_pct = round(spent_rmb / total_rmb * 100, 1) if total_rmb else 0

    # Compute relative path from report dir to summary file
    summary_rel = ""
    if summary_path:
        try:
            summary_rel = os.path.relpath(summary_path, Path(output_path).parent)
        except ValueError:
            summary_rel = summary_path

    # Build chunk index map: trace_id -> sequential number (1-based), skipping excluded IDs
    seen_trace_ids: list[str] = []
    for c in comments:
        if (c.trace_id and c.trace_id not in _EXCLUDED_TRACE_IDS
                and c.trace_id not in seen_trace_ids):
            seen_trace_ids.append(c.trace_id)
    chunk_index_map = {tid: i + 1 for i, tid in enumerate(seen_trace_ids)}

    # Group comments by file
    comments_by_file: dict[str, list[ReviewComment]] = defaultdict(list)
    skipped_files: list[str] = []
    for c in comments:
        if c.comment_body == "skipped — budget exhausted":
            skipped_files.append(c.filename)
        else:
            comments_by_file[c.filename].append(c)

    # Ensure all reviewed files appear (even those with no comments)
    for fd in file_diffs:
        if fd.filename not in comments_by_file and fd.filename not in skipped_files:
            comments_by_file[fd.filename] = []

    rendered = Template(_REPORT_TEMPLATE).render(
        pr_title=pr_meta.title,
        author=pr_meta.author,
        head_branch=pr_meta.head_branch,
        base_branch=pr_meta.base_branch,
        files_changed=pr_meta.files_changed,
        additions=pr_meta.additions,
        deletions=pr_meta.deletions,
        tokens_prompt=tokens_prompt,
        tokens_completion=tokens_completion,
        spent_rmb=spent_rmb,
        total_rmb=total_rmb,
        usage_pct=usage_pct,
        degraded=degraded,
        elapsed_s=round(elapsed_s, 1),
        comments_by_file=dict(sorted(comments_by_file.items())),
        skipped_files=skipped_files,
        summary_rel=summary_rel,
        excluded_trace_ids=_EXCLUDED_TRACE_IDS,
        chunk_index_map=chunk_index_map,
    )

    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    Path(output_path).write_text(rendered, encoding="utf-8")
    return rendered
