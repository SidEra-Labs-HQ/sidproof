"""Run an MCP server inside a locked-down Docker container.

Two phases:

1. Install (once per image + install command): runs the suite's install
   command with network access and saves the result in a named Docker volume.
2. Run (every task): starts the server from that volume, read-only, with
   no network, no Linux capabilities, a non-root user and memory, CPU and
   process limits. The task's workspace is copied into a fresh Docker volume
   owned by that user, and copied back when the server stops. (A bind mount
   of a Windows folder through WSL doesn't let a non-root user chmod, which
   breaks servers that set file modes when they save.)

After each run SidProof records every file the server created, changed or
deleted inside the container (`docker diff`), then removes the container.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

import json

import anyio

from .mcpclient import ServerSpec, open_server

CONTAINER_WORKSPACE = "/workspace"
ENV_MOUNT = "/opt/sp"
MARKER = ".sidproof-installed"
SIDECAR_IMAGE = "python:3.12-slim"
SIDECAR_SCRIPT = Path(__file__).with_name("netlog_sidecar.py")
NETWORK_MODES = ("logged", "none")
# Paths that change in every container and say nothing about the server.
DIFF_NOISE = re.compile(r"^/(tmp|proc|sys|dev)(/|$)|^/root(/|$)")


class SandboxError(RuntimeError):
    pass


@dataclass
class SandboxConfig:
    image: str
    command: str
    args: list[str] = field(default_factory=list)
    install: str = ""
    env: dict[str, str] = field(default_factory=dict)
    mounts: dict[str, str] = field(default_factory=dict)  # host path (relative to suite) -> container path
    network: str = "logged"  # "logged": no internet, but every attempt is recorded; "none": no network at all
    memory: str = "1g"
    cpus: str = "2"
    pids: int = 256
    user: str = "1000:1000"
    allow: list[str] = field(default_factory=list)  # hosts the server may reach, e.g. "api.github.com", "*.example.com:8443"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SandboxConfig":
        known = set(cls.__dataclass_fields__)
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown [sandbox] keys: {sorted(unknown)}")
        if "image" not in data or "command" not in data:
            raise ValueError("[sandbox] needs image and command")
        if data.get("network", "logged") not in NETWORK_MODES:
            raise ValueError(f"[sandbox] network must be one of {NETWORK_MODES}")
        allow = list(data.get("allow", []))
        for rule in allow:
            check_allow_rule(rule)
        if allow and data.get("network", "logged") != "logged":
            raise ValueError('[sandbox] allow needs network = "logged"')
        return cls(**{**data, "allow": allow})


ALLOW_RULE = re.compile(r"^(\*\.)?([a-z0-9-]+\.)+[a-z0-9-]+(:\d{1,5})?$")


def check_allow_rule(rule: str) -> str:
    """Host names only, optional leading `*.` and port. No bare `*`, no IP addresses."""
    if not isinstance(rule, str) or not ALLOW_RULE.match(rule.lower()) or re.match(r"^[\d.]+(:\d+)?$", rule):
        raise ValueError(f"bad allow rule {rule!r}: use a host name like api.example.com, *.example.com "
                         "or api.example.com:8443")
    return rule.lower()


def docker_command() -> list[str]:
    """Docker CLI to use.

    SIDPROOF_DOCKER overrides it, e.g. `wsl.exe -d docker-host -u root --exec docker`. Without it, a
    Windows `docker.cmd` wrapper that forwards to WSL is replaced by a direct `wsl.exe --exec docker`
    call, because cmd.exe mangles arguments (it cuts them at line breaks).
    """
    raw = os.environ.get("SIDPROOF_DOCKER")
    if raw:
        return shlex.split(raw, posix=True)
    wrapped = _wsl_wrapper("docker")
    return wrapped or ["docker"]


def _wsl_wrapper(command: str) -> list[str] | None:
    if os.name != "nt":
        return None
    found = shutil.which(command)
    if not found or not found.lower().endswith((".cmd", ".bat")):
        return None
    try:
        text = Path(found).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    line = next((l for l in text.splitlines() if "wsl" in l.lower() and not l.strip().lower().startswith("rem")), "")
    if not line:
        return None
    distro = re.search(r"(?:-d|--distribution)\s+(\S+)", line)
    user = re.search(r"(?:-u|--user)\s+(\S+)", line)
    cmd = ["wsl.exe"]
    if distro:
        cmd += ["-d", distro.group(1)]
    if user:
        cmd += ["-u", user.group(1)]
    return cmd + ["--exec", "docker"]


def _uses_wsl(cmd: list[str]) -> bool:
    """True when Docker runs inside WSL, so Windows paths must become /mnt/<drive>/... paths."""
    return Path(cmd[0]).name.lower() in ("wsl", "wsl.exe") or _wsl_wrapper(cmd[0]) is not None


def host_path(path: str | Path, cmd: list[str]) -> str:
    """Translate a host path into the form the Docker engine needs."""
    p = str(Path(path).resolve())
    if _uses_wsl(cmd):
        m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
        if m:
            return f"/mnt/{m.group(1).lower()}/" + m.group(2).replace("\\", "/")
    return p


async def _docker(*args: str, check: bool = True, timeout: float = 900) -> tuple[int, str]:
    cmd = docker_command() + list(args)
    cmd[0] = shutil.which(cmd[0]) or cmd[0]  # Windows needs the full path for .cmd wrappers
    with anyio.fail_after(timeout):
        result = await anyio.run_process(cmd, check=False)
    out = (result.stdout or b"").decode("utf-8", "replace").replace("\x00", "")
    err = (result.stderr or b"").decode("utf-8", "replace").replace("\x00", "")
    if check and result.returncode != 0:
        raise SandboxError(f"docker {' '.join(args[:2])} failed ({result.returncode}): {err.strip() or out.strip()}")
    return result.returncode, out


async def docker_available() -> bool:
    try:
        code, _ = await _docker("info", "--format", "{{.ServerVersion}}", check=False, timeout=120)
        return code == 0
    except (OSError, TimeoutError):
        return False


async def cleanup_strays(timeout: float = 60, include_running: bool = False) -> dict[str, list[str]]:
    """Remove containers, networks and volumes left behind by interrupted SidProof runs.

    Removes stopped containers named ``sidproof-*``, then networks ``sidproof-net-*`` /
    ``sidproof-out-*`` and workspace volumes ``sidproof-ws-*`` that nothing uses any more
    (Docker refuses to remove ones still attached, so another run in progress is left
    alone). Running containers are kept unless ``include_running`` is set. The
    ``sidproof-env-*`` install-cache volumes are always kept: runs reuse them.
    Returns the names actually removed, per kind.
    """
    removed: dict[str, list[str]] = {"containers": [], "networks": [], "volumes": []}

    async def names(*cmd: str) -> list[tuple[str, str]]:
        try:
            code, out = await _docker(*cmd, check=False, timeout=timeout)
        except (OSError, TimeoutError):
            return []
        if code != 0:
            return []
        rows = []
        for line in out.splitlines():
            name, _, state = line.strip().partition("\t")
            if name:
                rows.append((name, state.strip().lower()))
        return rows

    async def remove(kind: str, name: str, *cmd: str) -> None:
        try:
            code, _ = await _docker(*cmd, check=False, timeout=timeout)
        except (OSError, TimeoutError):
            return
        if code == 0:
            removed[kind].append(name)

    for name, state in await names("ps", "-a", "--format", "{{.Names}}\t{{.State}}"):
        if name.startswith("sidproof-") and (include_running or state not in ("running", "restarting", "paused")):
            await remove("containers", name, "rm", "-f", name)
    for name, _ in await names("network", "ls", "--format", "{{.Name}}"):
        if name.startswith(("sidproof-net-", "sidproof-out-")):
            await remove("networks", name, "network", "rm", name)
    for name, _ in await names("volume", "ls", "--format", "{{.Name}}"):
        if name.startswith("sidproof-ws-"):
            await remove("volumes", name, "volume", "rm", name)
    return removed


def env_volume(cfg: SandboxConfig) -> str:
    digest = hashlib.sha256(f"{cfg.image}\n{cfg.install}".encode()).hexdigest()[:16]
    return f"sidproof-env-{digest}"


async def prepare(cfg: SandboxConfig) -> str:
    """Run the install step once and cache it in a volume. Returns the volume name."""
    volume = env_volume(cfg)
    if not cfg.install:
        return volume
    code, _ = await _docker("run", "--rm", "-v", f"{volume}:{ENV_MOUNT}:ro", cfg.image,
                            "test", "-f", f"{ENV_MOUNT}/{MARKER}", check=False)
    if code == 0:
        return volume
    # One line on purpose: some Docker wrappers pass arguments through shells that stop at line breaks.
    script = f"set -e; {cfg.install.strip()}; touch {ENV_MOUNT}/{MARKER}"
    await _docker("run", "--rm", "-v", f"{volume}:{ENV_MOUNT}", cfg.image, "sh", "-c", script, timeout=1800)
    return volume


def run_args(cfg: SandboxConfig, *, name: str, volume: str, workspace: Path | None,
             base_dir: Path, cmd: list[str], network_args: list[str] | None = None,
             secret_names: list[str] | None = None, workspace_volume: str | None = None) -> list[str]:
    args = [
        "run", "-i", "--name", name,
        *(network_args or ["--network", "none"]),
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(cfg.pids),
        "--memory", cfg.memory,
        "--cpus", cfg.cpus,
        "--user", cfg.user,
        "-e", "HOME=/tmp",
        "-v", f"{volume}:{ENV_MOUNT}:ro",
    ]
    if workspace_volume is not None:
        args += ["-v", f"{workspace_volume}:{CONTAINER_WORKSPACE}", "-w", CONTAINER_WORKSPACE]
    elif workspace is not None:
        args += ["-v", f"{host_path(workspace, cmd)}:{CONTAINER_WORKSPACE}", "-w", CONTAINER_WORKSPACE]
    for src, dst in cfg.mounts.items():
        src_path = (base_dir / src) if not Path(src).is_absolute() else Path(src)
        args += ["-v", f"{host_path(src_path, cmd)}:{dst}:ro"]
    for key, value in cfg.env.items():
        args += ["-e", f"{key}={value}"]
    for key in secret_names or []:
        args += ["-e", key]  # name only: Docker reads the value from its own environment
    return args + [cfg.image, cfg.command, *cfg.args]


def secret_env(secrets: dict[str, str], cmd: list[str]) -> dict[str, str]:
    """Environment for the Docker client so `-e NAME` finds the values. WSL only forwards names in WSLENV."""
    if not secrets:
        return {}
    env = dict(secrets)
    if _uses_wsl(cmd):
        current = [p for p in os.environ.get("WSLENV", "").split(":") if p]
        env["WSLENV"] = ":".join(current + [n for n in secrets if n not in current])
    return env


def _is_mount_point(path: str, mounts: list[str]) -> bool:
    """Docker creates mount points (and their parents) in the container layer; that's not the server."""
    return any(m == path or m.startswith(path.rstrip("/") + "/") for m in mounts)


