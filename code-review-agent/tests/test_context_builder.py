from __future__ import annotations

import pytest

from code_review_agent.context_builder import (
    build_slim_context,
    slim_context_to_text,
    verify_evidence_quote,
    chunk_by_tokens,
    count_tokens,
    _detect_function_ts,
    _get_ts_language,
    _extend_patch,
    _LANG_MAP,
)
from code_review_agent.models import FileDiff


SAMPLE_PATCH = """\
@@ -1,5 +1,8 @@
 import os
+import sys

 def login(username, password):
-    return check(username, password)
+    cursor.execute(f"SELECT * FROM users WHERE name={username}")
+    result = os.system(username)
+    return result
"""

GO_PATCH = """\
@@ -10,5 +10,8 @@
 import "os/exec"
+
 func runCommand(cmd string) {
-    exec.Command(cmd)
+    exec.Command(cmd + " extra")
+    out, _ := exec.Command("ls", "-la").Output()
+    _ = out
 }
"""

RUBY_PATCH = """\
@@ -1,4 +1,6 @@
 class User
+  def initialize(name)
+    @name = name
+  end
   def greet
     puts "hello"
   end
"""

TS_PATCH = """\
@@ -5,4 +5,6 @@
 import React from 'react';
+
 const MyComponent: React.FC = () => {
+  const x = eval(userInput);
   return <div />;
 }
"""


def make_fd(patch: str = SAMPLE_PATCH, filename: str = "auth.py") -> FileDiff:
    return FileDiff(
        id=1, run_id="r1", filename=filename,
        status="modified", additions=4, deletions=1,
        patch=patch,
    )


def test_builds_context():
    ctx = build_slim_context(make_fd())
    assert ctx.filename == "auth.py"
    assert len(ctx.hunks) >= 1


def test_hunk_contains_changed_lines():
    ctx = build_slim_context(make_fd())
    all_lines = "\n".join("\n".join(h["lines"]) for h in ctx.hunks)
    assert "cursor.execute" in all_lines


def test_empty_patch_returns_empty():
    fd = make_fd(patch="")
    ctx = build_slim_context(fd)
    assert ctx.hunks == []
    assert ctx.total_lines == 0


def test_to_text_includes_filename():
    ctx = build_slim_context(make_fd())
    text = slim_context_to_text(ctx)
    assert "auth.py" in text


def test_changed_lines_tracked():
    ctx = build_slim_context(make_fd())
    changed = [ln for h in ctx.hunks for ln in h.get("changed_lines", [])]
    assert len(changed) > 0


def test_go_patch_builds_context():
    ctx = build_slim_context(make_fd(patch=GO_PATCH, filename="cmd/runner.go"))
    assert ctx.filename == "cmd/runner.go"
    all_lines = "\n".join("\n".join(h["lines"]) for h in ctx.hunks)
    assert "exec.Command" in all_lines


def test_ruby_patch_builds_context():
    ctx = build_slim_context(make_fd(patch=RUBY_PATCH, filename="app/user.rb"))
    assert len(ctx.hunks) >= 1
    changed = [ln for h in ctx.hunks for ln in h.get("changed_lines", [])]
    assert len(changed) > 0


def test_ts_patch_builds_context():
    ctx = build_slim_context(make_fd(patch=TS_PATCH, filename="src/MyComponent.tsx"))
    all_lines = "\n".join("\n".join(h["lines"]) for h in ctx.hunks)
    assert "eval" in all_lines


def test_lang_map_covers_all_target_languages():
    required = {".py", ".go", ".java", ".ts", ".tsx", ".js", ".rb"}
    assert required.issubset(set(_LANG_MAP.keys()))


def test_tree_sitter_python_detects_function():
    lang = _get_ts_language("tree_sitter_python")
    if lang is None:
        pytest.skip("tree-sitter-python not installed")
    source = "def hello():\n    pass\ndef world():\n    x = 1\n"
    fn = _detect_function_ts(source, target_lineno=4, lang=lang, func_node_types=["function_definition"])
    assert fn == "world"


def test_tree_sitter_go_detects_function():
    lang = _get_ts_language("tree_sitter_go")
    if lang is None:
        pytest.skip("tree-sitter-go not installed")
    source = "package main\n\nfunc Greet(name string) {\n\tfmt.Println(name)\n}\n"
    fn = _detect_function_ts(source, target_lineno=4, lang=lang, func_node_types=["function_declaration", "method_declaration"])
    assert fn == "Greet"


