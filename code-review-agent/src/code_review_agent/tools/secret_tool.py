from __future__ import annotations

from ..models import FileDiff
from ..secret_scanner import scan_and_redact
from ..tool_registry import register_tool
from .base import ToolFinding, ToolResult


@register_tool(
    name="secret_tool",
    description="Scan diff for secrets and credentials",
    file_extensions=["*"],
)
def run_secret_scan(file_diff: FileDiff) -> ToolResult:
    """Run secret scanning on a file diff and return findings."""
    _, findings = scan_and_redact(file_diff.patch or "")
    tool_findings = [
        ToolFinding(
            line_number=f.line_number,
            severity="critical",
            message=f"Secret detected: {f.pattern_name}",
            evidence=f.redacted_value,
        )
        for f in findings
    ]
    return ToolResult(
        tool_name="secret_tool",
        filename=file_diff.filename,
        findings=tool_findings,
    )
