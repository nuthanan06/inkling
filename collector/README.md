# collector

The production collector: receives `POST /v1/batch` from both SDKs, following the contract in [`../web-analytics-sdk/schema/`](../web-analytics-sdk/schema/README.md), and stores events. Python with FastAPI; it checks batches and events with [`collector-contract`](../web-analytics-sdk/collector-contract/), the same code the stub collector uses.

**Status:** receives batches and stores them in Postgres.

```sh
WRITE_KEYS="wk_abc=ssicsim,wk_xyz=demo" DATABASE_URL="postgresql://user:password@localhost/inkling" \
  uv run python -m collector   # http://0.0.0.0:8080

WRITE_KEYS="wk_abc=demo" STORE=memory uv run python -m collector   # no database; events are lost on exit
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
| `DATABASE_URL` | required | `postgresql://user:password@host:5432/db`. It holds a password, so it's never logged or quoted in an error. On Supabase or Neon, use the direct connection, not the transaction pooler: asyncpg is known to have trouble with transaction poolers (untested here). |
| `STORE` | `postgres` | `memory` keeps events in memory instead, for trying it out and tests. They're lost when it stops. |

Write keys are never logged, and a problem with one names its position in `WRITE_KEYS`, not the key.

## Endpoints

| Endpoint | Answers |
| --- | --- |
| `POST /v1/batch` | The [contract](../web-analytics-sdk/schema/README.md): 401 bad write key, 413 body over 512,000 bytes, 400 not a valid batch, 413 over 100 events, otherwise 200 with `accepted`, `duplicates` and `rejected`. 503 if the database can't be reached, 500 for any other storage failure; either way the SDK resends later, which is safe. |
| `GET /healthz` | `200 {"ok": true}` while the process is up |
| `GET /readyz` | `200 {"ok": true}` when the database answers; otherwise `503 {"error": "not_ready", "detail": ...}` within 2 seconds |

## How a batch is handled

- **Write keys** are compared in constant time: every configured key is checked, as SHA-256 digests, so the timing shows neither which key matched nor how long keys are. The matching key's app is where the events go.
- **The body limit is enforced while reading.** A `Content-Length` over 2 MB is refused unread. Otherwise bytes past 512,000 are read and dropped, never kept, so the sender gets its 413 instead of a reset connection, up to 2 MB, past which the body is abandoned.
- **Each event is judged on its own** by `collector-contract`'s `judge()`, so `accepted + duplicates + rejected` always equals the events sent. Only fields v1 defines are stored, plus the batch's `sent_at` and `received_at`, which the collector sets.
- **Duplicates are per app:** an `event_id` the app already stored, or one repeated within the batch, counts as a duplicate and isn't stored again.
- **A 200 means the events are committed.** The answer goes out only after the transaction that stored them has committed.
- **Logs have counts, never keys, bodies or property values:** one line per batch, like `app=demo events=20 accepted=19 duplicates=0 rejected=1 bad_property=1 dropped=0 ms=1.2`.

## Storage

One table, `events`, with a row per event: the v1 fields as columns, `context` and `properties` as `jsonb`, and the primary key `(app, event_id)`. Postgres catches duplicates through that key, so any number of collectors can write to one database.

- **`occurred_at` corrects clock skew:** `received_at - (sent_at - timestamp)`, when the event happened by the collector's clock. `timestamp` keeps what the sender said. Reads go by `(app, occurred_at)` and `(app, name, occurred_at)`, both indexed.
- **Migrations** are plain SQL files in [`collector/migrations/`](collector/migrations/), applied in name order on first use and recorded in `schema_migrations`. They run in one transaction under an advisory lock, so collectors starting together don't both apply one, and a failed one leaves nothing half done.
- **Batches that arrive together are written together.** While one insert runs, batches that arrive queue up, and the next insert takes all of them, up to 2,000 rows, in one transaction. A quiet collector writes each batch straight away; a busy one makes fewer, larger writes. Each batch still gets its own counts: an event two batches both sent counts as new for the first only.
- **Rows are sorted by `(app, event_id)` before inserting**, so two collectors writing the same events lock them in the same order and can't deadlock.
- **One bad batch doesn't fail the others written with it:** if an insert fails for a reason other than the connection, each batch is retried alone, and only the one that fails gets a 500.
- **The database being down is a 503,** not a crash. The collector starts without it, `/readyz` says so, and it reconnects on its own when the database is back.
- **A stuck database is a 503 within 5 seconds.** A database that's up but not answering would otherwise hold each batch for longer than the SDKs wait. A batch not stored within 5 seconds gets a 503, and once 20,000 rows are queued, new batches get one straight away, so the queue can't grow without limit. A batch whose write was already under way may still commit; its resend then counts as duplicates.

## Stopping

On SIGTERM it stops accepting connections, lets in-flight requests finish for up to `SHUTDOWN_TIMEOUT` seconds, writes any batch still queued, closes the database connections and exits. The exit status reports SIGTERM (143 in a shell), as process supervisors expect.

## Development

```sh
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

The Postgres tests need a database they can empty: set `TEST_DATABASE_URL` (for example `postgresql://postgres@localhost:5432/collector_test`). Without it they're skipped, except in CI, which runs Postgres 17 and fails if the variable is missing.
