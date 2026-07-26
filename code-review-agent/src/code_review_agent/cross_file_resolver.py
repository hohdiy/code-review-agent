from __future__ import annotations

import ast
import posixpath
from dataclasses import dataclass, field
from typing import Optional


# ---------------------------------------------------------------------------
# Standard-library and common third-party module names to skip (not in repo)
# ---------------------------------------------------------------------------

_STDLIB_PREFIXES = {
    "os", "sys", "re", "io", "abc", "ast", "copy", "csv", "datetime", "enum",
    "functools", "hashlib", "itertools", "json", "logging", "math", "operator",
    "pathlib", "pickle", "queue", "random", "shutil", "signal", "socket",
    "sqlite3", "string", "struct", "subprocess", "tempfile", "threading",
    "time", "traceback", "typing", "typing_extensions", "unittest", "uuid",
    "warnings", "weakref", "contextlib", "collections", "dataclasses",
    "inspect", "importlib", "base64", "binascii", "builtins", "codecs",
    "concurrent", "configparser", "difflib", "dis", "email", "fnmatch",
    "fractions", "gc", "getpass", "gettext", "glob", "gzip", "heapq",
    "html", "http", "hmac", "ipaddress", "keyword", "linecache", "locale",
    "mimetypes", "multiprocessing", "numbers", "optparse", "pdb", "platform",
    "pprint", "profile", "pty", "pwd", "readline", "resource", "select",
    "shelve", "shlex", "smtplib", "socketserver", "ssl", "stat", "statistics",
    "textwrap", "tokenize", "token", "tracemalloc", "tty", "urllib", "uu",
    "venv", "wsgiref", "xml", "xmlrpc", "zipfile", "zipimport", "zlib",
    # common third-party
    "pytest", "setuptools", "pip", "pkg_resources", "six", "attr", "attrs",
    "pydantic", "fastapi", "flask", "django", "sqlalchemy", "celery",
    "redis", "boto3", "botocore", "requests", "httpx", "aiohttp", "click",
    "typer", "rich", "yaml", "toml", "dotenv", "jinja2", "markupsafe",
    "cryptography", "paramiko", "fabric", "ansible", "docker", "kubernetes",
    "numpy", "pandas", "scipy", "sklearn", "torch", "tensorflow", "keras",
    "matplotlib", "seaborn", "plotly", "PIL", "cv2", "langchain", "langgraph",
    "openai", "anthropic", "tiktoken", "transformers", "huggingface_hub",
    "tree_sitter", "tree_sitter_python",
}


def _is_external_module(module_root: str) -> bool:
    """Return True if the module root looks like a stdlib/third-party package."""
    return module_root.lower() in _STDLIB_PREFIXES


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class ImportRef:
    module: str         # e.g. "utils.helpers" or ".helpers" (relative keeps leading dot)
    names: list[str]    # specific symbols; empty = bare `import module`
    is_relative: bool


@dataclass
class SymbolSnippet:
    symbol_name: str
    source_file: str
    start_line: int     # 1-based
    snippet: str        # possibly truncated source text


# ---------------------------------------------------------------------------
# 1. Extract imports from a diff patch
# ---------------------------------------------------------------------------

def extract_python_imports(patch: str) -> list[ImportRef]:
    """Parse import statements from lines added in a diff patch (+lines).

    Returns one ImportRef per distinct (module, names) pair found in new lines.
    Skips stdlib/common third-party modules.
    """
    added_lines: list[str] = []
    for line in patch.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added_lines.append(line[1:])

    # Try to parse as a module; fall back to line-by-line on SyntaxError
    source = "\n".join(added_lines)
    try:
        tree = ast.parse(source)
        return _extract_from_ast(tree)
    except SyntaxError:
        # Some added lines are not a complete module; try each line individually
        refs: list[ImportRef] = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for line in added_lines:
            line = line.strip()
            if not (line.startswith("import ") or line.startswith("from ")):
                continue
            try:
                node_tree = ast.parse(line)
                for ref in _extract_from_ast(node_tree):
                    key = (ref.module, tuple(sorted(ref.names)))
                    if key not in seen:
                        seen.add(key)
                        refs.append(ref)
            except SyntaxError:
                continue
        return refs


