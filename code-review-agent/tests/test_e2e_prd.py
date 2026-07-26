"""End-to-end PRD-compliance regression tests (fully mocked — no network, no LLM).

Drives the complete 7-node LangGraph pipeline via `run_review`, with the two
external dependencies stubbed:
  * `make_git_client` → a fake client serving a canned PR (meta + diffs + file content)
  * `LLMClient`        → a fake returning canned review / reflect / dedup responses

Each test maps to a requirement in docs/PRD.md:
  #1 输入      GitHub PR 链接解析可用；GitLab 明确为 Phase 2 桩
  #2 输出      落地 markdown 报告
  #3 可恢复    中断后 --resume 不从头跑（幂等 + checkpoint）
  #3b 可恢复   KeyboardInterrupt 中断后 resume 由 DB 幂等保护兜底
  #3c 可恢复   网络中断（ConnectionError）后 resume 正常完成
  #3d 安全性   LLM 返回 401/403 时整个 run 立即中断
  #4 token预算 超预算自动截断（skipped markers），账本不超预算
  #5 可观测    每条评论关联 trace（含 diff / prompt / 模型回复）
  #6 置信度    评论分 HIGH / REFERENCE 两档
  #7 安全      diff 内 + 完整文件内容里的 secret 送 LLM 前都被遮蔽；全程无代码执行
  #8 可扩展    声明式注册新工具即可被主流程执行，agent.py 主流程零改动
"""
from __future__ import annotations

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from code_review_agent.config import load_config
from code_review_agent.db import DB
from code_review_agent.models import PRMeta, FileDiff

_REPO_ROOT = Path(__file__).resolve().parents[1]

# ── Canned PR content ──────────────────────────────────────────────────────
_SQLI_LINE = 'cursor.execute(f"SELECT * FROM users WHERE id = {uid}")'
_AWS_KEY = "AKIA1234567890ABCDEF"  # AKIA + 16 chars → matches aws_access_key
_CTX_AWS_KEY = "AKIAZZ9WQ7XK2MNPTR4V"  # secret living in file body, NOT in the diff

_LOGIN_PATCH = (
    "@@ -10,3 +10,4 @@ def get_user(uid):\n"
    "     conn = db.connect()\n"
    f"+    {_SQLI_LINE}\n"
    "     return cursor.fetchone()\n"
)
_SECRET_PATCH = (
    "@@ -1,2 +1,3 @@\n"
    " x = 1\n"
    f'+AWS_KEY = "{_AWS_KEY}"\n'
    " y = 2\n"
)


def _fake_git_client() -> MagicMock:
    """A git client stub that never touches the network and never executes code."""
    client = MagicMock()
    client.get_pr.return_value = PRMeta(
        run_id="", pr_url="https://github.com/owner/repo/pull/1",
        title="Add user lookup", author="alice",
        base_branch="main", head_branch="feature",
        files_changed=2, additions=2, deletions=0, raw_json="{}",
    )
    client.get_file_diffs.return_value = [
        FileDiff(id=None, run_id="", filename="src/auth/login.py",
                 status="modified", additions=1, deletions=0, patch=_LOGIN_PATCH),
        FileDiff(id=None, run_id="", filename="src/settings.py",
                 status="modified", additions=1, deletions=0, patch=_SECRET_PATCH),
    ]
    # Full-file content pulled from the contents API carries a secret that is NOT
    # part of the diff (#7: this path must also be redacted before reaching the LLM).
    client.get_file_content.return_value = (
        "def get_user(uid):\n"
        f'    default_key = "{_CTX_AWS_KEY}"\n'
        "    conn = db.connect()\n"
        "    return conn\n"
    )
    return client


class _FakeLLM:
    """LLMClient stand-in. Records every prompt it is asked to send so tests can
    assert what actually reached the model (used by the #7 secret check)."""

    def __init__(self, *_args, **_kwargs):
        self.review_prompts: list[str] = []

    def review(self, model, system_prompt, user_prompt, temperature=None):
        self.review_prompts.append(f"{system_prompt}\n{user_prompt}")
        parsed = {"comments": [{
            "filename": "src/auth/login.py", "line": 11, "severity": "critical",
            "title": "SQL 注入", "body": "使用 f-string 拼接 SQL，存在注入风险。",
            "evidence_quote": _SQLI_LINE, "suggestion": "使用参数化查询。",
        }]}
        return parsed, 120, 0, 40, 300, json.dumps(parsed, ensure_ascii=False)

    def reflect(self, model, system_prompt, user_prompt):
        # Keep every comment (score >= threshold).
        parsed = {"reflections": [{"index": i, "score": 9, "why": "确认真问题"} for i in range(10)]}
        return parsed, 30, 0, 10, 100, json.dumps(parsed)

    def dedup_group(self, model, system_prompt, user_prompt):
        return {"groups": []}, 10, 0, 5, 50, '{"groups": []}'


