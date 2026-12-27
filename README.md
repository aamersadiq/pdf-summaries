# PDF Summaries

Summarises ASX announcement PDFs and stores the summaries in PostgreSQL. A worker watches `data/input/`, summarises each PDF with Claude (or, for local development, a free model on Ollama), records the result, and moves the file to `data/processed/` or `data/failed/`.

For now only PDFs of at most `MAX_PAGES` pages (default 10) are summarised. Longer ones go to `data/failed/` with the reason `too_many_pages`; longer documents come in a later phase.

Everything runs in one Docker Compose project: the database, a local LLM (Ollama), Langfuse (traces and review) and the worker. You need **Docker** and nothing else.

## Quick start

1. **Once:** get the code and create `.env` with random secrets.

   ```powershell
   git clone https://github.com/aamersadiq/pdf-summaries.git
   cd pdf-summaries
   docker compose run --rm init
   ```

   It prints the Langfuse web address and the admin login. The password is shown only this once; it is also in `.env`.

2. **Start everything:**

   ```powershell
   docker compose up -d --wait
   ```

   The first start downloads about 5 GB of images (Ollama is 3.5 GB of that) and the local model (about 1.5 GB for the default `lfm3-vl:2b-q4_K_M`), so it takes a while. Later starts are quick: the model stays in its volume and is not downloaded again.

   The worker summarises with the local Ollama model by default (`LLM_PROVIDER=ollama`). A `.env` made while the fake summariser was the default may still say `LLM_PROVIDER=fake`: change it to `ollama`. If the provider cannot be used (for example `LLM_PROVIDER=anthropic` with an empty `ANTHROPIC_API_KEY`), the worker stops at start and says why, and `up --wait` fails, because the worker never becomes healthy.

3. Open Langfuse at http://localhost:3000 and sign in with the admin login. The `pdf-summaries` project and its API keys are already there.

   The worker is healthy only while its loop runs: it touches a heartbeat file on every loop and before every model call, and its healthcheck (`pdfsum healthcheck`) fails once that is older than the longer of two poll intervals and one model request (`LLM_TIMEOUT_SECONDS`), plus a minute.

4. Drop PDFs into `data/input/`. The file name must hold the 8-digit ASX announcement ID, for example `BHP_02791234.pdf`, and end in `.pdf` (other files are left where they are). Within about a minute the PDF is recorded in the database. When it is done, it is moved to `data/processed/` or `data/failed/` (renamed `<document_id>_<name>`). On the local model a short PDF takes a few minutes. To keep the PDF folders somewhere else (another disk or a share), set `PDF_DATA_DIR` in `.env`; it holds `input/`, `processed/` and `failed/`. The default is `./data`.

