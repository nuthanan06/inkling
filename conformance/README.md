# conformance

Sends the same requests to the [stub collector](../web-analytics-sdk/stub-collector/) and the [production collector](../collector/), and fails where they answer differently. The SDKs are tested against the stub, so the stub only proves something if the collector behaves the same.

```sh
uv run pytest                                                        # stub, and the collector with its memory store
TEST_DATABASE_URL=postgresql://postgres@localhost:5432/collector_test uv run pytest   # and with Postgres
```

Each server runs as a real process on a port of its own, started with `uv run` from its own project, and the tests talk to them over HTTP. CI runs all three, with Postgres 17, and fails if `TEST_DATABASE_URL` is missing.

## What's compared

Every answer's status and body must match the stub's exactly, and every 200 must match `BatchResponse` in [`schema/collector.schema.json`](../web-analytics-sdk/schema/collector.schema.json), so the two can't agree on something wrong:

- **Batches the SDKs really send**, from `batches/`: accepted whole, then all duplicates when resent.
- **Duplicates:** an `event_id` in capitals, and the same event twice in one batch.
- **Each rejection reason,** one bad event next to a good one, and every one together, so the order and the details match too. That includes a year-9999 timestamp and a null byte, which Postgres can't store.
- **Whole batches refused:** no or unknown write key, not JSON, a list, missing fields, no events, a year-9999 `sent_at`, over 100 events, over the size limit, and a bad key winning over a too-big body.
- **The browser's view:** the CORS preflight allows `X-Write-Key`, and `Retry-After` is readable.

One known difference: for a body over the size limit, the `detail` text differs. The stub reads the whole body and says how big it was; the collector stops reading at the limit.

The stub has one app and the collector one per write key, so duplicates are only compared within one key.

## `batches/`

`js-sdk.json` and `py-sdk.json` are batches the SDKs built, written by their own tests: [`conformance-batch.test.ts`](../web-analytics-sdk/packages/js-sdk/test/conformance-batch.test.ts) and [`test_conformance_batch.py`](../web-analytics-sdk/packages/py-sdk/tests/test_conformance_batch.py). Those tests fail when an SDK starts sending something different (IDs, times and the SDK version aside), so the files can't go stale. After changing what an SDK sends, rewrite its file:

```sh
cd web-analytics-sdk/packages/js-sdk && UPDATE_CONFORMANCE=1 npx vitest run test/conformance-batch.test.ts
cd web-analytics-sdk/packages/py-sdk && UPDATE_CONFORMANCE=1 uv run pytest tests/test_conformance_batch.py
```

The suite gives each event a new `event_id` before sending, so runs never collide in the database.
