from __future__ import annotations

import io

import pytest
from pydantic_ai import Agent, ModelRetry, Tool
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError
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
from inkling.outages import DatabaseUnavailable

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

    assert result is not None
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
    assert result is not None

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


def always_querying(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart("query_events", {"sql": "SELECT 1"})])


async def test_a_run_that_never_answers_stops_at_the_step_limit() -> None:
    out = io.StringIO()
    looping = Agent(FunctionModel(always_querying))

    @looping.tool_plain
    def query_events(sql: str) -> str:
        return "1 row."

    result = await harness.run(looping, "?", None, max_steps=3, out=out)

    assert result is None
    printed = out.getvalue().splitlines()
    steps = [line.split(" · ")[0] for line in printed if line.startswith("── Step")]
    assert steps == ["── Step 1", "── Step 2", "── Step 3"]
    assert printed[-2:] == [
        "── Stopped after 3 steps, without an answer",
        "  It reached the limit of 3 steps, or 9 tool calls.",
    ]


async def test_a_query_that_keeps_failing_stops_the_run_after_its_retries() -> None:
    out = io.StringIO()
    tries: list[str] = []

    def query_events(sql: str) -> str:
        tries.append(sql)
        raise ModelRetry('Postgres refused the query: column "nope" does not exist')

    failing = Agent(FunctionModel(always_querying), tools=[Tool(query_events, max_retries=3)])

    result = await harness.run(failing, "?", None, out=out)

    assert result is None
    assert len(tries) == 4  # the first try and 3 retries
    printed = out.getvalue().splitlines()
    assert printed.count("  query_events needs another try:") == 3
    assert printed.count('    Postgres refused the query: column "nope" does not exist') == 3
    assert printed[-2:] == [
        "── Stopped after 4 steps, without an answer",
        "  Tool 'query_events' exceeded max retries count of 3.",
    ]


async def test_a_database_failure_stops_the_run_without_asking_the_model() -> None:
    out = io.StringIO()
    down = Agent(FunctionModel(always_querying))

    @down.tool_plain
    def query_events(sql: str) -> str:
        raise DatabaseUnavailable("ConnectionRefusedError: [Errno 61] Connection refused")

    result = await harness.run(down, "?", None, out=out)

    assert result is None
    assert out.getvalue().splitlines()[-2:] == [
        "── Stopped after 1 step, without an answer",
        "  The database failed, which no change to the query can fix: "
        "ConnectionRefusedError: [Errno 61] Connection refused",
    ]


@pytest.mark.parametrize(
    "error",
    [
        ModelHTTPError(401, "claude", {"message": "invalid x-api-key"}),
        ModelAPIError("claude", "Connection error."),
    ],
    ids=["bad-key", "no-connection"],
)
async def test_a_model_api_error_stops_the_run(error: ModelAPIError) -> None:
    out = io.StringIO()

    def fails(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise error

    result = await harness.run(Agent(FunctionModel(fails)), "?", None, out=out)

    assert result is None
    assert out.getvalue().splitlines()[-2:] == [
        "── Stopped after 0 steps, without an answer",
        f"  Couldn't get a reply from the model: {error}",
    ]
