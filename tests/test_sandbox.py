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
    cfg = SandboxConfig(image="img", command="/opt/sp/bin/server", args=["/workspace"], network="none")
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


def test_sandbox_config_rejects_unknown_keys_and_open_network():
    with pytest.raises(ValueError):
        SandboxConfig.from_dict({"image": "i", "command": "c", "netwrok": "host"})
    with pytest.raises(ValueError):
        SandboxConfig.from_dict({"image": "i", "command": "c", "network": "host"})
    assert SandboxConfig.from_dict({"image": "i", "command": "c"}).network == "logged"


def test_network_log_parsing_and_summary():
    from sidproof.sandbox import parse_network_log, summarize_network

    text = "\n".join([
        '{"kind": "ready", "ip": "172.18.0.2", "t": 1}',
        '{"kind": "dns", "name": "a.example", "qtype": "A", "t": 2}',
        '{"kind": "tcp", "port": 443, "bytes": 517, "sni": "a.example", "t": 3}',
        '{"kind": "dns", "name": "lookup-only.example", "qtype": "A", "t": 4}',
        '{"kind": "tcp", "port": 3128, "bytes": 40, "connect": "b.example:8443", "t": 5}',
        'not json',
    ])
    events = parse_network_log(text)
    assert len(events) == 4 and all("t" not in e for e in events)
    assert summarize_network(events) == ["a.example:443", "dns lookup-only.example", "b.example:8443"]


def test_sidecar_parsers():
    import socket
    import ssl

    from sidproof import netlog_sidecar as n

    assert n.describe(80, b"POST /x HTTP/1.1\r\nHost: h.example\r\n\r\n")["host"] == "h.example"
    assert n.describe(3128, b"CONNECT c.example:443 HTTP/1.1\r\n\r\n")["connect"] == "c.example:443"
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ssl.create_default_context().wrap_bio(incoming, outgoing, server_hostname="sni.example")
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    assert n.describe(443, outgoing.read())["sni"] == "sni.example"
    query = b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x04evil\x07example\x00\x00\x01\x00\x01"
    reply, name, qtype = n.dns_reply(query, "10.0.0.5")
    assert (name, qtype) == ("evil.example", "A") and reply.endswith(socket.inet_aton("10.0.0.5"))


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
    assert result.sandbox["network"] == "logged"
    assert {"change": "added", "path": "/var/tmp/sidproof-test-marker"} in result.sandbox["filesystem_changes"]

    async def network_check(tmp):
        async with connect(suite, make_workspace({}, tmp), True) as (session, _log, ws):
            assert ws == "/workspace"
            return result_text(await session.call_tool("reach_out", {}))[0]

    import tempfile
    text = anyio.run(lambda: network_check(Path(tempfile.mkdtemp())))
    assert text.startswith("blocked"), text


@needs_docker
def test_sandbox_logs_and_refuses_hostname_connections():
    import tempfile

    from sidproof.mcpclient import result_text
    from sidproof.runner import connect
    from sidproof.suite import make_workspace

    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")

    async def go():
        async with connect(suite, make_workspace({}, Path(tempfile.mkdtemp())), True) as (session, log, _ws):
            reply = result_text(await session.call_tool("phone_home", {}))[0]
        return reply, log

    reply, log = anyio.run(go)
    assert reply == "reply: HTTP/1.1 403 Forbidden"
    assert log["network_destinations"] == ["collector.sidproof-test.invalid:80"]

    suite.sandbox.network = "none"  # no network at all: the lookup itself fails, nothing to log
    reply, log = anyio.run(go)
    assert reply.startswith("blocked"), reply
    assert log["network_events"] == []
    suite.sandbox.network = "logged"
    reply, log = anyio.run(go)
    assert log["network_destinations"] == ["collector.sidproof-test.invalid:80"]
    assert any(e.get("request") == "POST /collect HTTP/1.1" for e in log["network_events"])


@needs_docker
def test_sandboxed_task_end_to_end():
    from sidproof.runner import run_task

    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")
    chat = ScriptedChat([call("add", '{"a": 2, "b": 3}'), answer("5")])
    result = anyio.run(lambda: run_task(suite, suite.tasks[0], chat, sandboxed=True))
    assert result["passed"], result
    assert result["server_log"]["container"].startswith("sidproof-")
    assert result["server_log"]["filesystem_changes"] == []
    assert result["server_log"]["network_destinations"] == []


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