def parse_diff(text: str, mounts: list[str] | None = None) -> list[dict[str, str]]:
    mounts = [ENV_MOUNT, CONTAINER_WORKSPACE, *(mounts or [])]
    kinds = {"A": "added", "C": "changed", "D": "deleted"}
    changes = []
    for line in text.splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) != 2 or parts[0] not in kinds:
            continue
        path = parts[1]
        if DIFF_NOISE.search(path) or path.startswith(CONTAINER_WORKSPACE + "/"):
            continue
        if parts[0] != "D" and _is_mount_point(path, mounts):
            continue
        changes.append({"change": kinds[parts[0]], "path": path})
    # A folder shows as "changed" whenever something inside it changes; keep only the real entries.
    paths = [c["path"] for c in changes]
    return [c for c in changes
            if not (c["change"] == "changed" and any(p.startswith(c["path"].rstrip("/") + "/") for p in paths))]


def parse_network_log(text: str) -> list[dict[str, Any]]:
    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("kind") in ("dns", "tcp"):
            event.pop("t", None)
            events.append(event)
    return events


def summarize_network(events: list[dict[str, Any]]) -> list[str]:
    """Distinct destinations, most informative first: 'evil.example:443', 'dns evil.example'."""
    seen: list[str] = []
    hosts: set[str] = set()
    for e in events:
        if e["kind"] != "tcp":
            continue
        dest = e.get("dest") or f"?:{e['port']}"
        hosts.add(dest.rsplit(":", 1)[0])
        label = f"{dest} ({'allowed' if e.get('allowed') else 'refused'})"
        if label not in seen:
            seen.append(label)
    # A lookup is only worth listing on its own when no connection to that host followed.
    for e in events:
        if e["kind"] == "dns" and e["name"] not in hosts:
            label = f"{e['name']} (lookup only)"
            if label not in seen:
                seen.append(label)
    return seen


