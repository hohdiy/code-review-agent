from __future__ import annotations

from typing import Optional, TypedDict


class ReviewState(TypedDict):
    """LangGraph state passed between nodes."""
    run_id: str
    pr_url: str
    config_dict: dict          # AppConfig serialized via to_dict_full()
    pr_meta: Optional[dict]    # PRMeta as dict, populated by fetch_pr
    file_diff_ids: list[int]   # DB IDs of file_diffs inserted, populated by fetch_pr
    is_summary_mode: bool
    phase: str                 # last completed phase name
    report_path: str
    summary_path: str
    error: Optional[str]
    # LangSmith-visible summaries per phase
    fetch_pr_summary: Optional[dict]
    build_context_summary: Optional[dict]
    run_tools_summary: Optional[list]
    llm_review_summary: Optional[dict]
    reflect_review_summary: Optional[dict]