def _extract_from_ast(tree: ast.AST) -> list[ImportRef]:
    refs: list[ImportRef] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            level = node.level or 0
            is_relative = level > 0
            # Relative: keep dots so resolve_file_path can use them
            full_module = ("." * level) + module if is_relative else module
            names = [alias.name for alias in node.names if alias.name != "*"]
            if not is_relative:
                root = module.split(".")[0]
                if _is_external_module(root):
                    continue
            key = (full_module, tuple(sorted(names)))
            if key not in seen:
                seen.add(key)
                refs.append(ImportRef(module=full_module, names=names, is_relative=is_relative))

        elif isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if _is_external_module(root):
                    continue
                key = (alias.name, ())
                if key not in seen:
                    seen.add(key)
                    refs.append(ImportRef(module=alias.name, names=[], is_relative=False))

    return refs


# ---------------------------------------------------------------------------
# 2. Resolve import → repo file path
# ---------------------------------------------------------------------------

def resolve_file_path(
    import_ref: ImportRef,
    current_file: str,
    file_tree: list[str],
) -> Optional[str]:
    """Map an ImportRef to a file path within the repository.

    For relative imports, resolves relative to current_file's directory.
    For absolute imports, converts dotted module path to a file path and
    looks for a match in file_tree.

    Returns the best-match path string, or None if not found.
    """
    if not file_tree:
        return None

    if import_ref.is_relative:
        return _resolve_relative(import_ref.module, current_file, file_tree)
    else:
        return _resolve_absolute(import_ref.module, file_tree)


def _resolve_relative(module: str, current_file: str, file_tree: list[str]) -> Optional[str]:
    """Resolve a relative import (e.g. '.helpers', '..utils.db')."""
    # Count leading dots to determine how many directory levels to go up
    level = 0
    while level < len(module) and module[level] == ".":
        level += 1
    rel_module = module[level:]  # part after the dots

    # Start from the directory of current_file
    current_dir = posixpath.dirname(current_file)
    # Go up `level - 1` directories (one dot = same package = current dir)
    for _ in range(level - 1):
        current_dir = posixpath.dirname(current_dir)

    if rel_module:
        candidate = posixpath.join(current_dir, rel_module.replace(".", "/")) + ".py"
        candidate = candidate.lstrip("/")
    else:
        # bare `from . import X` — refers to the package __init__.py
        candidate = posixpath.join(current_dir, "__init__.py").lstrip("/")

    return _find_in_tree(candidate, file_tree)


def _resolve_absolute(module: str, file_tree: list[str]) -> Optional[str]:
    """Resolve an absolute import by converting dotted path to file path."""
    as_path = module.replace(".", "/") + ".py"
    # Try exact suffix match first (handles src layouts, nested packages)
    match = _find_in_tree(as_path, file_tree)
    if match:
        return match
    # Also try __init__.py for package imports
    init_path = module.replace(".", "/") + "/__init__.py"
    return _find_in_tree(init_path, file_tree)


def _find_in_tree(candidate: str, file_tree: list[str]) -> Optional[str]:
    """Find `candidate` in file_tree by exact match or suffix match."""
    # Exact match
    if candidate in file_tree:
        return candidate
    # Suffix match (handles src/ layout or monorepo subdirs)
    matches = [p for p in file_tree if p.endswith("/" + candidate) or p == candidate]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Prefer shortest path (most specific)
        return min(matches, key=len)
    return None


# ---------------------------------------------------------------------------
# 3. Extract symbol snippets via Tree-sitter
# ---------------------------------------------------------------------------