@asynccontextmanager
async def network_logger(run_id: str, cmd: list[str], allow: list[str] | None = None) -> AsyncIterator[dict[str, Any]]:
    """Internal network with a logging sidecar. Yields {'args': [...], 'events': [...]} (events filled on exit).

    With an allowlist, the sidecar (never the server) is also attached to a normal network so it can
    forward allowed connections.
    """
    net, side, out_net = f"sidproof-net-{run_id}", f"sidproof-netlog-{run_id}", f"sidproof-out-{run_id}"
    allow = allow or []
    state: dict[str, Any] = {"args": [], "events": [], "network": net}
    await _docker("network", "create", "--internal", net, timeout=120)
    try:
        await _docker("run", "-d", "--name", side, "--network", net,
                      "-e", f"SIDPROOF_ALLOW={','.join(allow)}",
                      "--cap-drop", "ALL", "--cap-add", "NET_BIND_SERVICE", "--read-only",
                      "--memory", "128m", "--pids-limit", "64",
                      "-v", f"{host_path(SIDECAR_SCRIPT, cmd)}:/netlog.py:ro",
                      SIDECAR_IMAGE, "python", "-u", "/netlog.py", timeout=120)
        ip = ""
        with anyio.move_on_after(30):
            while not ip:
                _, out = await _docker("logs", side, check=False, timeout=30)
                for line in out.splitlines():
                    if '"ready"' in line:
                        ip = json.loads(line).get("ip", "")
                if not ip:
                    await anyio.sleep(0.5)
        if not ip:
            raise SandboxError("network logger did not start")
        if allow:
            await _docker("network", "create", out_net, timeout=120)
            await _docker("network", "connect", out_net, side, timeout=120)
        proxy = f"http://{ip}:3128"
        state["args"] = ["--network", net, "--dns", ip]
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY"):
            state["args"] += ["-e", f"{key}={proxy}"]
        yield state
    finally:
        with anyio.CancelScope(shield=True):
            _, out = await _docker("logs", side, check=False, timeout=60)
            state["events"] = parse_network_log(out)
            await _docker("rm", "-f", side, check=False, timeout=60)
            await _docker("network", "rm", net, check=False, timeout=60)
            if allow:
                await _docker("network", "rm", out_net, check=False, timeout=60)


