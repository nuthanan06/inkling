# collector

The production collector: receives `POST /v1/batch` from both SDKs, following the contract in [`../web-analytics-sdk/schema/`](../web-analytics-sdk/schema/README.md), and stores events. Python with FastAPI; it checks batches and events with [`collector-contract`](../web-analytics-sdk/collector-contract/), the same code the stub collector uses.

**Status:** receives batches and stores them in Postgres. It answers like the stub collector, which [`../conformance/`](../conformance/README.md) checks, and runs in Docker.

```sh
WRITE_KEYS="wk_abc=ssicsim,wk_xyz=demo" DATABASE_URL="postgresql://user:password@localhost/inkling" \
  uv run python -m collector   # http://0.0.0.0:8080

WRITE_KEYS="wk_abc=demo" STORE=memory uv run python -m collector   # no database; events are lost on exit
```

## Docker

Build from the repo root, since the image includes the contract code from `web-analytics-sdk/collector-contract`:

```sh
docker build -f collector/Dockerfile -t inkling-collector .
docker run -p 8080:8080 -e WRITE_KEYS="wk_abc=ssicsim" -e DATABASE_URL="postgresql://user:password@host/inkling" inkling-collector
```

The image is about 180 MB: Python 3.12 slim, the collector and its dependencies, nothing else from the repo. It runs as a non-root user, has a `HEALTHCHECK` on `/healthz`, and holds no keys or URLs; configuration is the environment, as below. `docker stop` sends SIGTERM, which it handles as in [Stopping](#stopping). Docker waits only 10 seconds by default before killing it, less than the collector's 25-second limit, so stop it with `docker stop --timeout 30` (or set `stop_grace_period: 30s` in Compose). Either way no confirmed event is lost: the SDKs resend anything that wasn't confirmed. CI builds the image, stores a batch in Postgres with it and checks it stops on its own.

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

[`../conformance/`](../conformance/README.md) sends the same requests to this collector and the stub, and fails where they answer differently. Run it after changing what the collector answers.

## Benchmark

```sh
DATABASE_URL="postgresql://..." uv run python benchmark.py   # --events, --batch-size, --concurrency, --keep
```

It starts the collector as its own process, sends it 100,000 events in batches of 20 (the SDKs' size) over 50 connections, and then counts the rows, failing if any confirmed event wasn't stored. Its rows go under an app of their own, `bench_<time>`, and are deleted afterwards unless `--keep` is given, so it's safe to run against a database with real events.

On an Apple Silicon laptop with Postgres 17 on the same machine:

| Connections | Events/s | Latency p50 | p95 | p99 |
| --- | --- | --- | --- | --- |
| 20 | 6,200 | 58 ms | 94 ms | 180 ms |
| 50 | 6,300 | 149 ms | 230 ms | 305 ms |
| 100 | 6,900 | 285 ms | 323 ms | 364 ms |

Every confirmed event was stored in each run. One collector process is CPU-bound at that rate, with Postgres mostly idle: each Postgres write took about 2 ms. For more, run more collector processes against the same database. Their writes take row locks in the same order, so they can't deadlock.

The benchmark sends with plain asyncio, not httpx: httpx's async client topped out near 250 requests a second here, so it measured itself, not the collector. CI runs a 5,000-event benchmark to check nothing confirmed goes missing; it doesn't check speed, which varies too much on shared runners.
