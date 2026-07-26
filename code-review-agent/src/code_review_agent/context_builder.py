from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

from .models import FileDiff

RE_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@[ ]?(.*)")


# ---------------------------------------------------------------------------
# Token counting + multi-file chunking (v2 parity)
# ---------------------------------------------------------------------------

_ENCODER = None


def count_tokens(text: str) -> int:
    """Approximate token count via tiktoken (o200k_base). Falls back to a
    char/4 heuristic if tiktoken is unavailable."""
    global _ENCODER
    if _ENCODER is None:
        try:
            import tiktoken
            _ENCODER = tiktoken.get_encoding("o200k_base")
        except Exception:
            _ENCODER = False
    if _ENCODER is False:
        return max(1, len(text) // 4)
    return len(_ENCODER.encode(text, disallowed_special=()))


def chunk_by_tokens(
    items: list[tuple[int, str]],
    max_chunk_tokens: int,
    max_calls: int,
) -> tuple[list[list[int]], list[int]]:
    """Greedy token-aware bin-packing over (file_id, slim_text) pairs, preserving
    order. Returns (chunks_of_file_ids, overflow_file_ids).

    A single item larger than max_chunk_tokens still gets its own chunk (never
    silently dropped) as long as the max_calls budget allows.
    """
    chunks: list[list[int]] = []
    current: list[int] = []
    current_tokens = 0
    overflow: list[int] = []

    for file_id, text in items:
        tokens = count_tokens(text)
        if current and current_tokens + tokens > max_chunk_tokens:
            chunks.append(current)
            current, current_tokens = [], 0
        if len(chunks) >= max_calls:
            overflow.append(file_id)
            continue
        current.append(file_id)
        current_tokens += tokens

    if current and len(chunks) < max_calls:
        chunks.append(current)
    elif current:
        overflow.extend(current)
    return chunks, overflow


# language-agnostic "enclosing scope" header for dynamic context alignment
RE_FUNC_HEADER = re.compile(
    r"^\s*(def |class |func |function |fn |sub |module |it\(|describe\(|"
    r"(public|private|protected|internal|static|final|async|export|override)\b.*[({]|"
    r"[A-Za-z_][\w<>\[\], .*&]*\s+[A-Za-z_]\w*\s*\(.*)"
)


# ---------------------------------------------------------------------------
# tree-sitter language map: ext -> (module_attr, func_node_types)
# ---------------------------------------------------------------------------

_LANG_MAP: dict[str, tuple[str, list[str]]] = {
    ".py":   ("tree_sitter_python",     ["function_definition"]),
    ".go":   ("tree_sitter_go",         ["function_declaration", "method_declaration"]),
    ".java": ("tree_sitter_java",       ["method_declaration", "constructor_declaration"]),
    ".ts":   ("tree_sitter_typescript", ["function_declaration", "method_definition", "arrow_function"]),
    ".tsx":  ("tree_sitter_typescript", ["function_declaration", "method_definition", "arrow_function"]),
    ".js":   ("tree_sitter_javascript", ["function_declaration", "method_definition", "arrow_function"]),
    ".jsx":  ("tree_sitter_javascript", ["function_declaration", "method_definition", "arrow_function"]),
    ".rb":   ("tree_sitter_ruby",       ["method", "singleton_method"]),
}

_ts_lang_cache: dict[str, object] = {}


def _get_ts_language(module_attr: str):
    """Import and cache tree-sitter Language object; return None on failure."""
    if module_attr in _ts_lang_cache:
        return _ts_lang_cache[module_attr]
    try:
        import importlib
        mod = importlib.import_module(module_attr)
        from tree_sitter import Language
        if hasattr(mod, "language"):
            lang = Language(mod.language())
        elif hasattr(mod, "LANGUAGE"):
            lang = Language(mod.LANGUAGE)
        else:
            lang = None
        _ts_lang_cache[module_attr] = lang
        return lang
    except Exception:
        _ts_lang_cache[module_attr] = None
        return None


def _detect_function_ts(
    source: str,
    target_lineno: int,  # 1-based
    lang,
    func_node_types: list[str],
) -> Optional[str]:
    """Return innermost function name in source containing target_lineno (tree-sitter)."""
    name, _span = _detect_function_ts_span(source, target_lineno, lang, func_node_types)
    return name


def _detect_function_ts_span(
    source: str,
    target_lineno: int,  # 1-based
    lang,
    func_node_types: list[str],
) -> tuple[Optional[str], Optional[tuple[int, int]]]:
    """Return (innermost function name, (start_line, end_line)) for the smallest
    function node containing target_lineno. Lines are 1-based, inclusive.
    Returns (None, None) on any failure."""
    try:
        from tree_sitter import Parser
        parser = Parser(lang)
        tree = parser.parse(source.encode("utf-8", errors="replace"))
    except Exception:
        return None, None

    target_row = target_lineno - 1
    best_name: Optional[str] = None
    best_span: Optional[tuple[int, int]] = None
    best_size = float("inf")

    def walk(node):
        nonlocal best_name, best_span, best_size
        if node.start_point[0] <= target_row <= node.end_point[0] and node.type in func_node_types:
            size = node.end_point[0] - node.start_point[0]
            if size < best_size:
                name_node = node.child_by_field_name("name")
                best_span = (node.start_point[0] + 1, node.end_point[0] + 1)
                best_size = size
                if name_node:
                    best_name = name_node.text.decode("utf-8", errors="replace")
        for child in node.children:
            walk(child)

    walk(tree.root_node)
    return best_name, best_span


# ---------------------------------------------------------------------------
# Regex fallback
# ---------------------------------------------------------------------------

_FUNC_PATTERNS = [
    re.compile(r"^(async\s+)?def\s+(\w+)\s*\("),
    re.compile(r"^(public|private|protected|static|\s)*(async\s+)?\w[\w<>\[\]]*\s+(\w+)\s*\("),
    re.compile(r"^(export\s+)?(async\s+)?function\s+(\w+)\s*\("),
    re.compile(r"^(export\s+)?const\s+(\w+)\s*=\s*(async\s+)?\("),
    re.compile(r"^func\s+(\w+)\s*\("),
    re.compile(r"^\s*def\s+(\w+)"),  # Ruby
]


def _detect_function_regex(lines: list[str], target_lineno: int, window: int = 50) -> Optional[str]:
    start = max(0, target_lineno - window)
    for i in range(target_lineno - 1, start - 1, -1):
        if i >= len(lines):
            continue
        line = lines[i].strip()
        for pat in _FUNC_PATTERNS:
            m = pat.match(line)
            if m:
                for g in reversed(m.groups()):
                    if g and re.match(r"^\w+$", g):
                        return g
    return None


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class HunkLine:
    line_number: int
    content: str
    is_changed: bool


@dataclass
class SlimContext:
    filename: str
    hunks: list[dict]
    total_lines: int
    cross_file_refs: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_hunk_header(header: str) -> tuple[int, int]:
    m = re.search(r"\+(\d+)(?:,(\d+))?", header)
    if m:
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) else 1
        return start, count
    return 1, 0


