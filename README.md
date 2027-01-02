# inkling

Product analytics that finds what's broken and proposes the fix.

Your app sends events. When something looks wrong, one agent works out whether it's real and why, from the events and the code. You read its finding and approve it or don't. If you do, a second agent writes a test that shows the bug, fixes it, and opens a draft pull request.

```text
events → signal → finding → you approve → tested fix → draft PR → you review
```

The first app it watches is the admin portal of SSICSIM, a student conference.

| Folder | What it is | Language |
| --- | --- | --- |
| [`web-analytics-sdk/`](web-analytics-sdk/README.md) | The browser and Python SDKs, the event contract (`schema/`) and a stub collector for testing | TypeScript, Python |
| [`collector/`](collector/README.md) | Receives events from the SDKs and stores them in Postgres | Python |
| [`conformance/`](conformance/README.md) | Sends the same requests to the stub and the collector, and fails where they answer differently | Python |
| [`platform/`](platform/README.md) | The agents: an analyst that investigates signals and answers questions, and a coding agent that fixes what it finds | Python |

The SDKs and the collector agree on the contract in [`web-analytics-sdk/schema/`](web-analytics-sdk/schema/README.md).

**Not built yet:** the agent that notices signals by itself (for now you write them), the one that checks a fix worked once it's live, and the one that suggests what to track.

## How to run it

You need [uv](https://docs.astral.sh/uv/), Postgres, Docker, and a key for Claude or [another model](platform/README.md#another-model).

- **See it work on a made-up bug:** [`platform/demo.md`](platform/demo.md) sets up a stand-in portal and takes one bug from signal to draft PR.
- **Ask about your own events:** [Asking a question](platform/README.md#asking-a-question) starts the collector and the analyst.
- **Use it on your app:** once its events are coming in,

  ```sh
  cd platform
  uv run inkling worker --code ~/code/my-app --repo apps/my-app.toml --context apps/my-app.md
  uv run inkling add-signal signal.json --app my-app    # in another terminal
  uv run inkling findings
  uv run inkling approve 1
  ```

  The [platform's README](platform/README.md#fixing-a-finding) explains the two files about your app, and the settings.

## How it's kept safe

- **A person decides, twice.** Nothing is fixed until you approve the finding, and a fix is only ever a draft pull request.
- **The analyst can only read.** It connects to the database as a role that sees one app's events and nothing else, in read-only queries that stop after 5 seconds.
- **Numbers are checked.** Each number in a finding has to be in the result of the query it came from, or the finding goes back.
- **Fixes are made in a fresh clone,** deleted afterwards. The agent can't change your existing tests or your GitHub workflows, or read secret files such as `.env`.
- **Code a model wrote runs only in Docker,** with no network, no secrets, and limits on time and memory.
- **Plain code decides what counts.** All tests have to pass with the fix, and the new test has to fail without it.
- **The model never sees the GitHub token.** Plain code pushes, always to a new branch.
- **It can't spend forever.** Every run has a step limit, and a signal gets 3 tries. Every step and its cost is saved.

What the agents read goes to the model's provider: events, code and commit messages. A key typed into an ordinary source file is read like the rest of it.

## Results

The evals are six made-up cases in a stand-in portal: four bugs, one false alarm, and one the events can't settle. [`platform/evals/README.md`](platform/evals/README.md) says how they're graded.

**Finding the problem** (Dec 31, 2026, Claude Opus 5.5, 5 runs each, $2.82 in all):

| Case | Right | Steps | Cost of 5 runs |
| --- | --- | --- | --- |
| `export`: an export that always fails | 5/5 | 6–9 | $0.85 |
| `slow`: a table that loads 6 times slower | 5/5 | 6–8 | $0.73 |
| `email`: the last batch is never sent | 5/5 | 5–7 | $0.58 |
| `holiday`: a false alarm | 5/5 | 4–6 | $0.66 |

There are no results yet for the two newest cases (`rows` and `gone`), nor for fixes. All results are in [`platform/evals/RESULTS.md`](platform/evals/RESULTS.md).