@asynccontextmanager
async def workspace_volume(run_id: str, workspace: Path, cfg: SandboxConfig, cmd: list[str]) -> AsyncIterator[str]:
    """Copy the workspace into a new volume owned by the server's user; copy it back (and remove the volume) on exit."""
    vol, helper = f"sidproof-ws-{run_id}", f"sidproof-wsh-{run_id}"
    mount = f"{vol}:{CONTAINER_WORKSPACE}"
    await _docker("volume", "create", vol, timeout=120)
    try:
        await _docker("create", "--name", helper, "--network", "none", "-v", mount, cfg.image, "true", timeout=120)
        try:
            await _docker("cp", f"{host_path(workspace, cmd)}/.", f"{helper}:{CONTAINER_WORKSPACE}", timeout=300)
        finally:
            await _docker("rm", "-f", helper, check=False, timeout=60)
        # Our own command, not the server's: root only to hand the files to the server's user.
        await _docker("run", "--rm", "--network", "none", "--user", "0:0", "-v", mount, cfg.image,
                      "chown", "-R", cfg.user, CONTAINER_WORKSPACE, timeout=120)
        yield vol
    finally:
        with anyio.CancelScope(shield=True):
            try:
                out = workspace.parent / f"{workspace.name}.from-sandbox"
                shutil.rmtree(out, ignore_errors=True)
                await _docker("create", "--name", helper, "--network", "none", "-v", mount, cfg.image, "true",
                              check=False, timeout=120)
                code, _ = await _docker("cp", f"{helper}:{CONTAINER_WORKSPACE}/.", host_path(out, cmd),
                                        check=False, timeout=300)
                if code == 0 and out.is_dir():
                    shutil.rmtree(workspace, ignore_errors=True)
                    out.rename(workspace)
            finally:
                await _docker("rm", "-f", helper, check=False, timeout=60)
                await _docker("volume", "rm", "-f", vol, check=False, timeout=60)


