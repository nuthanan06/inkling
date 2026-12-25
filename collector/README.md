# collector

The production collector: receives `POST /v1/batch` from both SDKs, following the contract in [`../web-analytics-sdk/schema/`](../web-analytics-sdk/schema/README.md), and stores events. Python with FastAPI; it checks batches and events with [`collector-contract`](../web-analytics-sdk/collector-contract/), the same code the stub collector uses.

**Status:** health checks and configuration. `POST /v1/batch` and Postgres storage come next; events are only kept in memory for now.

```sh
WRITE_KEYS="wk_abc=ssicsim,wk_xyz=demo" uv run python -m collector   # http://0.0.0.0:8080
```

## Configuration

From the environment. On any problem it refuses to start, lists every problem and exits with status 2.

| Variable | Default | What it is |
| --- | --- | --- |
| `WRITE_KEYS` | required | `key=app` pairs, comma-separated: `wk_abc=ssicsim,wk_xyz=demo`. The key in `X-Write-Key` decides which app an event belongs to. App names are lowercase letters, digits, `-` and `_`. |
| `ALLOWED_ORIGINS` | `*` | Origins browsers may send from, comma-separated: `https://app.example.com,http://localhost:3000`. Write keys ship in web pages, so they aren't secrets; listing origins only narrows which sites can post. Origins are lowercased, as browsers send them. |
| `KNOWN_EVENTS` | unset | The tracking plan's event names, comma-separated. Others are rejected as `unknown_event`. Unset accepts every valid name. |
| `HOST`, `PORT` | `0.0.0.0`, `8080` | Where to listen |
| `SHUTDOWN_TIMEOUT` | `25` | Seconds in-flight requests get to finish after SIGTERM |

Write keys are never logged, and a problem with one names its position in `WRITE_KEYS`, not the key.

## Endpoints

| Endpoint | Answers |
| --- | --- |
| `GET /healthz` | `200 {"ok": true}` while the process is up |
| `GET /readyz` | `200 {"ok": true}` when storage works; otherwise `503 {"error": "not_ready", "detail": ...}` within 2 seconds |

## Stopping

On SIGTERM it stops accepting connections, lets in-flight requests finish for up to `SHUTDOWN_TIMEOUT` seconds, closes storage and exits. The exit status reports SIGTERM (143 in a shell), as process supervisors expect.

## Development

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```
