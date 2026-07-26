from __future__ import annotations

import pytest

from code_review_agent.secret_scanner import scan_and_redact


def test_aws_key_detected():
    patch = "+  key = 'AKIAIOSFODNN7EXAMPLE'\n"
    redacted, findings = scan_and_redact(patch)
    assert findings
    assert findings[0].pattern_name == "aws_access_key"
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert "[REDACTED:aws_access_key]" in redacted


def test_github_token_detected():
    patch = "+  token = 'ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij'\n"
    redacted, findings = scan_and_redact(patch)
    assert any(f.pattern_name == "github_token" for f in findings)


def test_no_false_positive_on_clean_patch():
    patch = """+def hello():
+    return "world"
"""
    redacted, findings = scan_and_redact(patch)
    assert findings == []
    assert redacted == patch


def test_generic_password_no_longer_flagged():
    """The generic_secret rule (secret/password = <value>) was removed: it fired
    on ordinary field assignments and produced only false positives against the
    benchmark. Plain `password = '...'` should NOT be reported anymore."""
    patch = "+  password = 'mysecretpassword123'\n"
    redacted, findings = scan_and_redact(patch)
    assert findings == []
    assert redacted == patch


def test_private_key_header():
    patch = "+-----BEGIN RSA PRIVATE KEY-----\n"
    redacted, findings = scan_and_redact(patch)
    assert any(f.pattern_name == "private_key_header" for f in findings)


def test_multiline_patch_line_numbers():
    patch = "+line1 = 'safe'\n+key = 'AKIAIOSFODNN7EXAMPLE'\n+line3 = 'safe'\n"
    _, findings = scan_and_redact(patch)
    assert findings
    assert findings[0].line_number == 2