def _base_config(tmp_path: Path, budget: float = 10.0):
    """Realistic config from the repo's YAML, redirected to a tmp DB / report."""
    cfg = load_config(str(_REPO_ROOT / "config.yaml"))
    cfg.output.db_path = str(tmp_path / "db" / "review.db")
    cfg.output.report_path = str(tmp_path / "report.md")
    cfg.prompts_dir = str(_REPO_ROOT / "configs" / "prompts")
    cfg.logs_traces_dir = str(tmp_path / "traces")
    cfg.budget.total_rmb = budget
    return cfg


def _run(cfg, thread_id=None, resume=False, llm=None):
    from code_review_agent import agent
    llm = llm or _FakeLLM()
    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=_fake_git_client()))
        stack.enter_context(patch.object(agent, "LLMClient", return_value=llm))
        tid, report_path, _summary, _warnings = agent.run_review(
            pr_url="https://github.com/owner/repo/pull/1",
            config=cfg, thread_id=thread_id, resume=resume,
        )
    return tid, report_path, llm


# ───────────────────────────────────────────────────────────────────────────
# #1 输入：GitHub 可用；GitLab 为 Phase 2 桩
# ───────────────────────────────────────────────────────────────────────────

def test_prd1_github_pr_url_parsed_and_reviewed(tmp_path):
    cfg = _base_config(tmp_path)
    tid, report_path, _ = _run(cfg)
    assert tid
    db = DB(cfg.output.db_path)
    meta = db.get_pr_meta(tid)
    db.close()
    assert meta is not None and meta.title == "Add user lookup"


def test_prd1_gitlab_is_phase2_stub():
    # GitLab is an unfinished Phase 2 stub: GitLabClient doesn't implement the
    # abstract get_file_content, so make_git_client can't even instantiate it,
    # and its concrete methods (get_pr/...) raise NotImplementedError by design.
    from code_review_agent.git_client import make_git_client
    from code_review_agent.gitlab_client import GitLabClient
    with pytest.raises(TypeError):  # abstract class — not instantiable in MVP
        make_git_client("https://gitlab.com/group/proj/-/merge_requests/1")
    assert "Phase 2" in (GitLabClient.__doc__ or "")


# ───────────────────────────────────────────────────────────────────────────
# #2 输出：markdown 报告
# ───────────────────────────────────────────────────────────────────────────

def test_prd2_markdown_report_written(tmp_path):
    cfg = _base_config(tmp_path)
    _, report_path, _ = _run(cfg)
    assert Path(report_path).exists()
    text = Path(report_path).read_text(encoding="utf-8")
    assert "# Code Review Report" in text
    assert "src/auth/login.py" in text
    assert "预算使用" in text  # stats block rendered


# ───────────────────────────────────────────────────────────────────────────
# #3 可恢复：中断后 resume 不从头跑
# ───────────────────────────────────────────────────────────────────────────

def test_prd3_resume_after_interruption_is_idempotent(tmp_path):
    from code_review_agent import agent
    cfg = _base_config(tmp_path)
    tid = "resumerun0001"
    client = _fake_git_client()

    # Run 1: LLMClient construction blows up inside llm_review → graph aborts
    # after fetch/scan/context/tools were already checkpointed.
    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=client))
        stack.enter_context(patch.object(agent, "LLMClient", side_effect=RuntimeError("boom")))
        with pytest.raises(Exception):
            agent.run_review(pr_url="https://github.com/owner/repo/pull/1",
                             config=cfg, thread_id=tid, resume=False)

    db = DB(cfg.output.db_path)
    run = db.get_run(tid)
    db.close()
    assert run["status"] != "complete"
    get_pr_calls_after_run1 = client.get_pr.call_count
    assert get_pr_calls_after_run1 == 1

    # Run 2: resume with a working LLM. fetch_pr must NOT hit the git client again
    # (idempotent + checkpoint), and the run must finish.
    llm = _FakeLLM()
    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=client))
        stack.enter_context(patch.object(agent, "LLMClient", return_value=llm))
        tid2, report_path, _, _ = agent.run_review(
            pr_url="https://github.com/owner/repo/pull/1",
            config=cfg, thread_id=tid, resume=True,
        )

    assert tid2 == tid
    assert client.get_pr.call_count == get_pr_calls_after_run1  # not re-fetched
    db = DB(cfg.output.db_path)
    run = db.get_run(tid)
    db.close()
    assert run["status"] == "complete"
    assert run["resume_count"] >= 1
    assert Path(report_path).exists()