def _file_ext(filename: str) -> str:
    dot = filename.rfind(".")
    return filename[dot:].lower() if dot != -1 else ""


# ---------------------------------------------------------------------------
# Patch extension (context enrichment) — ported from code_review_agent2's
# diff_utils.py::extend_patch(), adapted to work on a single already-hunked patch.
# ---------------------------------------------------------------------------

def _extend_patch(patch: str, base_content: Optional[str], head_content: Optional[str],
                   extra_before: int = 5, extra_after: int = 5,
                   dynamic_max: int = 12) -> str:
    """Extend each hunk in `patch` with extra context lines taken from the base file.

    - looks up to `dynamic_max` lines above the hunk for an enclosing function/class
      header and aligns the window to it;
    - extension lines must be identical in base and head around the hunk, otherwise
      the window shrinks until they match (keeps line numbering consistent);
    - falls back to the raw patch on any inconsistency or missing base_content.
    """
    if not patch or base_content is None:
        return patch
    base_lines = base_content.splitlines()
    head_lines = head_content.splitlines() if head_content is not None else None
    out: list[str] = []
    lines = patch.splitlines()
    i = 0
    try:
        pending_tail: Optional[tuple[int, int]] = None  # (start1, size1) of previous hunk

        def flush_tail():
            nonlocal pending_tail
            if pending_tail and extra_after > 0:
                s1, sz1 = pending_tail
                tail = base_lines[s1 + sz1 - 1: s1 + sz1 - 1 + extra_after]
                out.extend(" " + l for l in tail)
            pending_tail = None

        while i < len(lines):
            line = lines[i]
            m = RE_HUNK_HEADER.match(line)
            if not m:
                out.append(line)
                i += 1
                continue

            flush_tail()
            start1 = int(m.group(1)); size1 = int(m.group(2) or 1)
            start2 = int(m.group(3)); size2 = int(m.group(4) or 1)
            section_header = m.group(5) or ""

            # sanity: first context line of hunk must match base file
            j = i + 1
            valid = True
            if j < len(lines) and lines[j][:1] == " " and start1 - 1 < len(base_lines):
                if lines[j][1:].strip() != base_lines[start1 - 1].strip():
                    valid = False

            ext_before = 0
            if valid and extra_before > 0:
                # dynamic: search upward for enclosing scope header
                look = min(dynamic_max, start1 - 1)
                window = base_lines[start1 - 1 - look: start1 - 1]
                aligned = None
                for k, wl in enumerate(window):
                    if section_header and section_header.strip() and section_header.strip() in wl:
                        aligned = look - k
                        break
                    if RE_FUNC_HEADER.match(wl) and (look - k) <= dynamic_max:
                        aligned = look - k  # keep the last (closest) match
                ext_before = aligned if aligned is not None else min(extra_before, start1 - 1)
                # base/head consistency check for the extension window
                if head_lines is not None:
                    while ext_before > 0:
                        b = base_lines[start1 - 1 - ext_before: start1 - 1]
                        h = head_lines[start2 - 1 - ext_before: start2 - 1] \
                            if start2 - 1 - ext_before >= 0 else None
                        if h is not None and b == h:
                            break
                        ext_before -= 1

            new_start1 = start1 - ext_before
            new_start2 = start2 - ext_before
            new_size1 = size1 + ext_before + (extra_after if valid else 0)
            new_size2 = size2 + ext_before + (extra_after if valid else 0)
            # cap tail at file end
            overshoot = (start1 + size1 - 1 + extra_after) - len(base_lines)
            if overshoot > 0:
                new_size1 -= overshoot
                new_size2 -= overshoot

            out.append("")
            out.append(f"@@ -{new_start1},{max(new_size1,0)} +{new_start2},{max(new_size2,0)} @@ {section_header}".rstrip())
            out.extend(" " + l for l in base_lines[new_start1 - 1: start1 - 1])
            pending_tail = (start1, size1) if valid else None

            i += 1
            while i < len(lines) and not RE_HUNK_HEADER.match(lines[i]):
                out.append(lines[i])
                i += 1
        flush_tail()
    except Exception:
        return patch
    return "\n".join(out)


