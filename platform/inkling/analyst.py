"""The analyst: an agent that answers questions about an app and its users.

This version has no tools, so it can only say what it would need to look at. The tools come next.
"""

from __future__ import annotations

from anthropic import AsyncAnthropic
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.providers.anthropic import AnthropicProvider

MODEL_NAME = "claude-opus-5-5"

INSTRUCTIONS = """\
You are inkling's analyst. Inkling collects product analytics events from an app and looks for things \
that are broken. You answer questions about the app and how people use it.

You can't see any events yet. When an answer depends on data, say what you would need to look at to \
answer it, and never make up numbers.\
"""

SETTINGS = AnthropicModelSettings(
    # Claude Opus 5.5 defaults to medium; working out what the data says is worth more thought.
    anthropic_effort="high",
    max_tokens=16_000,
    # If a request is refused, the API answers it with another model instead, picked for that kind of
    # refusal. Pydantic AI has no setting for this, so it goes into the request body.
    anthropic_betas=["server-side-fallback-2026-07-01"],
    extra_body={"fallbacks": "default"},
)


def claude(model_name: str = MODEL_NAME) -> AnthropicModel:
    """Claude, with credentials found the way the Anthropic SDK finds them.

    AnthropicProvider on its own only looks for ANTHROPIC_API_KEY. The SDK's client also picks up a
    sign-in from `ant auth login`, and only looks when the first request goes out.
    """
    return AnthropicModel(model_name, provider=AnthropicProvider(anthropic_client=AsyncAnthropic()))


def build_analyst(model: Model | None = None) -> Agent[None, str]:
    """The analyst agent. Tests pass a scripted model; everything else gets Claude."""
    return Agent(
        model if model is not None else claude(),
        name="analyst",
        instructions=INSTRUCTIONS,
        model_settings=SETTINGS,
    )
