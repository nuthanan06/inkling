import json

import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic_ai import Agent, models
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.anthropic import AnthropicProvider

from inkling.__main__ import main
from inkling.analyst import INSTRUCTIONS, MODEL_NAME, build_analyst, claude


def test_the_analyst_answers_in_plain_text() -> None:
    agent = build_analyst(TestModel(custom_output_text="I'd need the login events to answer that."))

    result = agent.run_sync("How many people logged in yesterday?")

    assert result.output == "I'd need the login events to answer that."


def test_each_request_carries_the_instructions_and_settings() -> None:
    seen: list[AgentInfo] = []

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(info)
        return ModelResponse(parts=[TextPart("ok")])

    build_analyst(FunctionModel(answer)).run_sync("Anything broken?")

    [info] = seen
    assert info.instructions == INSTRUCTIONS
    assert info.function_tools == []
    assert info.allow_text_output
    settings = dict(info.model_settings or {})
    assert settings["anthropic_effort"] == "high"
    assert settings["extra_body"] == {"fallbacks": "default"}
    assert settings["anthropic_betas"] == ["server-side-fallback-2026-07-01"]


def test_claude_is_built_without_credentials_and_never_called_in_tests() -> None:
    model = claude()

    assert isinstance(model, AnthropicModel)
    assert model.model_name == MODEL_NAME
    with pytest.raises(RuntimeError, match="ALLOW_MODEL_REQUESTS"):
        Agent(model).run_sync("hello")


def test_ask_prints_the_answer(capsys: pytest.CaptureFixture[str]) -> None:
    questions: list[str] = []

    def answer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        questions.append(str(messages[-1].parts[-1].content))  # type: ignore[union-attr]
        return ModelResponse(parts=[TextPart("Nothing looks broken.")])

    code = main(["ask", "Is anything broken?"], model=FunctionModel(answer))

    assert code == 0
    assert questions == ["Is anything broken?"]
    assert capsys.readouterr().out == "Nothing looks broken.\n"


def test_ask_needs_a_question(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        main(["ask"])

    assert exit_.value.code == 2
    assert "question" in capsys.readouterr().err


def test_the_request_to_claude_asks_for_high_effort_and_refusal_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        message = {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": MODEL_NAME,
            "content": [{"type": "text", "text": "hi"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx2.Response(200, json=message)

    # A fake transport: the request is built for real and goes nowhere.
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", True)
    client = AsyncAnthropic(
        api_key="test", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
    )
    model = AnthropicModel(MODEL_NAME, provider=AnthropicProvider(anthropic_client=client))

    assert build_analyst(model).run_sync("hello").output == "hi"

    [request] = sent
    body = json.loads(request.content)
    assert body["model"] == MODEL_NAME
    assert body["output_config"] == {"effort": "high"}
    assert body["fallbacks"] == "default"
    assert request.headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert body["system"] == [{"type": "text", "text": INSTRUCTIONS}]
