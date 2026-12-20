"""Command line: `sidproof probe`, `run`, `compare`, `init` and `site`."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import anyio

from . import __version__
from .keys import SecretError, check_secret_name, missing, redact, resolve
from .llm import ModelSpec
from .mcpclient import ServerSpec
from .probe import probe_server
from .report import probe_markdown, run_markdown
from .runner import probe_suite, run_suite
from .sandbox import cleanup_strays, docker_available
from .suite import Suite, load_suite

WARNING = ("Not sandboxed: SidProof is starting the server as a normal process on this computer. "
           "Only do this with servers you trust.")


def _want_sandbox(suite: Suite, args: argparse.Namespace) -> bool | None:
    """True/False, or None after printing why we can't go on."""
    if args.no_sandbox and not getattr(args, "allow", None):
        print(WARNING, file=sys.stderr)
        return False
    if getattr(args, "allow", None):
        if suite.sandbox is None or args.no_sandbox:
            print("--allow only works with the sandbox.", file=sys.stderr)
            return None
        from .sandbox import check_allow_rule
        try:
            extra = [check_allow_rule(a) for a in args.allow]
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return None
        if suite.sandbox.network != "logged":
            print('--allow needs network = "logged" in the suite.', file=sys.stderr)
            return None
        suite.sandbox.allow = sorted(set(suite.sandbox.allow) | set(extra))
    if suite.sandbox is None:
        print(f"Suite {suite.name!r} has no [sandbox] section. Add one, or pass --no-sandbox "
              "to run the server directly on this computer (trusted servers only).", file=sys.stderr)
        return None
    if not anyio.run(docker_available):
        print("Docker isn't reachable, so the sandbox can't start. Start Docker (or set SIDPROOF_DOCKER, e.g. "
              "'wsl.exe -d docker-host -u root -- docker'), or pass --no-sandbox for trusted servers.", file=sys.stderr)
        return None
    return True


def _secrets(names: list[str], args: argparse.Namespace) -> dict[str, str] | None:
    """Suite secrets plus --secret names, read from the environment. None after printing why not."""
    try:
        wanted = sorted(set(names) | {check_secret_name(n) for n in (getattr(args, "secret", None) or [])})
    except SecretError as exc:
        print(str(exc), file=sys.stderr)
        return None
    gone = missing(wanted)
    if gone:
        print("This server needs API keys from environment variables. Set them in your shell first "
              "(SidProof never reads keys from files or the command line): " + ", ".join(gone), file=sys.stderr)
        return None
    return resolve(wanted)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "run"


def _write(out_dir: Path, stem: str, data: dict, markdown: str) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    jp, mp = out_dir / f"{stem}.json", out_dir / f"{stem}.md"
    jp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    mp.write_text(markdown, encoding="utf-8")
    return jp, mp


