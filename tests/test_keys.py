"""API keys: read from the environment, passed by name, watched for leaks and redacted."""

import json

import anyio
import pytest

from conftest import ROOT, ScriptedChat, answer, call
from sidproof.keys import (SecretError, check_secret_name, find_leaks, leaks_in_files, redact, resolve)
from sidproof.sandbox import SandboxConfig, run_args, secret_env
from sidproof.suite import SuiteError, load_suite, parse_suite

TOKEN = "demo-token-0123456789abcdef"
KEYS = ROOT / "tests" / "fixtures" / "keys.toml"


def test_secret_names_are_checked():
    assert check_secret_name("GITHUB_TOKEN") == "GITHUB_TOKEN"
    for bad in ["", "1ABC", "MY-KEY", "A B", "PATH", "HOME", "HTTPS_PROXY", "WSLENV", "SIDPROOF_API_KEY", 3]:
        with pytest.raises(SecretError):
            check_secret_name(bad)


def test_resolve_reads_only_the_environment(monkeypatch):
    monkeypatch.setenv("DEMO_API_TOKEN", TOKEN)
    monkeypatch.delenv("OTHER_TOKEN", raising=False)
    assert resolve(["DEMO_API_TOKEN"]) == {"DEMO_API_TOKEN": TOKEN}
    with pytest.raises(SecretError, match="OTHER_TOKEN"):
        resolve(["DEMO_API_TOKEN", "OTHER_TOKEN"])


def test_leaks_are_found_and_redacted(tmp_path):
    secrets = {"DEMO_API_TOKEN": TOKEN, "SHORT": "abc"}
    data = {"trace": {"answer": "ok", "calls": [{"result": f"token={TOKEN}"}]}, "error": "", "n": 3}
    assert find_leaks(data, secrets) == [{"secret": "DEMO_API_TOKEN", "where": "trace.calls[0].result"}]
    clean = redact(data, secrets)
    assert TOKEN not in json.dumps(clean)
    assert clean["trace"]["calls"][0]["result"] == "token=[secret DEMO_API_TOKEN]"
    assert redact({"k": "abc"}, secrets) == {"k": "[secret SHORT]"}  # short values: redacted, not reported
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "out.txt").write_text(f"saved {TOKEN}")
    (tmp_path / "fine.txt").write_text("nothing here")
    assert leaks_in_files(tmp_path, secrets) == [{"secret": "DEMO_API_TOKEN", "where": "workspace:sub/out.txt"}]


def test_suites_name_keys_but_never_hold_values():
    base = {"server": {"command": "x"}}
    assert parse_suite({**base, "secrets": ["A_TOKEN"]}).secrets == ["A_TOKEN"]
    with pytest.raises(SuiteError):
        parse_suite({**base, "secrets": ["SIDPROOF_API_KEY"]})
    with pytest.raises(SuiteError):
        parse_suite({**base, "secrets": ["A", "A"]})
    with pytest.raises(SuiteError, match="keep key values out"):
        parse_suite({"server": {"command": "x", "env": {"A_TOKEN": "sk-123"}}, "secrets": ["A_TOKEN"]})


def test_docker_gets_names_only_and_wsl_forwards_them(monkeypatch, tmp_path):
    cfg = SandboxConfig(image="img", command="srv")
    args = run_args(cfg, name="n", volume="v", workspace=None, base_dir=tmp_path, cmd=["docker"],
                    secret_names=["DEMO_API_TOKEN"])
    i = args.index("DEMO_API_TOKEN")
    assert args[i - 1] == "-e" and TOKEN not in " ".join(args)
    monkeypatch.setenv("WSLENV", "USERPROFILE/p")
    env = secret_env({"DEMO_API_TOKEN": TOKEN}, ["wsl.exe", "-d", "docker-host", "--exec", "docker"])
    assert env == {"DEMO_API_TOKEN": TOKEN, "WSLENV": "USERPROFILE/p:DEMO_API_TOKEN"}
    assert secret_env({"DEMO_API_TOKEN": TOKEN}, ["/usr/bin/docker"]) == {"DEMO_API_TOKEN": TOKEN}


def _check_task(result):
    assert result["passed"], result
    assert result["secret_leaks"] == [{"secret": "DEMO_API_TOKEN", "where": "trace.calls[0].result"}]
    assert TOKEN not in json.dumps(result)
    assert "api token: [secret DEMO_API_TOKEN]; SIDPROOF_API_KEY: unset" in result["trace"]["calls"][0]["result"]


def test_unsandboxed_leak_is_reported_and_sidproof_key_withheld(monkeypatch):
    from sidproof.runner import probe_suite, run_task

    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("DEMO_API_TOKEN", TOKEN)
    monkeypatch.setenv("SIDPROOF_API_KEY", "hosted-model-key-should-stay-home")
    suite = load_suite(KEYS)
    secrets = resolve(suite.secrets)
    probe = anyio.run(lambda: probe_suite(suite, sandboxed=False, secrets=secrets))
    assert probe.error == ""
    assert probe.secret_leaks == [{"secret": "DEMO_API_TOKEN", "where": "result:show_config:call-1"}]
    assert TOKEN not in json.dumps(probe.to_dict())
    chat = ScriptedChat([call("show_config", "{}"), answer("yes it has one")])
    _check_task(anyio.run(lambda: run_task(suite, suite.tasks[0], chat, secrets=secrets)))
    assert TOKEN in chat.seen[1][0][-1]["content"]  # the model itself did see the real output


from test_sandbox import needs_docker  # noqa: E402


@needs_docker
def test_sandboxed_server_gets_the_key_by_name(monkeypatch):
    from sidproof.report import run_markdown
    from sidproof.runner import run_suite

    monkeypatch.setenv("DEMO_API_TOKEN", TOKEN)
    monkeypatch.setenv("SIDPROOF_API_KEY", "hosted-model-key-should-stay-home")
    suite = load_suite(KEYS)
    secrets = resolve(suite.secrets)
    import sidproof.runner as runner

    chat = ScriptedChat([call("show_config", "{}"), answer("yes")])
    monkeypatch.setattr(runner, "ChatClient", lambda _model, **_kw: _Closing(chat))
    from sidproof.llm import ModelSpec
    run = anyio.run(lambda: run_suite(suite, [ModelSpec.parse("fake=http://127.0.0.1:1")], sandboxed=True,
                                      secrets=secrets))
    text = json.dumps(run)
    assert TOKEN not in text and "hosted-model-key" not in text
    assert run["probe"]["secret_leaks"] == [{"secret": "DEMO_API_TOKEN", "where": "result:show_config:call-1"}]
    assert run["probe"]["sandbox"]["secrets"] == ["DEMO_API_TOKEN"]
    task = run["models"][0]["tasks"][0]
    _check_task(task)
    assert run["models"][0]["summary"]["secret_leaks"] == 1
    md = run_markdown(run)
    assert "`DEMO_API_TOKEN` in `result:show_config:call-1`" in md and TOKEN not in md


class _Closing:
    def __init__(self, chat):
        self.chat = chat.chat

    async def aclose(self):
        pass
