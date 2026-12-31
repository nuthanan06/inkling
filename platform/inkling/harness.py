"""Runs an agent and prints every step, so you can watch the loop: think, call a tool, read the result,
and again, until it answers."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from collections.abc import Mapping, Sequence
from typing import Any, TextIO

from pydantic import ValidationError
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.output import is_output_tool_part
from pydantic_ai.run import AgentRunResult
from pydantic_ai.usage import RunUsage, UsageLimits

from inkling.outages import DatabaseUnavailable, explain
from inkling.store import RunRecord

MAX_STEPS = 20
"""Model replies a run may take before it's stopped without an answer."""

_OUTCOMES = {"retried": "needs another try", "failed": "failed", "denied": "was denied"}

RESULT_LINES = 12
"""How much of a tool's result is printed. The model gets all of it."""


class Printer:
    def __init__(self, out: TextIO) -> None:
        self.out = out
        self.steps = 0
        self.submitted: dict[str, ToolCallPart] = {}  # answers not accepted yet
        self.calls = 0  # every call, including those sent back to fix: Pydantic AI counts only successes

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
                is_answer = is_output_tool_part(part)  # by name: as a condition it would widen the type
                if is_answer:
                    # The answer, as a tool call. It's printed when it's accepted or rejected.
                    self.line(f"calls {part.tool_name}", 2)
                    self.submitted[part.tool_call_id] = part
                else:
                    self.calls += 1
                    self.line(f"calls {part.tool_name}:", 2)
                    self.line(_arguments(part), 4)

    def results(self, request: ModelRequest) -> None:
        """What goes back to the model: each tool's result, or an error it's asked to fix."""
        for part in request.parts:
            if isinstance(part, ToolReturnPart | RetryPromptPart):
                self._rejected(part.tool_call_id)
            if is_output_tool_part(part) and isinstance(part, ToolReturnPart) and part.outcome == "success":
                continue  # "Final result processed.": the run is over, and finish() prints the answer
            if isinstance(part, ToolReturnPart):
                # A tool that raised ModelRetry comes back as a return whose outcome is "retried".
                said = "returned" if part.outcome == "success" else _OUTCOMES.get(part.outcome, part.outcome)
                self.line(f"{part.tool_name} {said}:", 2)
                self.line(_shorten(_content(part)), 4)
            elif isinstance(part, RetryPromptPart):
                self.line(f"{part.tool_name or 'the model'} needs another try:", 2)
                self.line(_shorten(part.model_response()), 4)
            elif isinstance(part, RetryFeedbackPart):
                self.line("the model needs another try:", 2)
                self.line(_shorten(str(part.content)), 4)

    def _rejected(self, call_id: str) -> None:
        """Print an answer that was sent back, so the log shows what was wrong with it."""
        call = self.submitted.pop(call_id, None)
        if call is not None:
            self.line(f"{call.tool_name} was sent:", 2)
            self.line(json.dumps(call.args_as_dict(), indent=2, ensure_ascii=False), 4)

    def stopped(self, why: str, *, rejected: str | None = None) -> None:
        if rejected is not None:
            for call_id, call in list(self.submitted.items()):
                self._rejected(call_id)
                self.line(f"{call.tool_name} was rejected:", 2)
                self.line(_shorten(rejected), 4)
        self.line(f"── Stopped after {self.steps} step{'' if self.steps == 1 else 's'}, without an answer")
        self.line(why, 2)

    def finish(self, result: AgentRunResult[Any]) -> None:
        usage = result.usage
        what = "Answer" if isinstance(result.output, str) else type(result.output).__name__
        self.line(f"── {what}, after {self.steps} step{'' if self.steps == 1 else 's'}")
        self.line(str(result.output).strip(), 2)
        self.line(
            f"── {usage.requests} request{'' if usage.requests == 1 else 's'}, {self.calls} tool "
            f"call{'' if self.calls == 1 else 's'}, {usage.input_tokens:,} tokens in, "
            f"{usage.output_tokens:,} out"
        )