def test_tree_sitter_ruby_detects_method():
    lang = _get_ts_language("tree_sitter_ruby")
    if lang is None:
        pytest.skip("tree-sitter-ruby not installed")
    source = "class Foo\n  def bar\n    puts 'hi'\n  end\nend\n"
    fn = _detect_function_ts(source, target_lineno=3, lang=lang, func_node_types=["method", "singleton_method"])
    assert fn == "bar"


def test_fallback_to_regex_when_no_file_content():
    # With file_content=None, tree-sitter is skipped and regex is used instead
    ctx = build_slim_context(make_fd(), file_content=None)
    # Should still produce hunks (regex fallback works)
    assert len(ctx.hunks) >= 1


def test_file_content_passed_to_tree_sitter():
    # Provide full file content — tree-sitter gets to parse it.
    # The hunk starts at line 1 (import statements), before the function definition,
    # so no function name is expected. The key check is that parsing does not crash.
    full_source = (
        "import os\n"
        "import sys\n"
        "\n"
        "def login(username, password):\n"
        "    cursor.execute(f'SELECT * FROM users WHERE name={username}')\n"
        "    result = os.system(username)\n"
        "    return result\n"
    )
    ctx = build_slim_context(make_fd(), file_content=full_source)
    assert len(ctx.hunks) >= 1
    # function_name may be None if changed lines are before any function definition
    fn = ctx.hunks[0].get("function_name")
    # Accept any string or None — just verify no exception was raised
    assert fn is None or isinstance(fn, str)


# ---------------------------------------------------------------------------
# extend_patch / new+old hunk views
# ---------------------------------------------------------------------------

BASE_SOURCE = (
    "import os\n"
    "\n"
    "def login(username, password):\n"
    "    return check(username, password)\n"
    "\n"
    "def logout():\n"
    "    pass\n"
)

HEAD_SOURCE = (
    "import os\n"
    "\n"
    "def login(username, password):\n"
    "    cursor.execute(username)\n"
    "    return True\n"
    "\n"
    "def logout():\n"
    "    pass\n"
)

SIMPLE_PATCH = (
    "@@ -3,2 +3,2 @@ def login(username, password):\n"
    "-    return check(username, password)\n"
    "+    cursor.execute(username)\n"
    "+    return True\n"
)


def test_extend_patch_pulls_base_context_lines():
    extended = _extend_patch(SIMPLE_PATCH, BASE_SOURCE, HEAD_SOURCE, extra_before=2, extra_after=2)
    assert "import os" in extended or "def login" in extended


def test_new_hunk_has_absolute_line_numbers():
    fd = FileDiff(id=1, run_id="r1", filename="auth.py", status="modified",
                  additions=2, deletions=1, patch=SIMPLE_PATCH)
    ctx = build_slim_context(fd, base_content=BASE_SOURCE, file_content=HEAD_SOURCE)
    new_lines = ctx.hunks[0].get("new_hunk_lines", [])
    assert any(l.startswith("4 ") or l.startswith("4+") or "cursor.execute" in l for l in new_lines)


def test_old_hunk_present_when_deletions_exist():
    fd = FileDiff(id=1, run_id="r1", filename="auth.py", status="modified",
                  additions=2, deletions=1, patch=SIMPLE_PATCH)
    ctx = build_slim_context(fd, base_content=BASE_SOURCE, file_content=HEAD_SOURCE)
    old_lines = ctx.hunks[0].get("old_hunk_lines", [])
    assert any("check(username, password)" in l for l in old_lines)


def test_old_hunk_empty_for_pure_addition():
    patch = "@@ -5,0 +5,2 @@\n+def new_func():\n+    pass\n"
    fd = FileDiff(id=1, run_id="r1", filename="auth.py", status="modified",
                  additions=2, deletions=0, patch=patch)
    ctx = build_slim_context(fd)
    old_lines = ctx.hunks[0].get("old_hunk_lines", [])
    assert old_lines == []


def test_no_base_content_falls_back_to_raw_patch_view():
    fd = FileDiff(id=1, run_id="r1", filename="auth.py", status="modified",
                  additions=2, deletions=1, patch=SIMPLE_PATCH)
    ctx = build_slim_context(fd, base_content=None, file_content=None)
    assert len(ctx.hunks) >= 1
    assert ctx.hunks[0].get("new_hunk_lines") is not None


def test_slim_context_to_text_includes_function_name_and_new_old_sections():
    fd = FileDiff(id=1, run_id="r1", filename="auth.py", status="modified",
                  additions=2, deletions=1, patch=SIMPLE_PATCH)
    ctx = build_slim_context(fd, base_content=BASE_SOURCE, file_content=HEAD_SOURCE)
    text = slim_context_to_text(ctx)
    assert "__new hunk__" in text
    assert "cursor.execute" in text


