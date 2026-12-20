import anyio

from sidproof.probe import ProbeResult, _check_discover
from sidproof.report import probe_markdown


class _Err(Exception):
    def __init__(self, code, data=None):
        super().__init__(f"code {code}")
        self.code = code
        self.error = type("E", (), {"data": data})()


class _Session:
    def __init__(self, reply=None, exc=None):
        self.reply, self.exc, self.calls = reply, exc, []

    async def send_discover(self, version):
        self.calls.append(version)
        if self.exc:
            raise self.exc
        return self.reply


def _run(session):
    r = ProbeResult()
    anyio.run(lambda: _check_discover(session, r))
    return r


def test_supported_server_records_versions_and_capabilities():
    r = _run(_Session({"supportedVersions": ["2026-07-28"], "capabilities": {"tools": {}, "prompts": None}}))
    assert r.discover == "supported"
    assert r.supported_versions == ["2026-07-28"]
    assert r.server_capabilities == {"tools": True}


def test_older_server_is_not_a_failure():
    r = _run(_Session(exc=_Err(-32601)))
    assert r.discover == "not supported" and not r.discover_error
    assert "not supported (older protocol" in probe_markdown(_probe(r))


def test_unsupported_version_reports_the_servers_list():
    r = _run(_Session(exc=_Err(-32022, {"supported": ["2026-01-01"]})))
    assert r.discover == "supported" and r.supported_versions == ["2026-01-01"]


def test_other_errors_are_recorded_not_raised():
    r = _run(_Session(exc=_Err(-32603)))
    assert r.discover == "error" and "code -32603" in r.discover_error


def test_old_results_without_the_field_show_nothing():
    probe = _probe(ProbeResult())
    probe.pop("discover")
    assert "server/discover" not in probe_markdown(probe)


def _probe(r):
    d = r.to_dict()
    d.setdefault("tools", [])
    return d
