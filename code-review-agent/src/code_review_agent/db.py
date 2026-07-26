from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator, Optional

from .models import (
    PRMeta, FileDiff, ToolResult, ReviewComment, TraceRecord, BudgetEntry
)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    pr_url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    resume_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    config_snapshot TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pr_meta (
    run_id TEXT PRIMARY KEY,
    title TEXT, author TEXT, base_branch TEXT, head_branch TEXT,
    files_changed INTEGER, additions INTEGER, deletions INTEGER,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS file_diffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    status TEXT,
    additions INTEGER, deletions INTEGER,
    patch TEXT,
    redacted INTEGER NOT NULL DEFAULT 0,
    slim_context TEXT,
    context_built INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tool_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    file_id INTEGER NOT NULL,
    tool_name TEXT NOT NULL,
    invoked_at TEXT NOT NULL,
    result_json TEXT NOT NULL,
    tokens_used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS review_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    file_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    line_number INTEGER,
    comment_body TEXT NOT NULL,
    confidence_score REAL NOT NULL,
    confidence_class TEXT NOT NULL,
    evidence TEXT,
    trace_id TEXT NOT NULL,
    trace_log_path TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS file_reflection_status (
    run_id TEXT NOT NULL,
    file_id INTEGER NOT NULL,
    reflected_at TEXT NOT NULL,
    PRIMARY KEY (run_id, file_id)
);

CREATE TABLE IF NOT EXISTS traces (
    trace_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    tools_used TEXT NOT NULL,
    prompt_snippet TEXT NOT NULL,
    prompt_full TEXT,
    model_used TEXT NOT NULL,
    model_response_snippet TEXT NOT NULL,
    model_response_full TEXT,
    tokens_prompt INTEGER NOT NULL,
    tokens_completion INTEGER NOT NULL,
    latency_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budget_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    event_time TEXT NOT NULL,
    model TEXT NOT NULL,
    tokens_prompt_uncached INTEGER NOT NULL DEFAULT 0,
    tokens_prompt_cached INTEGER NOT NULL DEFAULT 0,
    tokens_completion INTEGER NOT NULL DEFAULT 0,
    cost_rmb REAL NOT NULL,
    cumulative_cost_rmb REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_call_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    raw_json TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(run_id, cache_key)
);
"""


class DB:
    def __init__(self, db_path: str):
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self):
        self._conn.executescript(CREATE_TABLES_SQL)
        self._conn.commit()
        self._migrate_add_columns()

    def _migrate_add_columns(self):
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(review_comments)")}
        with self.tx() as conn:
            if "reflect_score" not in cols:
                conn.execute("ALTER TABLE review_comments ADD COLUMN reflect_score INTEGER")
            if "reflect_note" not in cols:
                conn.execute("ALTER TABLE review_comments ADD COLUMN reflect_note TEXT NOT NULL DEFAULT ''")
            if "evidence_quote" not in cols:
                conn.execute("ALTER TABLE review_comments ADD COLUMN evidence_quote TEXT NOT NULL DEFAULT ''")
        runs_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(runs)")}
        with self.tx() as conn:
            if "langsmith_run_id" not in runs_cols:
                conn.execute("ALTER TABLE runs ADD COLUMN langsmith_run_id TEXT")
        # llm_call_cache: created by CREATE TABLE IF NOT EXISTS, no column migration needed
        cache_cols = {row[1] for row in self._conn.execute("PRAGMA table_info(llm_call_cache)")}
        with self.tx() as conn:
            if "cost_rmb" not in cache_cols:
                conn.execute("ALTER TABLE llm_call_cache ADD COLUMN cost_rmb REAL NOT NULL DEFAULT 0.0")
    @contextmanager
    def tx(self) -> Generator[sqlite3.Connection, None, None]:
        try:
            yield self._conn
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    # ──────────────────────── runs ────────────────────────

    def create_run(self, run_id: str, pr_url: str, config_snapshot: dict) -> None:
        now = utcnow()
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO runs (run_id, pr_url, status, created_at, updated_at, config_snapshot) "
                "VALUES (?, ?, 'running', ?, ?, ?)",
                (run_id, pr_url, now, now, json.dumps(config_snapshot)),
            )

    def update_run_status(self, run_id: str, status: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                (status, utcnow(), run_id),
            )

    def get_run(self, run_id: str) -> Optional[dict]:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_latest_incomplete_run(self, pr_url: Optional[str] = None) -> Optional[dict]:
        if pr_url:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE status IN ('incomplete', 'error') AND pr_url = ? "
                "ORDER BY created_at DESC LIMIT 1",
                (pr_url,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE status IN ('incomplete', 'error') "
                "ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def increment_resume_count(self, run_id: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE runs SET resume_count = resume_count + 1, updated_at = ? WHERE run_id = ?",
                (utcnow(), run_id),
            )

    def update_langsmith_run_id(self, run_id: str, langsmith_run_id: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE runs SET langsmith_run_id = ?, updated_at = ? WHERE run_id = ?",
                (langsmith_run_id, utcnow(), run_id),
            )

    # ──────────────────────── pr_meta ────────────────────────

    def upsert_pr_meta(self, meta: PRMeta) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO pr_meta "
                "(run_id, title, author, base_branch, head_branch, files_changed, additions, deletions, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (meta.run_id, meta.title, meta.author, meta.base_branch, meta.head_branch,
                 meta.files_changed, meta.additions, meta.deletions, meta.raw_json),
            )

    def get_pr_meta(self, run_id: str) -> Optional[PRMeta]:
        row = self._conn.execute(
            "SELECT * FROM pr_meta WHERE run_id = ?", (run_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        # pr_url is stored in runs table, not pr_meta
        run_row = self._conn.execute(
            "SELECT pr_url FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        pr_url = run_row["pr_url"] if run_row else ""
        return PRMeta(
            run_id=d["run_id"], pr_url=pr_url, title=d["title"] or "",
            author=d["author"] or "", base_branch=d["base_branch"] or "",
            head_branch=d["head_branch"] or "", files_changed=d["files_changed"] or 0,
            additions=d["additions"] or 0, deletions=d["deletions"] or 0,
            raw_json=d["raw_json"] or "",
        )

    # ──────────────────────── file_diffs ────────────────────────

    def insert_file_diffs(self, diffs: list[FileDiff]) -> list[int]:
        ids = []
        with self.tx() as conn:
            for d in diffs:
                cur = conn.execute(
                    "INSERT INTO file_diffs (run_id, filename, status, additions, deletions, patch, redacted) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (d.run_id, d.filename, d.status, d.additions, d.deletions, d.patch, int(d.redacted)),
                )
                ids.append(cur.lastrowid)
        return ids

    def get_file_diffs(self, run_id: str) -> list[FileDiff]:
        rows = self._conn.execute(
            "SELECT * FROM file_diffs WHERE run_id = ?", (run_id,)
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            result.append(FileDiff(
                id=d["id"], run_id=d["run_id"], filename=d["filename"],
                status=d["status"] or "", additions=d["additions"] or 0,
                deletions=d["deletions"] or 0, patch=d["patch"] or "",
                redacted=bool(d["redacted"]), slim_context=d["slim_context"],
                context_built=bool(d["context_built"]),
            ))
        return result

    def update_file_diff_patch(self, file_id: int, patch: str, redacted: bool) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE file_diffs SET patch = ?, redacted = ? WHERE id = ?",
                (patch, int(redacted), file_id),
            )

    def update_slim_context(self, file_id: int, slim_context: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE file_diffs SET slim_context = ?, context_built = 1 WHERE id = ?",
                (slim_context, file_id),
            )

    # ──────────────────────── tool_results ────────────────────────

    def get_tool_result(self, run_id: str, file_id: int, tool_name: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT result_json FROM tool_results WHERE run_id = ? AND file_id = ? AND tool_name = ?",
            (run_id, file_id, tool_name),
        ).fetchone()
        return row[0] if row else None

    def insert_tool_result(self, tr: ToolResult) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO tool_results (run_id, file_id, tool_name, invoked_at, result_json, tokens_used) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (tr.run_id, tr.file_id, tr.tool_name, tr.invoked_at,
                 tr.result_json, tr.tokens_used),
            )

    # ──────────────────────── review_comments ────────────────────────

    def insert_comment(self, c: ReviewComment) -> int:
        with self.tx() as conn:
            cur = conn.execute(
                "INSERT INTO review_comments "
                "(run_id, file_id, filename, line_number, comment_body, confidence_score, "
                "confidence_class, evidence, trace_id, trace_log_path, evidence_quote) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (c.run_id, c.file_id, c.filename, c.line_number, c.comment_body,
                 c.confidence_score, c.confidence_class, c.evidence, c.trace_id, c.trace_log_path,
                 c.evidence_quote),
            )
        return cur.lastrowid

    def delete_skipped_comments(self, run_id: str, file_id: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "DELETE FROM review_comments WHERE run_id = ? AND file_id = ? "
                "AND comment_body = 'skipped — budget exhausted'",
                (run_id, file_id),
            )

    def get_comments(self, run_id: str) -> list[ReviewComment]:
        rows = self._conn.execute(
            "SELECT * FROM review_comments WHERE run_id = ? ORDER BY filename, line_number",
            (run_id,),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            result.append(ReviewComment(
                run_id=d["run_id"], file_id=d["file_id"], filename=d["filename"],
                line_number=d["line_number"], comment_body=d["comment_body"],
                confidence_score=d["confidence_score"], confidence_class=d["confidence_class"],
                evidence=d["evidence"] or "", trace_id=d["trace_id"],
                trace_log_path=d.get("trace_log_path") or "",
                id=d["id"], reflect_score=d.get("reflect_score"),
                reflect_note=d.get("reflect_note") or "",
                evidence_quote=d.get("evidence_quote") or "",
            ))
        return result

    def get_comments_for_file(self, run_id: str, file_id: int) -> list[ReviewComment]:
        rows = self._conn.execute(
            "SELECT * FROM review_comments WHERE run_id = ? AND file_id = ? ORDER BY line_number",
            (run_id, file_id),
        ).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            result.append(ReviewComment(
                run_id=d["run_id"], file_id=d["file_id"], filename=d["filename"],
                line_number=d["line_number"], comment_body=d["comment_body"],
                confidence_score=d["confidence_score"], confidence_class=d["confidence_class"],
                evidence=d["evidence"] or "", trace_id=d["trace_id"],
                trace_log_path=d.get("trace_log_path") or "",
                id=d["id"], reflect_score=d.get("reflect_score"),
                reflect_note=d.get("reflect_note") or "",
                evidence_quote=d.get("evidence_quote") or "",
            ))
        return result

    def update_comment_reflection(self, comment_id: int, reflect_score: int, reflect_note: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE review_comments SET reflect_score = ?, reflect_note = ? WHERE id = ?",
                (reflect_score, reflect_note, comment_id),
            )

    def delete_comment(self, comment_id: int) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM review_comments WHERE id = ?", (comment_id,))

    def mark_file_reflected(self, run_id: str, file_id: int) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO file_reflection_status (run_id, file_id, reflected_at) "
                "VALUES (?, ?, ?)",
                (run_id, file_id, utcnow()),
            )

    def file_has_reflection(self, run_id: str, file_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM file_reflection_status WHERE run_id = ? AND file_id = ?",
            (run_id, file_id),
        ).fetchone()
        return row is not None

    def file_has_review(self, run_id: str, file_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM review_comments WHERE run_id = ? AND file_id = ? "
            "AND comment_body != 'skipped — budget exhausted' LIMIT 1",
            (run_id, file_id),
        ).fetchone()
        return row is not None

    # ──────────────────────── traces ────────────────────────

    def insert_trace(self, t: TraceRecord) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO traces (trace_id, run_id, filename, tools_used, prompt_snippet, "
                "prompt_full, model_used, model_response_snippet, model_response_full, "
                "tokens_prompt, tokens_completion, latency_ms, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (t.trace_id, t.run_id, t.filename, t.tools_used, t.prompt_snippet,
                 t.prompt_full, t.model_used, t.model_response_snippet, t.model_response_full,
                 t.tokens_prompt, t.tokens_completion, t.latency_ms, t.created_at),
            )

    def get_trace(self, trace_id: str) -> Optional[TraceRecord]:
        row = self._conn.execute(
            "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        return TraceRecord(**{k: d[k] for k in TraceRecord.__dataclass_fields__})

    def get_chunk_slim_contexts(self, run_id: str, trace_id: str) -> list[Optional[str]]:
        """Return slim_context JSON strings for all files in the chunk that produced
        trace_id, in filename order.  The trace filename field is a comma-joined list
        of the chunk's file names (set by write_trace in llm_review).  Returns an
        empty list when the trace is not found or no file_diffs match."""
        row = self._conn.execute(
            "SELECT filename FROM traces WHERE trace_id = ?", (trace_id,)
        ).fetchone()
        if not row:
            return []
        filenames = [f.strip() for f in row[0].split(",") if f.strip()]
        result = []
        for fn in filenames:
            slim_row = self._conn.execute(
                "SELECT slim_context FROM file_diffs WHERE run_id = ? AND filename = ? LIMIT 1",
                (run_id, fn),
            ).fetchone()
            result.append(slim_row[0] if slim_row else None)
        return result

    # ──────────────────────── budget_ledger ────────────────────────

    def insert_budget_entry(self, entry: BudgetEntry) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO budget_ledger "
                "(run_id, event_time, model, tokens_prompt_uncached, tokens_prompt_cached, "
                "tokens_completion, cost_rmb, cumulative_cost_rmb) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (entry.run_id, entry.event_time, entry.model,
                 entry.tokens_prompt_uncached, entry.tokens_prompt_cached,
                 entry.tokens_completion, entry.cost_rmb, entry.cumulative_cost_rmb),
            )

    def get_cumulative_cost(self, run_id: str) -> float:
        row = self._conn.execute(
            "SELECT cumulative_cost_rmb FROM budget_ledger WHERE run_id = ? "
            "ORDER BY id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return row[0] if row else 0.0

    # ──────────────────────── llm_call_cache ────────────────────────

    def get_llm_cache(self, run_id: str, cache_key: str) -> Optional[dict]:
        """Return cached LLM response dict, or None on miss."""
        row = self._conn.execute(
            "SELECT raw_json FROM llm_call_cache WHERE run_id = ? AND cache_key = ?",
            (run_id, cache_key),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def save_llm_cache(
        self,
        run_id: str,
        cache_key: str,
        raw_json: dict,
        input_tokens: int,
        output_tokens: int,
        cost_rmb: float = 0.0,
    ) -> None:
        """Persist a completed LLM response. Silently ignores duplicate keys (INSERT OR IGNORE)."""
        with self.tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO llm_call_cache "
                "(run_id, cache_key, raw_json, input_tokens, output_tokens, cost_rmb, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, cache_key, json.dumps(raw_json, ensure_ascii=False),
                 input_tokens, output_tokens, cost_rmb, utcnow()),
            )

    def close(self):
        self._conn.close()
