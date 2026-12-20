"""Repeated runs, failure causes, baseline comparison, direct calls and the starter suite."""

import copy
import json
import sys
import tomllib

import anyio
import pytest

from conftest import DRIFTING, answer, call
from sidproof import runner
from sidproof.cli import main
from sidproof.probe import definition_issues
from sidproof.report import run_markdown
from sidproof.runner import run_suite, summarize
from sidproof.site import build
from sidproof.starter import starter_suite
from sidproof.suite import SuiteError, load_suite, parse_suite
from sidproof.llm import ModelSpec
from sidproof.verdict import CompareError, compare_runs, failure_cause


def _suite(**extra):
    return parse_suite({
        "name": "demo", "server": {"command": sys.executable, "args": [str(DRIFTING)]},
        "tasks": [{"id": "add", "prompt": "2+3?", "checks": [{"type": "answer_contains", "any": ["5"]}]}],
        "direct": [{"id": "sum", "tool": "add", "arguments": {"a": 2, "b": 3}, "expect": "5"}], **extra})


class FakeClient:
    """Stands in for ChatClient: right on odd seeds, wrong on even ones."""

    made = []

    def __init__(self, model, temperature=0.0):
        self.temperature, self.seed, self.turn = temperature, None, 0
        FakeClient.made.append(self)

    async def chat(self, messages, tools):
        if messages[-1]["role"] == "user":
            return call("add", '{"a": 2, "b": 3}')
        return answer("5" if self.seed is None or self.seed % 2 else "no idea")

    async def aclose(self):
        pass


def _run(monkeypatch, runs, **kw):
    monkeypatch.setattr(runner, "ChatClient", FakeClient)
    return anyio.run(lambda: run_suite(_suite(**kw), [ModelSpec("m", "http://x")], runs=runs))


def test_repeated_runs_count_attempts_and_name_a_cause(monkeypatch):
    run = _run(monkeypatch, 3)
    (m,) = run["models"]
    assert run["temperature"] == 0.4 and FakeClient.made[-1].temperature == 0.4
    assert [a["passed"] for a in m["tasks"][0]["attempts"]] == [True, False, True]
    assert m["tasks"][0]["passed"] and m["tasks"][0]["attempts"][1]["cause"] == "model"
    s = m["summary"]
    assert (s["tasks"], s["passed"], s["attempts"], s["attempts_passed"]) == (1, 1, 3, 2)
    assert s["flaky"] == ["add"] and s["failure_causes"]["model"] == 1 and s["tool_calls"] == 3
    md = run_markdown(run)
    assert "2 of 3 attempts" in md and "  - attempt 2: FAIL (likely cause: model)" in md


def test_single_run_keeps_the_flat_shape_and_temperature_zero(monkeypatch):
    run = _run(monkeypatch, 1)
    task = run["models"][0]["tasks"][0]
    assert task["passed"] and "attempts" not in task and task["trace"]["calls"]
    assert run["temperature"] == 0.0 and FakeClient.made[-1].seed is None


def test_half_the_attempts_is_not_a_pass():
    s = summarize([runner.combine([{"id": "a", "kind": "positive", "passed": p} for p in (True, False)])])
    assert s["passed"] == 0 and s["attempts_passed"] == 1


def test_direct_calls_run_without_a_model(monkeypatch):
    run = _run(monkeypatch, 1, direct=[
        {"id": "right", "tool": "add", "arguments": {"a": 2, "b": 3}, "expect": "5"},
        {"id": "wrong", "tool": "add", "arguments": {"a": 2, "b": 3}, "expect": "6"},
        {"id": "refused", "tool": "add", "arguments": {"a": "x"}, "expect_error": True},
        {"id": "not-refused", "tool": "add", "arguments": {"a": 1, "b": 1}, "expect_error": True}])
    assert [d["passed"] for d in run["probe"]["direct"]] == [True, False, True, False]
    assert "FAIL: result lacks" in run_markdown(run)


def test_direct_calls_are_validated():
    with pytest.raises(SuiteError):
        _suite(direct=[{"tool": "add"}])
    with pytest.raises(SuiteError):
        _suite(direct=[{"id": "a", "tool": "add", "expect": "1"}] * 2)


def _attempt(calls=(), **trace):
    return {"trace": {"calls": [{"name": n, "problem": p} for n, p in calls], "error": "", "malformed": 0,
                      "hit_turn_limit": False, **trace}}


@pytest.mark.parametrize("attempt, direct, cause", [
    ({"trace": None, "error": "boom"}, {}, "server"),
    (_attempt(error="ConnectError"), {}, "endpoint"),
    (_attempt([("t", "timeout")]), {"t": True}, "server"),
    (_attempt([("t", "")]), {"t": False}, "server"),
    (_attempt([("t", "")]), {"t": True}, "model"),
    (_attempt([("t", "tool-error")]), {}, "unclear"),
    (_attempt([("t", ""), ("u", "")]), {"t": True}, "unclear"),
    (_attempt(), {}, "model"),
    (_attempt([("t", "")], hit_turn_limit=True), {}, "model"),
])
def test_failure_cause(attempt, direct, cause):
    assert failure_cause(attempt, "positive", direct) == cause


