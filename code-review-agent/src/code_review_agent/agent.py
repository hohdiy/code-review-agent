from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from datetime import datetime
from typing import Optional

from langgraph.graph import END, StateGraph
from langgraph.checkpoint.sqlite import SqliteSaver

logger = logging.getLogger(__name__)

from .budget import BudgetManager
from .confidence import score_comment
from .config import AppConfig
from .context_builder import (
    build_slim_context, chunk_by_tokens, count_tokens, slim_context_to_json,
    slim_context_to_text, verify_evidence_quote, SlimContext,
)
from .db import DB, utcnow
from .git_client import make_git_client
from .graph_state import ReviewState
from .llm_client import LLMClient, LLMFatalError
from .models import FileDiff, ReviewComment, ToolResult as ToolResultModel
from .report import render_report
from .secret_scanner import scan_and_redact
from .tool_registry import init_registry, list_tools, get_invalid_modules
from .trace import write_secret_trace, write_trace, RunTracer


# ---------------------------------------------------------------------------
# Per-run tracer registry — kept outside LangGraph state to avoid msgpack
# serialization issues (RunTracer holds file handles and locks).
# ---------------------------------------------------------------------------

_tracers: dict[str, RunTracer] = {}


def _get_tracer(run_id: str) -> Optional[RunTracer]:
    return _tracers.get(run_id)


def _set_tracer(run_id: str, tracer: RunTracer) -> None:
    _tracers[run_id] = tracer


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _should_skip_file(filename: str, skip_patterns: list[str]) -> bool:
    for pat in skip_patterns:
        if fnmatch.fnmatch(filename, pat) or fnmatch.fnmatch(filename.split("/")[-1], pat):
            return True
    return False


def _sort_files_by_risk(
    files: list[FileDiff],
    high_risk_patterns: list[str],
    high_risk_keywords: list[str],
) -> list[FileDiff]:
    def risk_score(fd: FileDiff) -> int:
        for pat in high_risk_patterns:
            if fnmatch.fnmatch(fd.filename, pat):
                return 0
        for kw in high_risk_keywords:
            if kw in (fd.patch or ""):
                return 1
        return 2
    return sorted(files, key=risk_score)


def _build_schema(cfg: AppConfig) -> dict:
    comment_schema: dict = {
        "filename": "str",
        "line": "int",
        "severity": "critical|high|medium|low",
        "title": "str",
        "body": "str",
        "evidence_quote": "str",
        "suggestion": "str",
    }
    if cfg.review.require_score:
        comment_schema["score"] = "float 0-1"
    if cfg.review.require_tests:
        comment_schema["tests"] = "str"
    if cfg.review.require_security_review:
        comment_schema["security_concerns"] = "str"
    return {"comments": [comment_schema]}


def _dedup_comments(comments: list[dict], similarity_threshold: float) -> list[dict]:
    """Dedup raw LLM comment dicts across passes/files. Two comments on the same
    file collapse when their bodies are near-identical, or when they are within a
    few lines of each other and moderately similar (mirrors v2 postprocess.dedup)."""
    kept: list[dict] = []
    for c in comments:
        text = f"{c.get('title', '')} {c.get('body', '')}"[:240].lower()
        line = c.get("line") or 0
        is_dup = False
        for other in kept:
            if other.get("filename") != c.get("filename"):
                continue
            other_text = f"{other.get('title', '')} {other.get('body', '')}"[:240].lower()
            ratio = difflib.SequenceMatcher(None, other_text, text).ratio()
            near = abs((other.get("line") or 0) - line) <= 4
            if (near and ratio > 0.5) or ratio > similarity_threshold:
                is_dup = True
                break
        if not is_dup:
            kept.append(c)
    return kept


def _dedup_comments_pr_level(
    comments: list[ReviewComment], llm: "LLMClient", cfg: AppConfig
) -> tuple[list[int], dict]:
    """Collapse comments that describe the *same underlying issue* across the
    whole PR (any file), and return the ids of the ones to drop.

    The model routinely restates one root-cause defect several ways, sometimes
    split across files/chunks (e.g. "offset committed on failure -> message
    loss" surfaced in submit / worker / shutdown separately). The per-file
    `_dedup_comments` never sees those; word-level similarity across the PR
    misses them too (0.09-0.55 ratio for genuine restatements). So we ask the
    reflect model to group by underlying issue, then keep only the highest
    ranked comment per group. Survivors are chosen by (reflect_score,
    confidence). Any grouping failure is non-fatal: we drop nothing.

    Returns (dropped_ids, call_stats) where call_stats has token/latency info.
    """
    def rank(c: ReviewComment) -> tuple:
        return (
            c.reflect_score if c.reflect_score is not None else -1,
            c.confidence_score if c.confidence_score is not None else -1.0,
        )

    comments_str = "\n".join(
        f"[{i}] file={c.filename} line={c.line_number} body={(c.comment_body or '')[:200]}"
        for i, c in enumerate(comments)
    )
    system_prompt = cfg.render_prompt("dedup_group_system")
    user_prompt = cfg.render_prompt(
        "dedup_group_user", num_comments=len(comments), comments_str=comments_str
    )
    call_stats: dict = {}
    try:
        parsed, tok_uncached, tok_cached, tok_completion, latency_ms, _ = llm.dedup_group(
            model=cfg.models.reflect_profile().model,
            system_prompt=system_prompt, user_prompt=user_prompt,
        )
        call_stats = {
            "model": cfg.models.reflect_profile().model,
            "tokens_prompt": tok_uncached + tok_cached,
            "tokens_completion": tok_completion,
            "latency_ms": latency_ms,
        }
    except Exception:
        return [], call_stats

    groups = parsed.get("groups")
    if not isinstance(groups, list):
        return [], call_stats

    dropped_ids: list[int] = []
    seen: set[int] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        members = [
            comments[i] for i in group
            if isinstance(i, int) and 0 <= i < len(comments) and i not in seen
        ]
        for i in group:
            if isinstance(i, int):
                seen.add(i)
        if len(members) <= 1:
            continue
        members.sort(key=rank, reverse=True)
        for c in members[1:]:
            if c.id is not None:
                dropped_ids.append(c.id)
    return dropped_ids, call_stats


def _resolve_pass_temperature(pass_temperatures: list[float], pass_idx: int) -> Optional[float]:
    """Pick the temperature for a given sampling pass. A negative sentinel
    (e.g. -1.0) means 'use the profile default' (returned as None)."""
    if not pass_temperatures:
        return None
    temp = pass_temperatures[min(pass_idx, len(pass_temperatures) - 1)]
    return None if temp is None or temp < 0 else temp




# ---------------------------------------------------------------------------
# Node: fetch_pr
# ---------------------------------------------------------------------------