def extract_symbol_snippets(
    source: str,
    symbols: list[str],
    max_lines: int = 30,
) -> list[SymbolSnippet]:
    """Extract function/class definitions for `symbols` from Python source.

    Uses Tree-sitter for accurate AST parsing. Falls back to regex on failure.
    Returns at most one SymbolSnippet per symbol name.
    """
    if not symbols or not source:
        return []

    try:
        return _extract_ts(source, symbols, max_lines)
    except Exception:
        return _extract_regex(source, symbols, max_lines)


def _extract_ts(source: str, symbols: list[str], max_lines: int) -> list[SymbolSnippet]:
    from tree_sitter import Language, Parser
    import importlib

    mod = importlib.import_module("tree_sitter_python")
    if hasattr(mod, "language"):
        lang = Language(mod.language())
    elif hasattr(mod, "LANGUAGE"):
        lang = Language(mod.LANGUAGE)
    else:
        raise ImportError("tree_sitter_python has no language/LANGUAGE attribute")

    parser = Parser(lang)
    tree = parser.parse(source.encode("utf-8", errors="replace"))
    src_lines = source.splitlines()
    target_set = set(symbols)
    results: list[SymbolSnippet] = []
    found: set[str] = set()

    _walk_for_symbols(tree.root_node, target_set, found, src_lines, max_lines, results)
    return results


def _walk_for_symbols(
    node,
    target_set: set[str],
    found: set[str],
    src_lines: list[str],
    max_lines: int,
    results: list[SymbolSnippet],
) -> None:
    """Recursively walk tree-sitter nodes to find function/class definitions."""
    if node.type in ("function_definition", "class_definition", "decorated_definition"):
        # For decorated_definition, dig into the inner definition
        inner = node
        if node.type == "decorated_definition":
            for child in node.children:
                if child.type in ("function_definition", "class_definition"):
                    inner = child
                    break

        name_node = inner.child_by_field_name("name")
        if name_node:
            name = name_node.text.decode("utf-8", errors="replace")
            if name in target_set and name not in found:
                found.add(name)
                start_ln = node.start_point[0] + 1  # 1-based
                end_ln = node.end_point[0] + 1
                body_lines = src_lines[start_ln - 1: end_ln]
                if len(body_lines) > max_lines:
                    # Keep signature + first lines + truncation notice
                    body_lines = body_lines[:max_lines] + [f"    # ... ({end_ln - start_ln + 1 - max_lines} more lines truncated)"]
                results.append(SymbolSnippet(
                    symbol_name=name,
                    source_file="",  # filled by caller
                    start_line=start_ln,
                    snippet="\n".join(body_lines),
                ))

    for child in node.children:
        _walk_for_symbols(child, target_set, found, src_lines, max_lines, results)


def _extract_regex(source: str, symbols: list[str], max_lines: int) -> list[SymbolSnippet]:
    """Fallback: regex-based extraction for function/class definitions."""
    import re
    results: list[SymbolSnippet] = []
    src_lines = source.splitlines()
    target_set = set(symbols)

    def_re = re.compile(r"^(def|class)\s+(\w+)\s*[\(:]")
    for i, line in enumerate(src_lines):
        m = def_re.match(line)
        if m and m.group(2) in target_set:
            name = m.group(2)
            # Collect indented body
            start = i
            end = i + 1
            base_indent = len(line) - len(line.lstrip())
            while end < len(src_lines):
                next_line = src_lines[end]
                if next_line.strip() == "":
                    end += 1
                    continue
                indent = len(next_line) - len(next_line.lstrip())
                if indent <= base_indent and next_line.strip():
                    break
                end += 1
            body = src_lines[start:end]
            if len(body) > max_lines:
                body = body[:max_lines] + [f"    # ... ({len(body) - max_lines} more lines truncated)"]
            results.append(SymbolSnippet(
                symbol_name=name,
                source_file="",
                start_line=start + 1,
                snippet="\n".join(body),
            ))
            target_set.discard(name)
    return results