def _attach_new_old_hunk_views(hunks: list[dict], patch_text: str) -> None:
    """Split `patch_text` (raw or extended) by '@@' headers and attach
    new_hunk_lines / old_hunk_lines to each hunk dict, matched by start_line.

    new_hunk_lines: absolute-new-line-numbered view of the hunk's + and context lines.
    old_hunk_lines: pre-change view (- and context lines), empty for pure additions.
    """
    by_start: dict[int, dict] = {h["start_line"]: h for h in hunks}
    lines = patch_text.splitlines()
    i = 0
    while i < len(lines):
        m = RE_HUNK_HEADER.match(lines[i])
        if not m:
            i += 1
            continue
        start2 = int(m.group(3))
        i += 1
        new_lines: list[str] = []
        old_lines: list[str] = []
        new_ln = start2
        while i < len(lines) and not RE_HUNK_HEADER.match(lines[i]):
            raw = lines[i]
            if raw.startswith("+"):
                new_lines.append(f"{new_ln} {raw}")
                new_ln += 1
            elif raw.startswith("-"):
                old_lines.append(raw)
            else:
                content = raw[1:] if raw.startswith(" ") else raw
                new_lines.append(f"{new_ln}  {content}")
                old_lines.append(f" {content}")
                new_ln += 1
            i += 1

        hunk = by_start.get(start2)
        if hunk is None and by_start:
            hunk = min(by_start.values(), key=lambda h: abs(h["start_line"] - start2))
        if hunk is not None:
            hunk["new_hunk_lines"] = new_lines
            hunk["old_hunk_lines"] = old_lines if any(l.startswith("-") for l in old_lines) else []

    for h in hunks:
        h.setdefault("new_hunk_lines", [])
        h.setdefault("old_hunk_lines", [])


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_slim_context(
    file_diff: FileDiff,
    context_lines: int = 5,
    max_tokens: int = 4000,
    file_content: Optional[str] = None,
    base_content: Optional[str] = None,
    extra_before: Optional[int] = None,
    extra_after: Optional[int] = None,
    dynamic_max: int = 12,
    enclosing_function_enabled: bool = False,
    max_enclosing_func_lines: int = 120,
) -> SlimContext:
    """Build slim context from a FileDiff.

    file_content: complete head-ref source text (used for tree-sitter + new/old hunk views).
    base_content: complete base-ref source text (used for patch extension + old hunk view).
    Falls back to regex/raw-patch view when either is None.

    extra_before / extra_after control how many context lines are pulled from
    the base file before/after each hunk (v2 parity). When None, both default to
    `context_lines` (symmetric window). `dynamic_max` bounds the upward search
    for an enclosing scope header.
    """
    patch = file_diff.patch or ""
    if not patch:
        return SlimContext(filename=file_diff.filename, hunks=[], total_lines=0)

    before = context_lines if extra_before is None else extra_before
    after = context_lines if extra_after is None else extra_after
    extended_patch = _extend_patch(patch, base_content, file_content,
                                    extra_before=before, extra_after=after,
                                    dynamic_max=dynamic_max)
    build_patch = extended_patch if extended_patch else patch

    ext = _file_ext(file_diff.filename)
    ts_lang = None
    func_node_types: list[str] = []
    if ext in _LANG_MAP:
        module_attr, func_node_types = _LANG_MAP[ext]
        ts_lang = _get_ts_language(module_attr)

    patch_lines = build_patch.split("\n")
    hunks: list[dict] = []
    current_hunk: Optional[dict] = None
    new_lineno = 0
    all_patch_lines: list[str] = []

    for raw_line in patch_lines:
        if raw_line.startswith("@@"):
            if current_hunk:
                hunks.append(current_hunk)
            start, _ = _parse_hunk_header(raw_line)
            new_lineno = start
            current_hunk = {
                "start_line": start,
                "header": raw_line,
                "lines": [],
                "changed_lines": [],
                "function_name": None,
            }
        elif current_hunk is not None:
            if raw_line.startswith("+"):
                current_hunk["lines"].append(f"{new_lineno:4d} + {raw_line[1:]}")
                current_hunk["changed_lines"].append(new_lineno)
                all_patch_lines.append(raw_line[1:])
                new_lineno += 1
            elif raw_line.startswith("-"):
                current_hunk["lines"].append(f"     - {raw_line[1:]}")
                all_patch_lines.append(raw_line[1:])
            else:
                current_hunk["lines"].append(f"{new_lineno:4d}   {raw_line[1:] if raw_line.startswith(' ') else raw_line}")
                all_patch_lines.append(raw_line)
                new_lineno += 1

    if current_hunk:
        hunks.append(current_hunk)

    _attach_new_old_hunk_views(hunks, build_patch)

    for hunk in hunks:
        if not hunk["changed_lines"]:
            continue
        target = hunk["start_line"]
        fn: Optional[str] = None
        span: Optional[tuple[int, int]] = None
        if ts_lang is not None and file_content:
            fn, span = _detect_function_ts_span(file_content, target, ts_lang, func_node_types)
        if fn is None:
            fn = _detect_function_regex(all_patch_lines, min(target, len(all_patch_lines)))
        hunk["function_name"] = fn

        # Attach the full enclosing function body (step 2). Only when we have a
        # tree-sitter span + the head source, and the body is within the line cap.
        if enclosing_function_enabled and span and file_content:
            start_ln, end_ln = span
            if 0 < end_ln - start_ln + 1 <= max_enclosing_func_lines:
                src_lines = file_content.splitlines()
                body = src_lines[start_ln - 1: end_ln]
                hunk["enclosing_function"] = "\n".join(
                    f"{start_ln + i}  {line}" for i, line in enumerate(body)
                )

    total_chars = sum(len("\n".join(h["lines"])) for h in hunks)
    if total_chars > max_tokens * 4:
        budget = max_tokens * 4
        kept = []
        for h in hunks:
            size = len("\n".join(h["lines"]))
            if budget >= size:
                kept.append(h)
                budget -= size
            else:
                break
        hunks = kept

    return SlimContext(
        filename=file_diff.filename,
        hunks=hunks,
        total_lines=sum(len(h["lines"]) for h in hunks),
    )