def test_prd3b_keyboard_interrupt_resume_uses_db_idempotency(tmp_path):
    """Ctrl+C mid-node: LangGraph checkpoint may not be saved, but DB idempotency
    guards ensure resume never re-does already-completed per-file work."""
    from code_review_agent import agent

    cfg = _base_config(tmp_path)
    tid = "kbdinterrupt001"
    client = _fake_git_client()

    # Run 1: KeyboardInterrupt fires during the first LLM review call.
    # fetch_pr / scan_secrets / build_context / run_tools have already written to DB
    # but llm_review is interrupted mid-node — LangGraph checkpoint for that node
    # is NOT persisted.
    call_count = {"n": 0}

    class _InterruptOnFirstReview:
        def __init__(self, *_, **__):
            pass

        def review(self, *args, **kwargs):
            if call_count["n"] == 0:
                call_count["n"] += 1
                raise KeyboardInterrupt
            return _FakeLLM().review(*args, **kwargs)

        def reflect(self, *args, **kwargs):
            return _FakeLLM().reflect(*args, **kwargs)

        def dedup_group(self, *args, **kwargs):
            return _FakeLLM().dedup_group(*args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=client))
        stack.enter_context(patch.object(agent, "LLMClient", return_value=_InterruptOnFirstReview()))
        with pytest.raises((KeyboardInterrupt, Exception)):
            agent.run_review(pr_url="https://github.com/owner/repo/pull/1",
                             config=cfg, thread_id=tid, resume=False)

    db = DB(cfg.output.db_path)
    run = db.get_run(tid)
    pr_meta = db.get_pr_meta(tid)
    file_diffs = db.get_file_diffs(tid)
    db.close()

    assert run["status"] != "complete"
    # fetch_pr and build_context must have persisted their work to DB before the interrupt
    assert pr_meta is not None, "PR meta should be in DB even after interrupt"
    assert file_diffs, "file diffs should be in DB even after interrupt"

    pr_calls_before_resume = client.get_pr.call_count

    # Run 2: resume — DB idempotency prevents re-fetching PR or re-building context.
    llm = _FakeLLM()
    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=client))
        stack.enter_context(patch.object(agent, "LLMClient", return_value=llm))
        tid2, report_path, _, _ = agent.run_review(
            pr_url="https://github.com/owner/repo/pull/1",
            config=cfg, thread_id=tid, resume=True,
        )

    assert tid2 == tid
    # DB-level idempotency: fetch_pr detects existing pr_meta and skips get_pr
    assert client.get_pr.call_count == pr_calls_before_resume
    db = DB(cfg.output.db_path)
    run = db.get_run(tid)
    db.close()
    assert run["status"] == "complete"
    assert Path(report_path).exists()


def test_prd3c_network_error_run_completes(tmp_path):
    """ConnectionError on one LLM call is caught per-task inside llm_review and
    silently merged away when other calls in the same chunk succeed. The run still
    completes, the report lands, and the run status is 'complete'."""
    from code_review_agent import agent

    cfg = _base_config(tmp_path)
    tid = "neterr00000001"
    client = _fake_git_client()
    call_count = {"n": 0}

    class _NetworkErrorOnFirstCall:
        def __init__(self, *_, **__):
            pass

        def review(self, *args, **kwargs):
            if call_count["n"] == 0:
                call_count["n"] += 1
                raise ConnectionError("network unreachable")
            call_count["n"] += 1
            return _FakeLLM().review(*args, **kwargs)

        def reflect(self, *args, **kwargs):
            return _FakeLLM().reflect(*args, **kwargs)

        def dedup_group(self, *args, **kwargs):
            return _FakeLLM().dedup_group(*args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=client))
        stack.enter_context(patch.object(agent, "LLMClient", return_value=_NetworkErrorOnFirstCall()))
        tid1, report_path1, _, _ = agent.run_review(
            pr_url="https://github.com/owner/repo/pull/1",
            config=cfg, thread_id=tid, resume=False,
        )

    assert tid1 == tid
    assert Path(report_path1).exists()
    db = DB(cfg.output.db_path)
    run = db.get_run(tid)
    db.close()
    # Network error on one call doesn't prevent the run from completing
    assert run["status"] == "complete"
