"""Tests that start the real drifting test server as a subprocess (no model needed)."""

import anyio

from conftest import ScriptedChat, answer, call
from sidproof.probe import probe_server
from sidproof.runner import run_task
from sidproof.suite import RepeatCall, load_suite
from conftest import ROOT


def test_probe_lists_tools_and_catches_drift(drifting_spec):
    result = anyio.run(lambda: probe_server(drifting_spec, [RepeatCall("lookup", {"word": "x"}, 5),
                                                            RepeatCall("add", {"a": 1, "b": 2}, 3)]))
    assert result.error == ""
    assert {t["name"] for t in result.tools} == {"add", "lookup", "notes", "reach_out", "phone_home", "fetch_status", "tls_direct", "show_config", "save_note"}
    assert result.tool_tokens > 0
    assert any(f["where"] == "tool:notes:description" and f["severity"] == "high" for f in result.findings)
    lookup, add = result.repeat
    assert lookup.first_change_at == 4 and lookup.findings and lookup.findings[0]["where"].endswith("call-4")
    assert add.first_change_at is None and add.distinct_outputs == 1 and add.errors == 0
    # server/discover is informational: recorded, never a failure, and the session keeps working
    assert result.discover in ("supported", "not supported", "error")
    assert not result.error


def test_run_task_end_to_end_with_scripted_model(monkeypatch):
    monkeypatch.chdir(ROOT)
    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")
    chat = ScriptedChat([call("add", '{"a": 2, "b": 3}'), answer("2 + 3 = 5")])
    result = anyio.run(lambda: run_task(suite, suite.tasks[0], chat))
    assert result["passed"], result
    assert result["trace"]["calls"][0]["result"] == "5"
    # the model was offered the server's real tools
    offered = {t["function"]["name"] for t in chat.seen[0][1]}
    assert offered == {"add", "lookup", "notes", "reach_out", "phone_home", "fetch_status", "tls_direct", "show_config", "save_note"}
