"""Tests for LangGraph node functions in agent.py."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_agent.config import AppConfig, ReviewConfig, OutputConfig, BudgetConfig
from code_review_agent.graph_state import ReviewState
from code_review_agent.models import PRMeta, FileDiff, ReviewComment
from code_review_agent.db import DB
from code_review_agent.agent import (
    fetch_pr,
    scan_secrets,
    build_context,
    run_tools,
    llm_review,
    reflect_review,
    render_report_node,
    _build_graph,
    _should_skip_file,
    _sort_files_by_risk,
    _build_schema,
    _dedup_comments,
    _dedup_comments_pr_level,
    _resolve_pass_temperature,
    _make_llm_cache_key,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_db(tmp_path: Path) -> str:
    db_path = str(tmp_path / "test.db")
    db = DB(db_path)
    db.close()
    return db_path


@pytest.fixture
def base_config(tmp_db: str) -> AppConfig:
    cfg = AppConfig()
    cfg.output = OutputConfig(db_path=tmp_db, report_path="", mode="markdown")
    cfg.budget = BudgetConfig(total_rmb=10.0)
    cfg.review = ReviewConfig(
        max_comments_per_file=5,
        skip_files=["*.lock"],
        max_lines=1000,
        max_files=30,
        hunk_context_lines=3,
        require_score=False,
        require_tests=False,
        require_security_review=True,
    )
    cfg.prompts_dir = "./configs/prompts"
    cfg.logs_traces_dir = str(Path(tmp_db).parent / "traces")
    return cfg


@pytest.fixture
def base_state(base_config: AppConfig) -> ReviewState:
    return {
        "run_id": "testrun001",
        "pr_url": "https://github.com/owner/repo/pull/1",
        "config_dict": base_config.to_dict_full(),
        "pr_meta": None,
        "file_diff_ids": [],
        "is_summary_mode": False,
        "phase": "",
        "report_path": "",
        "error": None,
        "fetch_pr_summary": None,
        "build_context_summary": None,
        "run_tools_summary": None,
        "llm_review_summary": None,
        "reflect_review_summary": None,
    }


def _insert_test_run(db_path: str, run_id: str, pr_url: str) -> None:
    db = DB(db_path)
    db.create_run(run_id, pr_url, {})
    db.close()


def _insert_test_file_diff(db_path: str, run_id: str, patch: str = "@@ -1,3 +1,4 @@\n context\n+added\n context") -> int:
    db = DB(db_path)
    fd = FileDiff(id=None, run_id=run_id, filename="src/foo.py", status="modified",
                  additions=1, deletions=0, patch=patch)
    ids = db.insert_file_diffs([fd])
    db.close()
    return ids[0]


# ---------------------------------------------------------------------------
# Helper tests
# ---------------------------------------------------------------------------

def test_should_skip_file_lock():
    # package-lock.json does NOT match *.lock (it ends in .json), correct behavior
    assert _should_skip_file("package-lock.json", ["*.lock"]) is False
    assert _should_skip_file("go.sum", ["*.sum"]) is True
    assert _should_skip_file("yarn.lock", ["*.lock"]) is True


def test_should_skip_file_nested():
    assert _should_skip_file("vendor/lib/foo.go", ["vendor/**"]) is True


def test_should_skip_file_not_matched():
    assert _should_skip_file("src/main.py", ["*.lock"]) is False


def test_sort_files_by_risk_high_risk_first():
    files = [
        FileDiff(id=1, run_id="r", filename="src/utils.py", status="modified", additions=1, deletions=0, patch=""),
        FileDiff(id=2, run_id="r", filename="auth/login.py", status="modified", additions=1, deletions=0, patch="eval(x)"),
    ]
    sorted_f = _sort_files_by_risk(files, ["auth/**"], ["eval("])
    assert sorted_f[0].filename == "auth/login.py"


def test_build_schema_with_flags():
    cfg = AppConfig()
    cfg.review = ReviewConfig(require_score=True, require_tests=True, require_security_review=True)
    schema = _build_schema(cfg)
    comment = schema["comments"][0]
    assert "score" in comment
    assert "tests" in comment
    assert "security_concerns" in comment


def test_build_schema_minimal():
    cfg = AppConfig()
    cfg.review = ReviewConfig(require_score=False, require_tests=False, require_security_review=False)
    schema = _build_schema(cfg)
    comment = schema["comments"][0]
    assert "score" not in comment
    assert "tests" not in comment
    assert "security_concerns" not in comment


# ---------------------------------------------------------------------------
# Config serialization round-trip
# ---------------------------------------------------------------------------

def test_config_roundtrip(base_config: AppConfig):
    d = base_config.to_dict_full()
    restored = AppConfig.from_dict_full(d)
    assert restored.review.require_security_review == base_config.review.require_security_review
    assert restored.output.db_path == base_config.output.db_path
    assert restored.budget.total_rmb == base_config.budget.total_rmb


# ---------------------------------------------------------------------------
# Node: fetch_pr
# ---------------------------------------------------------------------------

def test_fetch_pr_calls_git_client(base_state: ReviewState, tmp_db: str):
    _insert_test_run(tmp_db, "testrun001", base_state["pr_url"])

    mock_meta = PRMeta(
        run_id="", pr_url=base_state["pr_url"],
        title="Test PR", author="alice", base_branch="main", head_branch="feat",
        files_changed=1, additions=5, deletions=2, raw_json="{}",
    )
    mock_diff = FileDiff(id=None, run_id="", filename="src/app.py", status="modified",
                         additions=5, deletions=2, patch="@@ -1 +1 @@\n+new line")

    with patch("code_review_agent.agent.make_git_client") as mock_gc:
        client = MagicMock()
        client.get_pr.return_value = mock_meta
        client.get_file_diffs.return_value = [mock_diff]
        mock_gc.return_value = client

        result = fetch_pr(base_state)

    assert result["phase"] == "fetch_pr"
    assert result["pr_meta"]["title"] == "Test PR"
    assert len(result["file_diff_ids"]) == 1
    assert result["fetch_pr_summary"]["files_fetched"] == 1
    assert result["fetch_pr_summary"]["file_names"] == ["src/app.py"]


def test_fetch_pr_idempotent(base_state: ReviewState, tmp_db: str):
    """Second call returns cached data without calling git client."""
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])

    db = DB(tmp_db)
    meta = PRMeta(run_id=run_id, pr_url=base_state["pr_url"], title="Cached", author="bob",
                  base_branch="main", head_branch="feat", files_changed=0,
                  additions=0, deletions=0, raw_json="{}")
    db.upsert_pr_meta(meta)
    db.close()

    with patch("code_review_agent.agent.make_git_client") as mock_gc:
        result = fetch_pr(base_state)
        mock_gc.assert_not_called()

    assert result["pr_meta"]["title"] == "Cached"


def test_fetch_pr_skips_lock_files(base_state: ReviewState, tmp_db: str):
    _insert_test_run(tmp_db, "testrun001", base_state["pr_url"])

    mock_meta = PRMeta(run_id="", pr_url=base_state["pr_url"], title="T", author="a",
                       base_branch="main", head_branch="feat", files_changed=2,
                       additions=1, deletions=0, raw_json="{}")
    diffs = [
        FileDiff(id=None, run_id="", filename="yarn.lock", status="modified", additions=100, deletions=0, patch=""),
        FileDiff(id=None, run_id="", filename="src/app.py", status="modified", additions=1, deletions=0, patch="@@ -1 +1 @@\n+x"),
    ]

    with patch("code_review_agent.agent.make_git_client") as mock_gc:
        client = MagicMock()
        client.get_pr.return_value = mock_meta
        client.get_file_diffs.return_value = diffs
        mock_gc.return_value = client
        result = fetch_pr(base_state)

    assert len(result["file_diff_ids"]) == 1


# ---------------------------------------------------------------------------
# Node: scan_secrets
# ---------------------------------------------------------------------------

def test_scan_secrets_detects_and_redacts(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    patch_with_secret = "@@ -1,2 +1,3 @@\n context\n+AKIA1234567890ABCDEF\n context"
    _insert_test_file_diff(tmp_db, run_id, patch=patch_with_secret)

    result = scan_secrets(base_state)
    assert result["phase"] == "scan_secrets"

    db = DB(tmp_db)
    comments = db.get_comments(run_id)
    db.close()
    assert any("HIGH" in c.confidence_class for c in comments)
    assert any("secret_scanner" in (c.evidence or "") for c in comments)


def test_scan_secrets_no_findings(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    _insert_test_file_diff(tmp_db, run_id)

    result = scan_secrets(base_state)
    assert result["phase"] == "scan_secrets"

    db = DB(tmp_db)
    comments = db.get_comments(run_id)
    db.close()
    assert len(comments) == 0


# ---------------------------------------------------------------------------
# Node: build_context
# ---------------------------------------------------------------------------

def test_build_context_populates_slim_context(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    _insert_test_file_diff(tmp_db, run_id)

    result = build_context(base_state)
    assert result["phase"] == "build_context"
    assert "build_context_summary" in result
    assert result["build_context_summary"]["files_processed"] >= 1

    db = DB(tmp_db)
    diffs = db.get_file_diffs(run_id)
    db.close()
    assert diffs[0].slim_context is not None
    ctx = json.loads(diffs[0].slim_context)
    assert ctx["filename"] == "src/foo.py"


def test_build_context_idempotent(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    file_id = _insert_test_file_diff(tmp_db, run_id)

    db = DB(tmp_db)
    db.update_slim_context(file_id, '{"filename": "src/foo.py", "hunks": [], "total_lines": 0}')
    db.close()

    with patch("code_review_agent.agent.build_slim_context") as mock_build:
        build_context(base_state)
        mock_build.assert_not_called()


def test_build_context_redacts_secrets_in_fetched_content(base_state: ReviewState, tmp_db: str):
    # #7: the FULL file content pulled from the contents API (not just the diff)
    # must pass the same redact() entry before it can reach the LLM. A secret that
    # lives in the enclosing function body / context window — but is NOT part of the
    # diff — would otherwise leak into the prompt. Assert it is redacted in the
    # slim_context persisted to DB (which is what slim_context_to_text feeds the LLM).
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    # A tiny diff whose hunk sits inside a function whose body holds a secret.
    _insert_test_file_diff(
        tmp_db, run_id,
        patch="@@ -1,3 +2,4 @@ def load():\n     conn = db.connect()\n+    x = 1\n     return conn\n",
    )

    aws_key = "AKIA1234567890ABCDEF"
    gh_token = "ghp_" + "a" * 36
    full_content = (
        "def load():\n"
        "    conn = db.connect()\n"
        f'    secret = "{aws_key}"\n'
        f'    token = "{gh_token}"\n'
        "    x = 1\n"
        "    return conn\n"
    )

    fake_client = MagicMock()
    fake_client.get_file_content.return_value = full_content

    with patch("code_review_agent.agent.make_git_client", return_value=fake_client):
        build_context(base_state)

    db = DB(tmp_db)
    diffs = db.get_file_diffs(run_id)
    db.close()
    slim = diffs[0].slim_context or ""
    assert aws_key not in slim
    assert gh_token not in slim
    assert "[REDACTED:aws_access_key]" in slim
    assert "[REDACTED:github_token]" in slim


# ---------------------------------------------------------------------------
# Node: run_tools
# ---------------------------------------------------------------------------

def test_run_tools_stores_results(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    _insert_test_file_diff(tmp_db, run_id)

    result = run_tools(base_state)
    assert result["phase"] == "run_tools"
    assert "run_tools_summary" in result
    assert isinstance(result["run_tools_summary"], list)
    assert len(result["run_tools_summary"]) >= 1
    entry = result["run_tools_summary"][0]
    assert "filename" in entry
    assert "tools" in entry
    assert any(t["tool"] == "diff_analyzer" for t in entry["tools"])

    db = DB(tmp_db)
    diffs = db.get_file_diffs(run_id)
    # At least diff_analyzer should have run
    tool_result = db.get_tool_result(run_id, diffs[0].id, "diff_analyzer")
    db.close()
    assert tool_result is not None


def test_run_tools_idempotent(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    file_id = _insert_test_file_diff(tmp_db, run_id)

    db = DB(tmp_db)
    from code_review_agent.models import ToolResult as TR
    from code_review_agent.db import utcnow
    db.insert_tool_result(TR(run_id=run_id, file_id=file_id, tool_name="diff_analyzer",
                              invoked_at=utcnow(), result_json='{"tool":"diff_analyzer","findings":[]}'))
    db.close()

    with patch("code_review_agent.agent.list_tools") as mock_tools:
        tool_mock = MagicMock()
        tool_mock.name = "diff_analyzer"
        mock_tools.return_value = [tool_mock]
        run_tools(base_state)
        tool_mock.func.assert_not_called()


# ---------------------------------------------------------------------------
# Node: llm_review
# ---------------------------------------------------------------------------

def test_llm_review_skips_on_budget_exhausted(base_state: ReviewState, tmp_db: str):
    """When budget is 0, all files should be marked skipped."""
    run_id = "testrun001"
    cfg = AppConfig.from_dict_full(base_state["config_dict"])
    cfg.budget.total_rmb = 0.0
    state = {**base_state, "config_dict": cfg.to_dict_full()}

    _insert_test_run(tmp_db, run_id, base_state["pr_url"])
    _insert_test_file_diff(tmp_db, run_id)

    result = llm_review(state)
    assert result["phase"] == "llm_review"

    db = DB(tmp_db)
    comments = db.get_comments(run_id)
    db.close()
    assert any("budget exhausted" in c.comment_body for c in comments)


def test_llm_review_stores_comments(tmp_path: Path):
    run_id = "testrun001"
    db_path = str(tmp_path / "test.db")
    db = DB(db_path)
    db.close()

    cfg = AppConfig()
    cfg.output = OutputConfig(db_path=db_path, report_path="", mode="markdown")
    cfg.budget = BudgetConfig(total_rmb=10.0)
    cfg.review = ReviewConfig(max_comments_per_file=5, skip_files=["*.lock"])
    cfg.prompts_dir = "./configs/prompts"
    cfg.logs_traces_dir = str(tmp_path / "traces")

    state: ReviewState = {
        "run_id": run_id,
        "pr_url": "https://github.com/owner/repo/pull/1",
        "config_dict": cfg.to_dict_full(),
        "pr_meta": None, "file_diff_ids": [],
        "is_summary_mode": False, "phase": "", "report_path": "", "error": None,
    }

    db = DB(db_path)
    db.create_run(run_id, state["pr_url"], {})
    fd = FileDiff(id=None, run_id=run_id, filename="src/foo.py", status="modified",
                  additions=1, deletions=0,
                  patch="@@ -1,3 +1,4 @@\n context\n+added\n context")
    ids = db.insert_file_diffs([fd])
    db.update_slim_context(ids[0], '{"filename":"src/foo.py","hunks":[],"total_lines":0}')
    db.close()

    mock_response = (
        {"comments": [{"filename": "src/foo.py", "line": 2, "severity": "warning",
                        "title": "Test issue", "body": "Details", "evidence_quote": "added", "suggestion": "Fix it"}]},
        100, 0, 20, 500, '{"comments": [...]}'
    )

    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        instance.review.return_value = mock_response
        MockLLM.return_value = instance
        result = llm_review(state)

    assert result["phase"] == "llm_review"
    db = DB(db_path)
    comments = db.get_comments(run_id)
    db.close()
    real_comments = [c for c in comments if "budget" not in c.comment_body and "LLM" not in c.comment_body]
    assert len(real_comments) >= 1


# ---------------------------------------------------------------------------
# Helpers: dedup + pass temperature
# ---------------------------------------------------------------------------

def test_dedup_comments_collapses_near_identical():
    comments = [
        {"filename": "a.py", "line": 10, "title": "Null deref", "body": "x may be None here causing a crash"},
        {"filename": "a.py", "line": 11, "title": "Null deref", "body": "x may be None here causing a crash"},
        {"filename": "a.py", "line": 90, "title": "Other", "body": "completely different unrelated problem text"},
    ]
    kept = _dedup_comments(comments, similarity_threshold=0.72)
    assert len(kept) == 2


def test_dedup_comments_keeps_different_files():
    comments = [
        {"filename": "a.py", "line": 10, "title": "Bug", "body": "same wording same wording same wording"},
        {"filename": "b.py", "line": 10, "title": "Bug", "body": "same wording same wording same wording"},
    ]
    kept = _dedup_comments(comments, similarity_threshold=0.72)
    assert len(kept) == 2


class _FakeDedupLLM:
    """Minimal LLMClient stand-in returning a canned grouping."""
    def __init__(self, groups):
        self._groups = groups
        self.calls = 0

    def dedup_group(self, model, system_prompt, user_prompt):
        self.calls += 1
        return {"groups": self._groups}, 0, 0, 0, 0, ""


def _mk_comment(cid, body, reflect_score=None, confidence=0.5, filename="a.py"):
    return ReviewComment(
        run_id="r", file_id=1, filename=filename, line_number=cid,
        comment_body=body, confidence_score=confidence, confidence_class="HIGH",
        evidence="", trace_id="pass_1", id=cid, reflect_score=reflect_score,
    )


def test_dedup_pr_level_keeps_top_ranked_per_group(base_config):
    comments = [
        _mk_comment(1, "offset committed on failure in submit", reflect_score=7),
        _mk_comment(2, "offset committed on failure in worker", reflect_score=9),
        _mk_comment(3, "unrelated shutdown race", reflect_score=6),
    ]
    llm = _FakeDedupLLM(groups=[[0, 1], [2]])
    dropped, _ = _dedup_comments_pr_level(comments, llm, base_config)
    # group [0,1] -> keep id=2 (score 9), drop id=1 (score 7); [2] untouched
    assert dropped == [1]
    assert llm.calls == 1


def test_dedup_pr_level_no_groups_drops_nothing(base_config):
    comments = [_mk_comment(1, "a"), _mk_comment(2, "b")]
    llm = _FakeDedupLLM(groups=[[0], [1]])
    dropped, _ = _dedup_comments_pr_level(comments, llm, base_config)
    assert dropped == []


def test_dedup_pr_level_llm_failure_is_non_fatal(base_config):
    class _BoomLLM:
        def dedup_group(self, model, system_prompt, user_prompt):
            raise RuntimeError("boom")
    comments = [_mk_comment(1, "a"), _mk_comment(2, "b")]
    dropped, _ = _dedup_comments_pr_level(comments, _BoomLLM(), base_config)
    assert dropped == []


def test_dedup_pr_level_malformed_indices_ignored(base_config):
    comments = [_mk_comment(1, "a", reflect_score=5), _mk_comment(2, "b", reflect_score=8)]
    # out-of-range and duplicate indices must not crash or double-count
    llm = _FakeDedupLLM(groups=[[0, 1, 99], [0]])
    dropped, _ = _dedup_comments_pr_level(comments, llm, base_config)
    # group [0,1] -> keep id=2 (score 8), drop id=1; index 99 ignored, second group's 0 already seen
    assert dropped == [1]


def test_resolve_pass_temperature_sentinel_and_override():
    temps = [-1.0, 0.7]
    assert _resolve_pass_temperature(temps, 0) is None       # sentinel -> profile default
    assert _resolve_pass_temperature(temps, 1) == 0.7
    assert _resolve_pass_temperature(temps, 5) == 0.7        # clamps to last
    assert _resolve_pass_temperature([], 0) is None


def test_chat_json_normalizes_bare_array():
    """A model that emits a bare JSON array instead of an object must not
    crash downstream `.get(...)` consumers — it gets wrapped under both keys."""
    from code_review_agent.config import ModelsConfig, ModelProfile
    from code_review_agent.llm_client import LLMClient

    cfg = AppConfig()
    cfg.models = ModelsConfig(profiles={"primary": ModelProfile(model="m", base_url="http://x")})

    client = LLMClient(cfg)
    usage = MagicMock(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None)
    msg = MagicMock()
    msg.content = '[{"filename": "f.py", "line": 1, "title": "t", "body": "b"}]'
    resp = MagicMock(usage=usage, choices=[MagicMock(message=msg)])

    with patch.object(client, "_get_client") as mock_get:
        mock_get.return_value.chat.completions.create.return_value = resp
        parsed, *_ = client._chat_json("m", "sys", "user")

    assert isinstance(parsed, dict)
    assert parsed["comments"] == parsed["reflections"]
    assert parsed["comments"][0]["filename"] == "f.py"


def test_llm_review_packs_two_files_into_one_chunk(tmp_path: Path):
    """Two small files should be reviewed in a single LLM chunk call."""
    run_id = "testrun001"
    db_path = str(tmp_path / "test.db")
    DB(db_path).close()

    cfg = AppConfig()
    cfg.output = OutputConfig(db_path=db_path, report_path="", mode="markdown")
    cfg.budget = BudgetConfig(total_rmb=10.0)
    cfg.review = ReviewConfig(max_comments_per_file=5, skip_files=["*.lock"],
                              generation_passes=1, max_chunk_tokens=16000, max_calls=6)
    cfg.prompts_dir = "./configs/prompts"
    cfg.logs_traces_dir = str(tmp_path / "traces")

    state: ReviewState = {
        "run_id": run_id, "pr_url": "https://github.com/owner/repo/pull/1",
        "config_dict": cfg.to_dict_full(), "pr_meta": None, "file_diff_ids": [],
        "is_summary_mode": False, "phase": "", "report_path": "", "error": None,
    }

    db = DB(db_path)
    db.create_run(run_id, state["pr_url"], {})
    for name in ("src/a.py", "src/b.py"):
        fd = FileDiff(id=None, run_id=run_id, filename=name, status="modified",
                      additions=1, deletions=0,
                      patch="@@ -1,3 +1,4 @@\n context\n+added\n context")
        ids = db.insert_file_diffs([fd])
        db.update_slim_context(ids[0], f'{{"filename":"{name}","hunks":[],"total_lines":0}}')
    db.close()

    mock_response = (
        {"comments": [{"filename": "src/a.py", "line": 2, "severity": "warning",
                        "title": "Issue A", "body": "Details", "evidence_quote": "added", "suggestion": "Fix"}]},
        100, 0, 20, 500, '{"comments": [...]}'
    )
    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        instance.review.return_value = mock_response
        MockLLM.return_value = instance
        result = llm_review(state)
        # One chunk holding both files => a single review() call (generation_passes=1)
        assert instance.review.call_count == 1

    assert result["llm_review_summary"]["chunks"] == 1



# ---------------------------------------------------------------------------
# Node: reflect_review
# ---------------------------------------------------------------------------

def _setup_reflect_fixture(tmp_db: str, run_id: str, pr_url: str, evidence_quote: str = "added") -> int:
    _insert_test_run(tmp_db, run_id, pr_url)
    file_id = _insert_test_file_diff(tmp_db, run_id)
    db = DB(tmp_db)
    cid = db.insert_comment(ReviewComment(
        run_id=run_id, file_id=file_id, filename="src/foo.py",
        line_number=2, comment_body="Some issue", confidence_score=0.8,
        confidence_class="REFERENCE", evidence="base", trace_id="t1",
        evidence_quote=evidence_quote,
    ))
    db.close()
    return file_id, cid


def test_reflect_review_drops_low_score_comments(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    state = {**base_state, "run_id": run_id}
    file_id, cid = _setup_reflect_fixture(tmp_db, run_id, base_state["pr_url"])

    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        instance.reflect.return_value = ({"reflections": [{"index": 0, "score": 1, "why": "trivial"}]}, 10, 0, 5, 50, "{}")
        MockLLM.return_value = instance
        result = reflect_review(state)

    assert result["phase"] == "reflect_review"
    db = DB(tmp_db)
    comments = db.get_comments_for_file(run_id, file_id)
    db.close()
    assert comments == []


def test_reflect_review_drops_unverified_evidence(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    state = {**base_state, "run_id": run_id}
    file_id, cid = _setup_reflect_fixture(tmp_db, run_id, base_state["pr_url"],
                                           evidence_quote="this text does not exist in the patch at all")

    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        result = reflect_review(state)
        instance.reflect.assert_not_called()

    assert result["phase"] == "reflect_review"
    db = DB(tmp_db)
    comments = db.get_comments_for_file(run_id, file_id)
    db.close()
    assert comments == []


def test_reflect_review_idempotent(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    state = {**base_state, "run_id": run_id}
    file_id, cid = _setup_reflect_fixture(tmp_db, run_id, base_state["pr_url"])

    db = DB(tmp_db)
    db.mark_file_reflected(run_id, file_id)
    db.close()

    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        MockLLM.return_value = instance
        reflect_review(state)
        instance.reflect.assert_not_called()

    db = DB(tmp_db)
    comments = db.get_comments_for_file(run_id, file_id)
    db.close()
    # untouched — still present, since reflection was skipped as already-done
    assert len(comments) == 1


def test_reflect_review_graceful_degradation_on_llm_error(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    state = {**base_state, "run_id": run_id}
    file_id, cid = _setup_reflect_fixture(tmp_db, run_id, base_state["pr_url"])

    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        instance.reflect.side_effect = RuntimeError("boom")
        MockLLM.return_value = instance
        result = reflect_review(state)

    assert result["phase"] == "reflect_review"
    db = DB(tmp_db)
    comments = db.get_comments_for_file(run_id, file_id)
    db.close()
    assert len(comments) == 1
    assert comments[0].reflect_score is not None
    assert "reflection_failed" in comments[0].reflect_note


def test_reflect_review_disabled_skips_llm_call(base_state: ReviewState, tmp_db: str):
    run_id = "testrun001"
    cfg = AppConfig.from_dict_full(base_state["config_dict"])
    cfg.review.reflect_enabled = False
    state = {**base_state, "run_id": run_id, "config_dict": cfg.to_dict_full()}
    file_id, cid = _setup_reflect_fixture(tmp_db, run_id, base_state["pr_url"])

    with patch("code_review_agent.agent.LLMClient") as MockLLM:
        instance = MagicMock()
        MockLLM.return_value = instance
        result = reflect_review(state)
        instance.reflect.assert_not_called()

    assert result["phase"] == "reflect_review"
    db = DB(tmp_db)
    comments = db.get_comments_for_file(run_id, file_id)
    db.close()
    assert len(comments) == 1


# ---------------------------------------------------------------------------
# Node: render_report_node
# ---------------------------------------------------------------------------

def test_render_report_node_creates_file(base_state: ReviewState, tmp_db: str, tmp_path: Path):
    run_id = "testrun001"
    cfg = AppConfig.from_dict_full(base_state["config_dict"])
    report_path = str(tmp_path / "report.md")
    cfg.output.report_path = report_path
    state = {**base_state, "config_dict": cfg.to_dict_full()}

    _insert_test_run(tmp_db, run_id, base_state["pr_url"])

    db = DB(tmp_db)
    meta = PRMeta(run_id=run_id, pr_url=base_state["pr_url"], title="Test PR", author="alice",
                  base_branch="main", head_branch="feat", files_changed=1,
                  additions=5, deletions=0, raw_json="{}")
    db.upsert_pr_meta(meta)
    db.close()

    result = render_report_node(state)
    assert result["phase"] == "render_report"
    assert Path(report_path).exists()
    content = Path(report_path).read_text()
    assert "Test PR" in content


# ---------------------------------------------------------------------------
# Full graph smoke test (no LLM calls)
# ---------------------------------------------------------------------------

def test_full_graph_no_llm(base_state: ReviewState, tmp_db: str, tmp_path: Path):
    """Run the full graph with mocked git client and LLM."""
    run_id = "smoketest01"
    cfg = AppConfig.from_dict_full(base_state["config_dict"])
    cfg.output.report_path = str(tmp_path / "report.md")
    state = {
        **base_state,
        "run_id": run_id,
        "config_dict": cfg.to_dict_full(),
    }

    mock_meta = PRMeta(run_id="", pr_url=state["pr_url"], title="Smoke", author="tester",
                       base_branch="main", head_branch="feature", files_changed=1,
                       additions=3, deletions=0, raw_json="{}")
    mock_diff = FileDiff(id=None, run_id="", filename="src/app.py", status="modified",
                         additions=3, deletions=0,
                         patch="@@ -1,2 +1,4 @@\n context\n+line1\n+line2\n context")

    with patch("code_review_agent.agent.make_git_client") as mock_gc, \
         patch("code_review_agent.agent.LLMClient") as MockLLM:
        gc = MagicMock()
        gc.get_pr.return_value = mock_meta
        gc.get_file_diffs.return_value = [mock_diff]
        mock_gc.return_value = gc

        llm_instance = MagicMock()
        llm_instance.review.return_value = ({"comments": []}, 50, 0, 10, 300, "{}")
        llm_instance.reflect.return_value = ({"reflections": []}, 20, 0, 5, 100, "{}")
        MockLLM.return_value = llm_instance

        import sqlite3 as _sq3
        cp_path = tmp_db + ".langgraph.db"
        conn = _sq3.connect(cp_path, check_same_thread=False)
        from langgraph.checkpoint.sqlite import SqliteSaver
        checkpointer = SqliteSaver(conn)
        graph = _build_graph().compile(checkpointer=checkpointer)

        _insert_test_run(tmp_db, run_id, state["pr_url"])
        lg_config = {"configurable": {"thread_id": run_id}}
        result = graph.invoke(state, config=lg_config)
        conn.close()

    assert result["phase"] == "render_report"
    assert Path(cfg.output.report_path).exists()


# ───────────────────────────────────────────────────────────────────────────
# LLMClient retry / fatal-error behaviour
# ───────────────────────────────────────────────────────────────────────────

def _make_llm_client(max_retries: int = 2):
    from code_review_agent.config import ModelsConfig, ModelProfile
    from code_review_agent.llm_client import LLMClient
    cfg = AppConfig()
    cfg.models = ModelsConfig(profiles={"primary": ModelProfile(model="m", base_url="http://x")})
    cfg.review = ReviewConfig(llm_max_retries=max_retries)
    return LLMClient(cfg)


def _ok_response():
    usage = MagicMock(prompt_tokens=10, completion_tokens=5, prompt_tokens_details=None)
    msg = MagicMock()
    msg.content = '{"comments": []}'
    return MagicMock(usage=usage, choices=[MagicMock(message=msg)])


def test_llm_client_retries_transient_error_then_succeeds():
    """429 on the first call is retried; the second call succeeds."""
    from openai import RateLimitError
    from code_review_agent.llm_client import LLMClient

    client = _make_llm_client(max_retries=2)
    call_count = {"n": 0}

    def _side_effect(**_kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RateLimitError("rate limited", response=MagicMock(status_code=429), body={})
        return _ok_response()

    with patch.object(client, "_get_client") as mock_get, \
         patch("code_review_agent.llm_client.time.sleep") as mock_sleep:
        mock_get.return_value.chat.completions.create.side_effect = _side_effect
        parsed, *_ = client._chat_json("m", "sys", "user")

    assert call_count["n"] == 2
    mock_sleep.assert_called_once_with(1)  # 2^0 = 1s backoff before retry 1
    assert parsed == {"comments": []}


def test_llm_client_exhausts_retries_and_raises():
    """Transient errors on every attempt should raise LLMFatalError after max_retries."""
    from openai import APIConnectionError as OAIConnErr
    from code_review_agent.llm_client import LLMClient, LLMFatalError

    client = _make_llm_client(max_retries=2)

    with patch.object(client, "_get_client") as mock_get, \
         patch("code_review_agent.llm_client.time.sleep"):
        mock_get.return_value.chat.completions.create.side_effect = OAIConnErr(request=MagicMock())
        with pytest.raises(LLMFatalError, match="retries exhausted"):
            client._chat_json("m", "sys", "user")


def test_llm_client_fatal_401_raises_immediately():
    """HTTP 401 must raise LLMFatalError without any retry."""
    from openai import AuthenticationError
    from code_review_agent.llm_client import LLMClient, LLMFatalError

    client = _make_llm_client(max_retries=2)
    call_count = {"n": 0}

    def _side_effect(**_kwargs):
        call_count["n"] += 1
        raise AuthenticationError("invalid key", response=MagicMock(status_code=401), body={})

    with patch.object(client, "_get_client") as mock_get, \
         patch("code_review_agent.llm_client.time.sleep") as mock_sleep:
        mock_get.return_value.chat.completions.create.side_effect = _side_effect
        with pytest.raises(LLMFatalError):
            client._chat_json("m", "sys", "user")

    assert call_count["n"] == 1   # no retries
    mock_sleep.assert_not_called()


def test_llm_client_fatal_403_raises_immediately():
    """HTTP 403 via APIStatusError must raise LLMFatalError without any retry."""
    from openai import PermissionDeniedError
    from code_review_agent.llm_client import LLMClient, LLMFatalError

    client = _make_llm_client(max_retries=2)
    call_count = {"n": 0}

    def _side_effect(**_kwargs):
        call_count["n"] += 1
        raise PermissionDeniedError("forbidden", response=MagicMock(status_code=403), body={})

    with patch.object(client, "_get_client") as mock_get, \
         patch("code_review_agent.llm_client.time.sleep") as mock_sleep:
        mock_get.return_value.chat.completions.create.side_effect = _side_effect
        with pytest.raises(LLMFatalError):
            client._chat_json("m", "sys", "user")

    assert call_count["n"] == 1
    mock_sleep.assert_not_called()


# ───────────────────────────────────────────────────────────────────────────
# LangSmith run-ID chaining across resume
# ───────────────────────────────────────────────────────────────────────────

def test_db_update_langsmith_run_id(tmp_path: Path):
    """update_langsmith_run_id persists and is readable via get_run."""
    db_path = str(tmp_path / "test.db")
    db = DB(db_path)
    db.create_run("run1", "https://github.com/o/r/pull/1", {})
    db.update_langsmith_run_id("run1", "ls-uuid-aabbcc")
    row = db.get_run("run1")
    db.close()
    assert row["langsmith_run_id"] == "ls-uuid-aabbcc"


def test_db_langsmith_run_id_defaults_null(tmp_path: Path):
    """New runs have langsmith_run_id = None until explicitly set."""
    db_path = str(tmp_path / "test.db")
    db = DB(db_path)
    db.create_run("run1", "https://github.com/o/r/pull/1", {})
    row = db.get_run("run1")
    db.close()
    assert row.get("langsmith_run_id") is None


def test_run_review_stores_langsmith_run_id_on_first_run(tmp_path: Path):
    """First call to run_review must persist a non-null langsmith_run_id in the DB."""
    from code_review_agent import agent
    from code_review_agent.config import load_config
    from tests.test_e2e_prd import _fake_git_client, _FakeLLM, _base_config

    cfg = _base_config(tmp_path)
    tid = "lschain001"
    with patch.object(agent, "make_git_client", return_value=_fake_git_client()), \
         patch.object(agent, "LLMClient", return_value=_FakeLLM()):
        agent.run_review(pr_url="https://github.com/owner/repo/pull/1",
                         config=cfg, thread_id=tid, resume=False)

    db = DB(cfg.output.db_path)
    row = db.get_run(tid)
    db.close()
    assert row["langsmith_run_id"] is not None
    assert len(row["langsmith_run_id"]) > 0


def test_run_review_resume_uses_different_run_id_but_same_parent(tmp_path: Path):
    """On resume, lg_config gets a fresh run_id (not the stored langsmith_run_id),
    and the stored langsmith_run_id remains unchanged in the DB as the root anchor."""
    from code_review_agent import agent
    from tests.test_e2e_prd import _fake_git_client, _FakeLLM, _base_config

    cfg = _base_config(tmp_path)
    tid = "lschain002"

    # Run 1 — interrupt before llm_review
    with patch.object(agent, "make_git_client", return_value=_fake_git_client()), \
         patch.object(agent, "LLMClient", side_effect=RuntimeError("boom")):
        with pytest.raises(Exception):
            agent.run_review(pr_url="https://github.com/owner/repo/pull/1",
                             config=cfg, thread_id=tid, resume=False)

    db = DB(cfg.output.db_path)
    stored_ls_id = db.get_run(tid)["langsmith_run_id"]
    db.close()
    assert stored_ls_id is not None

    # Run 2 — resume; intercept lg_config by patching graph.invoke on the compiled graph
    invoke_configs: list[dict] = []
    original_build = agent._build_graph

    def _patched_build():
        compiled = original_build().compile(
            checkpointer=MagicMock()  # checkpointer replaced by run_review anyway
        )
        original_compiled_invoke = compiled.__class__.invoke

        def _capturing_invoke(self, state, config=None, **kwargs):
            invoke_configs.append(config or {})
            return original_compiled_invoke(self, state, config=config, **kwargs)

        compiled.__class__.invoke = _capturing_invoke
        return MagicMock(compile=MagicMock(return_value=compiled))

    # Simpler approach: patch graph.invoke directly via the SqliteSaver-compiled graph
    invoke_configs2: list[dict] = []

    _real_run_review = agent.run_review

    def _intercepting_run_review(pr_url, config, thread_id=None, resume=False):
        import sqlite3 as _sq
        from langgraph.checkpoint.sqlite import SqliteSaver as _SS

        captured = {}

        original_graph_invoke = None

        class _CapturingConn:
            def __init__(self, inner): self._inner = inner
            def __getattr__(self, name): return getattr(self._inner, name)

        # patch graph.invoke to capture config
        with patch("code_review_agent.agent.SqliteSaver") as mock_ss:
            real_conn = _sq.connect(config.output.db_path + ".langgraph.db", check_same_thread=False)
            real_saver = _SS(real_conn)
            mock_ss.return_value = real_saver

            compiled_holder = {}
            orig_build = agent._build_graph

            def _build_and_capture():
                g = orig_build()
                c = g.compile(checkpointer=real_saver)
                orig_invoke = c.invoke

                def _cap_invoke(state, config=None, **kw):
                    invoke_configs2.append(config or {})
                    return orig_invoke(state, config=config, **kw)

                c.invoke = _cap_invoke
                return MagicMock(compile=MagicMock(return_value=c))

            with patch("code_review_agent.agent._build_graph", side_effect=_build_and_capture):
                return _real_run_review(pr_url=pr_url, config=config,
                                        thread_id=thread_id, resume=resume)

    with patch.object(agent, "make_git_client", return_value=_fake_git_client()), \
         patch.object(agent, "LLMClient", return_value=_FakeLLM()):
        _intercepting_run_review(pr_url="https://github.com/owner/repo/pull/1",
                                 config=cfg, thread_id=tid, resume=True)

    assert invoke_configs2, "graph.invoke must have been called on resume"
    resume_config = invoke_configs2[0]
    resume_run_id = resume_config.get("run_id")

    # The resume run gets a fresh run_id — different from the stored root anchor
    assert resume_run_id is not None
    assert resume_run_id != stored_ls_id

    # The stored langsmith_run_id is unchanged (it stays as the root trace anchor)
    db = DB(cfg.output.db_path)
    assert db.get_run(tid)["langsmith_run_id"] == stored_ls_id
    db.close()


# ---------------------------------------------------------------------------
# _make_llm_cache_key
# ---------------------------------------------------------------------------

def test_make_llm_cache_key_deterministic():
    key1 = _make_llm_cache_key("run1", "deepseek-v4-pro", [3, 1, 2], 0, 0.7, "sys", "user")
    key2 = _make_llm_cache_key("run1", "deepseek-v4-pro", [3, 1, 2], 0, 0.7, "sys", "user")
    assert key1 == key2


def test_make_llm_cache_key_chunk_ids_order_independent():
    key_sorted = _make_llm_cache_key("run1", "model", [1, 2, 3], 0, 0.5, "sys", "user")
    key_reversed = _make_llm_cache_key("run1", "model", [3, 2, 1], 0, 0.5, "sys", "user")
    assert key_sorted == key_reversed


def test_make_llm_cache_key_differs_by_run_id():
    k1 = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys", "user")
    k2 = _make_llm_cache_key("run2", "model", [1], 0, 0.5, "sys", "user")
    assert k1 != k2


def test_make_llm_cache_key_differs_by_model():
    k1 = _make_llm_cache_key("run1", "model-a", [1], 0, 0.5, "sys", "user")
    k2 = _make_llm_cache_key("run1", "model-b", [1], 0, 0.5, "sys", "user")
    assert k1 != k2


def test_make_llm_cache_key_differs_by_temperature():
    k1 = _make_llm_cache_key("run1", "model", [1], 0, 0.0, "sys", "user")
    k2 = _make_llm_cache_key("run1", "model", [1], 0, 1.0, "sys", "user")
    assert k1 != k2


def test_make_llm_cache_key_differs_by_pass_idx():
    k1 = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys", "user")
    k2 = _make_llm_cache_key("run1", "model", [1], 1, 0.5, "sys", "user")
    assert k1 != k2


def test_make_llm_cache_key_differs_by_system_prompt():
    k1 = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys_v1", "user")
    k2 = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys_v2", "user")
    assert k1 != k2


def test_make_llm_cache_key_differs_by_user_prompt():
    k1 = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys", "diff_A")
    k2 = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys", "diff_B")
    assert k1 != k2


def test_make_llm_cache_key_none_temperature_differs_from_zero():
    k1 = _make_llm_cache_key("run1", "model", [1], 0, None, "sys", "user")
    k2 = _make_llm_cache_key("run1", "model", [1], 0, 0.0, "sys", "user")
    assert k1 != k2


def test_make_llm_cache_key_returns_hex_string():
    key = _make_llm_cache_key("run1", "model", [1], 0, 0.5, "sys", "user")
    assert len(key) == 64
    assert all(c in "0123456789abcdef" for c in key)
