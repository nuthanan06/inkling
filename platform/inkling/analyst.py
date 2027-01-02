"""The analyst: an agent that answers questions about an app and its users, from its events."""

from __future__ import annotations

import re
import warnings
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from anthropic import AsyncAnthropic
from pydantic_ai import Agent, Tool, ToolOutput
from pydantic_ai.exceptions import UserError
from pydantic_ai.models import Model, infer_model
from pydantic_ai.models.anthropic import (
    AnthropicLossyStrictSchemaWarning,
    AnthropicModel,
    AnthropicModelSettings,
)
from pydantic_ai.output import OutputSpec
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.settings import ModelSettings

from inkling.code import check_code, list_files, only_with_code, read_file, search_code
from inkling.evidence import check_evidence
from inkling.history import only_with_history, recent_changes
from inkling.models import Finding
from inkling.outages import PatientModel
from inkling.tools import QUERY_RETRIES, AnalystDeps, query_events

MODEL_NAME = "claude-opus-5-5"

FINDING_RETRIES = 3
"""Tries the model gets to submit a finding that fits, in a row."""

PLATFORM = Path(__file__).resolve().parents[1]
INSTRUCTIONS = (Path(__file__).with_name("prompt.md")).read_text().strip()
"""The analyst's own instructions, from prompt.md beside this file."""
INKLING_MD = PLATFORM / "inkling.md"
"""What inkling is, its agents and their rules: the same for every app."""


# Strict mode has no minimum lengths, so Pydantic AI warns that submit_finding's move to the descriptions.
# Finding still checks them when a finding comes in, so the warning says nothing new on every run.
warnings.filterwarnings("ignore", category=AnthropicLossyStrictSchemaWarning)

SETTINGS = AnthropicModelSettings(
    # Claude Opus 5.5 defaults to medium; working out what the data says is worth more thought.
    anthropic_effort="high",
    # A readable summary of the model's reasoning, so the harness can print it. It's empty by default.
    anthropic_thinking_display="summarized",
    max_tokens=16_000,
    # Each step resends everything before it, so most of a run's input is repeats: cached, they cost a
    # fraction of the price. The second breakpoint lets the next run reuse the tools and instructions.
    anthropic_cache=True,
    anthropic_cache_instructions=True,
    # If a request is refused, the API answers it with another model instead, picked for that kind of
    # refusal. Pydantic AI has no setting for this, so it goes into the request body.
    anthropic_betas=["server-side-fallback-2026-07-01"],
    extra_body={"fallbacks": "default"},
)


OTHER_SETTINGS = ModelSettings(max_tokens=16_000)
"""For models other than Claude: the settings above are Claude's own, and another API would refuse them."""


def claude(model_name: str = MODEL_NAME) -> AnthropicModel:
    """Claude, with credentials found the way the Anthropic SDK finds them.

    AnthropicProvider on its own only looks for ANTHROPIC_API_KEY. The SDK's client also picks up a
    sign-in from `ant auth login`, and only looks when the first request goes out. Its own retries are off,
    since PatientModel does them.
    """
    return AnthropicModel(
        model_name, provider=AnthropicProvider(anthropic_client=AsyncAnthropic(max_retries=0))
    )


def model_named(name: str | None) -> Model:
    """A model from a Pydantic AI name such as `openai:gpt-6.3-astra`; Claude when there's none.

    Claude, by any `anthropic:` name, gets the client above, so `ant auth login` works too. Others
    need their extra installed (`uv sync --extra openai`) and their own key, e.g. OPENAI_API_KEY.
    Raises pydantic_ai.exceptions.UserError for a name or provider it doesn't know.
    """
    if not name:
        return claude()
    if name.startswith("anthropic:"):
        return claude(name.removeprefix("anthropic:"))
    model = infer_model(name)
    # Retries are PatientModel's job. OpenAI's SDK, among others, also makes its own, two per try and
    # without a word, so they're turned off as in claude(). Google's makes none.
    client = getattr(model, "client", None)
    if client is not None and hasattr(client, "max_retries"):
        client.max_retries = 0
    return model