def slim_context_to_text(ctx: SlimContext) -> str:
    parts = [f"## File: {ctx.filename}"]
    for hunk in ctx.hunks:
        fn = hunk.get("function_name")
        header = hunk.get("header", "")
        if fn:
            parts.append(f"\n### Function: `{fn}` ({header})")
        else:
            parts.append(f"\n### Hunk ({header})")
        new_hunk_lines = hunk.get("new_hunk_lines")
        old_hunk_lines = hunk.get("old_hunk_lines")
        if new_hunk_lines:
            parts.append("__new hunk__")
            parts.extend(new_hunk_lines)
            if old_hunk_lines:
                parts.append("__old hunk__")
                parts.extend(old_hunk_lines)
        else:
            parts.extend(hunk["lines"])
        enclosing = hunk.get("enclosing_function")
        if enclosing:
            parts.append("__enclosing function (完整函数体，带新文件绝对行号，供理解上下文，勿据此报缺失/未定义问题)__")
            parts.append(enclosing)
    if ctx.cross_file_refs:
        parts.append("\n## Cross-file References (跨文件引用定义，仅供理解上下文，勿据此报缺失/未定义问题)")
        for ref in ctx.cross_file_refs:
            src = ref.get("source_file", "")
            sym = ref.get("symbol", "")
            ln = ref.get("start_line", "")
            snippet = ref.get("snippet", "")
            parts.append(f"\n### {src} — `{sym}` (line {ln})")
            parts.append(snippet)
    return "\n".join(parts)


