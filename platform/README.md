# platform

The agents that read an app's events and explain what they find. The plan has five: instrumentation, scout, analyst, coding and verification. This folder has two of them, the **analyst** and the **coding** agent, built on [Pydantic AI](https://ai.pydantic.dev) with Claude Opus 5.5.

| File | What it is |
| --- | --- |
| `inkling/analyst.py` | The analyst agent: its instructions, its model and the request settings |
| `inkling/harness.py` | Runs an agent and prints every step as it happens |
| `inkling/models.py` | What the analyst is handed and hands on: a `Signal` in, a `Finding` out |
| `inkling/evidence.py` | Runs a finding's queries again and rejects numbers that aren't in the results |
| `inkling/code.py` | `list_files`, `search_code` and `read_file` over the app's code, read-only, and the check on the code a finding names |
| `inkling/history.py` | `recent_changes`: what changed in the app's code and when, from git's log |
| `inkling/tools.py` | Its tool, `query_events`: one read-only SQL query over the app's events |
| `inkling/sql_check.py` | Checks the model's SQL before it runs: one `SELECT` that reads only `analyst_events` |
| `inkling/outages.py` | What happens when the model's API or Postgres fails: wait, or stop and say why |
| `inkling/coding.py`, `inkling/coding.md` | The coding agent: an approved finding in, a tested fix out, and its own instructions |
| `inkling/edit.py` | Its tools: `edit_file`, `create_file` and `run_tests` |
| `inkling/repo.py` | An app's repository, and a fresh clone of it for each fix |
| `inkling/sandbox.py` | Runs the app's tests in Docker, with no network, no secrets and a time limit |
| `inkling/pull_request.py` | Pushes a fix to its own branch and opens a draft pull request. Plain code, no model |
| `inkling/store.py`, `inkling/sql/migrations/` | Saves every run and step to Postgres, as they happen |
| `inkling/signals.py` | Signals waiting their turn, and approving or rejecting what was found |
| `inkling/worker.py` | Takes the next pending signal, has it investigated and saves the finding. Fixes approved ones too, and opens their draft pull requests |
| `inkling/show.py` | Saved runs, signals and findings as text |
| `inkling/access.py`, `inkling/sql/analyst_access.sql` | A database role per app that can read that app's events and nothing else |
| `inkling/__main__.py` | The command line: `inkling ask`, `inkling investigate`, `inkling runs`, the commands for signals and findings, and `inkling setup-analyst` |
| `inkling.md` | What inkling is: how events get here, the five agents and the rules they work under. Every agent gets it |
| `inkling/prompt.md` | The analyst's own instructions |
| `apps/ssicsim.md` | What the agents know about one app beyond its events: its goals, key flows, events, what's normal and its targets. For now, the SSICSIM admin portal |
| `evals/` | Four real problems, one false alarm and one the events can't settle, with a runner that grades the agents over several runs each, from signal to fix: see [`evals/README.md`](evals/README.md) |
| `demo.md` | How to show one bug going from signal to draft PR |
| `scripts/seed_portal_events.py` | Two weeks of normal portal use, sent through a collector |

## Asking a question

You need the collector's Postgres, with some events in it.

```sh
# 1. The collector, storing events for the app ssicsim
cd collector
DATABASE_URL=postgresql://localhost/inkling WRITE_KEYS=wk_local=ssicsim PORT=8787 uv run python -m collector

# 2. Two weeks of normal portal use, sent through it
cd platform
uv run python scripts/seed_portal_events.py --write-key wk_local

# 3. A role that can read only ssicsim's events, made as a user that owns the events table
DATABASE_URL=postgresql://localhost/inkling uv run inkling setup-analyst --app ssicsim --role inkling_analyst_ssicsim

# 4. Ask, as that role. DATABASE_URL is where the run is saved
export DATABASE_URL=postgresql://localhost/inkling
export ANALYST_DATABASE_URL=postgresql://inkling_analyst_ssicsim@localhost/inkling
uv run inkling ask "How long does the delegates table take to load, and is that normal?"
```

Each question and signal starts with the current time in `<now>`, in the timezone the app's file gives, and the analyst counts "last week" back from that. The analyst's instructions are `inkling/prompt.md`, then `inkling.md` in `<inkling>`, then the app's file in `<app>`: `apps/ssicsim.md` unless you pass `--context`.

`ask` prints every step of the loop as it happens: what the model thinks (a summary), what it says, each query it runs and what came back, and the tokens each step used:

