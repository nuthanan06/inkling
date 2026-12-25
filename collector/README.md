# collector

The production collector: receives `POST /v1/batch` from both SDKs, following the contract in [`../web-analytics-sdk/schema/`](../web-analytics-sdk/schema/README.md), and stores events. Python with FastAPI; it checks batches and events with [`collector-contract`](../web-analytics-sdk/collector-contract/), the same code the stub collector uses.

**Status:** receives batches. Postgres storage comes next; events are only kept in memory for now.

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
| `POST /v1/batch` | The [contract](../web-analytics-sdk/schema/README.md): 401 bad write key, 413 body over 512,000 bytes, 400 not a valid batch, 413 over 100 events, otherwise 200 with `accepted`, `duplicates` and `rejected`. 500 if storage fails; the SDK resends later, which is safe. |
| `GET /healthz` | `200 {"ok": true}` while the process is up |
| `GET /readyz` | `200 {"ok": true}` when storage works; otherwise `503 {"error": "not_ready", "detail": ...}` within 2 seconds |

## How a batch is handled

- **Write keys** are compared in constant time: every configured key is checked, as SHA-256 digests, so the timing shows neither which key matched nor how long keys are. The matching key's app is where the events go.
- **The body limit is enforced while reading.** A `Content-Length` over 2 MB is refused unread. Otherwise bytes past 512,000 are read and dropped, never kept, so the sender gets its 413 instead of a reset connection, up to 2 MB, past which the body is abandoned.
- **Each event is judged on its own** by `collector-contract`'s `judge()`, so `accepted + duplicates + rejected` always equals the events sent. Only fields v1 defines are stored, plus `received_at`, which the collector sets.
- **Duplicates are per app:** an `event_id` the app already stored, or one repeated within the batch, counts as a duplicate and isn't stored again.
- **Logs have counts, never keys, bodies or property values:** one line per batch, like `app=demo events=20 accepted=19 duplicates=0 rejected=1 bad_property=1 dropped=0 ms=1.2`.

## Stopping

On SIGTERM it stops accepting connections, lets in-flight requests finish for up to `SHUTDOWN_TIMEOUT` seconds, closes storage and exits. The exit status reports SIGTERM (143 in a shell), as process supervisors expect.

## Development

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```
