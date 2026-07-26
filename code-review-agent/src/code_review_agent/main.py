from __future__ import annotations

import sys

# Load .env from current directory before anything else
from dotenv import load_dotenv
load_dotenv()

import click
from rich.console import Console
from rich.table import Table

from .agent import run_review
from .config import load_config
from .db import DB
from .llm_client import LLMFatalError

import httpx

console = Console()

_NODE_LABELS: dict[str, str] = {
    "fetch_pr":      "拉取 PR 信息",
    "scan_secrets":  "安全扫描",
    "build_context": "构建代码上下文",
    "run_tools":     "静态分析工具",
    "llm_review":    "LLM Review",
    "reflect_review": "Reflect & 去重",
    "render_report": "生成报告",
}


@click.group(invoke_without_command=True)
@click.pass_context
@click.option("--pr-url", default="", help="GitHub PR URL to review")
@click.option("--config", "config_path", default="config.yaml", show_default=True, help="Path to config.yaml")
@click.option("--budget", default=None, type=float, help="Override budget (RMB)")
@click.option("--resume", "resume_id", default=None, help="Resume run by thread_id")
@click.option("--resume-latest", is_flag=True, default=False, help="Resume latest incomplete run")
@click.option("--output", default=None, help="Override report output path")
def cli(ctx: click.Context, pr_url: str, config_path: str, budget: float | None,
        resume_id: str | None, resume_latest: bool, output: str | None) -> None:
    """Code Review Agent — powered by LangGraph + DeepSeek."""
    if ctx.invoked_subcommand is not None:
        return

    cfg = load_config(config_path)

    if budget is not None:
        cfg.budget.total_rmb = budget
    if output:
        cfg.output.report_path = output

    thread_id = None
    resume = False

    if resume_id:
        thread_id = resume_id
        resume = True
    elif resume_latest:
        db = DB(cfg.output.db_path)
        run = db.get_latest_incomplete_run()
        db.close()
        if not run:
            console.print("[red]No incomplete or failed runs found.[/red]")
            sys.exit(1)
        thread_id = run["run_id"]
        resume = True
        console.print(f"[cyan]Resuming run {thread_id}[/cyan]")

    if not pr_url and not resume:
        console.print("[red]--pr-url is required (or use --resume / --resume-latest)[/red]")
        sys.exit(1)

    if resume and not pr_url:
        db = DB(cfg.output.db_path)
        run = db.get_run(thread_id)
        db.close()
        if run:
            pr_url = run["pr_url"]

    console.print(f"[bold green]Starting review:[/bold green] {pr_url}")
    console.print(f"  Config: {config_path} | Budget: {cfg.budget.total_rmb} RMB")
    console.print("")

    def on_run_id(run_id: str, langsmith_run_id: str | None) -> None:
        console.print(f"  [cyan]Run ID:[/cyan]      {run_id}  (用于断点续跑: --resume {run_id})")
        if langsmith_run_id:
            console.print(f"  [cyan]LangSmith:[/cyan]   run_id={langsmith_run_id}")
        console.print("")

    def on_node_done(node_name: str, elapsed_ms: int) -> None:
        label = _NODE_LABELS.get(node_name, node_name)
        console.print(f"  [green]✓[/green] {label:<20} ({elapsed_ms / 1000:.1f}s)")

    try:
        _, report_path, summary_path, skip_warnings = run_review(
            pr_url=pr_url, config=cfg, thread_id=thread_id, resume=resume,
            on_node_done=on_node_done, on_run_id=on_run_id,
        )
        console.print("")
        console.print(f"[bold green]✓ Review complete[/bold green]")
        console.print(f"  Report:      {report_path}")
        if summary_path:
            console.print(f"  Summary:     {summary_path}")
        for w in skip_warnings:
            console.print(f"  [yellow]⚠ {w}[/yellow]")
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        sys.exit(1)
    except LLMFatalError as e:
        console.print(f"[red]LLM fatal error: {e}[/red]")
        sys.exit(1)
    except httpx.RequestError as e:
        console.print(f"[red]Network error: {e}[/red]")
        sys.exit(1)
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        raise


@cli.command("list-runs")
@click.option("--config", "config_path", default="config.yaml", show_default=True)
@click.option("--limit", default=20, show_default=True)
def list_runs(config_path: str, limit: int) -> None:
    """List recent review runs."""
    cfg = load_config(config_path)
    db = DB(cfg.output.db_path)
    rows = db._conn.execute(
        "SELECT run_id, pr_url, status, resume_count, created_at FROM runs "
        "ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    db.close()

    table = Table(title="Recent Runs")
    table.add_column("Run ID", style="cyan")
    table.add_column("PR URL")
    table.add_column("Status", style="bold")
    table.add_column("Resumes", justify="right")
    table.add_column("Created At")

    for row in rows:
        status_color = {"complete": "green", "incomplete": "yellow", "failed": "red"}.get(row[2], "white")
        table.add_row(row[0], row[1], f"[{status_color}]{row[2]}[/{status_color}]", str(row[3]), row[4])

    console.print(table)
