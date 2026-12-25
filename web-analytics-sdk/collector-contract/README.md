# collector-contract

The collector contract from [`../schema/`](../schema/README.md) as Python code, shared by the stub collector ([`../stub-collector/`](../stub-collector/README.md)) and the production collector ([`../../collector/`](../../collector/)). Both import it, so they can't disagree about what's valid.

```python
from collector_contract import Accepted, BadBatch, judge, read_batch

batch = read_batch(body)          # body: at most MAX_BATCH_BYTES, which the caller enforces
if isinstance(batch, BadBatch):
    ...                           # batch.status is 400 or 413; send {"error", "detail"}
for raw in batch.events:
    verdict = judge(raw, known_events=None)   # Accepted (v1 fields only) or Rejected
```

Both are pure functions: no I/O, no state. Storing events, checking write keys and duplicates are the collector's job.

- `read_batch` checks the body: valid UTF-8 JSON (no `NaN` or `Infinity`), a valid batch shell, 1 to 100 events.
- `judge` checks one event and returns the most basic reason when it breaks several rules: `bad_envelope`, `bad_timestamp`, `bad_property`, `personal_data`, `unknown_event`.

The Pydantic models in `collector_contract/generated/` come from `schema/` via `npm run generate`; don't edit them by hand.

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```