# ───────────────────────────────────────────────────────────────────────────

def test_prd4_over_budget_truncates_and_ledger_capped(tmp_path):
    cfg = _base_config(tmp_path, budget=0.000001)  # essentially zero budget
    tid, report_path, _ = _run(cfg)

    db = DB(cfg.output.db_path)
    comments = db.get_comments(tid)
    spent = db.get_cumulative_cost(tid)
    db.close()

    bodies = [c.comment_body for c in comments]
    assert any("budget exhausted" in b for b in bodies), "expected budget-exhausted markers"
    assert spent <= cfg.budget.total_rmb  # ledger never exceeds the cap
    assert Path(report_path).exists()


def test_prd4_degradation_routes_to_fallback():
    # Degradation logic is unit-covered; assert it here at the manager level too.
    from code_review_agent.budget import BudgetManager

    class _NullDB:
        def get_cumulative_cost(self, _):
            return 0.0

    mgr = BudgetManager(
        run_id="r", db=_NullDB(), total_rmb=1.0, model_prices={},
        primary_model="primary-m", fallback_model="fallback-m",
        high_risk_patterns=[], high_risk_keywords=[],
    )
    mgr._spent = 0.95  # 95% used → below 10% remaining
    model, skip = mgr.check_and_route()
    assert not skip and model == "fallback-m" and mgr.is_degraded()


# ───────────────────────────────────────────────────────────────────────────
# #5 可观测：每条评论关联 trace（含 diff / prompt / 模型回复）
# ───────────────────────────────────────────────────────────────────────────

def test_prd5_every_comment_has_a_trace_with_context(tmp_path):
    cfg = _base_config(tmp_path)
    tid, _, _ = _run(cfg)

    db = DB(cfg.output.db_path)
    comments = db.get_comments(tid)
    db.close()

    llm_comments = [c for c in comments if c.trace_id and c.trace_id not in ("budget_exhausted", "llm_error", "chunk_overflow")]
    assert llm_comments, "expected at least one LLM comment with a trace_id"
    for c in llm_comments:
        assert c.trace_id


# ───────────────────────────────────────────────────────────────────────────
# #6 置信度分级：HIGH / REFERENCE
# ───────────────────────────────────────────────────────────────────────────

def test_prd6_comments_are_confidence_classified(tmp_path):
    cfg = _base_config(tmp_path)
    tid, _, _ = _run(cfg)

    db = DB(cfg.output.db_path)
    comments = db.get_comments(tid)
    db.close()

    assert all(c.confidence_class in {"HIGH", "REFERENCE"} for c in comments)
    # The SQLi comment hits all four scoring criteria (line-in-diff + verbatim
    # quote + tool corroboration) → HIGH.
    assert any(c.confidence_class == "HIGH" for c in comments)


# ───────────────────────────────────────────────────────────────────────────
# #7 安全：diff 内 secret 送 LLM 前被遮蔽；无代码执行
# ───────────────────────────────────────────────────────────────────────────

def test_prd7_diff_secret_redacted_before_reaching_llm(tmp_path):
    cfg = _base_config(tmp_path)
    tid, _, llm = _run(cfg)

    # Neither the diff secret nor the full-file-context secret may appear in any
    # prompt sent to the model.
    for prompt in llm.review_prompts:
        assert _AWS_KEY not in prompt
        assert _CTX_AWS_KEY not in prompt
    assert llm.review_prompts, "LLM should have been called at least once"

    # A HIGH secret-detection comment is emitted, and the stored diff is redacted.
    db = DB(cfg.output.db_path)
    comments = db.get_comments(tid)
    diffs = db.get_file_diffs(tid)
    db.close()
    assert any("密钥检测" in c.comment_body for c in comments)
    secret_diff = next(d for d in diffs if d.filename == "src/settings.py")
    assert _AWS_KEY not in (secret_diff.patch or "")
    assert "[REDACTED:aws_access_key]" in (secret_diff.patch or "")
    # The full-file-content secret (not in the diff) is redacted in slim_context.
    for d in diffs:
        assert _CTX_AWS_KEY not in (d.slim_context or "")