5. Read the summaries, newest first (or use a [database tool](#connect-a-database-tool)):

   ```powershell
   docker compose exec postgres psql -U pdfsum -d pdfsum -x -c "SELECT original_name, status, is_published, last_error, summary_markdown FROM documents ORDER BY created_at DESC LIMIT 5"
   ```

   `is_published` is false while a summary waits for a person: see [Reviewing held summaries](#reviewing-held-summaries).

## The three commands

| What | Command | Your data |
|---|---|---|
| Start | `docker compose up -d --wait` | Kept from last time |
| Stop | `docker compose down` | Kept: database, models and traces |
| Remove everything | `docker compose --profile "*" down -v --remove-orphans` | **Deleted**: database, models, traces and the dev container's `.venv`. Your PDFs in `data/` (or `PDF_DATA_DIR`) are never deleted. |

Why `--profile "*"`: `down -v` only removes the volumes of services in the profiles that are on. Naming every profile (`"*"`) also removes the dev container and its `dev-venv` volume, and `ollama-models` when `COMPOSE_PROFILES` is empty. Images stay; add `--rmi all` to remove them too (they are downloaded again on the next `up`).

If the dev container is running, plain `docker compose down` stops everything else but leaves the dev container and the network (it says "Resource is still in use"). Add `--remove-orphans` to stop the dev container as well.

`docker compose stop` and `docker compose down` do not stop an `eval run` or `draft-facts` in progress. Stop that first: [The test set](#the-test-set), step 5.

## The worker

The `worker` service runs `pdfsum run`. Other commands run in the same image:

| What | Command |
|---|---|
| Process one file now | `docker compose run --rm worker process /data/input/<file>.pdf` |
| Try a failed document again (its file is read from `data/failed/`) | `docker compose run --rm worker retry <document_id>` |
| Follow the worker's log | `docker compose logs -f worker` |
| See how things stand | `docker compose exec worker pdfsum status` |

**Status.** `pdfsum status` shows the number of documents in each status, how many summaries wait for a person and for how long, what failed in the last 24 hours and why, documents stuck in `processing`, and documents that wait because of the model provider, and what live work has cost against its limits. It only reads. With `--exit-code`, for a monitor, it exits 1 if a document failed in the last 24 hours, a review has waited longer than that, the model provider cannot be used, or a spending limit is reached. It exits 2 if the database cannot be read.

**The model provider cannot be used** (a bad key, no credit left, an unknown model; for Ollama a model that is not pulled). No PDF is lost and no attempt is counted: the document stays `pending` and its PDF stays in `input/`. The worker writes one error line, `provider_cannot_be_used`, with the provider's own message and what to check. It then starts no document for 5 minutes (`PROVIDER_PAUSE_SECONDS`) and tries again. The container stays healthy, and new PDFs are still registered. `pdfsum status` lists the document under "Waiting for the model provider" with the reason, and `--exit-code` exits 1. Put it right in the account, or in `.env` followed by `docker compose up -d --wait`, which starts the worker again at once.

**The model provider is busy or cannot be reached.** This attempt counts, so a document can fail after three. But the worker waits before it starts another one (`provider_busy` in the log): 5 minutes, then 30 minutes each time until the provider answers. If a document failed for it (`llm_busy`), use `retry` once the provider is back.

**The spending limit is reached.** Live work on Claude may cost US$5 a day and US$50 a month, Sydney time (`LIVE_DAILY_LIMIT_USD` and `LIVE_MONTHLY_LIMIT_USD` in `.env`). At a limit the worker starts no PDF and no grading, and writes one error line, `spending_limit_reached`. Nothing is lost: the PDFs wait, and work goes on by itself the next day or month. To go on sooner, raise the limit in `.env` and run `docker compose up -d --wait`. A PDF already started is finished, so the total can end a few cents higher. A call that got no answer has no known cost, so set a limit in the Claude Console too. Test runs have a limit of their own, and Ollama has none. With Claude, the worker does not start if a model is missing from `config/prices.yaml`.

**Stopping.** `docker compose stop` and `docker compose down` can take up to 2 minutes. The worker starts nothing new and gives the PDF it is working on 90 seconds (`STOP_GRACE_SECONDS`) to finish. Then it cuts the model call and puts the document back: the PDF stays in `input/`, the attempt does not count, and the next start does it again. For another time, set both `STOP_GRACE_SECONDS` and `WORKER_STOP_GRACE_PERIOD` in `.env`. The second must be at least `STOP_GRACE_SECONDS` + `DATABASE_TIMEOUT_SECONDS` + 20 seconds (90 + 10 + 20 = 120 by default), or Docker may kill the worker first. Ctrl+C during `process` does the same. It then exits 1.

**A file stays in `data/input/`.** Only files whose name ends in `.pdf` are read, and only directly in that folder. Any other file is named once in the log (`not_a_pdf`).

**A PDF ends in `data/failed/`.** `pdfsum status` shows the reason for the last 24 hours, and `last_error` in the `documents` table keeps it:

| Reason | What to do |
|---|---|
| `no_announcement_id`, `ambiguous_announcement_id` | The file name has no 8-digit ID, or more than one. Rename the PDF and drop it into `input/` again |
| `announcement_id_conflict` | Another document already has that ID, with different content. Check which PDF is right |
| `too_many_pages` | Over `MAX_PAGES`. Raise it in `.env`, run `docker compose up -d --wait`, then `retry` |
| `encrypted` | The PDF needs a password to open. Drop a copy without one into `input/`, under the same name. See also "A damaged PDF" below |
| `corrupt`, `no_pages` | See "A damaged PDF" below |
| `file_changed`, `file_missing` | The PDF was replaced or removed before it was done. Drop it into `input/` again under its original name; `retry` does not help |
| `llm_busy` | The model provider was busy or could not be reached. `retry` once it is back |
| Anything else | Usually the model or the file could not be reached. See the worker's log, then `retry` |

**A move is blocked (`move_blocked` in the log).** A crash while copying can leave a partial file at the target. The worker never overwrites it, so it leaves the PDF in `input/` and logs the error with both paths (`source` and `target`) on every scan. Check the target: if it is smaller than the source or does not open, delete the target. The worker finishes the move on its next scan. Never delete the source.

**A PDF stays in `input/` (`source_not_removed` in the log).** It is filed, but the worker cannot delete it from `input/`. Give the worker write access to that folder, or close the program that has the file open. The worker tries again on every scan. You can also delete this source yourself, because the log line only appears once the copy at `target` is complete.

**A damaged PDF (`corrupt` or `no_pages` as the reason), or a locked one (`encrypted`).** Just drop the good copy into `input/`, under the same name. The damaged PDF has given up its announcement ID, so the good copy is processed like any new file. The damaged one stays in `data/failed/`. If you dropped both together, the good one can end in `data/failed/` too, as `announcement_id_conflict`: drop it into `input/` once more and it is processed. The log names it (`refused_pdf_can_be_dropped_again`). A document that failed this way before 2026-12-26 still holds its ID: run `retry` on it once, and drop the good copy when it has failed again.

## Reviewing held summaries

A summary that fails a check (format, numbers or tone), or that the judge scores 3 or below, is saved but not published until a person approves it. If the judge finds the fault after a summary was published, the summary is taken down until then.

The numbers check compares every figure with the PDF. **It does not check dates, years, or numbers written as words ("three mines").** Read those yourself when you review.

### In Langfuse

`docker compose up` creates the review queue (the `langfuse-setup` service). To review:

1. Open Langfuse, go to the annotation queues and open **Summary review**.
2. Each item is one held summary: the summary (the trace's output), the failed checks (scores, with what was wrong in the comment), every model call, and the path of the PDF (`pdf_path`). Open the PDF from `data/processed/`.
3. **Write a comment first, if you want one**, then choose `approve`, `reject` or `rerun` under `review_decision`. The choice counts as soon as you click it; it does not wait for you to finish the item.
4. The worker applies it at its next sync, within about a minute (`REVIEW_SYNC_SECONDS`), or after the document it is working on. `approve` publishes the summary, `reject` keeps it unpublished, `rerun` summarises the PDF again.

You can change your mind until the worker has applied the choice; your last choice counts. After that, changes in Langfuse are ignored (and logged).

**If two reviewers disagree** and one of them chose `approve`, nothing happens: the summary stays held and the worker logs `review_decisions_conflict` once. Change or delete one of the scores, or decide with the CLI.

Only a choice made by a person in Langfuse, on the item as a whole, counts. A score set on a single step of the trace, or sent by a script, is ignored (and logged).

**If an item opens without a trace** ("not found"), Langfuse was down when the summary was made and the trace never arrived. Use `pdfsum review show <id>` instead; `pdfsum review list` gives the ids.

`reviewed_by` in the database is `Langfuse user <id>`: the project's API keys may not read names. Langfuse itself shows the name beside the score.

If the queue is missing (the log says `Langfuse has no annotation queue named ...`), run `docker compose run --rm langfuse-setup`. Summaries held in the meantime are added once the queue exists.

### With the CLI (the backup)

It works without Langfuse. Put `docker compose exec worker` in front of each command. The decision is also shown in Langfuse as a score.

```
pdfsum review list                          # held summaries and the checks that failed
pdfsum review show <id>                     # the summary, the reasons and the check results
pdfsum review approve <id> --code <code>    # publish it; `show` prints the code
pdfsum review reject <id>                   # keep it unpublished
pdfsum review rerun <id>                    # summarise it again from processed/
pdfsum review takedown <id> --reason "..." --by <name>   # unpublish a published summary
```

The code stands for the exact summary you read. If the document has been summarised again since, the code no longer fits and nothing is published: read the new summary first. `reject` and `rerun` work without a code, but check it if you give one.

**A published summary is wrong?** `takedown` unpublishes it at once. `<id>` can be the ASX announcement ID here. The reason and the name are required and are kept for good. The summary then waits for review like any held one, in Langfuse too: reject it, rerun it, or approve it again if it was right after all.

`--note "..."` adds a comment. `--by` names the reviewer. Always give it: inside the container the default is `pdfsum`, whoever you are.

A placeholder from the fake summariser (`LLM_PROVIDER=fake`) cannot be approved, here or in Langfuse. Reject it, or rerun it with a real model.

## The test set

30–50 real announcements with an answer key each (`facts.yaml`), used to pass or fail a prompt or model change ([TRACING_AND_EVALUATIONS.md](docs/TRACING_AND_EVALUATIONS.md) §3.4). The PDFs stay outside git, in `evals/dataset/` (or the folder `EVAL_DATA_DIR` names in `.env`). Git holds `evals/manifest.yaml` and `evals/cases/<case_id>/facts.yaml`.

The commands run in the one-shot `eval` service, which a plain `up` never starts.

1. **Add a PDF.** Copy it from wherever it is into `evals/dataset/incoming/`, then:

   ```powershell
   docker compose run --rm eval add incoming/<name>.pdf --kind capital-raising
   ```

   It is copied to `evals/dataset/<case_id>.pdf` (for example `capital-raising-001.pdf`) and listed in the manifest; you can then delete the copy in `incoming/`. Kinds: `results`, `quarterly`, `capital-raising`, `exploration`, `annual-report`, `presentation`, `director-change`, `trading-halt`, `short-notice`, `scanned`, `tricky`. A file that is not a readable PDF, has more than `MAX_PAGES` pages or is already a case is refused.

2. **Draft the answer keys** for the cases that have none:

   ```powershell
   docker compose run --rm eval draft-facts                        # free, local Ollama
   docker compose run --rm eval draft-facts --provider anthropic   # paid, Claude (JUDGE_MODEL)
   ```

   The default is always Ollama, whatever `LLM_PROVIDER` says. It prints the provider, model and number of calls before calling, and the tokens and cost at the end. Every call is recorded in the database (`llm_calls`), so it needs the database (`run` starts it). With Ollama, a PDF over `OLLAMA_MAX_PAGES_PER_REQUEST` (5) pages is too large and is reported.

3. **Check each draft.** Open `evals/cases/<case_id>/facts.yaml` beside the PDF, correct it and set `reviewed: true`. Figures the PDF's text does not have are listed at the top. A short document (up to `LONG_DOC_PAGES`, 20) may have 1–8 facts, a longer one 1–20. A file that exists is never overwritten: delete it to draft it again.

4. **Mirror to Langfuse** (dataset `asx-summaries-eval`; the PDFs are not sent):

   ```powershell
   docker compose run --rm eval sync-dataset
   ```

5. **Run the test set.** It summarises every case with the current prompt and model, has each summary checked and judged, and says if the change passes:

   ```powershell
   docker compose run --rm eval run                        # free, local Ollama: a trial, it can never pass
   docker compose run --rm eval run --provider anthropic   # paid, Claude
   ```

   It prints the models and the usual number of calls first. A paid run makes no more calls once US$20 is spent; `--max-cost-usd 5` sets another limit. Calls already under way still finish, so it can end a little above that. The result, with the reasons, is in `evals/reports/<run>.md`. The exit code is 0 for passed and 1 for anything else. To pass, at least 30 cases need a checked answer key; the limits are in `config/eval_thresholds.yaml`.

   **To stop a run** (or `draft-facts`), press Ctrl+C in its window. From another window, find its container and stop it by name:

   ```powershell
   docker ps --filter "name=pdfsum-eval-run"
   docker stop <name>
   ```

   The calls that ended stay recorded, and the run shows as unfinished. `docker stop` gives it 30 seconds for that; the save itself normally takes less than one. If the database is down or hangs, the save gives up after at most about 16 seconds and the cost of the current case is printed instead ([details](docs/TRACING_AND_EVALUATIONS.md), §3.4).

   > **Warning:** `docker compose stop` and `docker compose down` do not stop a run in progress. They stop the database under it while it goes on calling the model, so the cost of its current case is not recorded. Stop the run first.

   **To check a finished run again** after a check or a limit was corrected, without calling a model (free):

   ```powershell
   docker compose run --rm eval rescore <run_id>
   ```

   It uses the summaries and the judge's marks saved in that run, and makes a new run with its own report. The old run stays as it was. It is refused if the test set has changed since ([details](docs/TRACING_AND_EVALUATIONS.md), §3.4).

6. **Accept a run** that passed. Later runs are compared with it:

   ```powershell
   docker compose run --rm eval runs                          # lists the runs and their ids
   docker compose run --rm eval accept <run_id> --by <name>
   ```

`docker compose run` also starts the services the command may need (Langfuse, and Ollama's model pull when the `ollama` profile is on). `add` needs none of them, and `--no-deps` skips that: `docker compose run --rm --no-deps eval add ...`. With `COMPOSE_PROFILES` empty, Ollama is not running: use `--provider anthropic`.

On Linux, a folder of your own in `EVAL_DATA_DIR` must exist, with an `incoming/` folder, and be writable by `APP_UID`/`APP_GID`. The default folders come with the clone.

## Check the code

```powershell
docker compose run --rm test
```

This runs ruff, the format check, mypy and pytest, with only Docker installed. The database tests start their own throwaway Postgres, so the test service has access to the Docker socket. It is opt-in and never runs with the app.

**The stack itself.** `$env:PDFSUM_STACK_TESTS="1"; uv run pytest tests/test_stack.py` (or the same inside the dev container) checks that `docker compose up -d --wait` exits 0 with and without the `ollama` profile, and that a `down` and `up` do not download the model again. It restarts the running stack but never deletes data. To check from a clean state, run `docker compose --profile "*" down -v --remove-orphans` first (this **deletes** the database, the model and the traces).

## Settings

All settings are in `.env` (see `.env.example`; the keys below the "Docker Compose only" line are read by Compose, not by the app).

- **Linux hosts:** the worker runs as the owner of the project folder (`APP_UID` and `APP_GID`, written by `init`), so it can write `data/input/`, `data/processed/` and `data/failed/` (or the same folders under `PDF_DATA_DIR`, which must be writable by that user). The three folders come with the clone (each holds a `.gitkeep`), so Docker never creates them as root. On Docker Desktop the worker runs as the image's own user (10001). It never runs as root.
- **Port 3000 or 5433 busy?** Set `LANGFUSE_WEB_PORT` or `POSTGRES_HOST_PORT` in `.env`. They are the only two ports the stack publishes, both on `127.0.0.1` only.
- **Use Claude instead of Ollama:** set `LLM_PROVIDER=anthropic`, `ANTHROPIC_API_KEY=...` and `COMPOSE_PROFILES=` (empty) in `.env`.
- **A bigger local model:** set `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` (for example `qwen3.8:27b`). The next `up` pulls it. Ollama runs on the CPU in Docker, so big models are slow.

## Connect a database tool

To browse the app database with DBeaver, pgAdmin or DataGrip, use:

| Field | Value |
|---|---|
| Host | `127.0.0.1` |
| Port | `POSTGRES_HOST_PORT` from `.env` (default `5433`) |
| Database | `pdfsum` |
| User | `pdfsum` |
| Password | `POSTGRES_PASSWORD` in `.env` |

The port is open on your own machine only, not on the network.

## Developing

### In the dev container (recommended)

You need Docker Desktop and VS Code with the **Dev Containers** extension. No Python on your machine.

1. Create `.env` once (Quick start, step 1).
2. Open this folder in VS Code and choose **Reopen in Container** (or run *Dev Containers: Reopen in Container*). VS Code starts the database, Ollama, Langfuse and a `dev` container, all on the stack's own network, and runs `uv sync --frozen` the first time. The `dev` container itself publishes no ports; only Langfuse and the database (on `127.0.0.1`) are reachable from your machine, as with a normal start.
3. Run the tests in the VS Code terminal: `uv run pytest -m "not live"`, and the checks: `uv run ruff check . ; uv run ruff format --check . ; uv run mypy`.
4. **Debug:** set a breakpoint (for example in `Worker.tick` in `src/pdfsum/pipeline/worker.py`), open *Run and Debug* and start one of:
   - **Debug worker:** the full worker loop (`pdfsum run`). Drop a PDF into `data/input/` on your machine; the container sees it at `/data/input`.
   - **Debug CLI: process file:** one file, at a path you type (for example `/data/input/BHP_02791234.pdf`).
   - **Debug current test:** the test file open in the editor.

   Stop the stack's own worker first (`docker compose stop worker`) so the two do not race for the same files. Closing VS Code leaves the stack running.

The dev container has its own `.venv` in a Docker volume, because the one on a Windows host cannot run in Linux.

The dev container runs as root, because it needs the Docker socket for the database tests. On a Linux host, files it creates in the repo are therefore owned by root. The worker can still move PDFs the dev container dropped, because moving a file depends on the folder's permissions, not the file's.

### With uv on your machine (alternative)

For quick checks without the container, use [uv](https://docs.astral.sh/uv/) (it fetches Python 3.12 itself):

```powershell
uv sync
uv run pytest -m "not live"
uv run ruff check . ; uv run ruff format --check . ; uv run mypy
```

The database tests use Testcontainers, so they need Docker but never touch the running stack. Code run this way cannot reach Ollama, which is not published to the host. The database is, on `127.0.0.1` (see [Connect a database tool](#connect-a-database-tool)).

## Docs

New to the code or to Python? Start with [PYTHON_GUIDE.md](docs/PYTHON_GUIDE.md). New to Langfuse? Start with [LANGFUSE.md](docs/LANGFUSE.md).

How the app works is in [`docs/`](docs/): [ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it is built, [TRACING_AND_EVALUATIONS.md](docs/TRACING_AND_EVALUATIONS.md) for how summaries are checked, and [TECH_STACK.md](docs/TECH_STACK.md). [AWS_DEPLOYMENT.md](docs/AWS_DEPLOYMENT.md) proposes how to run it on AWS. The build records are in [`build_docs/`](build_docs/): `STATE.md` and `STATUS.md` for where we are, the specs, the plans and the diagrams.
