from __future__ import annotations

import re
from typing import Optional

from ..models import FileDiff
from ..tool_registry import register_tool
from .base import ToolFinding, ToolResult


# Patterns that suggest risky code constructs, grouped by language
_RISK_PATTERNS: list[tuple[str, str, str]] = [
    # ── Python ──────────────────────────────────────────────────────────────
    (r"cursor\.execute\(f['\"]", "critical", "[Python] SQL injection via f-string in cursor.execute()"),
    (r"os\.system\(", "critical", "[Python] os.system() allows shell injection; prefer subprocess with list args"),
    (r"subprocess\.call\(.+shell=True", "warning", "[Python] subprocess with shell=True is risky"),
    (r"pickle\.loads?\(", "warning", "[Python] pickle.loads() is unsafe with untrusted data"),
    (r"hashlib\.md5\(|hashlib\.sha1\(", "warning", "[Python] MD5/SHA1 are weak; prefer SHA-256+"),
    (r"yaml\.load\([^,)]+\)", "warning", "[Python] yaml.load() without Loader is unsafe; use yaml.safe_load()"),
    (r"__import__\(", "warning", "[Python] Dynamic __import__() may load arbitrary modules"),

    # ── Go ──────────────────────────────────────────────────────────────────
    (r'exec\.Command\([^)]*\+[^)]*\)', "critical", "[Go] exec.Command with string concatenation risks command injection"),
    (r'\.Exec\(fmt\.Sprintf', "critical", "[Go] SQL injection via fmt.Sprintf in database Exec()"),
    (r'"crypto/md5"|"crypto/sha1"', "warning", "[Go] crypto/md5 or crypto/sha1 are weak; prefer crypto/sha256+"),
    (r'math/rand\.', "warning", "[Go] math/rand is not cryptographically secure; use crypto/rand for secrets"),
    (r'unsafe\.Pointer', "warning", "[Go] unsafe.Pointer bypasses type safety"),

    # ── Java ─────────────────────────────────────────────────────────────────
    (r'Runtime\.getRuntime\(\)\.exec\(', "critical", "[Java] Runtime.exec() risks command injection"),
    (r'Statement.*\.execute\([^)]*\+[^)]*\)', "critical", "[Java] SQL Statement.execute() with string concatenation risks SQL injection"),
    (r'MessageDigest\.getInstance\("MD5|SHA-1"\)', "warning", "[Java] MD5/SHA-1 are weak hash algorithms; prefer SHA-256+"),
    (r'ObjectInputStream\b', "critical", "[Java] ObjectInputStream.readObject() is unsafe with untrusted data"),
    (r'new\s+Random\(\)', "warning", "[Java] java.util.Random is not cryptographically secure; use SecureRandom"),

    # ── TypeScript / JavaScript ──────────────────────────────────────────────
    (r'child_process\.(exec|execSync)\(', "critical", "[JS/TS] child_process.exec() risks command injection"),
    (r'dangerouslySetInnerHTML', "warning", "[React/TS] dangerouslySetInnerHTML risks XSS"),
    (r'document\.write\(', "warning", "[JS] document.write() risks DOM-based XSS"),
    (r'\.innerHTML\s*=', "warning", "[JS/TS] innerHTML assignment risks XSS; use textContent or DOM APIs"),
    (r'localStorage\.setItem\([^,]+,\s*[^)]*(?:token|password|secret)', "warning", "[JS/TS] Storing sensitive data in localStorage is risky"),

    # ── Ruby ─────────────────────────────────────────────────────────────────
    (r'`[^`]*#\{', "critical", "[Ruby] Shell backtick with string interpolation risks command injection"),
    (r'system\([^)]*#\{', "critical", "[Ruby] system() with string interpolation risks command injection"),
    (r'%x\{[^}]*#\{', "critical", "[Ruby] %x{} with string interpolation risks command injection"),
    (r'Marshal\.load\(', "critical", "[Ruby] Marshal.load() is unsafe with untrusted data"),
    (r'(instance_eval|class_eval|module_eval)\s*\(', "warning", "[Ruby] *_eval with dynamic input risks code injection"),
    (r'Digest::MD5|Digest::SHA1\b', "warning", "[Ruby] MD5/SHA1 are weak; prefer Digest::SHA256+"),
    (r'\.send\(\s*params\[', "critical", "[Ruby] Dynamic send() with user params risks remote code execution"),

    # ── Language-agnostic — placed last so language-specific patterns take priority ──
    (r"eval\(", "warning", "[Python/JS/Ruby] eval() is dangerous with untrusted input"),
    (r"exec\(", "warning", "[Python] exec() is dangerous with untrusted input"),
    (r"TODO|FIXME|HACK|XXX", "info", "Code marker found"),
    (r"password\s*=\s*['\"][^'\"]{3,}", "critical", "Hardcoded password literal"),
    (r"secret\s*=\s*['\"][^'\"]{3,}", "critical", "Hardcoded secret literal"),
]


@register_tool(
    name="diff_analyzer",
    description="Parse diff hunks and extract structured findings",
    file_extensions=["*"],
)
def analyze_diff(file_diff: FileDiff) -> ToolResult:
    patch = file_diff.patch or ""
    findings: list[ToolFinding] = []
    lines = patch.split("\n")
    new_lineno = 0

    for raw_line in lines:
        if raw_line.startswith("@@"):
            m = re.search(r"\+(\d+)", raw_line)
            new_lineno = int(m.group(1)) if m else new_lineno
            continue

        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            code = raw_line[1:]
            new_lineno += 1
            for pattern, severity, message in _RISK_PATTERNS:
                if re.search(pattern, code, re.IGNORECASE):
                    findings.append(ToolFinding(
                        line_number=new_lineno,
                        severity=severity,
                        message=message,
                        evidence=code.strip()[:200],
                    ))
                    break  # one finding per line
        elif raw_line.startswith(" "):
            new_lineno += 1
        elif raw_line.startswith("-"):
            pass  # deleted line, no new line number

    return ToolResult(
        tool_name="diff_analyzer",
        filename=file_diff.filename,
        findings=findings,
    )

