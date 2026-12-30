# inkling

Product analytics that finds what's broken and proposes the fix.

| Folder | What it is | Language |
| --- | --- | --- |
| [`web-analytics-sdk/`](web-analytics-sdk/README.md) | The browser and Python SDKs, the event contract (`schema/`) and a stub collector for testing | TypeScript, Python |
| [`collector/`](collector/README.md) | Receives events from the SDKs and stores them in Postgres | Python |
| [`conformance/`](conformance/README.md) | Sends the same requests to the stub and the collector, and fails where they answer differently | Python |
| [`platform/`](platform/README.md) | The agents that read the events and explain what they find, starting with an analyst you can ask questions | Python |

The SDKs and the collector agree on the contract in [`web-analytics-sdk/schema/`](web-analytics-sdk/schema/README.md).
