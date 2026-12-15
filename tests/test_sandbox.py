from pathlib import Path

import anyio
import pytest

from conftest import ROOT, ScriptedChat, answer, call
from sidproof.sandbox import SandboxConfig, docker_available, host_path, parse_diff, run_args
from sidproof.suite import load_suite

WSL = ["wsl.exe", "-d", "docker-host", "--", "docker"]


def test_wsl_paths_are_translated():
    assert host_path("C:\\Users\\x\\ws", WSL) == "/mnt/c/Users/x/ws"
    assert host_path("F:/SidEra Labs/a", WSL) == "/mnt/f/SidEra Labs/a"


def test_run_args_lock_the_container_down():
    cfg = SandboxConfig(image="img", command="/opt/sp/bin/server", args=["/workspace"])
    args = run_args(cfg, name="n", volume="v", workspace=Path("C:/ws"), base_dir=Path("."), cmd=WSL)
    joined = " ".join(args)
    for flag in ["--network none", "--cap-drop ALL", "--security-opt no-new-privileges", "--user 1000:1000",
                 "--pids-limit 256", "--memory 1g", "-v v:/opt/sp:ro", "/mnt/c/ws:/workspace"]:
        assert flag in joined
    assert args[-3:] == ["img", "/opt/sp/bin/server", "/workspace"]


def test_diff_drops_noise_mount_points_and_parent_folders():
    text = "C /opt\nA /opt/sp\nC /var\nC /var/tmp\nA /var/tmp/x\nA /tmp/cache\nD /etc/hosts\nA /srv\n"
    assert parse_diff(text, ["/srv"]) == [
        {"change": "added", "path": "/var/tmp/x"},
        {"change": "deleted", "path": "/etc/hosts"},
    ]


def test_sandbox_config_rejects_unknown_keys():
    with pytest.raises(ValueError):
        SandboxConfig.from_dict({"image": "i", "command": "c", "netwrok": "host"})


needs_docker = pytest.mark.skipif(not anyio.run(docker_available), reason="Docker isn't reachable")


@needs_docker
def test_sandboxed_probe_logs_writes_and_blocks_network(monkeypatch):
    from sidproof.mcpclient import result_text
    from sidproof.probe import ProbeResult, probe_session
    from sidproof.runner import connect, probe_suite
    from sidproof.suite import make_workspace

    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")
    result = anyio.run(lambda: probe_suite(suite, sandboxed=True))
    assert result.error == ""
    assert result.sandbox["network"] == "none"
    assert {"change": "added", "path": "/var/tmp/sidproof-test-marker"} in result.sandbox["filesystem_changes"]

    async def network_check(tmp):
        async with connect(suite, make_workspace({}, tmp), True) as (session, _log, ws):
            assert ws == "/workspace"
            return result_text(await session.call_tool("reach_out", {}))[0]

    import tempfile
    text = anyio.run(lambda: network_check(Path(tempfile.mkdtemp())))
    assert text.startswith("blocked"), text


@needs_docker
def test_sandboxed_task_end_to_end():
    from sidproof.runner import run_task

    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")
    chat = ScriptedChat([call("add", '{"a": 2, "b": 3}'), answer("5")])
    result = anyio.run(lambda: run_task(suite, suite.tasks[0], chat, sandboxed=True))
    assert result["passed"], result
    assert result["server_log"]["container"].startswith("sidproof-")
    assert result["server_log"]["filesystem_changes"] == []


def test_windows_wsl_wrapper_becomes_direct_exec(tmp_path, monkeypatch):
    import os
    import shutil

    from sidproof import sandbox

    wrapper = tmp_path / "docker.cmd"
    wrapper.write_text('@echo off\nrem runs docker in WSL\nwsl.exe -d my-distro -u root --cd "%CD%" -- docker %*\n',
                       encoding="utf-8")
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(shutil, "which", lambda c: str(wrapper) if c == "docker" else None)
    monkeypatch.delenv("SIDPROOF_DOCKER", raising=False)
    assert sandbox.docker_command() == ["wsl.exe", "-d", "my-distro", "-u", "root", "--exec", "docker"]