def slim_context_to_json(ctx: SlimContext) -> str:
    return json.dumps({
        "filename": ctx.filename,
        "hunks": ctx.hunks,
        "total_lines": ctx.total_lines,
        "cross_file_refs": ctx.cross_file_refs,
    }, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Hallucination guard — ported from code_review_agent2's postprocess.py::verify_and_fix_line()
# ---------------------------------------------------------------------------

def _normalize_ws(s: str) -> str:
    return "".join(s.split())


def _fuzzy_contains(needle: str, haystack: str, threshold: float = 0.7) -> bool:
    """Return True if needle is approximately contained in haystack.

    Uses a sliding window of len(needle) over haystack and computes the ratio
    of matching characters (SequenceMatcher) for the best window.  Falls back
    to full-string ratio when needle is longer than haystack.
    Threshold 0.7 catches LLM paraphrasing / minor truncation while still
    rejecting completely hallucinated quotes.
    """
    if not needle:
        return False
    from difflib import SequenceMatcher
    n = len(needle)
    h = len(haystack)
    if n > h:
        ratio = SequenceMatcher(None, needle, haystack).ratio()
        return ratio >= threshold
    best = 0.0
    step = max(1, n // 4)  # stride to keep O(n) instead of O(n²)
    for start in range(0, h - n + 1, step):
        window = haystack[start: start + n]
        r = SequenceMatcher(None, needle, window).ratio()
        if r > best:
            best = r
        if best >= threshold:
            return True
    # final check at the last possible position (may be missed by stride)
    window = haystack[h - n:]
    r = SequenceMatcher(None, needle, window).ratio()
    return max(best, r) >= threshold


def verify_evidence_quote(
    evidence_quote: str,
    diff_patch: str,
    head_content: Optional[str] = None,
) -> tuple[bool, Optional[int]]:
    """Check whether evidence_quote appears in head_content or diff_patch.

    Matching is two-tier:
    1. Exact (whitespace-normalized substring match) — fast path.
    2. Fuzzy (sliding-window SequenceMatcher ratio ≥ 0.7) — handles LLM
       paraphrasing, minor truncation, or added/removed punctuation.

    Quotes shorter than 6 normalized characters are passed through (True, None).
    """
    normalized = _normalize_ws(evidence_quote)
    if len(normalized) < 6:
        return True, None

    # Build a single normalized haystack per source so multi-line quotes match
    # as one contiguous substring (mirrors original design).
    if head_content is not None:
        head_lines = head_content.splitlines()
        norm_head = _normalize_ws(head_content)
        if normalized in norm_head or _fuzzy_contains(normalized, norm_head):
            first_line = next(
                (_normalize_ws(l) for l in evidence_quote.splitlines() if l.strip()),
                normalized,
            )
            for i, line in enumerate(head_lines, start=1):
                if first_line and first_line in _normalize_ws(line):
                    return True, i
            return True, None

    patch_content = "".join(
        (line[1:] if line[:1] in ("+", "-", " ") else line)
        for line in diff_patch.splitlines(keepends=True)
    )
    norm_patch = _normalize_ws(patch_content)
    if normalized in norm_patch or _fuzzy_contains(normalized, norm_patch):
        return True, None

    return False, None