async def run[DepsT, OutputT](
    agent: Agent[DepsT, OutputT],
    question: str,
    deps: DepsT,
    *,
    max_steps: int = MAX_STEPS,
    usage: RunUsage | None = None,
    raise_outages: bool = False,
    record: RunRecord | None = None,
    out: TextIO | None = None,
    heading: str = "Question",
) -> AgentRunResult[OutputT] | None:
    """Run `agent` on `question`, printing each step to `out` (standard output) as it happens.

    Returns None when the run stops without an answer: it reached `max_steps`, a tool kept failing
    after the model's tries to fix it, or the database or the model's API failed. What happened is printed.

    Pass a `usage` to have it filled in as the run goes, which also counts a run that stops. With
    `raise_outages`, a DatabaseUnavailable or ModelAPIError is raised after it's printed, for a caller
    that has to tell an outage from an agent that gave up. With a
    `record`, every step is saved as it happens.
    """
    printer = Printer(out if out is not None else sys.stdout)
    printer.line(f"── {heading}")
    printer.line(question.strip(), 2)
    # A step is one model reply. Each may call several tools at once, so tool calls get more room.
    limits = UsageLimits(request_limit=max_steps, tool_calls_limit=3 * max_steps)
    used = usage if usage is not None else RunUsage()

    async def end(status: str, why: str, *, rejected: str | None = None) -> None:
        printer.stopped(why, rejected=rejected)
        if record is not None:
            try:
                await record.ended(status, why, rejected=rejected)
            except DatabaseUnavailable as error:
                printer.line(f"This run is still marked as running: {error}", 2)

    try:
        async with agent.iter(question, deps=deps, usage=used, usage_limits=limits) as agent_run:
            async for node in agent_run:
                if Agent.is_call_tools_node(node):
                    # Saved before the tools run, so a run that's killed still has it.
                    if record is not None:
                        await record.replied(node.model_response, used)
                    printer.response(node.model_response)
                elif Agent.is_model_request_node(node):
                    if record is not None:
                        await record.came_back(node.request)
                    printer.results(node.request)
        result = agent_run.result
        assert result is not None, "the run ended without a result"
    except UsageLimitExceeded:
        await end("stopped", f"It reached the limit of {max_steps} steps, or {3 * max_steps} tool calls.")
        return None
    except DatabaseUnavailable as error:
        await end("failed", f"The database failed, which no change to the query can fix: {error}")
        if raise_outages:
            raise
        return None
    except ModelAPIError as error:
        await end("failed", explain(error))
        if raise_outages:
            raise
        return None
    except UnexpectedModelBehavior as error:
        # Raised when a tool still fails after its retries, among other things the model got wrong.
        await end("stopped", str(error).split(". Consider")[0] + ".", rejected=_last_rejection(error))
        return None
    except asyncio.CancelledError:  # Ctrl-C
        await end("interrupted", "It was interrupted.")
        raise
    except Exception as error:
        await end("failed", f"inkling itself failed: {type(error).__name__}: {error}")
        raise
    printer.finish(result)
    if record is not None:
        try:
            await record.finished(result.output)
        except DatabaseUnavailable as error:  # the answer is paid for and printed, so it still counts
            printer.line(f"This answer wasn't saved: {error}", 2)
    return result


def _last_rejection(error: UnexpectedModelBehavior) -> str | None:
    """Why the last finding was rejected, when that's what ended the run. It never went back to the
    model, so it's only here."""
    if "output retries" not in str(error) or error.__cause__ is None:
        return None
    if isinstance(error.__cause__, ValidationError):
        return _errors(error.__cause__.errors())
    return str(error.__cause__)


def _arguments(call: ToolCallPart) -> str:
    """A tool's arguments, with SQL shown as SQL rather than as a JSON string."""
    args = call.args_as_dict()
    if set(args) == {"sql"}:
        return str(args["sql"]).strip()
    return call.args_as_json_str()


def _content(part: ToolReturnPart) -> str:
    """What a tool sent back, as text. Validation errors, such as a finding that doesn't fit, come back
    as a list of errors that each repeat the whole input; only where each is and what's wrong is shown."""
    if isinstance(part.content, str):
        return part.content
    if isinstance(part.content, list) and all(isinstance(e, dict) and "msg" in e for e in part.content):
        return _errors(part.content)
    return part.model_response_str()


def _errors(errors: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(f"{'.'.join(map(str, e.get('loc') or ())) or 'the finding'}: {e['msg']}" for e in errors)


def _shorten(text: str) -> str:
    lines = text.splitlines()
    if len(lines) <= RESULT_LINES:
        return text
    hidden = len(lines) - RESULT_LINES
    return "\n".join([*lines[:RESULT_LINES], f"… {hidden} more line{'' if hidden == 1 else 's'}"])
