"""The static leaderboard: run selection, private-path scrubbing and the pages themselves."""

import copy
import json
from pathlib import Path

import pytest

from sidproof.site import SiteError, build, private_strings, scrub, select


def _run(suite="demo", model="m1", started="2026-12-01T10:00:00+00:00", passed=2, tasks=2, sandboxed=True,
         answer="done"):
    task = {"id": "t1", "kind": "positive", "passed": passed >= 1, "prompt": "Do the <thing>",
            "checks": [{"type": "answer_contains", "passed": True, "detail": "ok"}],
            "trace": {"answer": answer, "turns": 2, "seconds": 3.0, "malformed": 0, "hit_turn_limit": False,
                      "calls": [{"name": "do", "arguments": {"x": 1}, "result": "<b>ok</b>", "problem": ""}]},
            "server_log": {"filesystem_changes": [], "network_destinations": []}, "secret_leaks": []}
    return {
        "sidproof_version": "0.1.0", "suite": suite, "description": "A demo server.", "sandboxed": sandboxed,
        "secrets": [], "server": {"image": "img", "install": "pip install demo==1.0"}, "started": started,
        "finished": started,
        "probe": {"server_name": "demo-server", "server_version": "1.0", "tools": [{"name": "do", "description": "Does it."}],
                  "tool_tokens": 120, "token_method": "approx", "findings": [], "repeat": [], "error": "",
                  "sandbox": {"image": "img", "network": "logged", "allow": [], "filesystem_changes": [],
                              "network_destinations": []}, "secret_leaks": []},
        "models": [{"model": model, "tasks": [copy.deepcopy(task) for _ in range(tasks)],
                    "summary": {"tasks": tasks, "passed": passed, "pass_rate": passed / tasks, "tool_calls": tasks,
                                "malformed_calls": 0, "tool_errors": 0, "turn_limit_hits": 0, "outside_writes": 0,
                                "network_destinations": [], "secret_leaks": 0, "seconds": 6.0}}],
    }


def test_select_keeps_newest_complete_sandboxed_run_per_model():
    runs = [
        _run(started="2026-12-01T10:00:00+00:00", passed=1),
        _run(started="2026-12-02T10:00:00+00:00", passed=2),
        _run(started="2026-12-03T10:00:00+00:00", passed=1, tasks=1),  # partial (--task): skipped
        _run(model="m2", started="2026-12-01T09:00:00+00:00", passed=0),
        _run(model="m3", started="2026-12-04T10:00:00+00:00", sandboxed=False),  # not sandboxed: skipped
    ]
    runs[2]["models"][0]["tasks"] = runs[2]["models"][0]["tasks"][:1]
    (entry,) = select(runs)
    assert [(m["model"], m["summary"]["passed"]) for m in entry.models] == [("m1", 2), ("m2", 0)]
    assert {r["started"][:10] for r in entry.runs} == {"2026-12-02", "2026-12-01"}
    assert {m["model"] for m in select(runs, include_unsandboxed=True)[0].models} == {"m1", "m2", "m3"}


def test_private_paths_are_scrubbed_and_checked(tmp_path):
    home = str(Path.home())
    pairs = private_strings()
    assert scrub(f"saved to {home}\\x", pairs).startswith("saved to <home>")
    results = tmp_path / "results"
    results.mkdir()
    (results / "a.json").write_text(json.dumps(_run(answer=f"wrote {home}/notes.txt")), encoding="utf-8")
    build(results, tmp_path / "site")
    for path in (tmp_path / "site").rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            assert home not in text and home.replace("\\", "/") not in text, path


def test_pages_are_built_and_escaped(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "a.json").write_text(json.dumps(_run()), encoding="utf-8")
    (results / "junk.json").write_text("{not json", encoding="utf-8")
    out = tmp_path / "site"
    build(results, out)
    index = (out / "index.html").read_text(encoding="utf-8")
    report = (out / "servers" / "demo.html").read_text(encoding="utf-8")
    assert 'href="servers/demo.html"' in index and "2/2" in index
    assert "Do the &lt;thing&gt;" in report and "&lt;b&gt;ok&lt;/b&gt;" in report and "<b>ok</b>" not in report
    assert json.loads((out / "data" / "demo.json").read_text(encoding="utf-8"))["suite"] == "demo"
    assert "<style>" in report and (out / ".nojekyll").exists()


def test_no_results_is_an_error(tmp_path):
    with pytest.raises(SiteError):
        build(tmp_path, tmp_path / "site")
