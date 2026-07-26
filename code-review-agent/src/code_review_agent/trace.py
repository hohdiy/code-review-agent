from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

from .db import DB, utcnow
from .models import TraceRecord


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _safe_filename(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in name)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _date_subdir(base: str) -> Path:
    """Return base/YYYY-MM-DD, creating it if needed."""
    date_str = datetime.now().strftime("%Y-%m-%d")
    path = Path(base) / date_str
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------------------------------------------------------------------------
# RunTracer
# ---------------------------------------------------------------------------

class RunTracer:
    """Per-run tracer that writes two artefacts:

    1. events_{run_id}.jsonl  — structured event stream, one JSON object per line
    2. summary_{run_id}.md    — human-readable summary written at run_end

    Both files live in date-partitioned subdirectories under the configured
    logs_events_dir / logs_summaries_dir roots.
    """

    def __init__(self, run_id: str, events_dir: str, summaries_dir: str) -> None:
        self.run_id = run_id
        self._events_path = _date_subdir(events_dir) / f"events_{run_id}.jsonl"
        self._summaries_path = _date_subdir(summaries_dir) / f"summary_{run_id}.md"
        self._lock = threading.Lock()

    @property
    def events_path(self) -> str:
        return str(self._events_path)

    @property
    def summary_path(self) -> str:
        return str(self._summaries_path)

    def emit(self, event_type: str, **kwargs: Any) -> None:
        """Append one JSONL event line, thread-safe."""
        record = {"ts": _now_iso(), "run_id": self.run_id, "type": event_type}
        record.update(kwargs)
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            with open(self._events_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    @contextmanager
    def node_timer(self, node_name: str) -> Generator[None, None, None]:
        """Context manager that emits node_start / node_end with elapsed_ms."""
        self.emit("node_start", node=node_name)
        t0 = time.monotonic()
        try:
            yield
        finally:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            self.emit("node_end", node=node_name, elapsed_ms=elapsed_ms)

    # ------------------------------------------------------------------
    # Summary rendering
    # ------------------------------------------------------------------

    def write_summary(
        self,
        *,
        pr_meta: Any,
        db: DB,
        cfg: Any,
        elapsed_s: float,
        status: str,
        report_path: str,
        error: Optional[str] = None,
    ) -> str:
        """Render summary_{run_id}.md from events + DB data. Returns the path."""
        run_id = self.run_id

        # ── Load events ──────────────────────────────────────────────────
        events = self._load_events()

        # ── Aggregate budget stats from DB ────────────────────────────────
        rows = db._conn.execute(
            "SELECT model, SUM(tokens_prompt_uncached + tokens_prompt_cached), "
            "SUM(tokens_completion), SUM(cost_rmb) "
            "FROM budget_ledger WHERE run_id = ? GROUP BY model",
            (run_id,),
        ).fetchall()
        budget_by_model: list[dict] = [
            {"model": r[0], "tokens_prompt": int(r[1] or 0),
             "tokens_completion": int(r[2] or 0), "cost_rmb": float(r[3] or 0)}
            for r in rows
        ]
        total_cost = sum(r["cost_rmb"] for r in budget_by_model)
        total_prompt = sum(r["tokens_prompt"] for r in budget_by_model)
        total_completion = sum(r["tokens_completion"] for r in budget_by_model)

        # ── Final surviving comments from DB ──────────────────────────────
        final_comments = db.get_comments(run_id)

        # ── Derive sections from events ───────────────────────────────────
        tool_results = [e for e in events if e["type"] == "tool_result" and e.get("finding_count", 0) > 0]
        llm_review_calls = [e for e in events if e["type"] == "llm_call_end" and e.get("call_type") == "llm_review_call"]
        llm_review_budget_skips = [e for e in events if e["type"] == "llm_review_budget_skip"]
        llm_reflect_calls = [e for e in events if e["type"] == "llm_call_end" and e.get("call_type") == "llm_reflect_call"]
        llm_dedup_calls = [e for e in events if e["type"] == "llm_call_end" and e.get("call_type") == "llm_dedup_group_call"]
        reflect_filters = {e.get("filename"): e for e in events if e["type"] == "reflect_filter"}
        reflect_budget_skips = [e for e in events if e["type"] == "reflect_budget_skip"]
        pr_dedup_events = [e for e in events if e["type"] == "pr_dedup"]
        secret_events = [e for e in events if e["type"] == "secret_found"]

        # Relative path from summaries dir to events file
        try:
            events_rel = os.path.relpath(self._events_path, self._summaries_path.parent)
        except ValueError:
            events_rel = str(self._events_path)

        # Relative path from summaries dir to report file
        report_rel: Optional[str] = None
        if report_path:
            try:
                report_rel = os.path.relpath(report_path, self._summaries_path.parent)
            except ValueError:
                report_rel = report_path

        lines: list[str] = []

        # Header
        pr_title = pr_meta.title if pr_meta else ""
        status_icon = "✅" if status == "complete" else "❌"
        lines.append(f"# Review Run Summary: {pr_title}")
        lines.append("")
        lines.append(f"事件流: [{events_rel}]({events_rel})")
        if report_rel:
            lines.append(f"Report: [{report_rel}]({report_rel})")
        lines.append("")

        # Meta
        lines.append("## Meta")
        if pr_meta:
            lines.append(f"- **PR**: [{pr_meta.pr_url}]({pr_meta.pr_url})")
            lines.append(f"- **Title**: {pr_meta.title}")
            lines.append(f"- **Author**: {pr_meta.author} | **Branch**: `{pr_meta.head_branch}` → `{pr_meta.base_branch}`")
        lines.append(f"- **Run ID**: `{run_id}`")
        lines.append(f"- **Status**: {status_icon} {status}" + (f" — {error}" if error else ""))
        lines.append(f"- **Duration**: {round(elapsed_s, 1)}s | **Total cost**: ¥{total_cost:.4f}")
        lines.append("")

        # PR Stats
        if pr_meta:
            lines.append("## PR Stats")
            lines.append(f"- Files changed: {pr_meta.files_changed} | +{pr_meta.additions} -{pr_meta.deletions} lines")
        files_reviewed = len(set(c.filename for c in final_comments))
        lines.append(f"- Files with comments: {files_reviewed}")
        lines.append("")

        # Secrets
        if secret_events:
            lines.append("## Secret Scan")
            for e in secret_events:
                lines.append(f"- `{e.get('filename')}`: patterns={e.get('patterns', [])}")
            lines.append("")

        # Tool scan (only files with findings)
        if tool_results:
            lines.append("## Tool Scan Results (findings only)")
            lines.append("")
            lines.append("| File | Tool | Findings |")
            lines.append("|------|------|----------|")
            for e in tool_results:
                findings_str = "; ".join(
                    f"line {f.get('line')}: [{f.get('severity','')}] {f.get('message','')}"
                    for f in e.get("findings", [])
                )
                lines.append(f"| `{e.get('filename')}` | {e.get('tool')} | {findings_str} |")
            lines.append("")

        # LLM Review calls
        if llm_review_calls or llm_review_budget_skips:
            lines.append("## LLM Review Calls")
            lines.append("")
            for i, e in enumerate(llm_review_calls, 1):
                chunk = e.get("chunk_label", "")
                model = e.get("model", "")
                tp = e.get("tokens_prompt", 0)
                tc = e.get("tokens_completion", 0)
                lat = e.get("latency_ms", 0)
                cost = e.get("cost_rmb", 0.0)
                anchor = f"chunk-{i}"
                lines.append(f'<a id="{anchor}"></a>')
                lines.append(f"### Chunk {i}: `{chunk}`")
                lines.append(f"Model: `{model}` | Tokens: {tp} prompt / {tc} completion | Latency: {lat}ms | Cost: ¥{cost:.4f}")
                lines.append("")
                raw_comments = e.get("comments", [])
                if raw_comments:
                    lines.append("**Raw comments (before reflect):**")
                    lines.append("")
                    for j, c in enumerate(raw_comments, 1):
                        sev = c.get("severity", "").upper()
                        title = c.get("title", "")
                        ev = c.get("evidence_quote", "")
                        body = c.get("body", "")
                        lines.append(f"{j}. **[{sev}]** {title}")
                        if ev:
                            lines.append(f"   - Evidence: `{ev[:120]}`")
                        if body:
                            lines.append(f"   - {body[:200]}")
                else:
                    lines.append("_No comments generated._")
                lines.append("")

            if llm_review_budget_skips:
                lines.append("### Review Budget Skipped")
                lines.append("")
                for e in llm_review_budget_skips:
                    chunk_num = e.get("chunk_number", "?")
                    label = e.get("chunk_label", "")
                    lines.append(f"- **Chunk {chunk_num}**: `{label}` — skipped (budget exhausted)")
                lines.append("")

        # Reflect & Dedup
        if llm_reflect_calls or reflect_filters or llm_dedup_calls or reflect_budget_skips:
            lines.append("## Reflect & Dedup")
            lines.append("")

        if reflect_budget_skips:
            lines.append("### Reflect Budget Skipped")
            lines.append("")
            for e in reflect_budget_skips:
                fn = e.get("filename", "")
                kept = e.get("comments_kept", 0)
                lines.append(f"- `{fn}`: {kept} comment(s) kept unscored (budget exhausted)")
            lines.append("")

        if reflect_filters:
            for filename, fe in reflect_filters.items():
                kept = fe.get("kept", 0)
                dropped = fe.get("dropped", 0)
                decisions = fe.get("decisions", [])
                lines.append(f"### File: `{filename}`")
                lines.append(f"Kept: {kept} | Dropped: {dropped}")
                if decisions:
                    for d in decisions:
                        mark = "✅" if d.get("kept") else "❌"
                        lines.append(f"- {mark} comment[{d.get('idx')}] score={d.get('score')} — {d.get('why', '')[:120]}")
                lines.append("")

        if llm_dedup_calls:
            e = llm_dedup_calls[-1]
            pr_dedup_dropped = pr_dedup_events[-1].get("dropped_count", 0) if pr_dedup_events else 0
            lines.append(f"### PR-level dedup (llm_dedup_group_call)")
            lines.append(f"Dropped: {pr_dedup_dropped} | Model: `{e.get('model')}` | Tokens: {e.get('tokens_prompt',0)}/{e.get('tokens_completion',0)} | Cost: ¥{e.get('cost_rmb',0):.4f}")
            lines.append("")

        # Final comments
        real_final = [c for c in final_comments if c.comment_body not in ("skipped — budget exhausted", "_无 review 评论_")]
        if real_final:
            lines.append("## Final Comments")
            lines.append(f"Total: {len(real_final)}")
            lines.append("")
            lines.append("| File | Line | Sev | Title |")
            lines.append("|------|------|-----|-------|")
            for c in real_final:
                first_line = c.comment_body.split("\n")[0][:80]
                sev = c.confidence_class
                lines.append(f"| `{c.filename}` | {c.line_number or ''} | {sev} | {first_line} |")
            lines.append("")

        # Cost summary
        lines.append("## Cost & Token Summary")
        lines.append("")
        lines.append("| Model | Prompt tokens | Completion tokens | Cost (¥) |")
        lines.append("|-------|--------------|-------------------|----------|")
        for r in budget_by_model:
            lines.append(f"| `{r['model']}` | {r['tokens_prompt']} | {r['tokens_completion']} | {r['cost_rmb']:.4f} |")
        lines.append(f"| **Total** | **{total_prompt}** | **{total_completion}** | **{total_cost:.4f}** |")
        lines.append("")

        content = "\n".join(lines)
        self._summaries_path.write_text(content, encoding="utf-8")
        return str(self._summaries_path)

    def _load_events(self) -> list[dict]:
        if not self._events_path.exists():
            return []
        events: list[dict] = []
        with open(self._events_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
        return events


# ---------------------------------------------------------------------------
# Legacy write_trace — kept for DB insert; no longer writes .log files
# ---------------------------------------------------------------------------

def write_trace(
    db: DB,
    traces_dir: str,
    run_id: str,
    filename: str,
    tools_used: list[str],
    tool_results_summary: str,
    slim_context_text: str,
    system_prompt: str,
    user_prompt: str,
    raw_response: str,
    parsed_comments: list[dict],
    confidence_lines: list[str],
    model_used: str,
    tokens_prompt: int,
    tokens_completion: int,
    latency_ms: int,
    cost_rmb: float,
    cumulative_cost_rmb: float,
) -> tuple[str, str]:
    """Write trace to DB only (log file writing removed). Returns (trace_id, "")."""
    import uuid
    trace_id = uuid.uuid4().hex[:12]
    now = utcnow()

    full_prompt = f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_prompt}"
    prompt_snippet = full_prompt[:500]
    response_snippet = raw_response[:500]

    record = TraceRecord(
        trace_id=trace_id,
        run_id=run_id,
        filename=filename,
        tools_used=", ".join(tools_used),
        prompt_snippet=prompt_snippet,
        prompt_full=full_prompt,
        model_used=model_used,
        model_response_snippet=response_snippet,
        model_response_full=raw_response,
        tokens_prompt=tokens_prompt,
        tokens_completion=tokens_completion,
        latency_ms=latency_ms,
        created_at=now,
    )
    db.insert_trace(record)
    return trace_id, ""


def write_secret_trace(
    db: DB,
    traces_dir: str,
    run_id: str,
    filename: str,
    pattern_names: list[str],
) -> str:
    """Write a trace record for secret scanner findings (non-LLM path)."""
    import uuid
    trace_id = uuid.uuid4().hex[:12]
    now = utcnow()
    patterns_str = ", ".join(pattern_names)

    record = TraceRecord(
        trace_id=trace_id,
        run_id=run_id,
        filename=filename,
        tools_used="secret_scanner",
        prompt_snippet=f"secret_scanner patterns: {patterns_str}",
        prompt_full=f"Patterns matched: {patterns_str}",
        model_used="secret_scanner",
        model_response_snippet="(no LLM call)",
        model_response_full=None,
        tokens_prompt=0,
        tokens_completion=0,
        latency_ms=0,
        created_at=now,
    )
    db.insert_trace(record)
    return trace_id
