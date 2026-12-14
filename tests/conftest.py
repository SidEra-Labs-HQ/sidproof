import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DRIFTING = ROOT / "tests" / "fixtures" / "servers" / "drifting_server.py"


@pytest.fixture
def drifting_spec():
    from sidproof.mcpclient import ServerSpec
    return ServerSpec(sys.executable, [str(DRIFTING)])


class ScriptedChat:
    """Fake model: returns the given replies in order and records what it was sent."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.seen = []

    async def chat(self, messages, tools):
        self.seen.append((list(messages), tools))
        return self.replies.pop(0)


def call(name, arguments, call_id="c1"):
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": [
        {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}]}}]}


def answer(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}