def cmd_probe(args: argparse.Namespace) -> int:
    if args.suite:
        suite = load_suite(args.suite)
        sandboxed = _want_sandbox(suite, args)
        if sandboxed is None:
            return 2
        name = suite.name
        secrets = _secrets(suite.secrets, args)
        if secrets is None:
            return 2
        result = anyio.run(lambda: probe_suite(suite, sandboxed=sandboxed, tokenizer_url=args.tokenizer,
                                               secrets=secrets))
    else:
        if not args.command:
            print("give --suite FILE or a server command after --", file=sys.stderr)
            return 2
        print(WARNING, file=sys.stderr)
        secrets = _secrets([], args)
        if secrets is None:
            return 2
        spec, name = ServerSpec(args.command[0], args.command[1:]), args.command[0]
        result = anyio.run(lambda: probe_server(spec, [], tokenizer_url=args.tokenizer))
    data = redact(result.to_dict(), secrets)
    md = probe_markdown(data, f"SidProof probe: {name}")
    if args.out:
        jp, mp = _write(Path(args.out), f"probe-{_slug(name)}", data, md)
        print(f"wrote {jp} and {mp}", file=sys.stderr)
    print(md)
    if result.error:
        return 1
    if args.strict:
        bad = [f"direct call {d['id']}: {d['detail']}" for d in data["direct"] if not d["passed"]]
        bad += [f"{f['rule']} in {f['where']}" for f in data["findings"] if f["severity"] == "high"]
        bad += [f"{f['rule']} in {f['where']}" for r in data["repeat"] for f in r["findings"]]
        bad += [f"exposed the key {leak['secret']}" for leak in data["secret_leaks"]]
        for line in bad:
            print(f"strict: {line}", file=sys.stderr)
        return 1 if bad else 0
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    suite = load_suite(args.suite)
    models = [ModelSpec.parse(m) for m in args.model]
    sandboxed = _want_sandbox(suite, args)
    if sandboxed is None:
        return 2
    secrets = _secrets(suite.secrets, args)
    if secrets is None:
        return 2

    def progress(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    tokenizer = args.tokenizer or (models[0].base_url if models else None)
    run = anyio.run(lambda: run_suite(suite, models, sandboxed=sandboxed, tokenizer_url=tokenizer, only=args.task or None,
                                      keep=args.keep, progress=progress, secrets=secrets,
                                      runs=args.runs, temperature=args.temperature))
    md = run_markdown(run)
    stem = f"{_slug(suite.name)}-{run['started'][:19].replace(':', '').replace('-', '')}"
    jp, mp = _write(Path(args.out), stem, run, md)
    print(md)
    print(f"wrote {jp} and {mp}", file=sys.stderr)
    silent = [m["model"] for m in run["models"] if m["summary"]["failure_causes"]["endpoint"]]
    if silent:
        print(f"{', '.join(silent)} gave no answer to at least one task: check its server. Those failures say "
              "nothing about the MCP server.", file=sys.stderr)
        return 2
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from .verdict import compare_markdown, compare_runs

    try:
        base, new = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (args.baseline, args.new))
        result = compare_runs(base, new)
    except (OSError, ValueError) as exc:
        print(f"can't compare: {exc}", file=sys.stderr)
        return 2
    md = compare_markdown(result)
    if args.markdown:
        Path(args.markdown).write_text(md, encoding="utf-8")
    print(md)
    return 0 if result["ok"] else 1


def cmd_init(args: argparse.Namespace) -> int:
    from .starter import starter_suite

    try:
        text = starter_suite(args.package, command=args.command_name)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    out = Path(args.out)
    if out.exists():
        print(f"{out} already exists; not overwriting it", file=sys.stderr)
        return 2
    out.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {out}. Next: sidproof probe --suite {out}")
    return 0


def cmd_site(args: argparse.Namespace) -> int:
    from .site import SiteError, build

    try:
        entries = build(Path(args.results), Path(args.out), include_unsandboxed=args.include_unsandboxed)
    except SiteError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    for en in entries:
        models = ", ".join(f"{m['model']} {m['summary']['passed']}/{m['summary']['tasks']}" for m in en.models)
        print(f"{en.suite}: {models}")
    print(f"wrote {Path(args.out) / 'index.html'}", file=sys.stderr)
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    """Remove containers, networks and volumes left behind by interrupted runs."""
    removed = anyio.run(lambda: cleanup_strays(timeout=float(args.timeout), include_running=args.include_running))
    total = sum(len(v) for v in removed.values())
    for kind, names in removed.items():
        for name in names:
            print(f"removed {kind}: {name}", file=sys.stderr)
    print(f"cleaned up {total} leftover sidproof resource(s)", file=sys.stderr)
    if not args.include_running:
        print("running containers were kept; pass --include-running if no other run is in progress", file=sys.stderr)
    return 0


