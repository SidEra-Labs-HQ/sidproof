"""Command line: `sidproof probe` and `sidproof run`."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import anyio

from . import __version__
from .llm import ModelSpec
from .mcpclient import ServerSpec
from .probe import probe_server
from .report import probe_markdown, run_markdown
from .runner import run_suite
from .suite import filled_repeat, load_suite, make_workspace

WARNING = ("SidProof starts the server as a normal process on this computer. "
           "Only test servers you trust until the sandbox mode lands.")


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
        spec, repeat, name = suite.server, suite.repeat, suite.name
        workspace = (Path(args.out) / "probe-workspace").resolve()
        make_workspace(suite.files, workspace)
        spec = spec.fill(workspace=str(workspace))
        repeat = filled_repeat(repeat, str(workspace))
    else:
        if not args.command:
            print("give --suite FILE or a server command after --", file=sys.stderr)
            return 2
        spec, repeat, name = ServerSpec(args.command[0], args.command[1:]), [], args.command[0]
    print(WARNING, file=sys.stderr)
    result = anyio.run(lambda: probe_server(spec, repeat, tokenizer_url=args.tokenizer))
    data = result.to_dict()
    md = probe_markdown(data, f"SidProof probe: {name}")
    if args.out:
        jp, mp = _write(Path(args.out), f"probe-{_slug(name)}", data, md)
        print(f"wrote {jp} and {mp}", file=sys.stderr)
    print(md)
    return 1 if result.error else 0


def cmd_run(args: argparse.Namespace) -> int:
    suite = load_suite(args.suite)
    models = [ModelSpec.parse(m) for m in args.model]
    print(WARNING, file=sys.stderr)

    def progress(msg: str) -> None:
        print(msg, file=sys.stderr, flush=True)

    tokenizer = args.tokenizer or (models[0].base_url if models else None)
    run = anyio.run(lambda: run_suite(suite, models, tokenizer_url=tokenizer, only=args.task or None,
                                      keep=args.keep, progress=progress))
    md = run_markdown(run)
    stem = f"{_slug(suite.name)}-{run['started'][:19].replace(':', '').replace('-', '')}"
    jp, mp = _write(Path(args.out), stem, run, md)
    print(md)
    print(f"wrote {jp} and {mp}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sidproof", description="Does this MCP server actually work?")
    parser.add_argument("--version", action="version", version=f"sidproof {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("probe", help="list tools, token cost, hidden instructions and repeat-call drift")
    p.add_argument("--suite", help="suite file (uses its server and [[repeat]] calls)")
    p.add_argument("--tokenizer", help="llama-server URL for exact token counts")
    p.add_argument("--out", default="results", help="folder for JSON and Markdown output")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- server command and args")
    p.set_defaults(func=cmd_probe)

    r = sub.add_parser("run", help="run a suite's tasks against one or more models")
    r.add_argument("suite", help="suite file (TOML)")
    r.add_argument("--model", action="append", required=True,
                   help="name=URL of an OpenAI-compatible server, e.g. qwen3.5-4b=http://127.0.0.1:8089")
    r.add_argument("--task", action="append", help="run only this task id (repeatable)")
    r.add_argument("--tokenizer", help="llama-server URL for exact token counts (default: first model)")
    r.add_argument("--out", default="results", help="folder for JSON and Markdown output")
    r.add_argument("--keep", action="store_true", help="keep each task's workspace for inspection")
    r.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    if getattr(args, "command", None) and args.command[:1] == ["--"]:
        args.command = args.command[1:]
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
