"""Tests for multi-language security rules in diff_analyzer."""
from __future__ import annotations

import pytest

from code_review_agent.models import FileDiff
from code_review_agent.tools.diff_analyzer import analyze_diff


def _patch(added_line: str) -> str:
    return f"@@ -1,3 +1,4 @@\n context\n+{added_line}\n context"


def make_fd(added_line: str, filename: str = "src/app.py") -> FileDiff:
    return FileDiff(
        id=1, run_id="r1", filename=filename,
        status="modified", additions=1, deletions=0,
        patch=_patch(added_line),
    )


# ── Python ───────────────────────────────────────────────────────────────────

def test_python_sql_injection():
    result = analyze_diff(make_fd('cursor.execute(f"SELECT * FROM t WHERE id={x}")'))
    assert any("SQL" in f.message or "cursor" in f.message for f in result.findings)
    assert result.findings[0].severity == "critical"


def test_python_os_system():
    result = analyze_diff(make_fd("os.system(cmd)"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_python_pickle():
    result = analyze_diff(make_fd("data = pickle.loads(raw)"))
    assert result.findings
    assert result.findings[0].severity == "warning"


def test_python_yaml_load_unsafe():
    result = analyze_diff(make_fd("cfg = yaml.load(stream)"))
    assert result.findings
    assert any("yaml" in f.message.lower() for f in result.findings)


# ── Go ────────────────────────────────────────────────────────────────────────

def test_go_exec_command_injection():
    result = analyze_diff(make_fd('exec.Command(userInput + " extra")', filename="main.go"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_go_unsafe_pointer():
    result = analyze_diff(make_fd("var p unsafe.Pointer = &x", filename="util.go"))
    assert result.findings
    assert any("unsafe" in f.message.lower() for f in result.findings)


# ── Java ──────────────────────────────────────────────────────────────────────

def test_java_runtime_exec():
    result = analyze_diff(make_fd("Runtime.getRuntime().exec(cmd);", filename="App.java"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_java_object_input_stream():
    result = analyze_diff(make_fd("ObjectInputStream ois = new ObjectInputStream(in);", filename="Deser.java"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_java_new_random():
    result = analyze_diff(make_fd("Random rand = new Random();", filename="Util.java"))
    assert result.findings
    assert "Random" in result.findings[0].message or "random" in result.findings[0].message.lower()


# ── TypeScript / JavaScript ───────────────────────────────────────────────────

def test_ts_child_process_exec():
    result = analyze_diff(make_fd("child_process.exec(userCmd);", filename="server.ts"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_ts_dangerous_html():
    result = analyze_diff(make_fd("return <div dangerouslySetInnerHTML={{__html: val}} />;", filename="Comp.tsx"))
    assert result.findings
    assert any("XSS" in f.message or "dangerously" in f.message for f in result.findings)


def test_ts_inner_html():
    result = analyze_diff(make_fd("el.innerHTML = userContent;", filename="widget.ts"))
    assert result.findings


# ── Ruby ──────────────────────────────────────────────────────────────────────

def test_ruby_backtick_injection():
    result = analyze_diff(make_fd('`ls #{dir}`', filename="script.rb"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_ruby_marshal_load():
    result = analyze_diff(make_fd("obj = Marshal.load(data)", filename="loader.rb"))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_ruby_instance_eval():
    result = analyze_diff(make_fd("instance_eval(user_code)", filename="plugin.rb"))
    assert result.findings
    assert result.findings[0].severity == "warning"


def test_ruby_send_params():
    result = analyze_diff(make_fd("model.send(params[:action])", filename="controller.rb"))
    assert result.findings
    assert result.findings[0].severity == "critical"


# ── Language-agnostic ─────────────────────────────────────────────────────────

def test_hardcoded_password():
    result = analyze_diff(make_fd('password = "hunter2"'))
    assert result.findings
    assert result.findings[0].severity == "critical"


def test_no_findings_on_clean_code():
    result = analyze_diff(make_fd("x = compute(a, b)"))
    assert result.findings == []


def test_one_finding_per_line():
    # Line matches both eval and exec patterns; should only produce 1 finding
    result = analyze_diff(make_fd("eval(exec(x))"))
    assert len(result.findings) == 1