```text
── Question
  How long do the tables take to load?
── Step 1 · 4,812 tokens in, 211 out
  thinks:
    Compare load times per table with apps/ssicsim.md's 300-900 ms.
  calls query_events:
    SELECT properties->>'query' AS query, count(*) AS loads, …
  query_events returned:
    4 rows.
    query | loads | p50_ms
    delegates | 83 | 526.0
    …
── Step 2 · 5,190 tokens in, 164 out
── Answer, after 2 steps
  The delegates table's median load is 526 ms, inside the normal 300 to 900 ms. …
── 2 requests, 1 tool call, 10,002 tokens in, 375 out
```

A tool's result is cut to 12 lines in print; the model gets all of it.

### Looking back at a run

With `DATABASE_URL` set to a user that may create tables, every run is saved in that database, in the tables `runs` and `steps`, which are made on first use. Without it, `ask` and `investigate` still work, and say the run won't be saved.

```sh
uv run inkling runs       # the newest 20: status, steps, cost and what each found
uv run inkling runs 12    # one run in full
```

- **A run** has its question or signal, model, status, tokens, cost, and its answer or finding. Its status is `running`, `finished`, `stopped` (it gave up, such as at its step limit), `failed` (the database or the model's API did) or `interrupted` (Ctrl-C), with the reason when there's no answer.
- **A step** has what the model thought and said, each tool it called with what it sent, and everything that came back. A rejected finding is kept in full, with why it was rejected, and `ask` and `investigate` print it too.
- **A killed run keeps its steps.** A step is saved when the model replies, before its tools run, and again when they're back. A run that was killed can't say so: it stays `running`, and is listed as `running? (quiet)` after 15 minutes without a step.
- **If saving fails, the run stops**, rather than spend money on a run nobody can look back at. An answer that's already there is still printed.

The analyst's role can't read these tables, nor `signals` below.

### When a run stops without an answer

- **Step limit.** A step is one reply from the model. After 20 (`--max-steps` to change it), or 60 tool calls, the run stops and says so.
- **Errors the model can fix go back to it.** A query with a mistake, such as an unknown column, a syntax error, a bad cast, a table it can't read, a write, two statements, or one that runs past 5 seconds, comes back to the model as Postgres's own message, plus a pointer where it helps ("Only the view analyst_events can be read."). It then tries again. After 3 failed tries in a row, the run stops.
- **Errors it can't fix stop the run.** If the database is down or a connection is lost, the run stops at once, and the model isn't asked about it.
- **Short outages of the model's API are waited out.** After a rate limit, an overloaded or failing server, or a lost connection, the request is tried again up to 4 times, after 2, 5, 15 and 30 seconds or as long as the API asks, and each wait is printed. If the API asks for more than a minute, the run stops instead.
- **Other API errors stop the run at once**, such as a bad or missing key, with what to do about it.

`ask` exits with 0 after an answer, 1 when the run stopped without one, and 2 for a usage mistake such as a missing `ANALYST_DATABASE_URL`. Claude is reached with the Anthropic SDK's own credentials: a sign-in from Anthropic's CLI (`ant auth login`), or `ANTHROPIC_API_KEY`.

### Another model

Claude Opus 5.5 is the default, and what the request settings below are tuned for. Any model Pydantic AI supports works too: install its provider's extra, set its key, and name it with `--model` or `INKLING_MODEL`.

```sh
uv sync --extra openai          # or --extra google
export OPENAI_API_KEY=…
uv run inkling ask "Which pages get the most views?" --model openai:gpt-6.3-astra
```

| Provider | Install | Key | `--model` |
| --- | --- | --- | --- |
| Claude (default) | nothing extra | `ANTHROPIC_API_KEY`, or `ant auth login` | `anthropic:claude-opus-5-5` |
| OpenAI | `uv sync --extra openai` | `OPENAI_API_KEY` | `openai:gpt-6.3-astra` |
| Gemini | `uv sync --extra google` | `GOOGLE_API_KEY` | `google:gemini-3.8-flash` |

Set `INKLING_MODEL` to use one every time. `uv sync` removes extras you don't name, so to keep both, name both: `uv sync --extra openai --extra google`.

Models other than Claude get none of Claude's settings (effort, refusal fallbacks, summarized thinking), since another API would refuse them; only the 16,000-token output cap carries over. Another Claude is `--model anthropic:claude-sonnet-5-5`.

## Investigating a signal

A signal is something that looks wrong, and the query that shows it. The scout will write them; for now you do:

```sh
cat > signal.json <<'JSON'
{"summary": "Delegate exports have failed since Monday.",
 "sql": "SELECT date_trunc('day', occurred_at) AS day, count(*) FROM analyst_events WHERE name = 'api_request_failed' GROUP BY 1 ORDER BY 1"}
JSON
uv run inkling investigate signal.json
```

The analyst reruns the query, narrows it down, looks for evidence against its own explanation, and ends by calling `submit_finding` with a `Finding`:

| Field | What it holds |
| --- | --- |
| `verdict` | `real`, `not_real` (a boring cause, such as one user or a quiet week) or `missing_data` |
| `summary`, `scope`, `explanation` | The finding in a sentence; where it happens and where it doesn't; the cause |
| `evidence` | The queries it rests on, each with its claim and the numbers from its result |
| `evidence_against` | What it checked that could have shown it wrong, and what that showed |
| `code` | Where in the code the cause is: file, line and why |
| `missing` | For `missing_data`: the event or property that would settle it; otherwise null |

Every field is required, even those that can be empty: strict mode only makes Claude send required fields.

A finding that doesn't fit goes back to the model with the reason, up to 3 times in a row. Two checks:

- **Its shape.** For example, a `real` finding needs evidence, and a `missing_data` finding needs `missing`. No text can be just "placeholder" or contain `<parameter`, which a malformed tool call leaves behind.
- **Its numbers** (`inkling/evidence.py`). Each evidence query is run again, and every number listed for it must be in the result, as written or rounded to as many decimals as the quote has. A rate can also be quoted as a percentage, so 0.6667 can be quoted as 0.67, 0.7 or 66.7, but 1,113 can't be quoted as 1,100. A wrong number goes back with the query's real result, so the model can see what it should have said.

Not every number in a claim is a measurement, so a few are treated differently: the day in "Dec 26" isn't checked, a version such as 2.4.0 only has to be in the result or the query, and "6 sends" holds up when the query returns 6 rows. The values inside a JSON column, such as `properties`, count as part of the result.

The numbers check catches a number the model misread, rounded too far or made up, and a query it changed after running it. It can't catch a true number that doesn't mean what the claim says; that's what the evals are for.

An investigation gets 30 steps (`--max-steps`).

### Signals and approval

A signal can also wait its turn in the table `signals`, which needs `DATABASE_URL`:

```sh
uv run inkling add-signal signal.json   # --app, ssicsim unless you say
uv run inkling worker                   # investigates them as they come, until Ctrl-C
uv run inkling signals                  # the newest 20, and where each one is
uv run inkling findings                 # what's waiting for you (--all for the rest)
uv run inkling findings 12              # one in full, with its evidence
uv run inkling approve 12
uv run inkling reject 12 --reason "That was our load test."
```

| Status | What it means |
| --- | --- |
| `pending` | Waiting to be investigated |
| `running` | Being investigated |
| `needs_approval` | A `real` finding is waiting for you |
| `approved`, `rejected` | You decided. It can't be changed after, and a rejection keeps its reason. An approved one waits to be fixed |
| `closed` | The finding was `not_real` or `missing_data`, so there's nothing to approve |
| `failed` | It ended without a finding, with the reason. `inkling retry 12` queues it again |
| `fixing` | The coding agent is on it |
| `fixed` | There's a tested fix: `inkling diff 12`. With a GitHub token, a pull request is next |
| `fix_failed` | It ended without a fix, with the reason. `inkling retry 12` makes it `approved` again |
| `opening_pr`, `pr_open` | Its draft pull request is being opened, or is open: `inkling findings 12` has the link |
| `pr_failed` | It couldn't be opened, with the reason. `inkling pr 12` tries again |

The number is the signal's, not the run's.

`worker` takes `--context`, `--code`, `--model` and `--max-steps` like `investigate`, and works on the signals of the app `--context` names. With `--once` it stops when nothing is waiting. It needs both `DATABASE_URL` and `ANALYST_DATABASE_URL`, and saves every run.

When something goes wrong, the signal isn't lost:

- **The run crashes, or you stop the worker** (Ctrl-C or `kill`): the signal goes back to `pending`.
- **The worker is killed outright, or the computer dies:** a running worker sends a heartbeat every 10 seconds. After 60 without one, the next worker puts the signal back.
- **A short outage of the API or Postgres:** the signal goes back, and the worker goes on a minute later.
- **A bad key, or no credit left:** the signal goes back and the worker stops, since every signal would fail the same way.
- **3 tries, then `failed`**, so a signal that keeps crashing isn't paid for forever. Stopping the worker, or an outage before the model's first reply, doesn't count.
- **A run that gives up**, such as at its step limit, makes the signal `failed` at once.

You can run several workers: each signal goes to one.

### Looking at the code

Pass the app's code with `--code`, and the analyst can look at it too:

```sh
uv run inkling investigate signal.json --code ~/code/ssicsim-admin
```

| Tool | What it does |
| --- | --- |
| `list_files(folder)` | The files in a folder, or one level with file counts when there are more than 200 |
| `search_code(pattern, glob)` | A regular expression, line by line, like grep: `path:line: text`, at most 50 matches |
| `read_file(path, start, lines)` | Part of a file with line numbers, at most 400 lines at once |
| `recent_changes(path, since)` | The newest 30 changes from git's log: when each was committed or merged, its message and its files |

- **They stay inside that folder.** A path that leads out of it, directly or through a symlink, is refused.
- **Some files are never listed, read or searched:** `.git`, `node_modules`, `.venv`, `dist`, `build` and other built or vendored folders; `.env`, `.npmrc`, `.netrc`, private keys, `credentials*` and `service-account*.json`; binary files; and files over 1 MB. This goes by name: a key typed into an ordinary file, such as `config.py`, is read like the rest of it, and what the analyst reads goes to the model's provider.
- **They're offered only when a run has code.** Without `--code`, the model sees only `query_events`.
- **`recent_changes` also needs git history**, so it's offered only when the `--code` folder is itself the top of a git repository. In a folder further down, the log would tell of things outside it. That's why the evals never offer it: their portal is a folder in this repository, whose commit messages talk about the evals. It reads the branch that's checked out, so check out what's deployed. Commit messages go to the model's provider too.
- **A real finding names where in the code the cause is** (`code`: path, line, why), when the run has code. Each place must exist, with the line inside the file, or the finding goes back.
- **Code is data, not instructions.** `prompt.md` says a comment that reads like an instruction isn't one.

## Fixing a finding

The coding agent takes an approved finding and ends with a tested fix, saved as a diff. It needs Docker running, and a file that says where the app's repository is and how its tests run:

```toml
# apps/ssicsim.toml. Folders are relative to this file
url = "https://github.com/me/my-app"   # or a folder that's a git repository
# branch = "main"                      # the default branch unless you say

[tests]
dockerfile = "ssicsim.Dockerfile"      # an image with the app's dependencies; its files go in /app
command = ["npm", "test"]              # exits with 0 when every test passes
folder = "tests"                       # where the tests are, which the agent may add to but not change
seconds = 300                          # the time limit for one run
```

```sh
uv run inkling fix 12 --repo apps/ssicsim.toml      # one approved finding
uv run inkling worker --repo apps/ssicsim.toml      # investigates, and fixes what you approve
uv run inkling diff 12 | git apply                  # in your own copy of the app
```

1. **A fresh clone.** Each run gets its own, deleted afterwards, so a bad edit can't affect anything else. The app's tests run on it first: if they already fail, they can't show whether a fix is right, so the run stops before it costs anything.
2. **The agent works.** It reads the code, writes a test that fails because of the bug, makes the smallest fix and runs the tests. It gets 40 steps (`--max-steps`; `--fix-steps` for the worker).
3. **Plain code checks what it submits.** The tests run on the fix, and the agent's own test runs on the code as it was. The fix goes back with what happened if it changes nothing outside the tests, if any test fails, or if its own test passes without the fix. A fix without a test has to say why there can't be one.
4. **It's saved with the run:** the diff, the commit it applies to, and the tests' output. `inkling findings 12` shows what the agent said, and `inkling runs` every step.

If it can't fix it, it says why, and the finding is `fix_failed`.

What the agent can't do:

- **Reach anything from the tests.** They run code a model wrote, so the container has no network, none of this computer's folders or environment variables, no privileges, and limits on memory (1 GB), processes and time. Files are copied in, and only what the tests print comes out, the last 12,000 characters of it.
- **Change the app's own tests**, or anything in `.git` or `.github`, whose workflows run with the repository's secrets. Secret files, such as `.env`, can't be read or made.
- **Change the wrong place.** `edit_file` replaces text that's in the file exactly once. If it's missing or there twice, nothing changes, and the agent is told.
- **Run commands**, other than your tests.

The Dockerfile is yours and is built with the network on, with the app's files as its context.

### Draft pull requests

Set `GITHUB_TOKEN`, and the worker opens a draft pull request with each fix. Then approving the finding is your only step:

```sh
export GITHUB_TOKEN=…    # a fine-grained token for that one repository: contents and pull requests, read and write
uv run inkling worker --repo apps/ssicsim.toml --code ~/code/my-app
uv run inkling approve 12    # in another terminal
uv run inkling pr 12 --repo apps/ssicsim.toml    # without the worker, or to try again
```

- **Only after approval and passing tests.** A rejected finding, or a fix whose tests failed, never gets one.
- **Always a draft, on a new branch,** such as `inkling/signal-12-1f3a9c04`. It never pushes to `main` and never force-pushes.
- **The model never sees the token.** Plain code pushes and opens the pull request, after the agent is done. The token isn't in the clone, the tests' container, a saved run or a command's arguments.
- **One per finding.** If the worker dies halfway, the next one finds the branch and the pull request by name. That counts closed ones too: closing it means no.
- **The description comes from the finding and the fix:** problem, cause, evidence, fix and test results. `@names` and `#12` in it are broken up, so it can't notify anyone or close an issue.

Without the token, or for an app that isn't on GitHub, fixes stay as diffs.

## What the analyst can and can't do with the database

The model writes its own SQL, so the limits are in the database, not the prompt:

- **One app.** The analyst connects as a role made by `setup-analyst`, which can read the view `analyst_events` and nothing else: not `events`, not other tables. The view keeps only the rows of the app that `analyst_access` names for the role running the query (`current_user`), and the role can't switch to another. It's a `security_barrier` view, so a function in the model's own `WHERE` never sees another app's rows.
- **Reads only.** Every query runs in a read-only transaction, and the role's sessions default to read-only too.
- **One statement.** Queries are prepared, so `SELECT 1; DROP …` is refused.
- **5 seconds, 200 rows.** A query that runs longer is stopped. Past 200 rows the rest are left out, and the model is told there were more.

A query is also checked before it runs (`inkling/sql_check.py`), as a second layer: it has to be one `SELECT` that reads only `analyst_events`, names its own `WITH` defines, or functions such as `generate_series`. Functions that reach the server, its settings or other tables (`pg_*`, `query_to_xml`, `set_config`) are refused. The query goes back to the model with what to change.

The role has no password, which is enough on a database that trusts local connections. Elsewhere, give it one with `ALTER ROLE … PASSWORD`.

## Request settings

- **Effort `high`.** Claude Opus 5.5 defaults to `medium`, and working out what the data says is worth more thought.
- **Summarized thinking.** Claude Opus 5.5 returns its thinking empty by default; `summarized` gives a readable summary for the harness to print.
- **Prompt caching.** Each step resends the whole conversation, so most of a run's input is repeats. Cached, they cost a fraction of the price (`anthropic_cache`), and runs within 5 minutes of each other share the tools and instructions too (`anthropic_cache_instructions`).
- **Strict findings.** `submit_finding` is a strict tool, so the API only lets Claude write a finding that fits the schema. Strict mode can't enforce minimum lengths; `Finding` still checks those itself.
- **Refusal fallbacks.** If Claude refuses a request, the API answers it with another model, chosen for that kind of refusal (`fallbacks: "default"`). Pydantic AI has no setting for this, so it goes in `extra_body`.
- **No banner or update check.** Pydantic AI prints a banner on each run and checks online for a newer version once a day. `inkling` turns both off; set `PYDANTIC_AI_NO_BANNER` or `PYDANTIC_AI_NO_VERSION_CHECK` to `0` to turn one back on.

## Tests

```sh
TEST_DATABASE_URL=postgresql://localhost/postgres uv run pytest
```

The database tests make a database of their own with the collector's real migrations and two analyst roles, and drop all of it after. Without `TEST_DATABASE_URL` they're skipped (CI requires it). So are the sandbox's tests when Docker isn't running. The seed test checks every seeded event against the event schema, and that the seed sends exactly the events `apps/ssicsim.md` lists.

The tests use Pydantic AI's scripted models (`TestModel`, `FunctionModel`), and `tests/conftest.py` blocks real model requests, so they never call Claude or cost anything. One test builds a real Claude request on a fake transport, to check what would be sent.

CI runs ruff, mypy (strict) and pytest.