def _saved(passes, runs=3, **probe):
    tries = [{"id": "a", "kind": "positive", "passed": n < passes, "trace": {"error": ""}} for n in range(runs)]
    return {"suite": "s", "models": [{"model": "m", "tasks": [runner.combine(tries)]}],
            "probe": {"error": "", "tools": [{"name": "t", "description": "d", "input_schema": {}}], "findings": [],
                      "repeat": [], "direct": [], "tool_tokens": 10, "token_method": "x", **probe}}


def test_compare_flags_only_clear_regressions():
    assert compare_runs(_saved(3), _saved(3))["ok"]
    wobble = compare_runs(_saved(3), _saved(2))
    assert wobble["ok"] and wobble["tasks"][0]["change"] == "less reliable"
    assert not compare_runs(_saved(3), _saved(1))["ok"]
    assert compare_runs(_saved(2), _saved(0))["ok"]  # it was already unreliable
    assert not compare_runs(_saved(1, runs=1), _saved(0, runs=1))["ok"]


def test_compare_flags_safety_direct_calls_and_tool_changes():
    finding = {"rule": "hide-from-user", "where": "tool:t:description", "severity": "high", "evidence": "x"}
    worse = compare_runs(_saved(3), _saved(3, findings=[finding]))
    assert not worse["ok"] and "hide-from-user" in worse["regressions"][0]
    assert compare_runs(_saved(3, findings=[finding]), _saved(3, findings=[finding]))["ok"]
    ok = [{"id": "c", "tool": "t", "passed": True, "detail": ""}]
    bad = [{"id": "c", "tool": "t", "passed": False, "detail": "returned an error"}]
    assert not compare_runs(_saved(3, direct=ok), _saved(3, direct=bad))["ok"]
    changed = compare_runs(_saved(3), _saved(3, tools=[{"name": "t", "description": "new", "input_schema": {}}]))
    assert changed["ok"] and "changed definition: t" in changed["notes"][0]
    assert not compare_runs(_saved(3), _saved(3, error="it died"))["ok"]


def test_compare_refuses_unusable_input():
    other = {**_saved(3), "suite": "different"}
    silent = copy.deepcopy(_saved(0))
    silent["models"][0]["tasks"][0]["attempts"][0]["trace"]["error"] = "ConnectError"
    renamed = copy.deepcopy(_saved(3))
    renamed["models"][0]["model"] = "another"
    for new in (other, silent, renamed, {}):
        with pytest.raises(CompareError):
            compare_runs(_saved(3), new)


def test_compare_command_exit_codes(tmp_path, capsys):
    files = {}
    for name, run in {"good": _saved(3), "bad": _saved(0)}.items():
        files[name] = tmp_path / f"{name}.json"
        files[name].write_text(json.dumps(run), encoding="utf-8")
    report = tmp_path / "c.md"
    assert main(["compare", str(files["good"]), str(files["good"])]) == 0
    assert main(["compare", str(files["good"]), str(files["bad"]), "--markdown", str(report)]) == 1
    assert "passed 3/3 before, 0/3 now" in report.read_text(encoding="utf-8")
    assert main(["compare", str(files["good"]), str(tmp_path / "missing.json")]) == 2


def test_definition_issues():
    tools = [{"name": "ok", "description": "Fine.", "input_schema": {"properties": {"a": {"description": "A."}}}},
             {"name": "bad name!", "description": " ", "input_schema": {"properties": {"a": {}}, "required": ["a", "b"]}}]
    issues = definition_issues(tools)
    assert len(issues) == 4 and all(i.startswith("bad name!") for i in issues)


def test_site_shows_tries(monkeypatch, tmp_path):
    results = tmp_path / "r"
    results.mkdir()
    (results / "a.json").write_text(json.dumps(_run(monkeypatch, 3)), encoding="utf-8")
    build(results, tmp_path / "site", include_unsandboxed=True)
    page = (tmp_path / "site" / "servers" / "demo.html").read_text(encoding="utf-8")
    assert "2/3 tries" in page and "Try 2" in page and "2 of 3 tries passed" in page and "Likely cause" in page
    assert "Direct calls" in page and "as expected" in page


def test_starter_suite_is_valid(tmp_path):
    for package, command in (("npm:@scope/my-server@1.2.3", "my-server"), ("pypi:my_server==0.1", "my_server")):
        suite = parse_suite(tomllib.loads(starter_suite(package)))
        assert suite.name == command and suite.sandbox.command.endswith(command) and len(suite.tasks) == 2
    for bad in ("npm:server", "pypi:server", "server==1", "npm:a@1;rm", "pypi:a==1'"):
        with pytest.raises(ValueError):
            starter_suite(bad)
    out = tmp_path / "s.toml"
    assert main(["init", "npm:thing@1.0.0", "--out", str(out)]) == 0 and load_suite(out).tasks
    assert main(["init", "npm:thing@1.0.0", "--out", str(out)]) == 2
