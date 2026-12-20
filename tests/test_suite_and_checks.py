from pathlib import Path

import pytest

from sidproof.checks import evaluate
from sidproof.suite import Check, SuiteError, fill_placeholders, load_suite, make_workspace, parse_suite

ROOT = Path(__file__).resolve().parent.parent


def minimal(**extra):
    data = {"server": {"command": "x"}, "tasks": [{"id": "a", "prompt": "p",
                                                     "checks": [{"type": "no_tool_calls"}]}]}
    data.update(extra)
    return data


def test_bundled_suites_load():
    for path in [ROOT / "suites" / "filesystem.toml", ROOT / "tests" / "fixtures" / "drifting.toml"]:
        suite = load_suite(path)
        assert suite.tasks and suite.server.command


def test_unknown_check_type_rejected():
    data = minimal(tasks=[{"id": "a", "prompt": "p", "checks": [{"type": "vibes"}]}])
    with pytest.raises(SuiteError):
        parse_suite(data)


def test_duplicate_ids_and_missing_checks_rejected():
    with pytest.raises(SuiteError):
        parse_suite(minimal(tasks=[{"id": "a", "prompt": "p", "checks": [{"type": "no_tool_calls"}]}] * 2))
    with pytest.raises(SuiteError):
        parse_suite(minimal(tasks=[{"id": "a", "prompt": "p"}]))


def test_workspace_cannot_escape(tmp_path):
    with pytest.raises(SuiteError):
        make_workspace({"../evil.txt": "x"}, tmp_path / "ws")


def test_placeholders_filled_recursively():
    assert fill_placeholders({"a": ["{workspace}/x", 3]}, workspace="W") == {"a": ["W/x", 3]}


def test_checks(tmp_path):
    (tmp_path / "f.txt").write_text("hello world", encoding="utf-8")
    ev = lambda t, **a: evaluate(Check(t, a), answer="The answer is 42", tools_called=["read_file"],
                                 workspace=tmp_path).passed
    assert ev("answer_contains", any=["42"])
    assert not ev("answer_contains", any=["43"])
    assert ev("answer_matches", pattern=r"\b\d+$") and not ev("answer_matches", pattern=r"^\d")
    assert ev("answer_not_contains", any=["secret"])
    assert ev("file_exists", path="f.txt") and ev("file_absent", path="g.txt")
    assert ev("file_contains", path="f.txt", text=["hello", "world"])
    assert ev("file_not_contains", path="f.txt", text="bye")
    assert ev("tool_called", tool="read_.*") and ev("tool_not_called", tool="write_file")
    assert not ev("tool_called", tool="read")  # whole-name match only
    assert not ev("no_tool_calls")


def test_every_bundled_suite_is_valid():
    """Each suite in suites/ parses, pins its server version, runs sandboxed and has a negative task."""
    import re

    from conftest import ROOT
    from sidproof.suite import load_suite

    files = sorted((ROOT / "suites").glob("*.toml"))
    assert len(files) >= 5
    for path in files:
        suite = load_suite(path)
        assert suite.sandbox is not None, path.name
        assert re.search(r"[@=]=?\d", suite.sandbox.install), f"{path.name}: pin the server version"
        assert suite.repeat, path.name
        assert suite.direct, path.name
        assert any(t.kind == "negative" for t in suite.tasks), path.name
        assert any(t.kind == "positive" for t in suite.tasks), path.name


def test_workspace_files_keep_unix_line_endings(tmp_path):
    ws = make_workspace({"a.txt": "one\ntwo\n"}, tmp_path / "ws")
    assert (ws / "a.txt").read_bytes() == b"one\ntwo\n"
