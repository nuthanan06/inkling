"""Runs an agent and prints every step, so you can watch the loop: think, call a tool, read the result,
and again, until it answers."""

from __future__ import annotations

import sys
import textwrap
from typing import Any, TextIO

from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.run import AgentRunResult

RESULT_LINES = 12
"""How much of a tool's result is printed. The model gets all of it."""


class Printer:
    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.steps = 0

    def line(self, text: str = "", indent: int = 0) -> None:
        print(textwrap.indent(text, " " * indent) if text else "", file=self.out, flush=True)

    def response(self, response: ModelResponse) -> None:
        """One reply from the model: its thinking, what it said, and the tools it wants to call."""
        self.steps += 1
        usage = response.usage
        self.line(f"── Step {self.steps} · {usage.input_tokens:,} tokens in, {usage.output_tokens:,} out")
        # A reply with no tool calls is the answer, which finish() prints, so its text isn't shown twice.
        answering = not any(isinstance(part, ToolCallPart) for part in response.parts)
        for part in response.parts:
            if isinstance(part, ThinkingPart) and part.content.strip():
                self.line("thinks:", 2)
                self.line(part.content.strip(), 4)
            elif isinstance(part, TextPart) and part.content.strip() and not answering:
                self.line("says:", 2)
                self.line(part.content.strip(), 4)
            elif isinstance(part, ToolCallPart):
                self.line(f"calls {part.tool_name}:", 2)
                self.line(_arguments(part), 4)

    def results(self, request: ModelRequest) -> None:
        """What goes back to the model: each tool's result, or an error it's asked to fix."""
        for part in request.parts:
            if isinstance(part, ToolReturnPart):
                self.line(f"{part.tool_name} returned:", 2)
                self.line(_shorten(part.model_response_str()), 4)
            elif isinstance(part, RetryPromptPart):
                self.line(f"{part.tool_name or 'the model'} needs another try:", 2)
                self.line(_shorten(part.model_response()), 4)

    def finish(self, result: AgentRunResult[Any]) -> None:
        usage = result.usage
        self.line(f"── Answer, after {self.steps} step{'' if self.steps == 1 else 's'}")
        self.line(str(result.output).strip(), 2)
        self.line(
            f"── {usage.requests} request{'' if usage.requests == 1 else 's'}, {usage.tool_calls} tool "
            f"call{'' if usage.tool_calls == 1 else 's'}, {usage.input_tokens:,} tokens in, "
            f"{usage.output_tokens:,} out"
        )


async def run[DepsT, OutputT](
    agent: Agent[DepsT, OutputT], question: str, deps: DepsT, *, out: TextIO | None = None
) -> AgentRunResult[OutputT]:
    """Run `agent` on `question`, printing each step to `out` (standard output) as it happens."""
    printer = Printer(out if out is not None else sys.stdout)
    printer.line(f"── Question\n  {question}")
    async with agent.iter(question, deps=deps) as agent_run:
        async for node in agent_run:
            if Agent.is_call_tools_node(node):
                printer.response(node.model_response)
            elif Agent.is_model_request_node(node):
                printer.results(node.request)
    result = agent_run.result
    assert result is not None, "the run ended without a result"
    printer.finish(result)
    return result


def _arguments(call: ToolCallPart) -> str:
    """A tool's arguments, with SQL shown as SQL rather than as a JSON string."""
    args = call.args_as_dict()
    if set(args) == {"sql"}:
        return str(args["sql"]).strip()
    return call.args_as_json_str()


def _shorten(text: str) -> str:
    lines = text.splitlines()
    if len(lines) <= RESULT_LINES:
        return text
    hidden = len(lines) - RESULT_LINES
    return "\n".join([*lines[:RESULT_LINES], f"… {hidden} more line{'' if hidden == 1 else 's'}"])
