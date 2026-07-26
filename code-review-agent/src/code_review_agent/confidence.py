from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class ConfidenceResult:
    score: float
    classification: str   # HIGH | REFERENCE
    evidence: str


def score_comment(
    filename: str,
    line_number: Optional[int],
    evidence_quote: str,
    diff_patch: str,
    tool_findings_lines: list[int],
) -> ConfidenceResult:
    """
    Deterministic confidence scoring — no additional LLM calls.

    Scoring rules:
    +0.3  base score
    +0.3  line number appears in diff added lines
    +0.2  evidence_quote found verbatim in diff
    +0.3  aligns with a tool finding on same line or same pattern
    """
    score = 0.3
    reasons: list[str] = ["base"]

    diff_lines = diff_patch.split("\n")
    added_line_numbers: set[int] = set()
    current_new_lineno = 0

    import re
    for raw_line in diff_lines:
        if raw_line.startswith("@@"):
            m = re.search(r"\+(\d+)", raw_line)
            current_new_lineno = int(m.group(1)) if m else current_new_lineno
        elif raw_line.startswith("+") and not raw_line.startswith("+++"):
            added_line_numbers.add(current_new_lineno)
            current_new_lineno += 1
        elif raw_line.startswith(" "):
            current_new_lineno += 1

    if line_number and line_number in added_line_numbers:
        score += 0.3
        reasons.append(f"line {line_number} verified in diff")

    if evidence_quote and evidence_quote.strip() and evidence_quote.strip() in diff_patch:
        score += 0.2
        reasons.append("verbatim quote found")

    if line_number and line_number in tool_findings_lines:
        score += 0.3
        reasons.append(f"corroborated by tool finding at line {line_number}")

    score = min(score, 1.0)
    classification = "HIGH" if score >= 0.8 else "REFERENCE"

    return ConfidenceResult(
        score=round(score, 2),
        classification=classification,
        evidence="; ".join(reasons),
    )
