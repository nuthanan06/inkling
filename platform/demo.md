# The demo: one bug, from signal to draft PR

About 2 to 3 minutes, showing the `email` bug: since release 2.4.0, the last batch of every email send is never sent. It uses the evals' stand-in portal, so nothing real is at risk.

## Before recording

You need Postgres, Docker running, a model key, and an empty private GitHub repository. Run everything from `platform/`.

1. **Make the repository.** `gh repo create portal-demo --private`
2. **Make a token.** On GitHub: Settings, Developer settings, Fine-grained tokens. Give it only that repository, with contents and pull requests set to read and write.
3. **Set everything up:**

   ```sh
   EVAL_DATABASE_URL=postgresql://localhost/postgres uv run python -m evals.demo ~/inkling-demo --github YOUR_NAME/portal-demo
   git -C ~/inkling-demo/portal push https://github.com/YOUR_NAME/portal-demo main
   source ~/inkling-demo/env.sh
   export GITHUB_TOKEN=…    # type it before you record
   ```

4. **Practise once.** A run costs money, and shows how long the waits are. To go again, use a new folder and repository, after [cleaning up](#after).

Use two terminals with a large font. Both need `env.sh`; only the worker's needs `GITHUB_TOKEN` and the model's key.

## Recording

| Time | Show | Say |
| --- | --- | --- |
| 0:00 | `cat ~/inkling-demo/signal.json` | Since Dec 26, most email sends report dozens of failures. Inkling will find out why. |
| 0:15 | Terminal 1: `uv run inkling worker --repo ~/inkling-demo/app.toml --code ~/inkling-demo/portal` | The worker waits for signals. It can read events and code, but can't change either. |
| 0:25 | Terminal 2: `uv run inkling add-signal ~/inkling-demo/signal.json`, then the worker's steps | It queries the events, checks other explanations and reads the code. (Cut the waits.) |
| 0:55 | `uv run inkling findings 1` | The finding: failures are always the recipients left over after batches of 50, and here's the line. Every number was checked against the database. |
| 1:20 | `uv run inkling approve 1` | That's my only step. Nothing changes without it. |
| 1:25 | The worker again | In a fresh clone, it writes a test that fails, fixes the bug and runs the tests in Docker with no network. |
| 1:55 | The draft PR on GitHub: description, then files | Problem, cause, evidence, fix and test results, on its own branch, as a draft. |
| 2:20 | `uv run inkling runs` | Every step and its cost is saved. |

## After

```sh
psql postgresql://localhost/postgres -c 'DROP DATABASE inkling_demo' -c 'DROP ROLE inkling_analyst_demo'
```

Then delete `~/inkling-demo`, the GitHub repository and the token.
