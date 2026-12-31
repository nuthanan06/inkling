"""When the model's API or Postgres fails. The API's answers are Anthropic's own, on a fake transport."""

from __future__ import annotations

import io

import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic_ai import Agent, models
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from evals import run as evals
from inkling import harness
from inkling.__main__ import main
from inkling.analyst import OTHER_SETTINGS, build_analyst
from inkling.outages import LONGEST_WAIT, WAITS, PatientModel, cant_connect
from tests.conftest import Database
from tests.test_analyst import NO_DATABASE

NOWHERE = "postgresql://someone:hunter2@localhost:1/none"
ANSWER = {
    "id": "msg_test",
    "type": "message",
    "role": "assistant",
    "model": "claude-opus-5-5",
    "content": [{"type": "text", "text": "hi"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 1, "output_tokens": 1},
}


def failure(status: int, kind: str, said: str = "no", **headers: str) -> httpx2.Response:
    body = {"type": "error", "error": {"type": kind, "message": said}}
    return httpx2.Response(status, json=body, headers={k.replace("_", "-"): v for k, v in headers.items()})


class Api:
    """Claude, giving `answers` in turn and then a real one. Counts requests, and keeps the waits."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: httpx2.Response | Exception) -> None:
        monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
        self.answers = list(answers)
        self.requests = 0
        self.waits: list[float] = []
        self.said = io.StringIO()
        client = AsyncAnthropic(
            api_key="test",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self._reply)),
        )
        claude = AnthropicModel("claude-opus-5-5", provider=AnthropicProvider(anthropic_client=client))
        patient = PatientModel(claude, out=self.said, sleep=self._sleep)
        self.agent = Agent(patient, model_settings=OTHER_SETTINGS)

    def _reply(self, request: httpx2.Request) -> httpx2.Response:
        self.requests += 1
        answer = self.answers.pop(0) if self.answers else httpx2.Response(200, json=ANSWER)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    async def ask(self) -> tuple[str | None, str]:
        out = io.StringIO()
        result = await harness.run(self.agent, "?", None, out=out)
        return (result.output if result else None), out.getvalue()


@pytest.mark.anyio
async def test_short_outages_are_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api(
        monkeypatch,
        failure(429, "rate_limit_error", retry_after="7"),
        failure(529, "overloaded_error"),
        failure(500, "api_error"),
        httpx2.ConnectError("no route"),
    )

    answer, _ = await api.ask()

    assert answer == "hi"
    assert api.requests == 5
    assert api.waits == [7, *WAITS[1:]]  # the API's own wait where it gave one
    assert api.said.getvalue().splitlines() == [
        "The model's API says there were too many requests. Trying again in 7 seconds.",
        "The model's API is having trouble. Trying again in 5 seconds.",
        "The model's API is having trouble. Trying again in 15 seconds.",
        "Couldn't reach the model's API. Trying again in 30 seconds.",
    ]


@pytest.mark.anyio
async def test_an_outage_that_lasts_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api(monkeypatch, *[failure(529, "overloaded_error")] * 9)

    answer, printed = await api.ask()

    assert answer is None
    assert api.requests == len(WAITS) + 1
    assert "The model's API is having trouble. It still failed after 4 more tries" in printed


@pytest.mark.anyio
async def test_a_long_wait_isnt_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    api = Api(monkeypatch, failure(429, "rate_limit_error", retry_after=str(LONGEST_WAIT + 1)))

    answer, printed = await api.ask()

    assert (answer, api.requests, api.waits) == (None, 1, [])
    assert "It asked to wait 61 seconds, so try again later." in printed


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            failure(401, "authentication_error", "invalid x-api-key"),
            "The API refused the credentials for claude-opus-5-5. For Claude, set ANTHROPIC_API_KEY",
        ),
        (failure(404, "not_found_error"), "The API doesn't have a model called claude-opus-5-5."),
        (failure(400, "invalid_request_error", "bad field"), "Couldn't get a reply from the model:"),
    ],
    ids=["bad-key", "no-such-model", "bad-request"],
)
async def test_an_error_that_wont_pass_stops_at_once(
    monkeypatch: pytest.MonkeyPatch, answer: httpx2.Response, said: str
) -> None:
    api = Api(monkeypatch, answer)

    output, printed = await api.ask()

    assert (output, api.requests, api.waits) == (None, 1, [])
    assert "── Stopped after 0 steps, without an answer\n" in printed
    assert said in printed


@pytest.mark.anyio
async def test_no_credentials_stops_with_what_to_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no sign-in from `ant auth login` either
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    out = io.StringIO()

    assert await harness.run(build_analyst("# App"), "?", NO_DATABASE, out=out) is None
    assert "There are no credentials for claude-opus-5-5. For Claude, set ANTHROPIC_API_KEY" in out.getvalue()


def test_every_command_says_when_postgres_is_down(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: object
) -> None:
    context = ["--context", "apps/ssicsim.md", "--model", "test"]
    for name in ("ANALYST_DATABASE_URL", "DATABASE_URL", "EVAL_DATABASE_URL"):
        monkeypatch.setenv(name, NOWHERE)

    assert main(["ask", "?", *context]) == 1
    assert main(["setup-analyst", "--app", "ssicsim", "--role", "someone_new"]) == 1
    assert evals.main(["--runs", "1", "--case", "export", "--model", "test", "--results", str(tmp_path)]) == 2

    assert capsys.readouterr().err.splitlines() == [
        f"Can't connect to {name}: nothing is listening there. Is Postgres running?"
        for name in ("ANALYST_DATABASE_URL", "DATABASE_URL", "EVAL_DATABASE_URL")
    ]


def test_other_connection_errors_say_what_happened() -> None:
    said = cant_connect("DATABASE_URL", OSError("nodename nor servname provided"))
    assert said == "Can't connect to DATABASE_URL: OSError: nodename nor servname provided"


def test_setup_analyst_says_when_there_are_no_events_yet(
    database: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = database.admin_url.rpartition("/")[0] + "/template1"
    monkeypatch.setenv("DATABASE_URL", empty)

    assert main(["setup-analyst", "--app", "ssicsim", "--role", "someone_new"]) == 1
    assert "There's no events table yet. Start the collector" in capsys.readouterr().err
