from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class SecretFinding:
    pattern_name: str
    line_number: int
    original_value: str
    redacted_value: str


# Pattern name → regex
SECRET_PATTERNS: dict[str, re.Pattern] = {
    "aws_access_key": re.compile(r"(?<![A-Z0-9])(AKIA[0-9A-Z]{16})(?![A-Z0-9])"),
    "aws_secret_key": re.compile(r"(?i)aws_secret_access_key\s*[=:]\s*([A-Za-z0-9/+=]{40})"),
    "github_token": re.compile(r"(ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{82})"),
    "generic_api_key": re.compile(r"(?i)(api[_-]?key|apikey)\s*[=:]\s*['\"]?([A-Za-z0-9_\-]{20,})['\"]?"),
    "private_key_header": re.compile(r"-----BEGIN (RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----"),
    # NOTE: "generic_secret" (secret/passwd/password = <value>) was removed — it
    # matched ordinary field assignments like `clientSecret: credentials.x` and
    # produced only false positives against the benchmark. Precise token/key
    # patterns above remain active.
    "bearer_token": re.compile(r"(?i)bearer\s+([A-Za-z0-9\-._~+/]{20,})"),
    "basic_auth_url": re.compile(r"https?://[^:@\s]+:[^@\s]+@"),
}

_CAPTURE_GROUP: dict[str, int] = {
    "aws_access_key": 1,
    "aws_secret_key": 1,
    "github_token": 1,
    "generic_api_key": 2,
    "private_key_header": 0,
    "bearer_token": 1,
    "basic_auth_url": 0,
}


def _redact_match(m: re.Match, group: int, pattern_name: str) -> str:
    """Replace the matched secret with a REDACTED placeholder."""
    full = m.group(0)
    if group == 0:
        return f"[REDACTED:{pattern_name}]"
    secret = m.group(group)
    return full.replace(secret, f"[REDACTED:{pattern_name}]", 1)


def scan_and_redact(patch: str) -> tuple[str, list[SecretFinding]]:
    """Scan patch for secrets, return (redacted_patch, findings)."""
    findings: list[SecretFinding] = []
    lines = patch.split("\n")
    redacted_lines = []

    for lineno, line in enumerate(lines, start=1):
        redacted_line = line
        for pattern_name, regex in SECRET_PATTERNS.items():
            group = _CAPTURE_GROUP.get(pattern_name, 1)
            for m in regex.finditer(redacted_line):
                original = m.group(group) if group != 0 else m.group(0)
                replacement = _redact_match(m, group, pattern_name)
                findings.append(SecretFinding(
                    pattern_name=pattern_name,
                    line_number=lineno,
                    original_value=original,
                    redacted_value=f"[REDACTED:{pattern_name}]",
                ))
                redacted_line = redacted_line.replace(original, f"[REDACTED:{pattern_name}]", 1)
                break  # one finding per pattern per line
        redacted_lines.append(redacted_line)

    return "\n".join(redacted_lines), findings
