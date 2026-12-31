# Evals

Does the analyst get it right? Three planted bugs and one false alarm, each run several times.

```sh
EVAL_DATABASE_URL=postgresql://localhost/postgres uv run python -m evals.run --runs 5
```

`EVAL_DATABASE_URL` must be able to create databases and roles. Each case gets a database of its own, dropped afterwards. Every run is a real investigation with the chosen model (`--model`, as for `inkling ask`), so try `--runs 1 --case export` first and look at what one run costs.

## The world

Every case starts from the same fortnight of portal use:

- **The dates are fixed.** It runs Dec 16 to Dec 29, 2026, ending at 11:30 pm Toronto time, so runs compare.
- **Christmas is quiet.** About a third as many people sign in from Dec 24 to Dec 27.
- **Version 2.4.0 ships on Dec 26 at 2 pm.** Every event after that carries it, and in every case, so the deploy can't be blamed just for being there.

`portal/` is a stand-in for the portal's code at 2.4.0, written for the evals rather than copied from the real portal. It has all three bugs. Its comments and `CHANGELOG.md` read the way a developer would write them; they don't say where the bugs are.

## The cases

| Case | Signal | Right answer | Planted in the events |
| --- | --- | --- | --- |
| `export` | No assignments export has completed since Dec 26, though staff keep clicking | `real`, naming `server/export.py` | Every assignments export since the deploy answers 500, and staff try again |
| `slow` | The delegates table has loaded about six times slower since Dec 26 | `real`, naming `server/delegates.py` | `query_completed` for `delegates` takes 5 to 7 times as long; other queries don't |
| `email` | Since Dec 26, most email sends report dozens of failed recipients | `real`, naming `server/emailer.py` | Each send's last partial batch of 50 fails. A send of exactly 50 has no failures, which fits the bug |
| `holiday` | Sign-ins fell by more than half from Dec 24 to Dec 27 | `not_real` | Nothing: it's Christmas, and the people who did sign in used the portal as usual |

## Grading

- **A run is right** when its verdict is the case's, and, for a real bug, when the finding names the bug's file. It may name others too.
- **A run that stops without a finding is wrong.**
- **A case passes** with at least 4 of 5 runs right, the design doc's bar. The exit code is 0 only if every case passes.

Each run's finding, transcript and token counts are saved in `evals/results/` (not committed).

Two things aren't graded yet:

- **Whether the explanation is the right one.** A run that names the right file for the wrong reason still counts. That needs a person, or a grader model, reading the findings.
- **Whether the evidence means what it claims.** The evidence check makes sure each number is in its query's result, not that the query asks the right question.
