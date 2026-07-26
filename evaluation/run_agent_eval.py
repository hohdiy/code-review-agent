"""
Batch evaluation driver for code-review-agent against Code-Review-Bench.

Pipeline:
  1. Read benchmark_data.json (50 PRs)
  2. For each PR: call agent via CodeReviewAgent adapter, save progress
  3. Inject results into benchmark_data.json under tool "code-review-agent-v3"
  4. (Optionally) read evaluations.json to embed scores into a Markdown report
  5. Run step2 / step2_5 / step3 automatically (with live output)

Usage:
  cd evaluation
  python run_agent_eval.py [--limit N] [--force] [--benchmark DIR] [--env FILE]

  # After step2/step2_5/step3 finish, generate the final report:
  python run_agent_eval.py --report-only
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

# ── paths ────────────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent
_PROJECT_DIR = _HERE.parent
_DEFAULT_BENCHMARK = Path.home() / "code-review-benchmark" / "offline"
_OUTPUT_DIR = _HERE / "output" / "agent"
_PROGRESS_FILE = _OUTPUT_DIR / "progress.json"
_AGENT_DB_PATH = _PROJECT_DIR / "code-review-agent" / "data" / "db" / "review.db"

TOOL_NAME = "code-review-agent-v3"

_SENTINEL_BODIES: frozenset[str] = frozenset({
    "skipped — budget exhausted",
    "_无 review 评论_",
})


# ── DB stats lookup ──────────────────────────────────────────────────────────

def _get_db_stats_for_pr(pr_url: str) -> tuple[str, float, float]:
    """Return (run_id, cost_rmb, elapsed_s) for the latest completed run of pr_url from the agent DB.

    Returns ("", 0.0, 0.0) if no matching run is found or the DB is unavailable.
    """
    if not _AGENT_DB_PATH.exists():
        return "", 0.0, 0.0
    try:
        import sqlite3
        conn = sqlite3.connect(str(_AGENT_DB_PATH))
        try:
            row = conn.execute(
                "SELECT run_id, created_at, updated_at FROM runs "
                "WHERE pr_url = ? AND status = 'complete' ORDER BY created_at DESC LIMIT 1",
                (pr_url,),
            ).fetchone()
            if not row:
                return "", 0.0, 0.0
            run_id, created_at, updated_at = row
            cost_row = conn.execute(
                "SELECT cumulative_cost_rmb FROM budget_ledger WHERE run_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            cost_rmb = float(cost_row[0]) if cost_row else 0.0
            elapsed_s = 0.0
            if created_at and updated_at:
                t_start = datetime.fromisoformat(created_at)
                t_end = datetime.fromisoformat(updated_at)
                elapsed_s = max(0.0, (t_end - t_start).total_seconds())
            return run_id, cost_rmb, elapsed_s
        finally:
            conn.close()
    except Exception:
        return "", 0.0, 0.0




def _load_dotenv(path: str) -> None:
    p = Path(path)
    if not p.exists():
        return
    with open(p) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, val = line.partition("=")
                os.environ.setdefault(key.strip(), val.strip().strip("'\""))


# ── progress persistence ──────────────────────────────────────────────────────

def _load_progress() -> dict[str, list[dict]]:
    if _PROGRESS_FILE.exists():
        with open(_PROGRESS_FILE) as f:
            return json.load(f)
    return {}


def _save_progress(progress: dict[str, list[dict]]) -> None:
    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(_PROGRESS_FILE, "w") as f:
        json.dump(progress, f, indent=2, ensure_ascii=False)


# ── adapter import ────────────────────────────────────────────────────────────

def _get_agent():
    """Import CodeReviewAgent lazily after sys.path is set up."""
    if str(_HERE) not in sys.path:
        sys.path.insert(0, str(_HERE))
    from agent_adapter import CodeReviewAgent  # noqa: PLC0415
    return CodeReviewAgent()


# ── repo filter ──────────────────────────────────────────────────────────────

def _filter_by_repo(pr_urls: list[str], repos: list[str]) -> list[str]:
    """Keep only PRs whose URL contains any of the given repo name fragments.

    Accepts either a full owner/repo slug (e.g. 'keycloak/keycloak') or just
    the repo name (e.g. 'sentry'), matched case-insensitively against the URL.
    """
    filters = [r.lower() for r in repos]

    def _matches(url: str) -> bool:
        url_lower = url.lower()
        return any(f in url_lower for f in filters)

    return [u for u in pr_urls if _matches(u)]


# ── inject into benchmark_data.json ──────────────────────────────────────────

def _get_review_ts(comments: list[dict]) -> str | None:
    """Return the created_at timestamp from the first comment that has one."""
    for c in comments:
        ts = c.get("created_at")
        if ts:
            return ts
    return None


def _inject(
    benchmark_data: dict, progress: dict[str, list[dict]], pr_urls: list[str], force: bool
) -> tuple[int, int]:
    injected = skipped = 0
    for pr_url in pr_urls:
        entry = benchmark_data.get(pr_url)
        if entry is None or pr_url not in progress:
            continue

        new_comments = progress[pr_url]
        new_ts = _get_review_ts(new_comments)

        existing_review = next(
            (r for r in entry.get("reviews", []) if r["tool"] == TOOL_NAME), None
        )
        if existing_review is not None:
            if not force:
                existing_ts = _get_review_ts(existing_review.get("review_comments", []))
                # re-inject only when the new run is strictly newer
                if new_ts and existing_ts and new_ts <= existing_ts:
                    skipped += 1
                    continue
                if not new_ts:
                    # no timestamp on new data — skip to avoid regressing
                    skipped += 1
                    continue
            entry["reviews"] = [r for r in entry["reviews"] if r["tool"] != TOOL_NAME]

        entry.setdefault("reviews", []).append({
            "tool": TOOL_NAME,
            "repo_name": None,
            "pr_url": pr_url,
            "review_comments": new_comments,
        })
        injected += 1
    return injected, skipped


# ── report generation ─────────────────────────────────────────────────────────

def _write_report(
    *,
    benchmark_dir: Path,
    pr_urls: list[str],
    progress: dict[str, list[dict]],
    stats: dict,
    eval_scores: dict | None = None,
) -> Path:
    _OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    report_path = _OUTPUT_DIR / f"eval_report_{ts}.md"

    total = len(pr_urls)
    success = stats["success"]
    skipped = stats["skipped"]
    errors = stats["errors"]
    total_comments = sum(len(progress[u]) for u in pr_urls if u in progress)
    elapsed = stats.get("elapsed_s", 0)
    total_rmb = stats.get("total_rmb", 0.0)

    langsmith_project = os.environ.get("LANGCHAIN_PROJECT", "code-review-agent-eval")
    langsmith_org_id = ""
    langsmith_project_id = ""
    if os.environ.get("LANGCHAIN_TRACING_V2", "").lower() in ("true", "1"):
        try:
            from langsmith import Client as _LSClient  # noqa: PLC0415
            _ls = _LSClient()
            _proj = _ls.read_project(project_name=langsmith_project)
            langsmith_project_id = str(_proj.id)
            langsmith_org_id = str(getattr(_proj, "tenant_id", "") or "")
        except Exception:
            pass

    lines: list[str] = [
        f"# code-review-agent 评测报告",
        f"",
        f"生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} | 工具标识：`{TOOL_NAME}`",
        f"",
        f"---",
        f"",
        f"## 批跑摘要",
        f"",
        f"| 指标 | 值 |",
        f"|---|---|",
        f"| 评测 PR 数 | {success + skipped + errors} / {total} |",
        f"| 成功 | {success} |",
        f"| 跳过（已有结果） | {skipped} |",
        f"| 失败 | {errors} |",
        f"| 生成 comments 总数 | {total_comments} |",
        f"| 总耗时 | {int(elapsed // 60)}m {int(elapsed % 60)}s |",
        f"| 平均每 PR | {elapsed / max(success + skipped, 1):.1f}s |",
        f"| 累计 LLM 费用 | {total_rmb:.3f} RMB |",
        f"",
    ]

    # ── scores section ────────────────────────────────────────────────────────
    if eval_scores and TOOL_NAME in eval_scores.get("aggregate", {}):
        m = eval_scores["aggregate"][TOOL_NAME]
        precision = m.get("precision", 0)
        recall = m.get("recall", 0)
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) > 0 else 0
        lines += [
            f"## 评分结果（来自 step3）",
            f"",
            f"| 指标 | 值 |",
            f"|---|---|",
            f"| Precision | {precision:.1%} |",
            f"| Recall | {recall:.1%} |",
            f"| F1 | {f1:.1%} |",
            f"",
        ]
        # per-repo breakdown — scoped to the PRs in this run
        pr_urls_set = set(pr_urls)
        repo_data: dict[str, dict] = {}
        for pr_url_key, tool_map in eval_scores.get("per_pr", {}).items():
            if pr_url_key not in pr_urls_set:
                continue
            if TOOL_NAME not in tool_map:
                continue
            pr_entry = tool_map[TOOL_NAME]
            repo = pr_entry.get("source_repo", pr_url_key.split("/")[4] if "/" in pr_url_key else "unknown")
            if repo not in repo_data:
                repo_data[repo] = {"tp": 0, "fp": 0, "fn": 0, "count": 0}
            rd = repo_data[repo]
            rd["tp"] += len(pr_entry.get("true_positives", []))
            rd["fp"] += len(pr_entry.get("false_positives", []))
            rd["fn"] += len(pr_entry.get("false_negatives", []))
            rd["count"] += 1

        if repo_data:
            lines += [
                f"## 分 repo 细项",
                f"",
                f"| repo | PR 数 | TP | FP | FN | Precision | Recall | F1 |",
                f"|---|---|---|---|---|---|---|---|",
            ]
            for repo, rd in sorted(repo_data.items()):
                p = rd["tp"] / (rd["tp"] + rd["fp"]) if (rd["tp"] + rd["fp"]) > 0 else 0
                r = rd["tp"] / (rd["tp"] + rd["fn"]) if (rd["tp"] + rd["fn"]) > 0 else 0
                f = 2 * p * r / (p + r) if (p + r) > 0 else 0
                lines.append(
                    f"| {repo} | {rd['count']} | {rd['tp']} | {rd['fp']} | {rd['fn']} "
                    f"| {p:.1%} | {r:.1%} | {f:.1%} |"
                )
            lines.append("")
    else:
        lines += [
            f"## 评分结果",
            f"",
            f"> 评分尚未完成。请先运行 step2 / step2_5 / step3，然后用 `--report-only` 重新生成报告。",
            f"",
        ]

    # ── batch detail table ────────────────────────────────────────────────────
    langsmith_on = os.environ.get("LANGCHAIN_TRACING_V2", "").lower() in ("true", "1")

    lines += [
        f"## 批跑明细",
        f"",
    ]
    header = "| # | PR | comments | 耗时 | 费用 | 状态 | review 报告 |"
    sep    = "|---|---|---|---|---|---|---|"
    if langsmith_on:
        header += " LangSmith |"
        sep    += "---|"
    lines += [header, sep]

    for idx, url in enumerate(pr_urls, 1):
        pr_key = url.replace("https://github.com/", "").replace("/", "_")
        pr_result_file = _OUTPUT_DIR / "pr_results" / f"{pr_key}.json"
        pr_meta: dict = {}
        if pr_result_file.exists():
            try:
                with open(pr_result_file) as _f:
                    pr_meta = json.load(_f)
            except Exception:
                pass

        if url in progress:
            n = len(progress[url])
            status = "✓"
        elif url in stats.get("failed_urls", set()):
            n = 0
            status = "✗ ERROR"
        else:
            n = 0
            status = "跳过"

        elapsed_cell = f"{pr_meta['elapsed_s']:.0f}s" if pr_meta.get("elapsed_s") else "-"
        cost_cell = f"{pr_meta['cost_rmb']:.4f}" if pr_meta.get("cost_rmb") else "-"
        rp = pr_meta.get("report_path", "")
        report_cell = f"[report]({rp})" if rp else "-"

        short_url = url.replace("https://github.com/", "")
        row = f"| {idx} | [{short_url}]({url}) | {n} | {elapsed_cell} | {cost_cell} | {status} | {report_cell} |"

        if langsmith_on:
            ls_id = pr_meta.get("langsmith_run_id", "")
            if ls_id and langsmith_org_id and langsmith_project_id:
                from urllib.parse import quote  # noqa: PLC0415
                search = quote(f'and(eq(is_root, true),eq(id, "{ls_id}"))')
                ls_url = (
                    f"https://smith.langchain.com/o/{langsmith_org_id}"
                    f"/projects/p/{langsmith_project_id}"
                    f"?runview=traces&searchModel=%7B%22filter%22%3A%22{search}%22%7D"
                )
                row += f" [trace]({ls_url}) |"
            elif ls_id:
                # fallback when org/project IDs unavailable
                ls_url = f"https://smith.langchain.com/o/runs/{ls_id}"
                row += f" [trace]({ls_url}) |"
            else:
                row += " - |"

        lines.append(row)
    lines.append("")

    # ── LangSmith section ─────────────────────────────────────────────────────
    if langsmith_on:
        proj_url = (
            f"https://smith.langchain.com/o/{langsmith_org_id}/projects/p/{langsmith_project_id}"
            if langsmith_org_id and langsmith_project_id
            else f"https://smith.langchain.com/projects/{langsmith_project}"
        )
        lines += [
            f"## LangSmith Trace",
            f"",
            f"- Project: `{langsmith_project}`",
            f"- URL: {proj_url}",
            f"",
        ]

    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


# ── step commands helper ──────────────────────────────────────────────────────

def _clear_stale_tool_cache(benchmark_dir: Path) -> None:
    """Drop this tool's cached candidates/dedup_groups/evaluations before a fresh run.

    step2/step2_5/step3 each cache per-(golden_url, tool) results and skip
    recomputation when an entry already exists. Without this, a --limit N run
    silently reuses stale entries left over from a previous full run instead
    of recomputing against this run's PR set.
    """
    model = os.environ.get("MARTIAN_MODEL", "openai/gpt-4o-mini").replace("/", "_")
    model_dir = benchmark_dir / "results" / model

    for filename in ("candidates.json", "dedup_groups.json", "evaluations.json"):
        path = model_dir / filename
        if not path.exists():
            continue
        with open(path) as f:
            data = json.load(f)
        for golden_url in list(data.keys()):
            data[golden_url].pop(TOOL_NAME, None)
        with open(path, "w") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)


def _run_next_steps(benchmark_dir: Path) -> None:
    _clear_stale_tool_cache(benchmark_dir)

    model = os.environ.get("MARTIAN_MODEL", "openai/gpt-4o-mini").replace("/", "_")
    commands = [
        ["uv", "run", "--active", "python", "-m", "code_review_benchmark.step2_extract_comments", "--tool", TOOL_NAME, "--force"],
        ["uv", "run", "--active", "python", "-m", "code_review_benchmark.step2_5_dedup_candidates", "--tool", TOOL_NAME, "--force"],
        [
            "uv", "run", "--active", "python", "-m", "code_review_benchmark.step3_judge_comments",
            "--tool", TOOL_NAME,
            "--dedup-groups", f"results/{model}/dedup_groups.json",
            "--force",
        ],
    ]
    print()
    print("─" * 60)
    print("开始运行 LLM judge 打分步骤")
    for cmd in commands:
        print(f"\n$ {' '.join(cmd)}", flush=True)
        result = subprocess.run(cmd, cwd=benchmark_dir)
        if result.returncode != 0:
            print(f"命令失败（exit {result.returncode}），终止后续步骤", file=sys.stderr)
            return
    print()
    print("─" * 60)
    print("打分完成，正在生成最终评测报告…")


# ── main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Batch-evaluate code-review-agent on Code-Review-Bench"
    )
    parser.add_argument(
        "--benchmark",
        default=str(_DEFAULT_BENCHMARK),
        help="Path to the benchmark offline/ directory",
    )
    parser.add_argument("--limit", type=int, help="Only evaluate first N PRs")
    parser.add_argument(
        "--repo",
        action="append",
        dest="repos",
        metavar="REPO",
        help="Only evaluate PRs from this repo (e.g. 'sentry', 'keycloak/keycloak'). Repeatable.",
    )
    parser.add_argument("--force", action="store_true", help="Re-run even if results exist")
    parser.add_argument("--env", default=str(_HERE / ".env"), help="Path to .env file")
    parser.add_argument("--workers", type=int, default=1, help="Number of parallel PR workers (default 1)")
    parser.add_argument(
        "--report-only",
        action="store_true",
        help="Skip batch run; regenerate report from existing progress + evaluations.json",
    )
    args = parser.parse_args()

    _load_dotenv(args.env)

    benchmark_dir = Path(args.benchmark)
    benchmark_data_path = benchmark_dir / "results" / "benchmark_data.json"

    if not benchmark_data_path.exists():
        print(f"Error: benchmark_data.json not found at {benchmark_data_path}", file=sys.stderr)
        sys.exit(1)

    with open(benchmark_data_path) as f:
        benchmark_data: dict = json.load(f)

    pr_urls = list(benchmark_data.keys())
    if args.repos:
        pr_urls = _filter_by_repo(pr_urls, args.repos)
        print(f"代码库过滤 {args.repos} → {len(pr_urls)} 个 PR")
    if args.limit:
        pr_urls = pr_urls[: args.limit]

    progress = _load_progress()

    # ── report-only mode ──────────────────────────────────────────────────────
    if args.report_only:
        eval_scores = _load_eval_scores(benchmark_dir, pr_urls)
        # report-only: can't recover wall-clock time; leave at 0
        stats = {"success": len([u for u in pr_urls if u in progress]), "skipped": 0, "errors": 0, "elapsed_s": 0, "total_rmb": 0.0}
        report_path = _write_report(
            benchmark_dir=benchmark_dir,
            pr_urls=pr_urls,
            progress=progress,
            stats=stats,
            eval_scores=eval_scores,
        )
        print(f"报告已生成：{report_path}")
        return

    # ── batch run ─────────────────────────────────────────────────────────────
    total = len(pr_urls)
    success = skipped_agent = errors = 0
    total_rmb = 0.0
    total_elapsed_s = 0.0
    failed_urls: set[str] = set()

    print(f"开始批跑 {total} 个 PR | 工具：{TOOL_NAME} | 并发：{args.workers}")
    print(f"Benchmark: {benchmark_data_path}")
    print()

    _progress_lock = threading.Lock()
    _print_lock = threading.Lock()
    _counter_lock = threading.Lock()
    _abort = threading.Event()
    _in_flight: set[str] = set()  # PR URLs currently being processed by a worker

    def _run_one(idx: int, pr_url: str) -> None:
        nonlocal success, skipped_agent, errors, total_rmb, total_elapsed_s
        entry = benchmark_data[pr_url]
        pr_title = entry.get("pr_title", "")
        short = pr_url.replace("https://github.com/", "")

        with _progress_lock:
            already_done = (pr_url in progress and not args.force) or pr_url in _in_flight
            if not already_done:
                _in_flight.add(pr_url)

        if already_done:
            n = len(progress[pr_url])
            db_run_id, cost_rmb, elapsed_s = _get_db_stats_for_pr(pr_url)
            with _counter_lock:
                total_rmb += cost_rmb
                total_elapsed_s += elapsed_s
                skipped_agent += 1
            with _print_lock:
                run_id_tag = f" | run_id={db_run_id}" if db_run_id else ""
                if not db_run_id:
                    print(f"  [WARN] DB 中未找到 {short} 的完整记录，cost/elapsed 以 0.0 计", flush=True)
                print(f"[{idx}/{total}] SKIP {short} ({n} comments, {elapsed_s:.1f}s, {cost_rmb:.4f} RMB{run_id_tag})", flush=True)
            return

        with _print_lock:
            print(f"[{idx}/{total}] {short}", flush=True)
            print(f"  {pr_title[:70]}", flush=True)

        t0 = time.time()
        try:
            # each thread gets its own agent instance to avoid shared state
            thr_agent = _get_agent()
            from agent_adapter import PRContext  # noqa: PLC0415
            result = thr_agent.review(PRContext(pr_url=pr_url, pr_title=pr_title, files=[]))

            review_comments = [
                {"path": c.path, "line": c.line, "body": c.body, "created_at": result.run_finished_at or None}
                for c in result.comments
                if c.body.strip() and c.body.strip() not in _SENTINEL_BODIES
            ]
            with _progress_lock:
                # Re-read shared dict inside lock to avoid overwriting concurrent writes
                progress[pr_url] = review_comments
                _save_progress(dict(progress))

            # write per-PR result file
            pr_key = pr_url.replace("https://github.com/", "").replace("/", "_")
            pr_result_path = (_OUTPUT_DIR / "pr_results" / f"{pr_key}.json")
            pr_result_path.parent.mkdir(parents=True, exist_ok=True)
            pr_result_path.write_text(
                json.dumps({
                    "pr_url": pr_url,
                    "run_id": result.run_id,
                    "thread_id": result.thread_id,
                    "langsmith_run_id": result.langsmith_run_id,
                    "cost_rmb": result.cost_rmb,
                    "elapsed_s": result.elapsed_s,
                    "elapsed_source": result.elapsed_source,
                    "report_path": result.report_path,
                    "comment_count": len(review_comments),
                    "comments": review_comments,
                }, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

            n = len(review_comments)
            elapsed_src = getattr(result, "elapsed_source", "db")
            pr_elapsed = result.elapsed_s if result.elapsed_s > 0 else (time.time() - t0)
            if result.elapsed_s <= 0:
                elapsed_src = "wall-clock"
            with _counter_lock:
                total_rmb += result.cost_rmb
                total_elapsed_s += pr_elapsed
                success += 1
            with _print_lock:
                run_id_tag = f" | run_id={result.run_id}" if result.run_id else ""
                report_tag = f"\n  → report: {result.report_path}" if result.report_path else ""
                print(
                    f"  ✓ {n} comments | {pr_elapsed:.1f}s ({elapsed_src}) | "
                    f"{result.cost_rmb:.4f} RMB{run_id_tag}{report_tag}",
                    flush=True,
                )

        except KeyboardInterrupt:
            _abort.set()
        except Exception as e:
            elapsed = time.time() - t0
            with _print_lock:
                print(f"  ✗ ERROR ({elapsed:.1f}s): {e}", file=sys.stderr, flush=True)
            with _counter_lock:
                errors += 1
                failed_urls.add(pr_url)
        finally:
            with _progress_lock:
                _in_flight.discard(pr_url)

    if args.workers <= 1:
        try:
            for idx, pr_url in enumerate(pr_urls, 1):
                if _abort.is_set():
                    print("\n中断 — 进度已保存", flush=True)
                    break
                _run_one(idx, pr_url)
        except KeyboardInterrupt:
            print("\n中断 — 进度已保存", flush=True)
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: PLC0415
        try:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = {pool.submit(_run_one, idx, url): url for idx, url in enumerate(pr_urls, 1)}
                for fut in as_completed(futures):
                    if _abort.is_set():
                        pool.shutdown(wait=False, cancel_futures=True)
                        print("\n中断 — 进度已保存", flush=True)
                        break
                    fut.result()  # re-raise unexpected exceptions
        except KeyboardInterrupt:
            print("\n中断 — 进度已保存", flush=True)

    elapsed_total = total_elapsed_s
    total_comments = sum(len(v) for v in progress.values())

    print()
    print("─" * 60)
    print(
        f"批跑完成: {success} 成功 / {skipped_agent} 跳过 / {errors} 失败 | "
        f"总耗时 {int(elapsed_total // 60)}m{int(elapsed_total % 60)}s | "
        f"累计 comments {total_comments}"
    )

    # ── inject into benchmark_data.json ──────────────────────────────────────
    injected, inj_skipped = _inject(benchmark_data, progress, pr_urls, args.force)
    with open(benchmark_data_path, "w") as f:
        json.dump(benchmark_data, f, indent=2, ensure_ascii=False)
    print(f"已注入 benchmark_data.json: {injected} 条, {inj_skipped} 条跳过")

    stats = {
        "success": success,
        "skipped": skipped_agent,
        "errors": errors,
        "elapsed_s": elapsed_total,
        "total_rmb": total_rmb,
        "failed_urls": failed_urls,
    }

    _run_next_steps(benchmark_dir)

    # ── generate final report with scores ────────────────────────────────────
    eval_scores = _load_eval_scores(benchmark_dir, pr_urls)
    report_path = _write_report(
        benchmark_dir=benchmark_dir,
        pr_urls=pr_urls,
        progress=progress,
        stats=stats,
        eval_scores=eval_scores,
    )
    print(f"{'最终报告（含评分）' if eval_scores else '批跑报告（评分未完成）'}: {report_path}")


def _load_eval_scores(benchmark_dir: Path, pr_urls: list[str] | None = None) -> dict | None:
    """Try to load evaluations.json from the benchmark model dir.

    If pr_urls is provided, aggregate metrics are scoped to those PRs only.
    """
    model = os.environ.get("MARTIAN_MODEL", "openai/gpt-4o-mini").replace("/", "_")
    eval_path = benchmark_dir / "results" / model / "evaluations.json"
    if not eval_path.exists():
        return None
    with open(eval_path) as f:
        raw: dict = json.load(f)

    pr_filter: set[str] | None = set(pr_urls) if pr_urls else None

    # Build aggregate metrics across all PRs for our tool
    agg: dict[str, dict] = {}
    per_pr: dict[str, dict] = {}

    for pr_url, tool_map in raw.items():
        if TOOL_NAME not in tool_map:
            continue
        ev = tool_map[TOOL_NAME]
        per_pr.setdefault(pr_url, {})[TOOL_NAME] = ev
        # skip PRs outside the current run scope when aggregating
        if pr_filter is not None and pr_url not in pr_filter:
            continue
        if ev.get("skipped"):
            continue
        if TOOL_NAME not in agg:
            agg[TOOL_NAME] = {"tp": 0, "candidates": 0, "golden": 0, "count": 0, "errors": 0}
        a = agg[TOOL_NAME]
        a["tp"] += len(ev.get("true_positives", []))
        a["candidates"] += len(ev.get("true_positives", [])) + len(ev.get("false_positives", []))
        a["golden"] += len(ev.get("true_positives", [])) + len(ev.get("false_negatives", []))
        a["count"] += 1
        if ev.get("errors"):
            a["errors"] += len(ev["errors"])

    for _, a in agg.items():
        precision = a["tp"] / a["candidates"] if a["candidates"] > 0 else 0.0
        recall = a["tp"] / a["golden"] if a["golden"] > 0 else 0.0
        a["precision"] = precision
        a["recall"] = recall

    return {"aggregate": agg, "per_pr": per_pr}


if __name__ == "__main__":
    main()
