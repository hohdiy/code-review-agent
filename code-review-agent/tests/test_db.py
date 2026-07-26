from __future__ import annotations

import pytest

from code_review_agent.db import DB
from code_review_agent.models import (
    PRMeta, FileDiff, ReviewComment, TraceRecord, BudgetEntry
)


@pytest.fixture
def db(tmp_path):
    d = DB(str(tmp_path / "test.db"))
    yield d
    d.close()


def test_create_and_get_run(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {"key": "val"})
    row = db.get_run("run1")
    assert row is not None
    assert row["status"] == "running"
    assert row["pr_url"] == "https://github.com/owner/repo/pull/1"


def test_update_run_status(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    db.update_run_status("run1", "complete")
    assert db.get_run("run1")["status"] == "complete"


def test_upsert_and_get_pr_meta(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    meta = PRMeta(
        run_id="run1", pr_url="https://github.com/owner/repo/pull/1",
        title="Test PR", author="alice", base_branch="main", head_branch="feat",
        files_changed=3, additions=50, deletions=10, raw_json='{"id": 1}',
    )
    db.upsert_pr_meta(meta)
    got = db.get_pr_meta("run1")
    assert got.title == "Test PR"
    assert got.author == "alice"


def test_insert_and_get_file_diffs(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    diffs = [
        FileDiff(id=None, run_id="run1", filename="foo.py", status="modified",
                 additions=5, deletions=2, patch="@@ -1 +1 @@\n-old\n+new"),
        FileDiff(id=None, run_id="run1", filename="bar.py", status="added",
                 additions=10, deletions=0, patch="@@ -0,0 +1 @@\n+new"),
    ]
    ids = db.insert_file_diffs(diffs)
    assert len(ids) == 2

    got = db.get_file_diffs("run1")
    assert len(got) == 2
    assert got[0].filename in {"foo.py", "bar.py"}


def test_insert_and_get_comment(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    diffs = [FileDiff(id=None, run_id="run1", filename="foo.py", status="modified",
                      additions=1, deletions=0, patch="")]
    file_ids = db.insert_file_diffs(diffs)

    comment = ReviewComment(
        run_id="run1", file_id=file_ids[0], filename="foo.py",
        line_number=42, comment_body="SQL injection risk",
        confidence_score=0.9, confidence_class="HIGH",
        evidence="verbatim found", trace_id="trace1",
    )
    db.insert_comment(comment)
    comments = db.get_comments("run1")
    assert len(comments) == 1
    assert comments[0].comment_body == "SQL injection risk"


def test_get_cumulative_cost(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    entry = BudgetEntry(
        run_id="run1", event_time="2026-07-22T00:00:00Z",
        model="fallback", tokens_prompt_uncached=1000, tokens_prompt_cached=0,
        tokens_completion=200, cost_rmb=0.05, cumulative_cost_rmb=0.05,
    )
    db.insert_budget_entry(entry)
    assert db.get_cumulative_cost("run1") == pytest.approx(0.05)


def test_latest_incomplete_run(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    db.update_run_status("run1", "incomplete")
    row = db.get_latest_incomplete_run()
    assert row is not None
    assert row["run_id"] == "run1"


def test_file_has_review(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    diffs = [FileDiff(id=None, run_id="run1", filename="foo.py", status="modified",
                      additions=1, deletions=0, patch="")]
    [fid] = db.insert_file_diffs(diffs)
    assert not db.file_has_review("run1", fid)

    db.insert_comment(ReviewComment(
        run_id="run1", file_id=fid, filename="foo.py",
        line_number=1, comment_body="issue", confidence_score=0.9,
        confidence_class="HIGH", evidence="", trace_id="t1",
    ))
    assert db.file_has_review("run1", fid)


def test_migration_adds_reflect_columns_to_existing_db(tmp_path):
    db_path = str(tmp_path / "legacy.db")
    db1 = DB(db_path)
    cols = {row[1] for row in db1._conn.execute("PRAGMA table_info(review_comments)")}
    assert "reflect_score" in cols
    assert "reflect_note" in cols
    db1.close()

    # reopening an already-migrated db should be a no-op, not raise
    db2 = DB(db_path)
    cols2 = {row[1] for row in db2._conn.execute("PRAGMA table_info(review_comments)")}
    assert "reflect_score" in cols2
    db2.close()


def test_update_comment_reflection_and_get_comments_for_file(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    diffs = [FileDiff(id=None, run_id="run1", filename="foo.py", status="modified",
                      additions=1, deletions=0, patch="")]
    [fid] = db.insert_file_diffs(diffs)
    cid = db.insert_comment(ReviewComment(
        run_id="run1", file_id=fid, filename="foo.py",
        line_number=1, comment_body="issue", confidence_score=0.9,
        confidence_class="HIGH", evidence="", trace_id="t1",
    ))
    assert cid is not None

    db.update_comment_reflection(cid, 8, "confirmed real bug")
    comments = db.get_comments_for_file("run1", fid)
    assert len(comments) == 1
    assert comments[0].reflect_score == 8
    assert comments[0].reflect_note == "confirmed real bug"
    assert comments[0].id == cid


def test_delete_comment(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    diffs = [FileDiff(id=None, run_id="run1", filename="foo.py", status="modified",
                      additions=1, deletions=0, patch="")]
    [fid] = db.insert_file_diffs(diffs)
    cid = db.insert_comment(ReviewComment(
        run_id="run1", file_id=fid, filename="foo.py",
        line_number=1, comment_body="issue", confidence_score=0.9,
        confidence_class="HIGH", evidence="", trace_id="t1",
    ))
    db.delete_comment(cid)
    assert db.get_comments_for_file("run1", fid) == []


def test_mark_file_reflected_and_file_has_reflection(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    diffs = [FileDiff(id=None, run_id="run1", filename="foo.py", status="modified",
                      additions=1, deletions=0, patch="")]
    [fid] = db.insert_file_diffs(diffs)
    assert not db.file_has_reflection("run1", fid)
    db.mark_file_reflected("run1", fid)
    assert db.file_has_reflection("run1", fid)


# ──────────────────────── llm_call_cache ────────────────────────

def test_llm_cache_miss_returns_none(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    assert db.get_llm_cache("run1", "nonexistent_key") is None


def test_llm_cache_save_and_hit(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    payload = {"comments": [{"filename": "foo.py", "line_number": 1, "comment_body": "issue"}]}
    db.save_llm_cache("run1", "key_abc", payload, input_tokens=500, output_tokens=100, cost_rmb=0.05)
    got = db.get_llm_cache("run1", "key_abc")
    assert got is not None
    assert got["comments"][0]["comment_body"] == "issue"


def test_llm_cache_cost_rmb_stored(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    payload = {"comments": []}
    db.save_llm_cache("run1", "cost_key", payload, input_tokens=1000, output_tokens=200, cost_rmb=0.123)
    row = db._conn.execute(
        "SELECT cost_rmb FROM llm_call_cache WHERE run_id = ? AND cache_key = ?",
        ("run1", "cost_key"),
    ).fetchone()
    assert row is not None
    assert row[0] == pytest.approx(0.123)


def test_llm_cache_duplicate_key_is_ignored(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    first = {"comments": [{"comment_body": "first"}]}
    second = {"comments": [{"comment_body": "second"}]}
    db.save_llm_cache("run1", "same_key", first, 100, 50)
    db.save_llm_cache("run1", "same_key", second, 100, 50)  # INSERT OR IGNORE — must not raise
    got = db.get_llm_cache("run1", "same_key")
    assert got["comments"][0]["comment_body"] == "first"  # original preserved


def test_llm_cache_isolated_by_run_id(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    db.create_run("run2", "https://github.com/owner/repo/pull/2", {})
    payload = {"comments": []}
    db.save_llm_cache("run1", "shared_key", payload, 0, 0)
    assert db.get_llm_cache("run2", "shared_key") is None


def test_llm_cache_unicode_payload(db):
    db.create_run("run1", "https://github.com/owner/repo/pull/1", {})
    payload = {"comments": [{"comment_body": "潜在的 SQL 注入漏洞 🔐"}]}
    db.save_llm_cache("run1", "unicode_key", payload, 200, 80)
    got = db.get_llm_cache("run1", "unicode_key")
    assert "SQL 注入" in got["comments"][0]["comment_body"]
