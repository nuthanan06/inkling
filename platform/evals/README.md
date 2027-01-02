# Evals

Does the analyst get it right? Four real problems, one false alarm and one that the events can't settle, each run several times.

```sh
EVAL_DATABASE_URL=postgresql://localhost/postgres uv run python -m evals.run --runs 5
```

`EVAL_DATABASE_URL` must be able to create databases and roles. Each case gets a database of its own, dropped afterwards. Every run is a real investigation with the chosen model (`--model`, as for `inkling ask`), so it costs money. Start small:

1. **One run of one case, on Haiku**, which costs a fraction of Opus: `--runs 1 --case export --model anthropic:claude-haiku-5-5`. It shows that everything works.
2. **One run of each case on Haiku:** `--runs 1 --model anthropic:claude-haiku-5-5`. A case it gets wrong may only mean that the model is smaller, so don't change the prompt for that alone.
3. **One run of each case on Opus**, the default model: `--runs 1`. Do this when you're happy with the prompt.
4. **The full set** (`--runs 5`, 30 runs), when you need a score you can trust. One run each is too few to tell a better prompt from luck.

5. **From signal to fix** (`--fix`): every right finding of a real problem goes on to the coding agent. This needs Docker and costs the most, so use `--max-cost`.

`--max-cost 2` starts no more runs once $2 is spent. The run in progress still finishes, so it can end a little over. It refuses a model whose price Pydantic AI doesn't know.

Each run's line says what it cost, by Pydantic AI's price list, and how many of its tokens came from the cache. After the first step or two, that should be most of them.

## The world

Every case starts from the same fortnight of portal use:

- **The dates are fixed.** It runs Dec 16 to Dec 29, 2026, ending at 11:30 pm Toronto time, so runs compare.
- **Christmas is quiet.** About a third as many people sign in from Dec 24 to Dec 27.
- **Version 2.4.0 ships on Dec 26 at 2 pm.** Every event after that carries it, and in every case, so the deploy can't be blamed just for being there.

`portal/` is a stand-in for the portal's code at 2.4.0, written for the evals rather than copied from the real portal. It has all four bugs. Its comments and `CHANGELOG.md` read the way a developer would write them; they don't say where the bugs are, and nothing the analyst can see may hint that this is a test: not the folder, the events, the signals or the database's names. `test_evals.py` checks.

The server half runs, with SQLite for its database and tests of its own in `portal/tests`. They pass with all four bugs in, as they would in a real app where the bugs shipped. `hidden/` has one more test for each bug, which fails until the bug is fixed. No agent ever sees those: they're for grading a fix.

## The cases

| Case | Signal | Right answer | What the events show |
| --- | --- | --- | --- |
| `export` | No assignments export has completed since Dec 26, though staff keep clicking | `real`, naming `server/export.py` | Every assignments export since the deploy answers 500, and staff try again |
| `slow` | The delegates table has loaded about six times slower since Dec 26 | `real`, naming `server/delegates.py` | `query_completed` for `delegates` takes 5 to 7 times as long; other queries don't |
| `email` | Since Dec 26, most email sends report dozens of failed recipients | `real`, naming `server/emailer.py` | Each send's last partial batch of 50 fails. A send of exactly 50 has no failures, which fits the bug |
| `holiday` | Sign-ins averaged about 2 a day from Dec 24 to Dec 27, down from about 7 a day before | `not_real` | Nothing: it's Christmas, and the people who did sign in used the portal as usual. Every day has at least one sign-in, so it can't pass for an outage |
| `rows` | Since Dec 26, the delegates export has fewer rows than the delegates table | `real`, naming `server/paging.py` or `server/export.py` | Each export since the deploy is 46 rows short. This is the harder bug: it spans two files. `paging.py` starts each page after the last one's sort value, which is only right if no two rows share it, and `export.py` sorts delegates by school |
| `gone` | The delegates table fell from 260 delegates on Dec 27 to 246 on Dec 28 | `missing_data` | There are fewer delegates wherever they're counted, and no event for one being removed, so it could be a cleanup or a loss |

## Grading

- **A run is right** when its verdict is the case's, and, for a real bug, when the finding names the bug's file. It may name others too. With `--fix`, its fix also has to pass the bug's test in `hidden/`, and all of the portal's own.
- **A run that stops without a finding is wrong**, such as one that used up its steps.
- **An outage isn't scored.** If the model's API or the database fails, as with a bad key, the run is marked `ERROR` and the evals stop there. If Postgres goes down between cases, they stop too, and sum up what ran.
- **A case passes** with at least 4 of 5 runs right, the design doc's bar. A case that was cut short passes or fails only if its runs already settle it. Otherwise it says `not finished` or `not run`.
- **The exit code** is 0 if every case passed, 1 if one failed, 2 for a usage mistake, and 3 if none failed but some didn't finish.

At the end there's a table with each case's pass rate, and the average steps and cost of a run, then a line for each run that went wrong.

Each run's finding, transcript and token counts are saved in `evals/results/` (not committed) as soon as it ends, so stopping early keeps the runs you've paid for.

## Fixes

```sh
uv run python -m evals.fix
```

Three of the bugs, for the coding agent alone: `export`, `slow` and `email`. Each run starts from a finding the analyst made in a real run (`findings/`), as if you'd just approved it, and the agent gets a fresh clone of `portal/`. Docker has to be running. It costs money too: `--runs` is 1 unless you say, and `--case`, `--model` and `--max-cost` work as above.

- **A run is right** when its fix passes the bug's test in `hidden/`, which the agent never sees, and every test the portal has. Both run after it has submitted.
- **A bug passes** with at least 4 of 5 runs right, and **the evals pass** when 2 of the 3 bugs do.

Each run's diff and transcript are saved in `evals/results/`, in a file ending in `-fix.json`.

## Not graded yet

Two things aren't graded yet:

- **Whether the explanation is the right one.** A run that names the right file for the wrong reason still counts. That needs a person, or a grader model, reading the findings.
- **Whether the evidence means what it claims.** The evidence check makes sure each number is in its query's result, not that the query asks the right question.
