# inkling

Product analytics that finds what's broken and proposes the fix.

| Folder | What it is | Language |
| --- | --- | --- |
| [`web-analytics-sdk/`](web-analytics-sdk/README.md) | The browser and Python SDKs, the event contract (`schema/`) and a stub collector for testing | TypeScript, Python |
| [`rust-collector/`](rust-collector/README.md) | Receives events from the SDKs and stores them in Postgres | Rust |
| [`platform/`](platform/README.md) | Dashboard and AI, reading from Postgres | Not started |

The SDKs and the collector agree on the contract in [`web-analytics-sdk/schema/`](web-analytics-sdk/schema/README.md).
