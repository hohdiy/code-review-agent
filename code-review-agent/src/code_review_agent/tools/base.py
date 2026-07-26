from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class ToolFinding:
    line_number: Optional[int]
    severity: str          # critical | warning | info
    message: str
    evidence: str = ""


@dataclass
class ToolResult:
    tool_name: str
    filename: str
    findings: list[ToolFinding] = field(default_factory=list)
    error: Optional[str] = None

    def to_summary(self) -> str:
        if self.error:
            return f"[{self.tool_name}] error: {self.error}"
        if not self.findings:
            return f"[{self.tool_name}] 0 findings"
        lines = [f"[{self.tool_name}] {len(self.findings)} finding(s):"]
        for f in self.findings[:5]:
            lines.append(f"  line {f.line_number}: [{f.severity}] {f.message}")
        return "\n".join(lines)


@dataclass
class ToolSpec:
    name: str
    description: str
    file_extensions: list[str]
    func: Any  # callable
