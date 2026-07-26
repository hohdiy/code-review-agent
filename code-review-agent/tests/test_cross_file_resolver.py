from __future__ import annotations

import pytest
from code_review_agent.cross_file_resolver import (
    ImportRef,
    SymbolSnippet,
    extract_python_imports,
    extract_symbol_snippets,
    resolve_file_path,
)


# ---------------------------------------------------------------------------
# extract_python_imports
# ---------------------------------------------------------------------------

class TestExtractPythonImports:
    def test_from_import(self):
        patch = "+from utils.helpers import parse_config, load_env\n"
        refs = extract_python_imports(patch)
        assert len(refs) == 1
        assert refs[0].module == "utils.helpers"
        assert set(refs[0].names) == {"parse_config", "load_env"}
        assert not refs[0].is_relative

    def test_relative_import(self):
        patch = "+from .models import MyModel\n"
        refs = extract_python_imports(patch)
        assert len(refs) == 1
        assert refs[0].module == ".models"
        assert refs[0].names == ["MyModel"]
        assert refs[0].is_relative

    def test_relative_parent_import(self):
        patch = "+from ..db import connection\n"
        refs = extract_python_imports(patch)
        assert len(refs) == 1
        assert refs[0].module == "..db"
        assert refs[0].is_relative

    def test_bare_import(self):
        patch = "+import mypackage.utils\n"
        refs = extract_python_imports(patch)
        assert len(refs) == 1
        assert refs[0].module == "mypackage.utils"
        assert refs[0].names == []

    def test_stdlib_skipped(self):
        patch = "+import os\n+import sys\n+from collections import defaultdict\n"
        refs = extract_python_imports(patch)
        assert refs == []

    def test_non_added_lines_ignored(self):
        patch = " import os\n-from utils import foo\n+from mymod import bar\n"
        refs = extract_python_imports(patch)
        assert len(refs) == 1
        assert refs[0].module == "mymod"

    def test_dedup(self):
        patch = "+from utils.helpers import foo\n+from utils.helpers import foo\n"
        refs = extract_python_imports(patch)
        assert len(refs) == 1

    def test_empty_patch(self):
        assert extract_python_imports("") == []

    def test_no_added_lines(self):
        patch = "-from utils import foo\n unchanged line\n"
        assert extract_python_imports(patch) == []

    def test_star_import_skipped(self):
        patch = "+from mymod import *\n"
        refs = extract_python_imports(patch)
        # star imports produce no names but module is kept
        assert len(refs) == 1
        assert refs[0].names == []

    def test_syntax_error_fallback(self):
        # Partial diff lines that aren't a valid module individually
        patch = "+from mymod import (\n+    foo,\n+    bar,\n+)\n"
        refs = extract_python_imports(patch)
        # Should find mymod.foo/bar via full-module parse or per-line fallback
        assert any(r.module == "mymod" for r in refs)


# ---------------------------------------------------------------------------
# resolve_file_path
# ---------------------------------------------------------------------------

class TestResolveFilePath:
    def test_absolute_exact_match(self):
        tree = ["utils/helpers.py", "utils/db.py", "main.py"]
        ref = ImportRef(module="utils.helpers", names=["foo"], is_relative=False)
        result = resolve_file_path(ref, "src/app.py", tree)
        assert result == "utils/helpers.py"

    def test_absolute_suffix_match(self):
        tree = ["src/code_review_agent/utils/helpers.py"]
        ref = ImportRef(module="utils.helpers", names=[], is_relative=False)
        result = resolve_file_path(ref, "src/app.py", tree)
        assert result == "src/code_review_agent/utils/helpers.py"

    def test_relative_same_dir(self):
        tree = ["src/models.py", "src/app.py"]
        ref = ImportRef(module=".models", names=["MyModel"], is_relative=True)
        result = resolve_file_path(ref, "src/app.py", tree)
        assert result == "src/models.py"

    def test_relative_parent_dir(self):
        tree = ["src/db.py", "src/utils/helpers.py"]
        ref = ImportRef(module="..db", names=["conn"], is_relative=True)
        result = resolve_file_path(ref, "src/utils/helpers.py", tree)
        assert result == "src/db.py"

    def test_not_found_returns_none(self):
        tree = ["utils/other.py"]
        ref = ImportRef(module="utils.helpers", names=[], is_relative=False)
        result = resolve_file_path(ref, "main.py", tree)
        assert result is None

    def test_empty_tree_returns_none(self):
        ref = ImportRef(module="utils.helpers", names=[], is_relative=False)
        assert resolve_file_path(ref, "main.py", []) is None

    def test_package_init(self):
        tree = ["mypackage/__init__.py", "mypackage/utils.py"]
        ref = ImportRef(module="mypackage", names=[], is_relative=False)
        result = resolve_file_path(ref, "main.py", tree)
        assert result == "mypackage/__init__.py"

    def test_ambiguous_picks_shortest(self):
        tree = ["utils/helpers.py", "deep/nested/utils/helpers.py"]
        ref = ImportRef(module="utils.helpers", names=[], is_relative=False)
        result = resolve_file_path(ref, "main.py", tree)
        assert result == "utils/helpers.py"


# ---------------------------------------------------------------------------
# extract_symbol_snippets
# ---------------------------------------------------------------------------

SAMPLE_SOURCE = '''\
def parse_config(path: str) -> dict:
    """Load config from path."""
    with open(path) as f:
        return {}


class MyHelper:
    def __init__(self):
        self.value = 0

    def compute(self, x: int) -> int:
        return x + self.value


def _private_func():
    pass
'''


class TestExtractSymbolSnippets:
    def test_extracts_function(self):
        snippets = extract_symbol_snippets(SAMPLE_SOURCE, ["parse_config"])
        assert len(snippets) == 1
        s = snippets[0]
        assert s.symbol_name == "parse_config"
        assert "def parse_config" in s.snippet
        assert s.start_line == 1

    def test_extracts_class(self):
        snippets = extract_symbol_snippets(SAMPLE_SOURCE, ["MyHelper"])
        assert len(snippets) == 1
        assert snippets[0].symbol_name == "MyHelper"
        assert "class MyHelper" in snippets[0].snippet

    def test_multiple_symbols(self):
        snippets = extract_symbol_snippets(SAMPLE_SOURCE, ["parse_config", "_private_func"])
        names = {s.symbol_name for s in snippets}
        assert "parse_config" in names
        assert "_private_func" in names

    def test_unknown_symbol_returns_empty(self):
        snippets = extract_symbol_snippets(SAMPLE_SOURCE, ["nonexistent_func"])
        assert snippets == []

    def test_truncation(self):
        long_source = "def long_func():\n" + "    x = 1\n" * 50
        snippets = extract_symbol_snippets(long_source, ["long_func"], max_lines=5)
        assert len(snippets) == 1
        lines = snippets[0].snippet.splitlines()
        assert len(lines) <= 6  # 5 lines + truncation notice
        assert "truncated" in snippets[0].snippet

    def test_empty_symbols_list(self):
        assert extract_symbol_snippets(SAMPLE_SOURCE, []) == []

    def test_empty_source(self):
        assert extract_symbol_snippets("", ["foo"]) == []

    def test_decorated_function(self):
        source = '''\
import functools

@functools.lru_cache(maxsize=128)
def cached_func(x):
    return x * 2
'''
        snippets = extract_symbol_snippets(source, ["cached_func"])
        assert len(snippets) == 1
        assert "cached_func" in snippets[0].snippet