def _positive(text: str) -> int:
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sidproof", description="Does this MCP server actually work?")
    parser.add_argument("--version", action="version", version=f"sidproof {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="list tools, token cost, hidden instructions and repeat-call drift")
    p.add_argument("--suite", help="suite file (uses its server and [[repeat]] calls)")
    p.add_argument("--tokenizer", help="llama-server URL for exact token counts")
    p.add_argument("--out", default="results", help="folder for JSON and Markdown output")
    p.add_argument("--allow", action="append", metavar="HOST",
                   help="let the sandboxed server reach this host (repeatable), e.g. api.github.com or *.example.com:8443")
    p.add_argument("--no-sandbox", action="store_true",
                   help="run the suite's server directly on this computer (trusted servers only)")
    p.add_argument("--secret", action="append", metavar="NAME",
                   help="pass this environment variable to the server as an API key (repeatable); "
                        "its value is kept out of all output")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 when a direct call fails, a key leaks or hidden instructions are found (no model needed)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- server command and args")
    p.set_defaults(func=cmd_probe)

    r = sub.add_parser("run", help="run a suite's tasks against one or more models")
    r.add_argument("suite", help="suite file (TOML)")
    r.add_argument("--model", action="append", required=True,
                   help="name=URL of an OpenAI-compatible server, e.g. qwen3.5-4b=http://127.0.0.1:8089")
    r.add_argument("--runs", type=_positive, default=1, metavar="N",
                   help="attempts per task; more than 1 shows how reliable each result is")
    r.add_argument("--temperature", type=float, help="model temperature (default: 0, or 0.4 with --runs above 1)")
    r.add_argument("--task", action="append", help="run only this task id (repeatable)")
    r.add_argument("--tokenizer", help="llama-server URL for exact token counts (default: first model)")
    r.add_argument("--out", default="results", help="folder for JSON and Markdown output")
    r.add_argument("--allow", action="append", metavar="HOST",
                   help="let the sandboxed server reach this host (repeatable), e.g. api.github.com or *.example.com:8443")
    r.add_argument("--no-sandbox", action="store_true",
                   help="run the server directly on this computer (trusted servers only)")
    r.add_argument("--secret", action="append", metavar="NAME",
                   help="pass this environment variable to the server as an API key (repeatable); "
                        "its value is kept out of all output")
    r.add_argument("--keep", action="store_true", help="keep each task's workspace for inspection")
    r.set_defaults(func=cmd_run)

    c = sub.add_parser("compare", help="compare a run with a saved one; exit 1 if it got worse")
    c.add_argument("baseline", help="run JSON to compare against")
    c.add_argument("new", help="run JSON to judge")
    c.add_argument("--markdown", metavar="FILE", help="also write the comparison here")
    c.set_defaults(func=cmd_compare)

    i = sub.add_parser("init", help="write a starter suite for a server on npm or PyPI")
    i.add_argument("package", help="pinned package, e.g. npm:@scope/server@1.2.3 or pypi:some-server==1.2.3")
    i.add_argument("--command", dest="command_name", help="the server's command, if it differs from the package name")
    i.add_argument("--out", default="suite.toml", help="file to write (default: suite.toml)")
    i.set_defaults(func=cmd_init)

    w = sub.add_parser("site", help="build the static leaderboard pages from run results")
    w.add_argument("results", nargs="?", default="results", help="folder of run JSON files (default: results)")
    w.add_argument("--out", default="docs", help="output folder (default: docs, which GitHub Pages can serve)")
    w.add_argument("--include-unsandboxed", action="store_true",
                   help="also publish runs made with --no-sandbox (left out by default)")
    w.set_defaults(func=cmd_site)

    u = sub.add_parser("cleanup", help="remove containers, networks and volumes left by interrupted runs")
    u.add_argument("--timeout", type=float, default=60, metavar="SECONDS",
                   help="timeout for each docker call during cleanup")
    u.add_argument("--include-running", action="store_true",
                   help="also remove running sidproof containers (only when no other run is in progress)")
    u.set_defaults(func=cmd_cleanup)

    args = parser.parse_args(argv)
    if getattr(args, "command", None) and args.command[:1] == ["--"]:
        args.command = args.command[1:]
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