def fetch_pr(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    pr_url = state["pr_url"]

    tracer = RunTracer(run_id, cfg.logs_events_dir, cfg.logs_summaries_dir)
    _set_tracer(run_id, tracer)

    db = DB(cfg.output.db_path)

    # Idempotent: skip if already fetched
    existing_meta = db.get_pr_meta(run_id)
    if existing_meta is not None:
        existing_diffs = db.get_file_diffs(run_id)
        db.close()
        tracer.emit("run_start", pr_url=pr_url,
                    model_primary=cfg.models.primary_profile().model,
                    model_reflect=cfg.models.reflect_profile().model,
                    budget_rmb=cfg.budget.total_rmb,
                    resumed=True)
        return {
            "pr_meta": {
                "title": existing_meta.title,
                "author": existing_meta.author,
                "base_branch": existing_meta.base_branch,
                "head_branch": existing_meta.head_branch,
                "files_changed": existing_meta.files_changed,
                "additions": existing_meta.additions,
                "deletions": existing_meta.deletions,
            },
            "file_diff_ids": [fd.id for fd in existing_diffs],
            "is_summary_mode": state.get("is_summary_mode", False),
            "phase": "fetch_pr",
        }

    tracer.emit("run_start", pr_url=pr_url,
                model_primary=cfg.models.primary_profile().model,
                model_reflect=cfg.models.reflect_profile().model,
                budget_rmb=cfg.budget.total_rmb,
                resumed=False)

    with tracer.node_timer("fetch_pr"):
        git_client = make_git_client(pr_url, cfg.github.token, cfg.gitlab.token, cfg.gitlab.base_url)
        pr_meta = git_client.get_pr(pr_url)
        pr_meta.run_id = run_id
        db.upsert_pr_meta(pr_meta)

        raw_diffs = git_client.get_file_diffs(pr_url)
        filtered = [fd for fd in raw_diffs if not _should_skip_file(fd.filename, cfg.review.skip_files)]

        total_lines = sum(fd.additions + fd.deletions for fd in filtered)
        is_summary_mode = total_lines > cfg.review.max_lines or len(filtered) > cfg.review.max_files
        if is_summary_mode:
            filtered = sorted(filtered, key=lambda f: f.additions + f.deletions, reverse=True)[:cfg.review.max_files]

        for fd in filtered:
            fd.run_id = run_id
        file_ids = db.insert_file_diffs(filtered)
        for fd, fid in zip(filtered, file_ids):
            fd.id = fid

        db.update_run_status(run_id, "fetched")
        db.close()

    return {
        "pr_meta": {
            "title": pr_meta.title,
            "author": pr_meta.author,
            "base_branch": pr_meta.base_branch,
            "head_branch": pr_meta.head_branch,
            "files_changed": pr_meta.files_changed,
            "additions": pr_meta.additions,
            "deletions": pr_meta.deletions,
        },
        "file_diff_ids": file_ids,
        "is_summary_mode": is_summary_mode,
        "phase": "fetch_pr",
        "fetch_pr_summary": {
            "files_fetched": len(file_ids),
            "is_summary_mode": is_summary_mode,
            "file_names": [fd.filename for fd in filtered],
            "total_additions": sum(fd.additions for fd in filtered),
            "total_deletions": sum(fd.deletions for fd in filtered),
        },
    }


# ---------------------------------------------------------------------------
# Node: scan_secrets
# ---------------------------------------------------------------------------

def scan_secrets(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    tracer = _get_tracer(state["run_id"])

    db = DB(cfg.output.db_path)
    file_diffs = db.get_file_diffs(run_id)

    def _body():
        for fd in file_diffs:
            if fd.redacted:
                continue
            redacted_patch, findings = scan_and_redact(fd.patch or "")
            if findings:
                db.update_file_diff_patch(fd.id, redacted_patch, True)
                pattern_names = [f.pattern_name for f in findings]
                trace_id = write_secret_trace(db, cfg.logs_traces_dir, run_id, fd.filename, pattern_names)
                if tracer:
                    tracer.emit("secret_found", filename=fd.filename, patterns=pattern_names)
                for f in findings:
                    db.insert_comment(ReviewComment(
                        run_id=run_id,
                        file_id=fd.id,
                        filename=fd.filename,
                        line_number=f.line_number,
                        comment_body=f"**硬编码密钥检测**: `{f.pattern_name}` pattern 命中，原始值已遮蔽为 `{f.redacted_value}`",
                        confidence_score=1.0,
                        confidence_class="HIGH",
                        evidence=f"secret_scanner: {f.pattern_name}",
                        trace_id=trace_id,
                    ))

    if tracer:
        with tracer.node_timer("scan_secrets"):
            _body()
    else:
        _body()

    db.update_run_status(run_id, "scanned")
    db.close()
    return {"phase": "scan_secrets"}


# ---------------------------------------------------------------------------
# Node: build_context
# ---------------------------------------------------------------------------

def build_context(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    pr_url = state["pr_url"]
    tracer = _get_tracer(state["run_id"])

    db = DB(cfg.output.db_path)
    file_diffs = db.get_file_diffs(run_id)
    if tracer:
        tracer.emit("node_start", node="build_context")

    # Parse owner/repo/ref from PR URL for get_file_content calls
    from urllib.parse import urlparse
    parsed_url = urlparse(pr_url)
    url_parts = [p for p in parsed_url.path.split("/") if p]
    git_client = make_git_client(pr_url, cfg.github.token, cfg.gitlab.token, cfg.gitlab.base_url)
    pr_meta = db.get_pr_meta(run_id)
    head_ref = pr_meta.head_branch if pr_meta else "HEAD"
    base_ref = pr_meta.base_branch if pr_meta else "HEAD"
    owner = url_parts[0] if len(url_parts) >= 2 else ""
    repo = url_parts[1] if len(url_parts) >= 2 else ""

    context_summary = []
    file_tree: Optional[list[str]] = None  # lazily fetched for cross-file resolution
    for fd in file_diffs:
        if fd.context_built:
            hunk_count = len(json.loads(fd.slim_context or "{}").get("hunks", []))
            context_summary.append({"filename": fd.filename, "hunk_count": hunk_count, "tree_sitter": False})
            continue

        file_content: Optional[str] = None
        base_content: Optional[str] = None
        used_ts = False
        if owner and repo:
            try:
                file_content = git_client.get_file_content(owner, repo, fd.filename, head_ref)
                used_ts = True
            except Exception:
                pass
            if fd.status != "added":
                try:
                    base_content = git_client.get_file_content(owner, repo, fd.filename, base_ref)
                except Exception:
                    pass

        # #7 安全：一切送 LLM 的内容都必须过同一个遮蔽入口。diff 之外，经 contents
        # API 拉取的完整文件内容会经 build_slim_context 进入 enclosing 函数体/上下文
        # 窗口并最终拼进 prompt——这里在进上下文构建前遮蔽，堵住 diff 未改动但函数体
        # 里存在的 secret 泄漏给 LLM 的路径。只遮蔽、不产出评论（避免与 scan_secrets
        # 对 diff 内 secret 的评论重复）。
        if file_content is not None:
            file_content, _ = scan_and_redact(file_content)
        if base_content is not None:
            base_content, _ = scan_and_redact(base_content)

        ctx = build_slim_context(fd, context_lines=cfg.review.hunk_context_lines,
                                  file_content=file_content, base_content=base_content,
                                  extra_before=cfg.review.patch_extra_lines_before,
                                  extra_after=cfg.review.patch_extra_lines_after,
                                  dynamic_max=cfg.review.dynamic_context_max_lines,
                                  enclosing_function_enabled=cfg.review.enclosing_function_enabled,
                                  max_enclosing_func_lines=cfg.review.max_enclosing_func_lines)

        # Cross-file context: resolve Python imports and attach symbol definitions
        if (fd.filename.endswith(".py") and owner and repo
                and getattr(cfg.review, "cross_file_context_enabled", True)):
            from .cross_file_resolver import extract_python_imports, resolve_file_path, extract_symbol_snippets
            if file_tree is None:
                try:
                    file_tree = git_client.get_file_tree(owner, repo, head_ref)
                except Exception:
                    file_tree = []
            import_refs = extract_python_imports(fd.patch or "")
            cross_refs: list[dict] = []
            max_imports = getattr(cfg.review, "cross_file_max_imports", 5)
            max_sym_lines = getattr(cfg.review, "cross_file_max_lines", 30)
            # Check if the full-tree fetch was truncated (large repos like sentry)
            tree_truncated = getattr(git_client, "_last_tree_truncated", False)
            for ref in import_refs[:max_imports]:
                target_path = resolve_file_path(ref, fd.filename, file_tree)
                if not target_path and tree_truncated and not ref.is_relative:
                    # Fallback: fetch only the subdirectory containing the module
                    module_dir = "/".join(ref.module.split(".")[:-1]) if "." in ref.module else ""
                    if module_dir:
                        try:
                            subtree = git_client.get_subtree_files(owner, repo, head_ref, module_dir)
                            target_path = resolve_file_path(ref, fd.filename, subtree)
                        except Exception:
                            pass
                if not target_path:
                    continue
                try:
                    target_src = git_client.get_file_content(owner, repo, target_path, head_ref)
                    target_src, _ = scan_and_redact(target_src)
                except Exception:
                    continue
                snippets = extract_symbol_snippets(target_src, ref.names or [], max_lines=max_sym_lines)
                for s in snippets:
                    cross_refs.append({
                        "source_file": target_path,
                        "symbol": s.symbol_name,
                        "start_line": s.start_line,
                        "snippet": s.snippet,
                    })
            if cross_refs:
                ctx.cross_file_refs = cross_refs

        db.update_slim_context(fd.id, slim_context_to_json(ctx))
        context_summary.append({"filename": fd.filename, "hunk_count": len(ctx.hunks), "tree_sitter": used_ts})

    db.close()
    if tracer:
        tracer.emit("node_end", node="build_context",
                    files_processed=len(file_diffs))
    return {
        "phase": "build_context",
        "build_context_summary": {
            "files_processed": len(file_diffs),
            "contexts": context_summary,
        },
    }


# ---------------------------------------------------------------------------
# Node: run_tools
# ---------------------------------------------------------------------------

def run_tools(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    tracer = _get_tracer(state["run_id"])

    init_registry(cfg.tools_disabled)
    tools = list_tools()

    for mod in get_invalid_modules():
        logger.warning(
            "run_tools: module '%s' was scanned but registered no tools — missing @register_tool decorator?", mod
        )

    db = DB(cfg.output.db_path)
    file_diffs = db.get_file_diffs(run_id)
    sorted_files = _sort_files_by_risk(file_diffs, cfg.routing.high_risk_patterns, cfg.routing.high_risk_keywords)

    if tracer:
        tracer.emit("node_start", node="run_tools")

    for fd in sorted_files:
        for tool in tools:
            if db.get_tool_result(run_id, fd.id, tool.name):
                continue
            try:
                result = tool.func(fd)
                result_json = json.dumps({
                    "tool": result.tool_name,
                    "findings": [
                        {"line": f.line_number, "severity": f.severity, "message": f.message}
                        for f in result.findings
                    ]
                })
                db.insert_tool_result(ToolResultModel(
                    run_id=run_id, file_id=fd.id, tool_name=tool.name,
                    invoked_at=utcnow(), result_json=result_json,
                ))
            except Exception as e:
                db.insert_tool_result(ToolResultModel(
                    run_id=run_id, file_id=fd.id, tool_name=tool.name,
                    invoked_at=utcnow(),
                    result_json=json.dumps({"tool": tool.name, "error": str(e), "findings": []}),
                ))

    # Build run_tools_summary for LangSmith visibility + emit tracer events
    tools_summary = []
    for fd in sorted_files:
        file_entry = {"filename": fd.filename, "tools": []}
        for tool in tools:
            cached = db.get_tool_result(run_id, fd.id, tool.name)
            if cached:
                r = json.loads(cached)
                findings = r.get("findings", [])
                file_entry["tools"].append({
                    "tool": tool.name,
                    "status": "error" if "error" in r else "ok",
                    "finding_count": len(findings),
                    "findings": findings[:3],
                })
                if tracer:
                    tracer.emit("tool_result", filename=fd.filename, tool=tool.name,
                                finding_count=len(findings), findings=findings)
        tools_summary.append(file_entry)

    if tracer:
        tracer.emit("node_end", node="run_tools",
                    files_processed=len(sorted_files))

    db.close()
    return {"phase": "run_tools", "run_tools_summary": tools_summary}


# ---------------------------------------------------------------------------
# Node: llm_review
# ---------------------------------------------------------------------------

def _make_llm_cache_key(
    run_id: str,
    model: str,
    chunk_ids: list[int],
    pass_idx: int,
    temperature: float | None,
    system_prompt: str,
    user_prompt: str,
) -> str:
    payload = {
        "run_id": run_id,
        "chunk_ids": sorted(chunk_ids),
        "pass_idx": pass_idx,
        "model": model,
        "temperature": temperature,
        "system_prompt_sha256": hashlib.sha256(system_prompt.encode()).hexdigest(),
        "user_prompt_sha256": hashlib.sha256(user_prompt.encode()).hexdigest(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def llm_review(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    tracer = _get_tracer(state["run_id"])

    if tracer:
        tracer.emit("node_start", node="llm_review")

    db = DB(cfg.output.db_path)
    init_registry(cfg.tools_disabled)
    tools = list_tools()

    file_diffs = db.get_file_diffs(run_id)
    sorted_files = _sort_files_by_risk(file_diffs, cfg.routing.high_risk_patterns, cfg.routing.high_risk_keywords)

    budget = BudgetManager(
        run_id=run_id,
        db=db,
        total_rmb=cfg.budget.total_rmb,
        model_prices=cfg.model_prices,
        primary_model=cfg.models.primary_profile().model,
        fallback_model=cfg.models.fallback_profile().model,
        high_risk_patterns=cfg.routing.high_risk_patterns,
        high_risk_keywords=cfg.routing.high_risk_keywords,
        fallback_threshold=cfg.budget.fallback_threshold,
    )

    llm = LLMClient(cfg)

    schema = _build_schema(cfg)
    system_prompt = cfg.render_prompt(
        "system",
        output_schema=json.dumps(schema, indent=2),
        max_findings=cfg.review.max_findings_per_chunk,
    )
    if not system_prompt:
        system_prompt = (
            "你是一位资深代码审查员。分析给定的代码 diff，只返回一个 JSON 对象，"
            "其中 'comments' 键为 review 评论列表。每条评论需包含："
            "filename、line (int)、severity (critical|high|medium|low)、"
            "title、body、evidence_quote（diff 中的原文）、suggestion。"
            "所有面向用户的文本必须使用简体中文。没有问题时返回 {\"comments\": []}。不要赞美或输出废话。"
        )

    # ── Build per-file slim text + tool context, then token-pack into chunks ──
    files_by_id = {fd.id: fd for fd in sorted_files}
    pending = [fd for fd in sorted_files if not db.file_has_review(run_id, fd.id)]

    def _slim_text_for(fd: FileDiff) -> str:
        if not fd.slim_context:
            return f"## File: {fd.filename}\n(no diff context available)"
        ctx_data = json.loads(fd.slim_context)
        ctx_obj = SlimContext(filename=ctx_data["filename"], hunks=ctx_data.get("hunks", []),
                              total_lines=ctx_data.get("total_lines", 0),
                              cross_file_refs=ctx_data.get("cross_file_refs", []))
        return slim_context_to_text(ctx_obj)

    def _tool_context_for(fd: FileDiff) -> tuple[str, list[int]]:
        results = []
        for tool in tools:
            cached = db.get_tool_result(run_id, fd.id, tool.name)
            if cached:
                results.append(json.loads(cached))
        summary = "\n".join(
            f"[{r['tool']}] {len(r.get('findings', []))} findings"
            + ("".join(f"\n  line {f['line']}: [{f['severity']}] {f['message']}"
                       for f in r.get("findings", [])[:3]))
            for r in results
        )
        finding_lines = [f["line"] for r in results for f in r.get("findings", []) if f.get("line")]
        return summary, finding_lines

    slim_by_id = {fd.id: _slim_text_for(fd) for fd in pending}
    chunks, overflow_ids = chunk_by_tokens(
        [(fd.id, slim_by_id[fd.id]) for fd in pending],
        max_chunk_tokens=cfg.review.max_chunk_tokens,
        max_calls=cfg.review.max_calls,
    )

    passes = max(1, cfg.review.generation_passes)
    reviewed_ids: set[int] = set()
    db_lock = budget.lock  # serialize writes on the shared sqlite connection

    def _fallback_user_prompt(label: str, tool_summary: str, slim: str) -> str:
        return (
            f"## 待审查文件：{label}\n"
            f"## 工具扫描结果：\n{tool_summary}\n"
            f"## 代码上下文：\n{slim}\n"
            f"## 任务：报告 critical / high / medium / low 级别的问题，全部用简体中文。"
        )

    # ── Precompute each chunk's tool context + prompt ONCE (reused across passes) ──
    chunk_plans: list[dict] = []
    for chunk_ids in chunks:
        chunk_files = [files_by_id[fid] for fid in chunk_ids]
        chunk_slim = "\n\n".join(slim_by_id[fid] for fid in chunk_ids)
        tool_summaries: dict[int, str] = {}
        finding_lines_by_id: dict[int, list[int]] = {}
        for fd in chunk_files:
            summ, lines = _tool_context_for(fd)
            tool_summaries[fd.id] = summ
            finding_lines_by_id[fd.id] = lines
        chunk_tool_summary = "\n".join(
            f"### {files_by_id[fid].filename}\n{tool_summaries[fid]}" for fid in chunk_ids
        )
        chunk_label = ", ".join(fd.filename for fd in chunk_files)
        user_prompt = cfg.render_prompt(
            "review_user", filename=chunk_label,
            tool_findings=chunk_tool_summary, slim_context=chunk_slim,
        ) or _fallback_user_prompt(chunk_label, chunk_tool_summary, chunk_slim)
        input_tokens = count_tokens(system_prompt) + count_tokens(user_prompt)
        chunk_plans.append({
            "chunk_ids": chunk_ids, "chunk_files": chunk_files,
            "chunk_slim": chunk_slim, "chunk_tool_summary": chunk_tool_summary,
            "chunk_label": chunk_label, "user_prompt": user_prompt,
            "finding_lines_by_id": finding_lines_by_id,
            "input_tokens": input_tokens,
            "chunk_number": len(chunk_plans) + 1,  # 1-based generation order
        })

    ratio = cfg.review.output_token_ratio

    def _mark_budget_exhausted(chunk_files: list[FileDiff]) -> None:
        with db_lock:
            for fd in chunk_files:
                db.delete_skipped_comments(run_id, fd.id)
                db.insert_comment(ReviewComment(
                    run_id=run_id, file_id=fd.id, filename=fd.filename,
                    line_number=None, comment_body="skipped — budget exhausted",
                    confidence_score=0.0, confidence_class="REFERENCE",
                    evidence="budget_exhausted", trace_id="budget_exhausted",
                ))

    def _run_pass(plan_idx: int, pass_idx: int, chunk_model: str) -> dict:
        plan = chunk_plans[plan_idx]
        chunk_number = plan["chunk_number"]
        temperature = _resolve_pass_temperature(cfg.review.pass_temperatures, pass_idx)
        cache_key = _make_llm_cache_key(
            run_id=run_id, model=chunk_model, chunk_ids=plan["chunk_ids"],
            pass_idx=pass_idx, temperature=temperature,
            system_prompt=system_prompt, user_prompt=plan["user_prompt"],
        )
        with db_lock:
            cached = db.get_llm_cache(run_id, cache_key)
        if cached is not None:
            comments = [c for c in cached.get("comments", []) if isinstance(c, dict)]
            return {"plan_idx": plan_idx, "pass_idx": pass_idx,
                    "chunk_model": chunk_model, "error": None,
                    "comments": comments, "raw_resp": json.dumps(cached), "latency": 0,
                    "tok_uncached": 0, "tok_cached": 0, "tok_completion": 0,
                    "_cache_hit": True, "chunk_number": chunk_number}

        try:
            parsed, tok_uncached, tok_cached, tok_completion, latency_ms, raw_resp = llm.review(
                model=chunk_model, system_prompt=system_prompt,
                user_prompt=plan["user_prompt"], temperature=temperature,
            )
        except LLMFatalError:
            raise
        except Exception as e:  # noqa: BLE001
            return {"plan_idx": plan_idx, "pass_idx": pass_idx,
                    "chunk_model": chunk_model, "error": e, "comments": [],
                    "raw_resp": "", "latency": 0,
                    "tok_uncached": 0, "tok_cached": 0, "tok_completion": 0,
                    "chunk_number": chunk_number}

        with db_lock:
            actual_cost = budget.record_spend(tok_uncached, tok_cached, tok_completion, chunk_model)
            db.save_llm_cache(
                run_id=run_id, cache_key=cache_key, raw_json=parsed,
                input_tokens=tok_uncached + tok_cached,
                output_tokens=tok_completion, cost_rmb=actual_cost,
            )
        comments = [c for c in parsed.get("comments", []) if isinstance(c, dict)]
        return {"plan_idx": plan_idx, "pass_idx": pass_idx,
                "chunk_model": chunk_model, "error": None,
                "comments": comments, "raw_resp": raw_resp, "latency": latency_ms,
                "tok_uncached": tok_uncached, "tok_cached": tok_cached,
                "tok_completion": tok_completion, "chunk_number": chunk_number}

    # ── Serial-per-chunk loop: decide model + reserve using actual spent, then
    # run this chunk's passes in parallel, release reservation, merge result. ──
    for plan_idx, plan in enumerate(chunk_plans):
        chunk_files = plan["chunk_files"]
        chunk_label = plan["chunk_label"]
        finding_lines_by_id = plan["finding_lines_by_id"]

        # Gate: decide model based on current actual spent (not static snapshot)
        chunk_model, should_skip = budget.check_and_route()
        if should_skip:
            plan["_budget_skipped"] = True
            _mark_budget_exhausted(chunk_files)
            if tracer:
                tracer.emit("llm_review_budget_skip", chunk_number=plan["chunk_number"],
                            chunk_label=chunk_label, reason="budget_exhausted")
            continue

        pass0_cost = budget.estimate_cost(plan["input_tokens"], chunk_model, ratio, cached_input=False)
        cached_cost = budget.estimate_cost(plan["input_tokens"], chunk_model, ratio, cached_input=True)
        total_reserve = pass0_cost + cached_cost * (passes - 1)
        if not budget.reserve(total_reserve):
            plan["_budget_skipped"] = True
            _mark_budget_exhausted(chunk_files)
            if tracer:
                tracer.emit("llm_review_budget_skip", chunk_number=plan["chunk_number"],
                            chunk_label=chunk_label, reason="reserve_failed")
            continue

        plan["_model"] = chunk_model
        plan["_total_reserve"] = total_reserve

        # Run all passes for this chunk in parallel
        pass_tasks = [{"plan_idx": plan_idx, "pass_idx": p} for p in range(passes)]
        if len(pass_tasks) <= 1:
            plan_results = [_run_pass(plan_idx, p, chunk_model) for p in range(passes)]
        else:
            # Propagate LangSmith/LangGraph contextvars into worker threads
            def _run_pass_in_ctx(bundle: tuple) -> dict:
                ctx, pidx, passidx, model = bundle
                return ctx.run(_run_pass, pidx, passidx, model)

            bundles = [(copy_context(), plan_idx, p, chunk_model) for p in range(passes)]
            with ThreadPoolExecutor(max_workers=passes) as pool:
                plan_results = list(pool.map(_run_pass_in_ctx, bundles))

        # Release reservation now that actual spend is recorded
        budget.release_reservation(total_reserve)

        # ── Merge pass results for this chunk ──
        raw_comments: list[dict] = []
        last_raw_resp, last_latency = "", 0
        total_tok_uncached, total_tok_cached, total_tok_completion = 0, 0, 0
        errors = []
        for res in plan_results:
            if res.get("_budget_skip"):
                continue
            if res.get("error") is not None:
                errors.append(res["error"])
                continue
            raw_comments.extend(res["comments"])
            last_raw_resp = res.get("raw_resp") or last_raw_resp
            last_latency = res.get("latency") or last_latency
            total_tok_uncached += res.get("tok_uncached", 0)
            total_tok_cached += res.get("tok_cached", 0)
            total_tok_completion += res.get("tok_completion", 0)

        if errors and not raw_comments:
            with db_lock:
                for fd in chunk_files:
                    db.insert_comment(ReviewComment(
                        run_id=run_id, file_id=fd.id, filename=fd.filename,
                        line_number=None, comment_body=f"LLM call failed: {errors[0]}",
                        confidence_score=0.0, confidence_class="REFERENCE",
                        evidence="llm_error", trace_id="llm_error",
                    ))
            for fd in chunk_files:
                reviewed_ids.add(fd.id)
            continue

        deduped = _dedup_comments(raw_comments, cfg.review.dedup_similarity)

        # Assign comments back to their files (fall back to the chunk's first file
        # when the model reports a filename that is not in this chunk).
        chunk_filenames = {fd.filename: fd for fd in chunk_files}
        comments_by_file: dict[int, list[dict]] = {fd.id: [] for fd in chunk_files}
        for c in deduped:
            fd = chunk_filenames.get(str(c.get("filename", "")).strip())
            if fd is None:
                fd = chunk_files[0]
            comments_by_file[fd.id].append(c)

        # Pre-compute confidence outside the DB lock (CPU-bound, thread-safe).
        scored_by_file: dict[int, list[tuple[dict, object]]] = {}
        for fd in chunk_files:
            scored = []
            for c in comments_by_file[fd.id][:cfg.review.max_comments_per_file]:
                conf = score_comment(
                    filename=fd.filename,
                    line_number=c.get("line"),
                    evidence_quote=c.get("evidence_quote", ""),
                    diff_patch=fd.patch or "",
                    tool_findings_lines=finding_lines_by_id.get(fd.id, []),
                )
                scored.append((c, conf))
            scored_by_file[fd.id] = scored

        with db_lock:
            # One trace per chunk (shared across its files).
            prices = budget._model_prices.get(chunk_model, {})
            chunk_cost = (
                total_tok_uncached / 1000 * prices.get("prompt_per_1k", 0.002)
                + total_tok_cached / 1000 * prices.get("cache_read_per_1k", 0.001)
                + total_tok_completion / 1000 * prices.get("completion_per_1k", 0.008)
            )
            trace_id, trace_log_path = write_trace(
                db=db,
                traces_dir=cfg.logs_traces_dir,
                run_id=run_id,
                filename=chunk_label,
                tools_used=[t.name for t in tools],
                tool_results_summary=plan["chunk_tool_summary"],
                slim_context_text=plan["chunk_slim"],
                system_prompt=system_prompt,
                user_prompt=plan["user_prompt"],
                raw_response=last_raw_resp,
                parsed_comments=deduped,
                confidence_lines=[],
                model_used=chunk_model,
                tokens_prompt=total_tok_uncached + total_tok_cached,
                tokens_completion=total_tok_completion,
                latency_ms=last_latency,
                cost_rmb=chunk_cost,
                cumulative_cost_rmb=budget.spent,
            )

            for fd in chunk_files:
                scored = scored_by_file[fd.id]
                for c, conf in scored:
                    body = f"**[{c.get('severity', 'medium').upper()}] {c.get('title', '')}**\n\n{c.get('body', '')}"
                    if c.get("suggestion"):
                        body += f"\n\n**建议**: {c['suggestion']}"
                    db.insert_comment(ReviewComment(
                        run_id=run_id, file_id=fd.id, filename=fd.filename,
                        line_number=c.get("line"), comment_body=body,
                        confidence_score=conf.score, confidence_class=conf.classification,
                        evidence=conf.evidence, trace_id=trace_id, trace_log_path=trace_log_path,
                        evidence_quote=c.get("evidence_quote", ""),
                    ))
                if not scored:
                    db.insert_comment(ReviewComment(
                        run_id=run_id, file_id=fd.id, filename=fd.filename,
                        line_number=None, comment_body="_无 review 评论_",
                        confidence_score=1.0, confidence_class="HIGH",
                        evidence="llm_returned_empty", trace_id=trace_id, trace_log_path=trace_log_path,
                    ))

        if tracer:
            tracer.emit(
                "llm_call_end",
                call_type="llm_review_call",
                chunk_label=chunk_label,
                chunk_number=plan["chunk_number"],
                trace_id=trace_id,
                model=chunk_model,
                tokens_prompt=total_tok_uncached + total_tok_cached,
                tokens_completion=total_tok_completion,
                latency_ms=last_latency,
                cost_rmb=chunk_cost,
                cumulative_cost_rmb=budget.spent,
                comments=deduped,
            )

        for fd in chunk_files:
            reviewed_ids.add(fd.id)

    for fid in overflow_ids:
        fd = files_by_id[fid]
        if db.file_has_review(run_id, fd.id):
            continue
        db.insert_comment(ReviewComment(
            run_id=run_id, file_id=fd.id, filename=fd.filename,
            line_number=None, comment_body="skipped — chunk/token budget exhausted",
            confidence_score=0.0, confidence_class="REFERENCE",
            evidence="chunk_overflow", trace_id="chunk_overflow",
        ))

    db.update_run_status(run_id, "reviewed")
    db.close()

    budget_skipped_chunks = sum(
        1 for plan in chunk_plans if plan.get("_budget_skipped", False)
    )

    if tracer:
        tracer.emit("node_end", node="llm_review",
                    files_reviewed=len(reviewed_ids), chunks=len(chunks),
                    overflow_files=len(overflow_ids),
                    budget_skipped_chunks=budget_skipped_chunks)

    return {
        "phase": "llm_review",
        "llm_review_summary": {
            "files_reviewed": len(reviewed_ids),
            "chunks": len(chunks),
            "overflow_files": len(overflow_ids),
            "budget_skipped_chunks": budget_skipped_chunks,
            "generation_passes": passes,
            "concurrency": passes,
            "model_primary": cfg.models.primary_profile().model,
        },
    }


# ---------------------------------------------------------------------------
# Node: reflect_review
# ---------------------------------------------------------------------------

_EXCLUDED_REFLECT_SOURCES = {"budget_exhausted", "llm_error", "llm_returned_empty", "chunk_overflow"}

# Deterministic hallucination guard: comments claiming a *duplicate /
# re-declared / orphaned* definition. This is the classic fabrication the model
# produces when it sees a diff fragment and wrongly concludes code was pasted
# twice — the referenced "original" definition lives elsewhere in the file it
# never saw. Against the benchmark these were 100% false positives, so we drop
# them before the reflection LLM ever runs.
#
# The pattern is intentionally NARROW. Earlier we keyword-matched bare words
# like "syntax error", "编译错误", "未定义", "not defined", "orphaned" — a
# counterfactual replay showed those matched REAL bugs (an undefined-variable
# NameError, a `backupCode` may-be-`undefined` type bug, an SQL-injection
# "语法错误", a death-loop whose function was literally CleanOrphanedAnnotationTags),
# deleting true positives. We now only match the structural-duplication phrasing:
# "重复(的) … 定义/声明/方法/导入/代码", plus the equivalent English terms.
# This catches all four fabricated getShortcut-duplicate reports and the
# showToast double-import report while touching zero true positives.
_HALLUCINATION_RE = re.compile(
    r"重复.{0,8}(定义|声明|方法|导入|代码)"
    r"|duplicate\s+(definition|import|method|declaration|identifier)"
    r"|redefinition|redeclare[d]?|already defined"
    r"|orphaned code|游离代码",
    re.IGNORECASE,
)


def _looks_like_hallucination(body: str) -> bool:
    return bool(_HALLUCINATION_RE.search(body))


def reflect_review(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    tracer = _get_tracer(state["run_id"])

    if tracer:
        tracer.emit("node_start", node="reflect_review")

    db = DB(cfg.output.db_path)
    file_diffs = db.get_file_diffs(run_id)
    llm = LLMClient(cfg)

    system_prompt = cfg.render_prompt("reflect_system")
    reflect_model = cfg.models.reflect_profile().model
    files_summary = []
    reflect_file_index = 0  # counts files that get an actual LLM reflect call
    reflect_budget_skipped = 0  # files skipped due to budget

    budget = BudgetManager(
        run_id=run_id,
        db=db,
        total_rmb=cfg.budget.total_rmb,
        model_prices=cfg.model_prices,
        primary_model=cfg.models.primary_profile().model,
        fallback_model=cfg.models.fallback_profile().model,
        high_risk_patterns=cfg.routing.high_risk_patterns,
        high_risk_keywords=cfg.routing.high_risk_keywords,
        fallback_threshold=cfg.budget.fallback_threshold,
    )
    ratio = cfg.review.output_token_ratio

    for fd in file_diffs:
        if db.file_has_reflection(run_id, fd.id):
            continue

        comments = [
            c for c in db.get_comments_for_file(run_id, fd.id)
            if c.trace_id not in _EXCLUDED_REFLECT_SOURCES
            and c.evidence not in _EXCLUDED_REFLECT_SOURCES
            and not c.evidence.startswith("secret_scanner")
        ]
        if not comments:
            db.mark_file_reflected(run_id, fd.id)
            continue

        verified: list[ReviewComment] = []
        for c in comments:
            if _looks_like_hallucination(c.comment_body):
                db.delete_comment(c.id)
                continue
            ok, _ = verify_evidence_quote(c.evidence_quote, fd.patch or "", head_content=None)
            if ok:
                verified.append(c)
            else:
                db.delete_comment(c.id)

        if not verified:
            db.mark_file_reflected(run_id, fd.id)
            files_summary.append({"filename": fd.filename, "kept": 0, "dropped": len(comments)})
            continue

        if not cfg.review.reflect_enabled:
            db.mark_file_reflected(run_id, fd.id)
            files_summary.append({"filename": fd.filename, "kept": len(verified), "dropped": len(comments) - len(verified)})
            continue

        comments_str = "\n".join(
            f"[{i}] line={c.line_number} body={c.comment_body[:200]}"
            for i, c in enumerate(verified)
        )

        # Use the same chunk slim context that llm_review sent: fetch all
        # file slim contexts belonging to the chunk via the comment's trace_id,
        # then join them exactly as llm_review did.  This ensures reflect sees
        # the same cross-file context (e.g. a new abstract method in file B that
        # makes a comment about file A verifiable), instead of only the single
        # file's slim context which caused cross-chunk findings to be wrongly
        # scored low and dropped.
        chunk_trace_id = verified[0].trace_id if verified else None
        if chunk_trace_id and chunk_trace_id not in _EXCLUDED_REFLECT_SOURCES:
            chunk_slims = db.get_chunk_slim_contexts(run_id, chunk_trace_id)
            chunk_slim_parts = []
            for sc_json in chunk_slims:
                if not sc_json:
                    continue
                sc_data = json.loads(sc_json)
                chunk_slim_parts.append(slim_context_to_text(SlimContext(
                    filename=sc_data["filename"],
                    hunks=sc_data.get("hunks", []),
                    total_lines=sc_data.get("total_lines", 0),
                    cross_file_refs=sc_data.get("cross_file_refs", []),
                )))
            reflect_slim = "\n\n".join(chunk_slim_parts) if chunk_slim_parts else None
        else:
            reflect_slim = None

        # Fallback to single-file slim context when trace lookup fails.
        if not reflect_slim:
            reflect_slim = slim_context_to_text(SlimContext(
                filename=fd.filename,
                hunks=json.loads(fd.slim_context).get("hunks", []) if fd.slim_context else [],
                total_lines=0,
                cross_file_refs=json.loads(fd.slim_context).get("cross_file_refs", []) if fd.slim_context else [],
            ))

        user_prompt = cfg.render_prompt(
            "reflect_user", filename=fd.filename,
            slim_context=reflect_slim,
            num_comments=len(verified), comments_str=comments_str,
        )

        # Estimate cost; files after the first use cache-read price.
        cached_input = reflect_file_index > 0
        reflect_file_index += 1
        input_tokens = count_tokens(system_prompt) + count_tokens(user_prompt)
        est_cost = budget.estimate_cost(input_tokens, reflect_model, ratio, cached_input=cached_input)

        if not budget.reserve(est_cost):
            # Budget exhausted: keep all verified comments without scoring.
            for c in verified:
                db.update_comment_reflection(c.id, cfg.review.reflect_score_threshold, "reflect_skipped_budget")
            db.mark_file_reflected(run_id, fd.id)
            reflect_budget_skipped += 1
            files_summary.append({"filename": fd.filename, "kept": len(verified), "dropped": 0,
                                   "reflect_skipped_budget": True})
            if tracer:
                tracer.emit("reflect_budget_skip", filename=fd.filename, comments_kept=len(verified))
            continue

        try:
            parsed, _tok_uncached, _tok_cached, _tok_completion, _latency_ms, _ = llm.reflect(
                model=reflect_model,
                system_prompt=system_prompt, user_prompt=user_prompt,
            )
        except Exception as e:
            budget.release_reservation(est_cost)
            for c in verified:
                db.update_comment_reflection(c.id, cfg.review.reflect_score_threshold, f"reflection_failed: {e}")
            db.mark_file_reflected(run_id, fd.id)
            files_summary.append({"filename": fd.filename, "kept": len(verified), "dropped": 0, "reflection_error": str(e)})
            continue

        with budget.lock:
            budget.record_spend(_tok_uncached, _tok_cached, _tok_completion, reflect_model)
        budget.release_reservation(est_cost)

        if tracer:
            tracer.emit(
                "llm_call_end",
                call_type="llm_reflect_call",
                filename=fd.filename,
                model=reflect_model,
                tokens_prompt=_tok_uncached + _tok_cached,
                tokens_completion=_tok_completion,
                latency_ms=_latency_ms,
            )

        reflections = {r.get("index"): r for r in parsed.get("reflections", [])}
        kept = 0
        decisions = []
        for i, c in enumerate(verified):
            r = reflections.get(i)
            score = r.get("score") if r else None
            why = r.get("why", "") if r else "reflection_missing"
            if not isinstance(score, int):
                score = cfg.review.reflect_score_threshold
            if score < cfg.review.reflect_score_threshold:
                db.delete_comment(c.id)
                decisions.append({"idx": i, "score": score, "why": why, "kept": False})
            else:
                db.update_comment_reflection(c.id, score, why)
                kept += 1
                decisions.append({"idx": i, "score": score, "why": why, "kept": True})

        if tracer:
            tracer.emit("reflect_filter", filename=fd.filename,
                        kept=kept, dropped=len(verified) - kept, decisions=decisions)

        db.mark_file_reflected(run_id, fd.id)
        files_summary.append({"filename": fd.filename, "kept": kept, "dropped": len(verified) - kept})

    # PR-level cross-file semantic dedup (runs BEFORE the count cap): the model
    # often restates one underlying concern several times across files/chunks,
    # which the per-file `_dedup_comments` never sees, and word-level similarity
    # misses (genuine restatements score 0.09-0.55). Ask the reflect model to
    # group by underlying issue and keep only the top-ranked survivor per group,
    # so the count cap below then trims genuinely distinct comments, not dups.
    pr_deduped = 0
    if cfg.review.reflect_enabled:
        real_comments = [
            c for c in db.get_comments(run_id)
            if c.trace_id not in _EXCLUDED_REFLECT_SOURCES
            and c.evidence not in _EXCLUDED_REFLECT_SOURCES
            and not c.evidence.startswith("secret_scanner")
        ]
        if len(real_comments) > 1:
            dup_ids, dedup_call_stats = _dedup_comments_pr_level(real_comments, llm, cfg)
            for cid in dup_ids:
                db.delete_comment(cid)
                pr_deduped += 1
            if tracer and dedup_call_stats:
                tracer.emit(
                    "llm_call_end",
                    call_type="llm_dedup_group_call",
                    model=dedup_call_stats.get("model"),
                    tokens_prompt=dedup_call_stats.get("tokens_prompt", 0),
                    tokens_completion=dedup_call_stats.get("tokens_completion", 0),
                    latency_ms=dedup_call_stats.get("latency_ms", 0),
                )
            if tracer:
                tracer.emit("pr_dedup", dropped_count=pr_deduped)

    # PR-level total cap (v2 parity): keep only the top-N comments across the
    # whole PR, ranked by reflection score (fallback to confidence score),
    # deleting the overflow. Placeholder/skip markers are never counted or cut.
    pr_dropped = 0
    max_pr = cfg.review.max_comments_per_pr
    if max_pr and max_pr > 0:
        real_comments = [
            c for c in db.get_comments(run_id)
            if c.trace_id not in _EXCLUDED_REFLECT_SOURCES
            and not c.evidence.startswith("secret_scanner")
        ]
        if len(real_comments) > max_pr:
            real_comments.sort(
                key=lambda c: (
                    c.reflect_score if c.reflect_score is not None else -1,
                    c.confidence_score,
                ),
                reverse=True,
            )
            for c in real_comments[max_pr:]:
                if c.id is not None:
                    db.delete_comment(c.id)
                    pr_dropped += 1

    db.update_run_status(run_id, "reflected")

    # Count skipped files (budget/overflow markers) before closing DB.
    skipped_reflect_files = sum(
        1 for fd in file_diffs
        if any(
            c.evidence in ("budget_exhausted", "chunk_overflow")
            for c in db.get_comments_for_file(run_id, fd.id)
        )
    )

    db.close()

    if tracer:
        tracer.emit("node_end", node="reflect_review",
                    pr_dedup_dropped=pr_deduped, pr_cap_dropped=pr_dropped,
                    skipped_files=skipped_reflect_files,
                    reflect_budget_skipped=reflect_budget_skipped)

    return {
        "phase": "reflect_review",
        "reflect_review_summary": {
            "files": files_summary,
            "pr_dedup_dropped": pr_deduped,
            "pr_cap_dropped": pr_dropped,
            "skipped_files": skipped_reflect_files,
            "reflect_budget_skipped": reflect_budget_skipped,
        },
    }


# ---------------------------------------------------------------------------
# Node: render_report
# ---------------------------------------------------------------------------

def render_report_node(state: ReviewState) -> dict:
    cfg = AppConfig.from_dict_full(state["config_dict"])
    run_id = state["run_id"]
    pr_meta_dict = state.get("pr_meta") or {}
    tracer = _get_tracer(state["run_id"])

    if tracer:
        tracer.emit("node_start", node="render_report")

    db = DB(cfg.output.db_path)
    from .models import PRMeta
    pr_meta_obj = db.get_pr_meta(run_id)
    if pr_meta_obj is None:
        # Reconstruct from state
        pr_meta_obj = PRMeta(
            run_id=run_id, pr_url=state["pr_url"],
            title=pr_meta_dict.get("title", ""),
            author=pr_meta_dict.get("author", ""),
            base_branch=pr_meta_dict.get("base_branch", ""),
            head_branch=pr_meta_dict.get("head_branch", ""),
            files_changed=pr_meta_dict.get("files_changed", 0),
            additions=pr_meta_dict.get("additions", 0),
            deletions=pr_meta_dict.get("deletions", 0),
            raw_json="",
        )

    report_path = cfg.output.report_path
    if not report_path:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = f"output/review_{ts}_{run_id}.md"

    budget_row = db._conn.execute(
        "SELECT MAX(cumulative_cost_rmb) FROM budget_ledger WHERE run_id = ?", (run_id,)
    ).fetchone()
    spent = float(budget_row[0] or 0.0)
    degraded = spent >= cfg.budget.total_rmb * 0.9

    # Mark run complete first so updated_at reflects the true finish time,
    # then derive elapsed from the created_at → updated_at span in the DB.
    db.update_run_status(run_id, "complete")
    elapsed_s = 0.0
    run_row = db.get_run(run_id)
    if run_row:
        try:
            created = datetime.fromisoformat(run_row["created_at"])
            updated = datetime.fromisoformat(run_row["updated_at"])
            elapsed_s = (updated - created).total_seconds()
        except (ValueError, TypeError):
            elapsed_s = 0.0

    summary_path = ""
    if tracer:
        tracer.emit("node_end", node="render_report")
        tracer.emit("run_end", status="complete", total_cost_rmb=spent,
                    elapsed_s=elapsed_s, report_path=report_path)
        summary_path = tracer.write_summary(
            pr_meta=pr_meta_obj, db=db, cfg=cfg,
            elapsed_s=elapsed_s, status="complete", report_path=report_path,
        )

    render_report(
        db=db, run_id=run_id, pr_meta=pr_meta_obj,
        output_path=report_path, total_rmb=cfg.budget.total_rmb,
        elapsed_s=elapsed_s, degraded=degraded, summary_path=summary_path,
    )

    db.close()

    return {"phase": "render_report", "report_path": report_path, "summary_path": summary_path}


# ---------------------------------------------------------------------------
# Graph construction
# ---------------------------------------------------------------------------

def _build_graph() -> StateGraph:
    builder = StateGraph(ReviewState)
    builder.add_node("fetch_pr", fetch_pr)
    builder.add_node("scan_secrets", scan_secrets)
    builder.add_node("build_context", build_context)
    builder.add_node("run_tools", run_tools)
    builder.add_node("llm_review", llm_review)
    builder.add_node("reflect_review", reflect_review)
    builder.add_node("render_report", render_report_node)

    builder.set_entry_point("fetch_pr")
    builder.add_edge("fetch_pr", "scan_secrets")
    builder.add_edge("scan_secrets", "build_context")
    builder.add_edge("build_context", "run_tools")
    builder.add_edge("run_tools", "llm_review")
    builder.add_edge("llm_review", "reflect_review")
    builder.add_edge("reflect_review", "render_report")
    builder.add_edge("render_report", END)
    return builder


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _make_langsmith_tracer(parent_run_id: str):
    """Return a LangChainTracer that nests this run under parent_run_id in LangSmith.

    Returns None (no-op) when LangSmith tracing is not configured, so callers
    can safely filter it out before passing to lg_config["callbacks"].
    """
    import os
    if not os.environ.get("LANGCHAIN_API_KEY") and not os.environ.get("LANGSMITH_API_KEY"):
        return None
    try:
        from langchain_core.tracers.langchain import LangChainTracer
        return LangChainTracer(parent_run_id=parent_run_id)
    except Exception:
        return None


def run_review(
    pr_url: str,
    config: AppConfig,
    thread_id: Optional[str] = None,
    resume: bool = False,
    on_node_done: Optional[object] = None,
    on_run_id: Optional[object] = None,
) -> tuple[str, str]:
    """Run the review graph. Returns (thread_id, report_path).

    on_node_done: optional callable(node_name: str, elapsed_ms: int) called
    after each graph node completes.
    on_run_id: optional callable(run_id: str) called immediately after the
    run_id is determined, before any graph work starts.
    """
    import sqlite3
    import time

    thread_id = thread_id or uuid.uuid4().hex[:16]

    # Ensure run record exists in business DB
    db = DB(config.output.db_path)
    init_registry(config.tools_disabled)

    existing_run = db.get_run(thread_id)
    if resume and existing_run:
        if existing_run["status"] not in ("incomplete", "error", "reviewed", "scanned", "fetched", "running"):
            raise ValueError(f"Run {thread_id} is not resumable (status={existing_run['status']})")
        db.increment_resume_count(thread_id)
        db.update_run_status(thread_id, "running")
    elif resume and not existing_run:
        db.close()
        raise ValueError(f"Run {thread_id} not found")
    elif not existing_run:
        db.create_run(thread_id, pr_url, config.to_dict())

    # Determine the LangSmith run_id to use for graph.invoke.
    import os
    import uuid as _uuid_mod
    stored_ls_run_id = (db.get_run(thread_id) or {}).get("langsmith_run_id")
    if stored_ls_run_id:
        langsmith_run_id = str(_uuid_mod.uuid4())
        langsmith_parent_run_id = stored_ls_run_id
    else:
        langsmith_run_id = str(_uuid_mod.uuid4())
        langsmith_parent_run_id = None
        db.update_langsmith_run_id(thread_id, langsmith_run_id)
    # Notify caller with run_id and optional LangSmith URL
    if on_run_id:
        ls_active = bool(
            os.environ.get("LANGCHAIN_TRACING_V2") == "true"
            and (os.environ.get("LANGCHAIN_API_KEY") or os.environ.get("LANGSMITH_API_KEY"))
        )
        if ls_active:
            root_ls_id = stored_ls_run_id or langsmith_run_id
            on_run_id(thread_id, root_ls_id)
        else:
            on_run_id(thread_id, None)

    db.close()

    # Build LangGraph with SqliteSaver checkpoint
    checkpoint_path = config.output.db_path + ".langgraph.db"
    os.makedirs(os.path.dirname(checkpoint_path) if os.path.dirname(checkpoint_path) else ".", exist_ok=True)

    conn = sqlite3.connect(checkpoint_path, check_same_thread=False)
    checkpointer = SqliteSaver(conn)

    graph = _build_graph().compile(checkpointer=checkpointer)

    initial_state: ReviewState = {
        "run_id": thread_id,
        "pr_url": pr_url,
        "config_dict": config.to_dict_full(),
        "pr_meta": None,
        "file_diff_ids": [],
        "is_summary_mode": False,
        "phase": "",
        "report_path": "",
        "summary_path": "",
        "error": None,
        "fetch_pr_summary": None,
        "build_context_summary": None,
        "run_tools_summary": None,
        "llm_review_summary": None,
        "reflect_review_summary": None,
    }

    lg_config: dict = {"configurable": {"thread_id": thread_id}, "run_id": langsmith_run_id}
    if langsmith_parent_run_id:
        ls_tracer = _make_langsmith_tracer(langsmith_parent_run_id)
        if ls_tracer:
            lg_config["callbacks"] = [ls_tracer]

    result: dict = {}
    try:
        if on_node_done is None:
            result = graph.invoke(initial_state, config=lg_config)
        else:
            _last = time.monotonic()
            for chunk in graph.stream(initial_state, config=lg_config, stream_mode="updates"):
                now = time.monotonic()
                for node_name, _node_result in chunk.items():
                    elapsed_ms = int((now - _last) * 1000)
                    on_node_done(node_name, elapsed_ms)
                    result = _node_result if isinstance(_node_result, dict) else result
                _last = now
            # After stream completes, get the full final state
            result_state = graph.get_state({"configurable": {"thread_id": thread_id}})
            if result_state and result_state.values:
                result = result_state.values
    except Exception:
        db2 = DB(config.output.db_path)
        db2.update_run_status(thread_id, "error")
        db2.close()
        conn.close()
        raise

    report_path = result.get("report_path", "") if isinstance(result, dict) else ""
    summary_path = result.get("summary_path", "") if isinstance(result, dict) else ""

    # Collect skip warnings to surface in CLI.
    skip_warnings: list[str] = []
    if isinstance(result, dict):
        llm_summary = result.get("llm_review_summary") or {}
        overflow = llm_summary.get("overflow_files", 0)
        budget_skipped = llm_summary.get("budget_skipped_chunks", 0)
        if overflow:
            skip_warnings.append(f"{overflow} file(s) skipped — exceeded chunk/token limit")
        if budget_skipped:
            skip_warnings.append(f"{budget_skipped} chunk(s) skipped — budget exhausted during review")
        reflect_summary = result.get("reflect_review_summary") or {}
        skipped_files = reflect_summary.get("skipped_files", 0)
        if skipped_files:
            skip_warnings.append(f"{skipped_files} file(s) had no LLM review (budget/overflow) — reflect skipped")
        reflect_budget_skipped = reflect_summary.get("reflect_budget_skipped", 0)
        if reflect_budget_skipped:
            skip_warnings.append(f"{reflect_budget_skipped} file(s) reflect skipped — budget exhausted (comments kept unscored)")

    conn.close()
    return thread_id, report_path, summary_path, skip_warnings
