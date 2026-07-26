from __future__ import annotations

from ..models import FileDiff
from ..tool_registry import register_tool
from .base import ToolResult


@register_tool(
    name="sast_stub",
    description="SAST stub (Phase 2)",
    file_extensions=["*.py", "*.js", "*.ts"],
)
def run_sast(file_diff: FileDiff) -> ToolResult:
    """SAST stub — Phase 2 placeholder."""
    return ToolResult(tool_name="sast_stub", filename=file_diff.filename, findings=[])
