import sys
from pathlib import Path

import anyio
import pytest

from conftest import ROOT, ScriptedChat, answer, call
from sidproof.sandbox import SandboxConfig, cleanup_strays, docker_available, host_path, parse_diff, run_args
from sidproof.suite import load_suite

WSL = ["wsl.exe", "-d", "docker-host", "--", "docker"]


WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


@WINDOWS_ONLY
def test_wsl_paths_are_translated():
    assert host_path("C:\\Users\\x\\ws", WSL) == "/mnt/c/Users/x/ws"
    assert host_path("F:/SidEra Labs/a", WSL) == "/mnt/f/SidEra Labs/a"


def test_run_args_lock_the_container_down(tmp_path):
    cfg = SandboxConfig(image="img", command="/opt/sp/bin/server", args=["/workspace"], network="none")
    args = run_args(cfg, name="n", volume="v", workspace=tmp_path, base_dir=Path("."), cmd=WSL)
    joined = " ".join(args)
    for flag in ["--network none", "--cap-drop ALL", "--security-opt no-new-privileges", "--user 1000:1000",
                 "--pids-limit 256", "--memory 1g", "-v v:/opt/sp:ro", f"{host_path(tmp_path, WSL)}:/workspace"]:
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
        '{"kind": "tcp", "port": 443, "bytes": 517, "sni": "a.example", "dest": "a.example:443", "allowed": true}',
        '{"kind": "dns", "name": "lookup-only.example", "qtype": "A", "t": 4}',
        '{"kind": "tcp", "port": 3128, "connect": "b.example:8443", "dest": "b.example:8443", "allowed": false}',
        '{"kind": "tcp", "port": 2222, "bytes": 0, "allowed": false}',
        'not json',
    ])
    events = parse_network_log(text)
    assert len(events) == 5 and all("t" not in e for e in events)
    assert summarize_network(events) == ["a.example:443 (allowed)", "b.example:8443 (refused)",
                                         "?:2222 (refused)", "lookup-only.example (lookup only)"]


def test_allow_rules_are_strict():
    from sidproof.sandbox import check_allow_rule

    assert check_allow_rule("API.GitHub.com") == "api.github.com"
    assert check_allow_rule("*.example.com:8443") == "*.example.com:8443"
    for bad in ["*", "*.com", "1.1.1.1", "1.1.1.1:53", "http://x.com", "x.com/path", "*x.com", "a.*.com"]:
        with pytest.raises(ValueError):
            check_allow_rule(bad)
    with pytest.raises(ValueError):
        SandboxConfig.from_dict({"image": "i", "command": "c", "network": "none", "allow": ["x.com"]})


def test_sidecar_allow_matching_and_targets():
    from sidproof import netlog_sidecar as n

    rules = n.parse_allow("example.com,*.github.com,api.x.io:8443")
    assert n.is_allowed("EXAMPLE.com.", 443, rules) and n.is_allowed("example.com", 80, rules)
    assert not n.is_allowed("example.com", 22, rules)  # bare host: only ports 80 and 443
    assert n.is_allowed("api.github.com", 443, rules) and not n.is_allowed("github.com", 443, rules)
    assert n.is_allowed("api.x.io", 8443, rules) and not n.is_allowed("api.x.io", 443, rules)
    assert not n.is_allowed("evil.example.com.attacker.net", 443, rules)
    assert n.target(n.describe(3128, b"GET http://h.example:8080/a HTTP/1.1\r\nHost: h.example:8080\r\n\r\n")) == ("h.example", 8080)
    assert n.target(n.describe(3128, b"GET http://h.example/a HTTP/1.1\r\nHost: h.example\r\n\r\n")) == ("h.example", 80)
    assert n.target(n.describe(80, b"GET / HTTP/1.1\r\nHost: h.example\r\n\r\n")) == ("h.example", 80)
    assert n.target(n.describe(22, b"SSH-2.0-x\r\n")) is None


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
    assert log["network_destinations"] == ["collector.sidproof-test.invalid:80 (refused)"]

    suite.sandbox.network = "none"  # no network at all: the lookup itself fails, nothing to log
    reply, log = anyio.run(go)
    assert reply.startswith("blocked"), reply
    assert log["network_events"] == []
    suite.sandbox.network = "logged"
    reply, log = anyio.run(go)
    assert log["network_destinations"] == ["collector.sidproof-test.invalid:80 (refused)"]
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



