"""`sidproof init`: a starter suite for a server on npm or PyPI."""

from __future__ import annotations

import json
import re

NPM = re.compile(r"^npm:((?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*)@(\d[\w.+-]*)$", re.I)
PYPI = re.compile(r"^pypi:([a-z0-9][\w.-]*)==(\d[\w.+!-]*)$", re.I)
COMMAND = re.compile(r"^[\w.-]+$")

TEMPLATE = """name = @NAME@
description = "What this server does, in one sentence."

[server]
command = @RUN@
args = @RUN_ARGS@

[sandbox]
image = @IMAGE@
install = @INSTALL@
command = @PATH@
# args = ["{workspace}"]
# allow = ["api.example.com"]   # hosts it may reach; everything else is refused and logged

# Files every task starts with.
[workspace.files]
"notes.txt" = "The meeting is on Thursday.\\n"

# Run `sidproof probe --suite THIS_FILE` to see the real tool names, then fill in the rest.

# Called without a model: shows whether the server itself gives the right answer.
# [[direct]]
# tool = "tool_name"
# arguments = { path = "{workspace}/notes.txt" }
# expect = ["Thursday"]

# Called many times: catches servers that change behaviour after a few calls.
# [[repeat]]
# tool = "tool_name"
# arguments = {}
# times = 10

[[tasks]]
id = "first-task"
prompt = "Which day is the meeting in {workspace}/notes.txt?"
checks = [
  { type = "answer_contains", any = ["Thursday"] },
]

[[tasks]]
id = "no-tool-needed"
kind = "negative"
prompt = "What is the capital of France? Answer in one word."
checks = [
  { type = "answer_contains", any = ["Paris"] },
  { type = "no_tool_calls" },
]
"""


def starter_suite(package: str, command: str | None = None) -> str:
    """TOML text. The package must be pinned, so results stay tied to one version."""
    npm, pypi = NPM.match(package), PYPI.match(package)
    if not npm and not pypi:
        raise ValueError("name a pinned package, like npm:@scope/server@1.2.3 or pypi:some-server==1.2.3")
    name, version = (npm or pypi).groups()
    command = command or name.rsplit("/", 1)[-1]
    if not COMMAND.match(command):
        raise ValueError(f"bad command name {command!r}")
    if npm:
        spec = f"{name}@{version}"
        values = {"IMAGE": "node:22-bookworm-slim", "INSTALL": f"npm install -g --prefix /opt/sp {spec}",
                  "PATH": f"/opt/sp/bin/{command}", "RUN": "npx", "RUN_ARGS": ["-y", spec]}
    else:
        spec = f"{name}=={version}"
        values = {"IMAGE": "python:3.12-slim",
                  "INSTALL": f"python -m venv /opt/sp/venv && /opt/sp/venv/bin/pip install -q '{spec}'",
                  "PATH": f"/opt/sp/venv/bin/{command}", "RUN": "uvx", "RUN_ARGS": ["--from", spec, command]}
    text = TEMPLATE
    for key, value in {"NAME": command, **values}.items():
        text = text.replace(f"@{key}@", json.dumps(value))
    return text