class ModelUnusable(Exception):
    """A model that can't be used, with what to do about it."""


def choose_model(name: str | None) -> Model:
    """model_named, with every way it can fail as ModelUnusable."""
    try:
        return model_named(name)
    except ImportError as error:
        provider = str(name).partition(":")[0]
        raise ModelUnusable(f"{name!r} needs its extra installed: uv sync --extra {provider}") from error
    except UserError as error:
        raise ModelUnusable(f"Can't use the model {name!r}: {error}") from error
    except Exception as error:  # the provider's own client, e.g. a missing OPENAI_API_KEY
        raise ModelUnusable(f"Can't use the model {name!r}: {type(error).__name__}: {error}") from error


def instructions_for(app: str, own: str = INSTRUCTIONS) -> str:
    """An agent's own instructions (the analyst's prompt.md), then inkling.md in <inkling>, then the app's own
    file (e.g. apps/ssicsim.md) in <app>."""
    inkling = INKLING_MD.read_text().strip()
    return f"{own}\n\n<inkling>\n{inkling}\n</inkling>\n\n<app>\n{app.strip()}\n</app>"


def at_time(prompt: str, now: datetime, app: str) -> str:
    """A question or a signal with the current time ahead of it, in the timezone the app's file gives
    (`Timezone: America/Toronto`), or UTC.

    It's in the message rather than the instructions, which stay the same from run to run so they can be
    cached. `now` needs a timezone.
    """
    if now.tzinfo is None:
        raise ValueError("now needs a timezone")
    named = re.search(r"^Timezone: *([\w+-]+(?:/[\w+-]+)*)", app, re.MULTILINE)
    zone = ZoneInfo(named[1]) if named else UTC
    local = now.astimezone(zone)
    name = named[1] if named else "UTC"
    return f"<now>{local:%A, %Y-%m-%d %H:%M} {name} (UTC{local:%:z})</now>\n\n{prompt}"


def build_analyst(app: str, model: Model | None = None) -> Agent[AnalystDeps, str]:
    """The analyst, answering a question in words. `app` is the app's file, such as apps/ssicsim.md."""
    return _agent(app, model, str)


def build_investigator(app: str, model: Model | None = None) -> Agent[AnalystDeps, Finding]:
    """The analyst, investigating a Signal. It ends by calling submit_finding with a Finding, which is
    accepted only once every evidence query, run again, has the numbers it quotes."""
    agent = _agent(
        app,
        model,
        ToolOutput(
            Finding,
            name="submit_finding",
            description="Submit your finding. Call it once, at the end.",
            # The API then only lets Claude write a finding that fits the schema.
            strict=True,
        ),
    )
    agent.output_validator(check_evidence)
    agent.output_validator(check_code)
    return agent


def _agent[OutputT](
    app: str, model: Model | None, output: OutputSpec[OutputT]
) -> Agent[AnalystDeps, OutputT]:
    chosen = model if model is not None else claude()
    return Agent(
        PatientModel(chosen),
        name="analyst",
        deps_type=AnalystDeps,
        output_type=output,
        retries={"output": FINDING_RETRIES},
        instructions=instructions_for(app),
        model_settings=SETTINGS if isinstance(chosen, AnthropicModel) else OTHER_SETTINGS,
        tools=[Tool(query_events, max_retries=QUERY_RETRIES), *_code_tools()],
    )


def _code_tools() -> list[Tool[AnalystDeps]]:
    """The tools over the app's code, offered only on runs given it; recent_changes also needs its git
    history."""
    # Annotated one by one: mypy can't infer Tool's parameters when prepare= is passed.
    listing: Tool[AnalystDeps] = Tool(list_files, max_retries=QUERY_RETRIES, prepare=only_with_code)
    search: Tool[AnalystDeps] = Tool(search_code, max_retries=QUERY_RETRIES, prepare=only_with_code)
    read: Tool[AnalystDeps] = Tool(read_file, max_retries=QUERY_RETRIES, prepare=only_with_code)
    changes: Tool[AnalystDeps] = Tool(recent_changes, max_retries=QUERY_RETRIES, prepare=only_with_history)
    return [listing, search, read, changes]
