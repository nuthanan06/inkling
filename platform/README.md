# platform

The agents that read an app's events and explain what they find. The plan has five: instrumentation, scout, analyst, coding and verification. This folder has the first, the **analyst**, built on [Pydantic AI](https://ai.pydantic.dev) with Claude Opus 5.5.

| File | What it is |
| --- | --- |
| `inkling/analyst.py` | The analyst agent: its instructions, its model and the request settings |
| `inkling/__main__.py` | The command line, `inkling ask "…"` |

## Asking a question

```sh
cd platform
uv run inkling ask "Which pages do people leave from most?"
```

The analyst has no tools yet, so for now it says what it would need to look at rather than answering from data.

Claude is reached with the Anthropic SDK's own credentials: a sign-in from Anthropic's CLI (`ant auth login`), or `ANTHROPIC_API_KEY`.

### Request settings

- **Effort `high`.** Claude Opus 5.5 defaults to `medium`, and working out what the data says is worth more thought.
- **Refusal fallbacks.** If Claude refuses a request, the API answers it with another model, chosen for that kind of refusal (`fallbacks: "default"`). Pydantic AI has no setting for this, so it goes in `extra_body`.
- **No banner or update check.** Pydantic AI prints a banner on each run and checks online for a newer version once a day. `inkling` turns both off; set `PYDANTIC_AI_NO_BANNER` or `PYDANTIC_AI_NO_VERSION_CHECK` to `0` to turn one back on.

## Tests

```sh
uv run pytest
```

The tests use Pydantic AI's scripted models (`TestModel`, `FunctionModel`), and `tests/conftest.py` blocks real model requests, so they never call Claude or cost anything. One test builds a real Claude request on a fake transport, to check what would be sent.

CI runs ruff, mypy (strict) and pytest.
