from __future__ import annotations

import pytest

from code_review_agent.confidence import score_comment


SAMPLE_DIFF = """\
@@ -10,6 +10,8 @@
 def login(username, password):
+    cursor.execute(f"SELECT * FROM users WHERE name={username}")
+    result = os.system(cmd)
     return result
"""


def test_full_score_all_criteria():
    result = score_comment(
        filename="auth.py",
        line_number=11,  # the cursor.execute line
        evidence_quote='cursor.execute(f"SELECT * FROM users WHERE name={username}")',
        diff_patch=SAMPLE_DIFF,
        tool_findings_lines=[11],
    )
    # base(0.3) + line verified(0.3) + verbatim(0.2) + tool(0.3) = 1.0 (capped)
    assert result.score >= 0.8
    assert result.classification == "HIGH"


def test_base_only_score():
    result = score_comment(
        filename="other.py",
        line_number=999,
        evidence_quote="nonexistent_snippet",
        diff_patch=SAMPLE_DIFF,
        tool_findings_lines=[],
    )
    assert result.score == pytest.approx(0.3, abs=0.01)
    assert result.classification == "REFERENCE"


def test_line_verified_adds_score():
    result = score_comment(
        filename="auth.py",
        line_number=11,
        evidence_quote="",
        diff_patch=SAMPLE_DIFF,
        tool_findings_lines=[],
    )
    assert result.score >= 0.6
    assert "line 11 verified" in result.evidence


def test_verbatim_quote_adds_score():
    result = score_comment(
        filename="auth.py",
        line_number=None,
        evidence_quote="os.system(cmd)",
        diff_patch=SAMPLE_DIFF,
        tool_findings_lines=[],
    )
    assert result.score >= 0.5
    assert "verbatim" in result.evidence


def test_score_capped_at_1():
    result = score_comment(
        filename="auth.py",
        line_number=11,
        evidence_quote='cursor.execute(f"SELECT * FROM users WHERE name={username}")',
        diff_patch=SAMPLE_DIFF,
        tool_findings_lines=[11, 12],
    )
    assert result.score <= 1.0