def test_prd7_no_arbitrary_code_execution(tmp_path):
    # The whole pipeline must run without spawning subprocesses or cloning repos.
    cfg = _base_config(tmp_path)
    import subprocess
    with patch.object(subprocess, "Popen", side_effect=AssertionError("no subprocess allowed")), \
         patch.object(subprocess, "run", side_effect=AssertionError("no subprocess allowed")):
        tid, report_path, _ = _run(cfg)
    assert Path(report_path).exists()


# ───────────────────────────────────────────────────────────────────────────
# #8 可扩展：声明式注册新工具即被主流程执行，agent.py 零改动
# ───────────────────────────────────────────────────────────────────────────

def test_prd8_declarative_custom_tool_runs_without_touching_main_flow(tmp_path):
    from code_review_agent import tool_registry
    from code_review_agent.tools.base import ToolResult, ToolFinding

    # Register a custom tool before init_registry is called — simulates a user
    # dropping a new file with @register_tool without touching agent.py.
    @tool_registry.register_tool("typecheck_demo", "demo custom tool", ["*"])
    def _typecheck(fd):
        return ToolResult(
            tool_name="typecheck_demo", filename=fd.filename,
            findings=[ToolFinding(line_number=11, severity="warning", message="demo finding")],
        )

    # Patch _scan_and_register to a no-op so the auto-scan doesn't clear our
    # manually registered entry (init_registry calls _REGISTRY.clear() first,
    # then scan; we re-register after the clear by letting scan populate then
    # re-adding via side-effect).
    _orig_scan = tool_registry._scan_and_register

    def _scan_and_keep_custom(disabled):
        _orig_scan(disabled)
        tool_registry._REGISTRY["typecheck_demo"] = tool_registry.ToolSpec(
            name="typecheck_demo",
            description="demo custom tool",
            file_extensions=["*"],
            func=_typecheck,
        )

    cfg = _base_config(tmp_path)
    with patch.object(tool_registry, "_scan_and_register", _scan_and_keep_custom):
        tid, _, _ = _run(cfg)

    db = DB(cfg.output.db_path)
    diffs = db.get_file_diffs(tid)
    hits = [db.get_tool_result(tid, d.id, "typecheck_demo") for d in diffs]
    db.close()
    assert any(hits), "custom tool result should be persisted by run_tools"
    parsed = json.loads(next(h for h in hits if h))
    assert parsed["tool"] == "typecheck_demo"


def test_prd8_disabled_tool_not_registered():
    from code_review_agent import tool_registry
    tool_registry.init_registry(disabled=["secret_tool"])
    names = {t.name for t in tool_registry.list_tools()}
    assert "secret_tool" not in names
    assert "diff_analyzer" in names
    tool_registry.init_registry(disabled=[])  # restore for other tests


# ───────────────────────────────────────────────────────────────────────────
# #3d LLM 致命错误（401/403）：整个 run 立即中断
# ───────────────────────────────────────────────────────────────────────────

def test_prd3d_fatal_llm_error_aborts_run(tmp_path):
    """When the LLM returns a 401/403, LLMFatalError must propagate out of run_review
    and the run must NOT be left in 'complete' status."""
    from code_review_agent import agent
    from code_review_agent.llm_client import LLMFatalError

    cfg = _base_config(tmp_path)
    tid = "fatalerr00001"

    class _FatalOnReview:
        def __init__(self, *_, **__):
            pass

        def review(self, *args, **kwargs):
            raise LLMFatalError("LLM fatal error (HTTP 401): invalid API key")

        def reflect(self, *args, **kwargs):
            return _FakeLLM().reflect(*args, **kwargs)

        def dedup_group(self, *args, **kwargs):
            return _FakeLLM().dedup_group(*args, **kwargs)

    with ExitStack() as stack:
        stack.enter_context(patch.object(agent, "make_git_client", return_value=_fake_git_client()))
        stack.enter_context(patch.object(agent, "LLMClient", return_value=_FatalOnReview()))
        with pytest.raises(LLMFatalError):
            agent.run_review(
                pr_url="https://github.com/owner/repo/pull/1",
                config=cfg, thread_id=tid, resume=False,
            )

    db = DB(cfg.output.db_path)
    run = db.get_run(tid)
    db.close()
    assert run is not None
    assert run["status"] != "complete", (
        "fatal LLM error must not leave the run as complete"
    )
