import anyio

from conftest import ScriptedChat, answer, call
from sidproof.agent import run_agent

TOOLS = [{"type": "function", "function": {"name": "add", "description": "", "parameters": {}}}]


class FakeSession:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, arguments=None, **kw):
        self.calls.append((name, arguments))

        class Block:
            text = str(arguments["a"] + arguments["b"])

        class Result:
            content = [Block()]
            is_error = False

        return Result()


def run(replies, session=None):
    session = session or FakeSession()
    trace = anyio.run(lambda: run_agent(ScriptedChat(replies), session, TOOLS, "add 2 and 3"))
    return trace, session


def test_normal_tool_call_then_answer():
    trace, session = run([call("add", '{"a": 2, "b": 3}'), answer("It is 5.")])
    assert session.calls == [("add", {"a": 2, "b": 3})]
    assert trace.answer == "It is 5." and trace.malformed == 0 and trace.tools_called == ["add"]
    assert trace.calls[0].result == "5" and trace.calls[0].ok


def test_bad_json_and_unknown_tool_are_counted_not_executed():
    trace, session = run([call("add", "{a: 2"), call("multiply", "{}"), answer("sorry")])
    assert session.calls == []
    assert trace.malformed == 2 and trace.tools_called == []
    assert [c.problem for c in trace.calls] == ["bad-json", "unknown-tool"]


def test_tool_call_written_as_text_is_counted():
    trace, _ = run([answer('<tool_call>{"name": "add", "arguments": {"a": 2}}</tool_call>')])
    assert trace.malformed == 1


def test_turn_limit_and_think_stripping():
    trace, _ = run([call("add", '{"a":1,"b":1}')] * 8)
    assert trace.hit_turn_limit and trace.turns == 8
    trace, _ = run([answer("<think>hmm</think>Five")])
    assert trace.answer == "Five"
