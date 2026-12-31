from __future__ import annotations

import io

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from inkling import harness

pytestmark = pytest.mark.anyio


def scripted(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Think and query, then answer once the rows are back."""
    last = messages[-1]
    assert isinstance(last, ModelRequest)
    if not any(isinstance(part, ToolReturnPart) for part in last.parts):
        return ModelResponse(
            parts=[
                ThinkingPart("Count sign-ins per day."),
                TextPart("Checking the sign-ins."),
                ToolCallPart("query_events", {"sql": "SELECT count(*)\nFROM analyst_events"}),
            ],
            usage=RequestUsage(input_tokens=1200, output_tokens=80),
        )
    return ModelResponse(
        parts=[TextPart("There were 42 sign-ins.")], usage=RequestUsage(input_tokens=1400, output_tokens=20)
    )


def agent(rows: int = 1) -> Agent[None, str]:
    agent = Agent(FunctionModel(scripted))

    @agent.tool_plain
    def query_events(sql: str) -> str:
        return "\n".join([f"{rows} rows.", "count", *["42"] * rows])

    return agent


async def test_every_step_is_printed_in_order() -> None:
    out = io.StringIO()

    result = await harness.run(agent(), "How many sign-ins?", None, out=out)

    assert result.output == "There were 42 sign-ins."
    assert out.getvalue().splitlines() == [
        "── Question",
        "  How many sign-ins?",
        "── Step 1 · 1,200 tokens in, 80 out",
        "  thinks:",
        "    Count sign-ins per day.",
        "  says:",
        "    Checking the sign-ins.",
        "  calls query_events:",
        "    SELECT count(*)",
        "    FROM analyst_events",
        "  query_events returned:",
        "    1 rows.",
        "    count",
        "    42",
        "── Step 2 · 1,400 tokens in, 20 out",
        "── Answer, after 2 steps",
        "  There were 42 sign-ins.",
        "── 2 requests, 1 tool call, 2,600 tokens in, 100 out",
    ]


async def test_long_tool_results_are_shortened_in_print_but_not_for_the_model() -> None:
    out = io.StringIO()

    result = await harness.run(agent(rows=30), "How many sign-ins?", None, out=out)

    printed = out.getvalue().splitlines()
    start = printed.index("  query_events returned:")
    assert printed[start + 1 : start + 14] == [
        "    30 rows.",
        "    count",
        *["    42"] * 10,
        "    … 20 more lines",
    ]
    [returned] = [
        part
        for message in result.all_messages()
        if isinstance(message, ModelRequest)
        for part in message.parts
        if isinstance(part, ToolReturnPart)
    ]
    assert str(returned.content).count("42") == 30


async def test_arguments_other_than_sql_are_printed_as_json() -> None:
    out = io.StringIO()

    def call_then_answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            return ModelResponse(parts=[ToolCallPart("lookup", {"page": "/delegates", "days": 7})])
        return ModelResponse(parts=[TextPart("done")])

    lookup_agent = Agent(FunctionModel(call_then_answer))

    @lookup_agent.tool_plain
    def lookup(page: str, days: int) -> str:
        return "ok"

    await harness.run(lookup_agent, "?", None, out=out)

    assert '    {"page":"/delegates","days":7}' in out.getvalue().splitlines()
