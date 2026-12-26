// @vitest-environment jsdom
/// <reference types="node" />
// A real batch from this SDK, kept in conformance/batches/js-sdk.json at the repo root, where the
// collector conformance suite sends it to both collectors. This test fails when the SDK starts
// sending something different, so the file can't go stale: rerun with UPDATE_CONFORMANCE=1.

import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { expect, it } from "vitest";
import { createClient, type Batch } from "../src/index.js";
import { memoryTransport } from "../src/testing.js";

// import.meta.dirname, not new URL(): under jsdom, URL is jsdom's, which node:url refuses.
const file = join(import.meta.dirname, "../../../../conformance/batches/js-sdk.json");

/** IDs and times change on every run, and the SDK version on every release; the rest must match. */
const normalize = (batch: Batch): unknown =>
  JSON.parse(
    JSON.stringify(batch)
      .replace(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g, "<uuid>")
      .replace(/\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z/g, "<time>")
      .replace(/"sdk_version":"[^"]*"/g, '"sdk_version":"<version>"'),
  );

it("sends the batch the conformance suite uses", async () => {
  const transport = memoryTransport();
  const client = createClient({
    endpoint: "https://collector.test",
    writeKey: "wk_test",
    transport,
    appVersion: "1.4.2",
    autocapture: false,
  });
  client.track(
    "csv_exported",
    { row_count: 42, format: "csv", filtered: true, note: null, ratio: 0.5 },
    { target: { type: "delegate", id: "d_456" } },
  );
  client.identify("u_123");
  client.track("report_viewed");
  client.track("search_ran", { query_length: 12, locale: "fr-CA", label: "Café ☕ été" });
  client.track(
    "delegate_updated",
    { field_count: 3 },
    { target: { type: "delegate", id: "d_789" } },
  );
  await client.flush();

  const batches = transport.requests.map((request) => request.batch);
  expect(batches).toHaveLength(1);
  if (process.env.UPDATE_CONFORMANCE === "1") {
    writeFileSync(file, `${JSON.stringify(batches, null, 2)}\n`);
  }
  const committed = JSON.parse(readFileSync(file, "utf8")) as Batch[];
  expect(batches.map(normalize)).toEqual(committed.map(normalize));
});