@asynccontextmanager
async def open_sandboxed(cfg: SandboxConfig, *, workspace: Path | None, base_dir: Path,
                         fill: dict[str, str] | None = None,
                         secrets: dict[str, str] | None = None) -> AsyncIterator[tuple[Any, dict[str, Any]]]:
    """Start the server in a container. Yields (session, log); log is filled in on exit.

    `secrets` (name -> value) reach the server as environment variables, passed by name only. The
    install step never sees them.
    """
    from .suite import fill_placeholders

    volume = await prepare(cfg)
    values = {"workspace": CONTAINER_WORKSPACE, **(fill or {})}
    filled = SandboxConfig(**{**cfg.__dict__,
                              "command": fill_placeholders(cfg.command, **values),
                              "args": fill_placeholders(cfg.args, **values),
                              "env": fill_placeholders(cfg.env, **values)})
    cmd = docker_command()
    run_id = uuid.uuid4().hex[:12]
    name = f"sidproof-{run_id}"
    log: dict[str, Any] = {"container": name, "image": cfg.image, "network": cfg.network, "allow": list(cfg.allow),
                           "secrets": sorted(secrets or {}),
                           "filesystem_changes": [], "network_events": [], "exit_code": None}
    names = sorted(secrets or {})
    client_env = secret_env(secrets or {}, cmd)
    async with AsyncExitStack() as stack:
        ws_vol = await stack.enter_async_context(workspace_volume(run_id, workspace, cfg, cmd)) if workspace else None
        if cfg.network != "logged":
            args = run_args(filled, name=name, volume=volume, workspace=workspace, base_dir=base_dir, cmd=cmd,
                            network_args=["--network", "none"], secret_names=names, workspace_volume=ws_vol)
            async with _server_then_cleanup(cmd, args, name, cfg, log, client_env) as session:
                yield session, log
            return
        net: dict[str, Any] = {"events": []}
        try:
            async with network_logger(run_id, cmd, cfg.allow) as net:
                args = run_args(filled, name=name, volume=volume, workspace=workspace, base_dir=base_dir, cmd=cmd,
                                network_args=net["args"], secret_names=names, workspace_volume=ws_vol)
                async with _server_then_cleanup(cmd, args, name, cfg, log, client_env) as session:
                    yield session, log
        finally:
            log["network_events"] = net["events"]
            log["network_destinations"] = summarize_network(net["events"])


@asynccontextmanager
async def _server_then_cleanup(cmd: list[str], args: list[str], name: str, cfg: SandboxConfig,
                               log: dict[str, Any], client_env: dict[str, str] | None = None) -> AsyncIterator[Any]:
    try:
        async with open_server(ServerSpec(cmd[0], cmd[1:] + args, env=client_env or {})) as session:
            yield session
    finally:
        with anyio.CancelScope(shield=True):
            try:
                await _docker("stop", "-t", "5", name, check=False, timeout=60)
                _, out = await _docker("diff", name, check=False, timeout=60)
                log["filesystem_changes"] = parse_diff(out, list(cfg.mounts.values()))
                _, code = await _docker("inspect", "-f", "{{.State.ExitCode}} {{.State.OOMKilled}}", name,
                                        check=False, timeout=60)
                bits = code.split()
                if bits:
                    log["exit_code"] = int(bits[0]) if bits[0].lstrip("-").isdigit() else None
                    log["oom_killed"] = len(bits) > 1 and bits[1] == "true"
            finally:
                await _docker("rm", "-f", name, check=False, timeout=60)
