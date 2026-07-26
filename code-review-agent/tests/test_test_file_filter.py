from __future__ import annotations

from code_review_agent.models import FileDiff
from code_review_agent.tools.test_file_filter import run_test_file_filter


def _make_diff(filename: str) -> FileDiff:
    return FileDiff(
        id=1, run_id="r1",
        filename=filename,
        patch="+ some code",
        additions=1,
        deletions=0,
        status="modified",
    )


def test_test_file_is_flagged():
    result = run_test_file_filter(_make_diff("tests/test_utils.py"))
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.severity == "info"
    assert "test_" in finding.message
    assert "Skipped" in finding.message


def test_non_test_file_has_no_findings():
    result = run_test_file_filter(_make_diff("src/utils.py"))
    assert result.findings == []


def test_test_file_in_subdir():
    result = run_test_file_filter(_make_diff("pkg/auth/test_login.py"))
    assert len(result.findings) == 1


def test_tool_name_is_correct():
    result = run_test_file_filter(_make_diff("test_foo.py"))
    assert result.tool_name == "test_file_filter"


def test_file_with_test_in_middle_is_not_flagged():
    # "my_test_helpers.py" doesn't start with "test_"
    result = run_test_file_filter(_make_diff("my_test_helpers.py"))
    assert result.findings == []


def test_registry_includes_test_file_filter():
    from code_review_agent.tool_registry import init_registry, list_tools
    init_registry()
    names = [t.name for t in list_tools()]
    assert "test_file_filter" in names


def test_registry_can_disable_test_file_filter():
    from code_review_agent.tool_registry import init_registry, list_tools
    init_registry(disabled=["test_file_filter"])
    names = [t.name for t in list_tools()]
    assert "test_file_filter" not in names