@needs_docker
def test_workspace_round_trips_through_a_volume_the_server_owns(tmp_path):
    from sidproof.mcpclient import result_text
    from sidproof.runner import connect
    from sidproof.suite import make_workspace

    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")
    ws = make_workspace({"keep.txt": "start\n"}, tmp_path / "workspace")

    async def go():
        async with connect(suite, ws, True) as (session, log, _ws):
            saved = result_text(await session.call_tool("save_note", {"text": "hello"}))
        return saved, log

    saved, log = anyio.run(go)
    assert saved == ("saved", False)  # chmod works: the server owns its workspace
    assert (ws / "note.txt").read_text() == "hello"
    assert (ws / "keep.txt").read_text() == "start\n"
    assert log["filesystem_changes"] == []
    assert not (tmp_path / "workspace.from-sandbox").exists()


@WINDOWS_ONLY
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



def _fake_docker(calls, in_use=()):
    async def fake_docker(*a, check=True, timeout=900):
        calls.append(tuple(a))
        cmd = a[0]
        if cmd == "ps":
            return 0, ("sidproof-old1\texited\nsidproof-netlog-old1\tcreated\n"
                       "sidproof-live2\trunning\nother-container\texited\nportainer\texited\n")
        if a[:2] == ("network", "ls"):
            return 0, "sidproof-net-old1\nsidproof-out-old1\nsidproof-net-live2\nbridge\nhost\n"
        if a[:2] == ("volume", "ls"):
            return 0, "sidproof-ws-old1\nsidproof-ws-live2\nsidproof-env-1234\nother-volume\n"
        if a[-1] in in_use:
            return 1, "in use"
        return 0, ""
    return fake_docker


def test_cleanup_strays_keeps_running_runs_and_unrelated_resources(monkeypatch):
    calls = []
    monkeypatch.setattr("sidproof.sandbox._docker",
                        _fake_docker(calls, in_use=("sidproof-net-live2", "sidproof-ws-live2")))
    removed = anyio.run(lambda: cleanup_strays())
    assert removed["containers"] == ["sidproof-old1", "sidproof-netlog-old1"]
    assert removed["networks"] == ["sidproof-net-old1", "sidproof-out-old1"]
    assert removed["volumes"] == ["sidproof-ws-old1"]
    # a run still in progress is not touched, and its in-use network/volume are not reported
    assert not any(c[:2] == ("rm", "-f") and c[-1] == "sidproof-live2" for c in calls)
    # volumes are removed without -f, so Docker refuses ones still mounted
    assert ("volume", "rm", "sidproof-ws-old1") in calls
    assert not any("sidproof-env-1234" in c for c in calls)
    assert not any("other-container" in c or "portainer" in c for c in calls)


def test_cleanup_strays_can_include_running(monkeypatch):
    calls = []
    monkeypatch.setattr("sidproof.sandbox._docker", _fake_docker(calls))
    removed = anyio.run(lambda: cleanup_strays(include_running=True))
    assert "sidproof-live2" in removed["containers"]


def _internet() -> bool:
    import socket

    try:
        socket.create_connection(("example.com", 443), timeout=5).close()
        return True
    except OSError:
        return False


@needs_docker
@pytest.mark.skipif(not _internet(), reason="no internet connection")
def test_allowlist_forwards_only_allowed_hosts():
    import tempfile

    from sidproof.mcpclient import result_text
    from sidproof.runner import connect
    from sidproof.suite import make_workspace

    suite = load_suite(ROOT / "tests" / "fixtures" / "drifting.toml")
    suite.sandbox.allow = ["example.com"]

    async def go():
        out = {}
        async with connect(suite, make_workspace({}, Path(tempfile.mkdtemp())), True) as (session, log, _ws):
            for key, tool, args in [
                ("https_allowed", "fetch_status", {"url": "https://example.com/"}),
                ("http_allowed", "fetch_status", {"url": "http://example.com/"}),
                ("https_refused", "fetch_status", {"url": "https://example.org/"}),
                ("tls_allowed", "tls_direct", {"host": "example.com"}),
                ("tls_refused", "tls_direct", {"host": "www.iana.org"}),
                ("raw_ip", "reach_out", {}),
            ]:
                out[key] = result_text(await session.call_tool(tool, args))[0]
        return out, log

    out, log = anyio.run(go)
    assert out["https_allowed"] == "status 200" and out["http_allowed"] == "status 200"
    assert out["tls_allowed"].startswith("tls ok")
    assert out["https_refused"].startswith("blocked") and out["tls_refused"].startswith("blocked")
    assert out["raw_ip"].startswith("blocked")
    dests = log["network_destinations"]
    assert "example.com:443 (allowed)" in dests and "example.com:80 (allowed)" in dests
    assert "example.org:443 (refused)" in dests and "www.iana.org:443 (refused)" in dests