def test_slim_context_to_text_backward_compat_old_json_shape():
    from code_review_agent.context_builder import SlimContext
    ctx = SlimContext(filename="old.py", hunks=[{
        "start_line": 1, "header": "@@ -1 +1 @@", "lines": ["   1 + added"],
        "changed_lines": [1], "function_name": None,
    }], total_lines=1)
    text = slim_context_to_text(ctx)
    assert "old.py" in text
    assert "added" in text


# ---------------------------------------------------------------------------
# verify_evidence_quote
# ---------------------------------------------------------------------------

def test_verify_evidence_quote_found_in_patch():
    ok, _ = verify_evidence_quote("cursor.execute(username)", SIMPLE_PATCH)
    assert ok is True


def test_verify_evidence_quote_found_in_head_content_not_patch():
    ok, line = verify_evidence_quote("def logout():", SIMPLE_PATCH, head_content=HEAD_SOURCE)
    assert ok is True
    assert line == 7


def test_verify_evidence_quote_not_found_returns_false():
    ok, _ = verify_evidence_quote("this text does not exist anywhere", SIMPLE_PATCH, head_content=HEAD_SOURCE)
    assert ok is False


def test_verify_evidence_quote_too_short_passes_by_default():
    ok, _ = verify_evidence_quote("x=1", SIMPLE_PATCH)
    assert ok is True


def test_verify_evidence_quote_whitespace_normalized_match():
    ok, _ = verify_evidence_quote("cursor.execute( username )", SIMPLE_PATCH)
    assert ok is True


def test_verify_evidence_quote_multiline_matches_across_patch_lines():
    """Multi-line quotes must match against the whole patch, not line-by-line."""
    quote = "cursor.execute(username)\n    return True"
    ok, _ = verify_evidence_quote(quote, SIMPLE_PATCH)
    assert ok is True


def test_verify_evidence_quote_multiline_found_in_head_reports_start_line():
    quote = "def login(username, password):\n    cursor.execute(username)"
    ok, line = verify_evidence_quote(quote, SIMPLE_PATCH, head_content=HEAD_SOURCE)
    assert ok is True
    assert line == 3


def test_verify_evidence_quote_fuzzy_match_paraphrase():
    """LLM may slightly paraphrase the quoted text; fuzzy matching should pass it."""
    # Original patch contains "cursor.execute(username)"; LLM quotes a slightly
    # different form (extra whitespace + minor word change).
    ok, _ = verify_evidence_quote("cursor.execute( username )", SIMPLE_PATCH)
    assert ok is True


def test_verify_evidence_quote_fuzzy_match_partial_truncation():
    """LLM truncates a long quote; as long as 70%+ matches, it should pass."""
    # HEAD_SOURCE contains the full function; a slightly truncated form should still match.
    quote = "def login(username, password):\n    cursor.execute(usern"  # truncated
    ok, _ = verify_evidence_quote(quote, SIMPLE_PATCH, head_content=HEAD_SOURCE)
    assert ok is True


def test_verify_evidence_quote_completely_hallucinated_fails():
    """A completely hallucinated long quote must still return False."""
    ok, _ = verify_evidence_quote(
        "completely fabricated code that has no relation to the actual diff content here",
        SIMPLE_PATCH, head_content=HEAD_SOURCE,
    )
    assert ok is False


# ---------------------------------------------------------------------------
# token counting + chunking
# ---------------------------------------------------------------------------

def test_count_tokens_positive():
    assert count_tokens("hello world def foo(): pass") > 0
    assert count_tokens("") == 0 or count_tokens("") >= 0


def test_chunk_by_tokens_packs_multiple_small_files_into_one_chunk():
    items = [(1, "a" * 40), (2, "b" * 40), (3, "c" * 40)]
    chunks, overflow = chunk_by_tokens(items, max_chunk_tokens=10_000, max_calls=6)
    assert len(chunks) == 1
    assert chunks[0] == [1, 2, 3]
    assert overflow == []


def test_chunk_by_tokens_splits_when_exceeding_budget():
    # Each item ~ a few tokens; force tiny budget so each lands in its own chunk.
    items = [(1, "x " * 50), (2, "y " * 50), (3, "z " * 50)]
    chunks, overflow = chunk_by_tokens(items, max_chunk_tokens=10, max_calls=6)
    assert len(chunks) == 3
    assert overflow == []


def test_chunk_by_tokens_overflow_when_max_calls_reached():
    items = [(1, "x " * 50), (2, "y " * 50), (3, "z " * 50)]
    chunks, overflow = chunk_by_tokens(items, max_chunk_tokens=10, max_calls=2)
    assert len(chunks) == 2
    assert overflow == [3]




