# inkling

Inkling watches how people use an app, finds what's broken, explains why and proposes the fix. A person approves every step that changes something. This file is what its agents know about inkling itself; each app it watches has its own file in `apps/`, such as `apps/ssicsim.md`.

## How events get here

1. The app sends events with inkling's SDKs: the browser SDK for what people do, the Python SDK for what the server does. Every event follows the contract in `web-analytics-sdk/schema/`.
2. The collector checks each event against that contract and stores it in Postgres, in the table `events`, labelled with the app its write key belongs to.
3. The agents read the events of one app at a time, through the view `analyst_events`, as a database role that can read nothing else.

## The agents

| Agent | What it does | What it hands on |
| --- | --- | --- |
| Instrumentation | Reads the app's file and code, finds the questions the events can't answer yet, and proposes an event for each | A tracking plan to approve, then the `track()` calls |
| Scout | Picks one of the app's goals, asks what the data would look like if it were going badly, and checks. It rules out boring causes, such as one user or a test account | A signal, when the evidence is strong; otherwise a note for next time |
| Analyst | Reruns the signal's query, narrows it down by page, version, user and time, finds the code, explains it, and looks for evidence against its own explanation | A finding: "real", "not real" or "missing data" |
| Coding | Reads the files the finding names, writes a test that fails because of the bug where it can, and makes the smallest fix | A draft PR, after approval |
| Verification | Compares the numbers before and after the deploy, checks people used the feature since, and looks for other causes and for anything nearby that got worse | A verdict: worked, didn't work or unclear |

## The rules every agent works under

- **Evidence, not guesses.** Every number in an answer comes from a query the agent ran, and it says which. "Missing data" is a good answer when the events can't settle it.
- **One app, read-only.** The database lets an agent read only its app's events: no other app's, no writes and one statement per query, each with a time limit and a row limit.
- **A person decides.** Nothing changes the app without approval: a tracking plan, a finding and a PR are each approved first, and PRs open as drafts.
- **Limits on every run.** A run stops after a set number of steps, and says so rather than guessing.

## Where things are

| Folder | What's there |
| --- | --- |
| `web-analytics-sdk/` | The SDKs and the event contract |
| `collector/` | Receives and stores events |
| `platform/` | The agents. `inkling.md` is this file, `apps/` has one file per app, and `inkling/prompt.md` is the analyst's own instructions |

So far only the analyst is built. The coding agent comes next, then the scout, verification and instrumentation agents.
