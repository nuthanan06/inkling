"""What happens when something outside inkling fails: the model's API, or Postgres.

A short outage of the model's API is waited out. Anything else stops the run, with a message that says
what to do about it.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from typing import TextIO

import asyncpg
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelHTTPError,
    ModelNotFoundError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelServerError,
    ModelUnavailableError,
)
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings

WAITS = (2.0, 5.0, 15.0, 30.0)
"""Seconds to wait before each new try, when the API doesn't say."""

LONGEST_WAIT = 60.0
"""If the API asks for a longer wait than this, it isn't a short outage, and the run stops."""

PASSING = (ModelRateLimitError, ModelUnavailableError, ModelServerError, ModelConnectionError)
"""Errors that can go away by themselves. A bad key or a refused request doesn't."""

CANT_CONNECT = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError)
"""What asyncpg raises when it can't connect."""

_NO_CREDENTIALS = "Could not resolve authentication method"


class DatabaseUnavailable(Exception):
    """The database failed in a way no change to a query can fix. It stops the run."""


class PatientModel(WrapperModel):
    """A model whose requests wait out a short outage, such as a rate limit, saying so as they do."""

    def __init__(
        self,
        wrapped: Model,
        *,
        out: TextIO | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(wrapped)
        self._out = out
        self._sleep = sleep

    async def request(
        self,
        messages: list[ModelMessage],
        model_settings: ModelSettings | None,
        model_request_parameters: ModelRequestParameters,
    ) -> ModelResponse:
        for wait in (*WAITS, None):
            try:
                return await super().request(messages, model_settings, model_request_parameters)
            except TypeError as error:
                # The Anthropic SDK looks for credentials when it sends, and this is how it says it has none.
                if _NO_CREDENTIALS not in str(error):
                    raise
                raise ModelAuthenticationError(self.model_name, _NO_CREDENTIALS) from error
            except PASSING as error:
                asked = _retry_after(error)
                if wait is None or (asked is not None and asked > LONGEST_WAIT):
                    raise
                pause = asked if asked is not None else wait
                print(
                    f"{_what(error)} Trying again in {pause:g} seconds.",
                    file=self._out if self._out is not None else sys.stderr,
                    flush=True,
                )
                await self._sleep(pause)
        raise AssertionError("the last try returns or raises")


def _retry_after(error: ModelAPIError) -> float | None:
    headers = error.headers if isinstance(error, ModelHTTPError) else None
    for name, value in (headers or {}).items():
        if name.lower() == "retry-after":
            try:
                return max(0.0, float(value))
            except ValueError:
                return None  # a date, which the APIs here don't send
    return None


def _what(error: ModelAPIError) -> str:
    if isinstance(error, ModelRateLimitError):
        return "The model's API says there were too many requests."
    if isinstance(error, ModelConnectionError):
        return "Couldn't reach the model's API."
    return "The model's API is having trouble."


def explain(error: ModelAPIError) -> str:
    """Why the model's API can't be used, and what to do about it."""
    if isinstance(error, ModelAuthenticationError):
        missing = _NO_CREDENTIALS in str(error)
        said = "There are no credentials for" if missing else "The API refused the credentials for"
        return (
            f"{said} {error.model_name}. For Claude, set ANTHROPIC_API_KEY or sign in with `ant auth login`; "
            "for another provider, set its own key."
        )
    if isinstance(error, ModelQuotaExceededError):
        return f"The account has no credit or quota left for {error.model_name}: {error}"
    if isinstance(error, ModelNotFoundError):
        return f"The API doesn't have a model called {error.model_name}. Check --model or INKLING_MODEL."
    if isinstance(error, PASSING):
        asked = _retry_after(error)
        if asked is not None and asked > LONGEST_WAIT:
            return f"{_what(error)} It asked to wait {asked:g} seconds, so try again later. {error}"
        return f"{_what(error)} It still failed after {len(WAITS)} more tries, so try again later. {error}"
    return f"Couldn't get a reply from the model: {error}"


def cant_connect(name: str, error: Exception) -> str:
    """Why the database in the environment variable `name` can't be reached. Never shows the URL, which
    may hold a password."""
    if isinstance(error, OSError) and ("Connect call failed" in str(error) or "refused" in str(error)):
        return f"Can't connect to {name}: nothing is listening there. Is Postgres running?"
    return f"Can't connect to {name}: {type(error).__name__}: {error}"
