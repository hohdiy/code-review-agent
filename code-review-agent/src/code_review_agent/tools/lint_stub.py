from __future__ import annotations

from ..models import FileDiff
from ..tool_registry import register_tool
from .base import ToolResult


@register_tool(
    name="lint_stub",
    description="Lint stub (Phase 2)",
    file_extensions=["*.py", "*.js", "*.ts"],
)
def run_lint(file_diff: FileDiff) -> ToolResult:
    """Lint stub — Phase 2 placeholder."""
    return ToolResult(tool_name="lint_stub", filename=file_diff.filename, findings=[])
