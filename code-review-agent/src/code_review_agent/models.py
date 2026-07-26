from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class PRMeta:
    run_id: str
    pr_url: str
    title: str
    author: str
    base_branch: str
    head_branch: str
    files_changed: int
    additions: int
    deletions: int
    raw_json: str = ""


@dataclass
class FileDiff:
    id: Optional[int]
    run_id: str
    filename: str
    status: str
    additions: int
    deletions: int
    patch: str
    redacted: bool = False
    slim_context: Optional[str] = None
    context_built: bool = False


@dataclass
class ToolResult:
    run_id: str
    file_id: int
    tool_name: str
    invoked_at: str
    result_json: str
    tokens_used: int = 0


@dataclass
class ReviewComment:
    run_id: str
    file_id: int
    filename: str
    line_number: Optional[int]
    comment_body: str
    confidence_score: float
    confidence_class: str   # HIGH | REFERENCE
    evidence: str
    trace_id: str
    trace_log_path: str = ""
    id: Optional[int] = None
    reflect_score: Optional[int] = None
    reflect_note: str = ""
    evidence_quote: str = ""


@dataclass
class TraceRecord:
    trace_id: str
    run_id: str
    filename: str
    tools_used: str
    prompt_snippet: str
    prompt_full: Optional[str]
    model_used: str
    model_response_snippet: str
    model_response_full: Optional[str]
    tokens_prompt: int
    tokens_completion: int
    latency_ms: int
    created_at: str


@dataclass
class BudgetEntry:
    run_id: str
    event_time: str
    model: str
    tokens_prompt_uncached: int
    tokens_prompt_cached: int
    tokens_completion: int
    cost_rmb: float
    cumulative_cost_rmb: float


@dataclass
class AgentState:
    run_id: str
    pr_url: str
    config: dict = field(default_factory=dict)
    pr_meta: Optional[PRMeta] = None
    file_diffs: list[FileDiff] = field(default_factory=list)
    is_summary_mode: bool = False
    status: str = "running"
    error: Optional[str] = None
