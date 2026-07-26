"""
Evaluation adapter for code-review-agent.

Wraps run_review() so that run_agent_eval.py can call it without
knowing about LangGraph internals. The adapter:

  1. chdirs into code-review-agent/ so all relative paths resolve correctly
     and agent/.env (containing LangSmith / LLM keys) is loaded by dotenv.
  2. Calls run_review(pr_url, config) — the full six-phase LangGraph pipeline,
     including fetch_pr (GitHub API), secret scan, context build, tools, LLM.
  3. Reads the resulting ReviewComment rows from the SQLite DB.
  4. Filters sentinel-only comments and converts to the evaluation framework's
     ReviewComment type.
"""
from __future__ import annotations

import os
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ── locate agent source ──────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent               # evaluation/
_AGENT_DIR = _HERE.parent / "code-review-agent"      # homework/code-review-agent/
_AGENT_SRC = _AGENT_DIR / "src"

if str(_AGENT_SRC) not in sys.path:
    sys.path.insert(0, str(_AGENT_SRC))

# ── evaluation framework types ───────────────────────────────────────────────

@dataclass
class ReviewComment:
    body: str
    path: Optional[str] = None
    line: Optional[int] = None


@dataclass
class PRContext:
    pr_url: str
    pr_title: str = ""
    files: list = field(default_factory=list)


@dataclass
class ReviewResult:
    pr_url: str
    comments: list[ReviewComment] = field(default_factory=list)
    cost_rmb: float = 0.0
    elapsed_s: float = 0.0
    run_id: str = ""
    thread_id: str = ""
    elapsed_source: str = "db"  # "db" | "wall-clock"
    report_path: str = ""
    run_finished_at: str = ""  # ISO timestamp from runs.updated_at, used as created_at for injected comments
    langsmith_run_id: str = ""


class BaseReviewAgent:
    def review(self, pr: PRContext) -> ReviewResult:
        raise NotImplementedError

# ── sentinel bodies that should not be surfaced as real comments ─────────────
_SENTINEL_BODIES: frozenset[str] = frozenset({
    "skipped — budget exhausted",
    "_无 review 评论_",
})

_CONFIG_PATH = str(_AGENT_DIR / "config.yaml")


class CodeReviewAgent(BaseReviewAgent):
    """
    Drives the full code-review-agent pipeline for one PR.

    Each call to review() is independent: a fresh run_id is used so
    multiple PRs don't share state in the DB.
    """

    def review(self, pr: PRContext) -> ReviewResult:
        original_cwd = os.getcwd()
        try:
            # Switch into agent dir so relative paths (configs/, data/, logs/)
            # and agent/.env (LangSmith + LLM keys) resolve correctly.
            os.chdir(_AGENT_DIR)

            from dotenv import load_dotenv
            load_dotenv(override=False)  # don't override keys already set by caller

            from code_review_agent.config import load_config
            from code_review_agent.agent import run_review
            from code_review_agent.db import DB
            from code_review_agent.models import ReviewComment as AgentComment
            from code_review_agent.tool_registry import init_registry

            cfg = load_config(_CONFIG_PATH)
            init_registry(cfg.tools_disabled)

            thread_id = uuid.uuid4().hex
            _run_id, _report_path, *_ = run_review(
                pr_url=pr.pr_url,
                config=cfg,
                thread_id=thread_id,
                resume=False,
            )

            db = DB(cfg.output.db_path)
            try:
                agent_comments: list[AgentComment] = db.get_comments(_run_id)
                cost_rmb = db.get_cumulative_cost(_run_id)
                run_row = db._conn.execute(
                    "SELECT created_at, updated_at, langsmith_run_id FROM runs WHERE run_id = ?", (_run_id,)
                ).fetchone()
            finally:
                db.close()

            elapsed_s = 0.0
            elapsed_source = "db"
            run_finished_at = ""
            langsmith_run_id = ""
            if run_row and run_row[0] and run_row[1]:
                from datetime import datetime
                try:
                    t_start = datetime.fromisoformat(run_row[0])
                    t_end = datetime.fromisoformat(run_row[1])
                    elapsed_s = (t_end - t_start).total_seconds()
                    run_finished_at = run_row[1]
                except ValueError:
                    elapsed_source = "wall-clock"
                langsmith_run_id = run_row[2] or ""
            else:
                elapsed_source = "wall-clock"

            if elapsed_s == 0.0:
                print(f"  [WARN] DB 中未找到 run_id={_run_id} 的有效时间戳，elapsed_s 将回退到 wall-clock", flush=True)

            eval_comments: list[ReviewComment] = []
            for c in agent_comments:
                if c.comment_body.strip() in _SENTINEL_BODIES:
                    continue
                eval_comments.append(ReviewComment(
                    body=c.comment_body,
                    path=c.filename,
                    line=c.line_number,
                ))

            return ReviewResult(
                pr_url=pr.pr_url,
                comments=eval_comments,
                cost_rmb=cost_rmb,
                elapsed_s=elapsed_s,
                run_id=_run_id,
                thread_id=thread_id,
                elapsed_source=elapsed_source,
                report_path=str(_report_path) if _report_path else "",
                run_finished_at=run_finished_at,
                langsmith_run_id=langsmith_run_id,
            )

        finally:
            os.chdir(original_cwd)
