# PDF Summaries

Summarises ASX announcement PDFs and stores the summaries in PostgreSQL. A worker watches `input/`, summarises each PDF with Claude (or, for local development, a free model on Ollama), records the result, and moves the file to `processed/` or `failed/`.

Everything runs in one Docker Compose project: the database, a local LLM (Ollama), Langfuse (traces and review) and the worker. You need **Docker** and nothing else.

## Quick start

1. **Once:** create `.env` with random secrets.

   ```powershell
   docker compose run --rm init
   ```

   It prints the Langfuse web address and the admin login. The password is shown only this once; it is also in `.env`.

2. **Start everything:**

   ```powershell
   docker compose up -d --wait
   ```

   The first start downloads about 1 GB of images and the local model (about 3 GB for the default `bonsai-2:9b`), so it takes a while. Later starts are quick: the model stays in its volume and is not downloaded again.

   **Until Phase 2** the worker has only the fake summariser, which writes a fixed placeholder summary. Set `LLM_PROVIDER=fake` in `.env` to run it; with any other value the worker stops at start and says why.

3. Open Langfuse at http://localhost:3000 and sign in with the admin login. The `pdf-summaries` project and its API keys are already there.

4. Drop PDFs into `input/`. Within about a minute each one is recorded in the database and moved to `processed/` or `failed/` (renamed `<document_id>_<name>`).

## The three commands

| What | Command | Your data |
|---|---|---|
| Start | `docker compose up -d --wait` | Kept from last time |
| Stop | `docker compose down` | Kept: database, models and traces |
| Remove everything | `docker compose down -v --remove-orphans` | **Deleted**: database, models and traces. Your PDFs in `input/`, `processed/` and `failed/` stay. |

## The worker

The `worker` service runs `pdfsum run`. Other commands run in the same image:

| What | Command |
|---|---|
| Process one file now | `docker compose run --rm worker process /data/input/<file>.pdf` |
| Try a failed document again (its file is read from `failed/`) | `docker compose run --rm worker retry <document_id>` |
| Follow the worker's log | `docker compose logs -f worker` |

**A move is blocked (`move_blocked` in the log).** A crash while copying can leave a partial file at the target. The worker never overwrites it, so it leaves the PDF in `input/` and logs the error with both paths (`source` and `target`) on every scan. Check the target: if it is smaller than the source or does not open, delete the target. The worker finishes the move on its next scan. Never delete the source.

## Check the code

```powershell
docker compose run --rm test
```

This runs ruff, the format check, mypy and pytest, with only Docker installed. The database tests start their own throwaway Postgres, so the test service has access to the Docker socket. It is opt-in and never runs with the app.

**The stack itself.** `$env:PDFSUM_STACK_TESTS="1"; uv run pytest tests/test_stack.py` (or the same inside the dev container) checks that `docker compose up -d --wait` exits 0 with and without the `ollama` profile, and that a `down` and `up` do not download the model again. It restarts the running stack but never deletes data. To check from a clean state, run `docker compose down -v --remove-orphans` first (this **deletes** the database, the model and the traces).

## Settings

All settings are in `.env` (see `.env.example`; the keys below the "Docker Compose only" line are read by Compose, not by the app).

- **Port 3000 busy?** Set `LANGFUSE_WEB_PORT` in `.env`. It is the only port the stack publishes.
- **Use Claude instead of Ollama:** set `LLM_PROVIDER=anthropic`, `ANTHROPIC_API_KEY=...` and `COMPOSE_PROFILES=` (empty) in `.env`.
- **A bigger local model:** set `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` (for example `qwen3.8:27b`). The next `up` pulls it. Ollama runs on the CPU in Docker, so big models are slow.

## Developing

### In the dev container (recommended)

You need Docker Desktop and VS Code with the **Dev Containers** extension. No Python on your machine.

1. Create `.env` once (Quick start, step 1).
2. Open this folder in VS Code and choose **Reopen in Container** (or run *Dev Containers: Reopen in Container*). VS Code starts the database, Ollama, Langfuse and a `dev` container, all on the stack's own network, and runs `uv sync --frozen` the first time. Nothing new is published to your machine.
3. Run the tests in the VS Code terminal: `uv run pytest -m "not live"`, and the checks: `uv run ruff check . ; uv run ruff format --check . ; uv run mypy`.
4. **Debug:** set a breakpoint (for example in `Worker.tick` in `src/pdfsum/pipeline/worker.py`), open *Run and Debug* and start one of:
   - **Debug worker:** the full worker loop (`pdfsum run`). Drop a PDF into `input/` on your machine; the container sees it at `/data/input`.
   - **Debug CLI: process file:** one file, at a path you type (for example `/data/input/BHP_02791234.pdf`).
   - **Debug current test:** the test file open in the editor.

   Stop the stack's own worker first (`docker compose stop worker`) so the two do not race for the same files. Closing VS Code leaves the stack running.

The dev container has its own `.venv` in a Docker volume, because the one on a Windows host cannot run in Linux.

### With uv on your machine (alternative)

For quick checks without the container, use [uv](https://docs.astral.sh/uv/) (it fetches Python 3.12 itself):

```powershell
uv sync
uv run pytest -m "not live"
uv run ruff check . ; uv run ruff format --check . ; uv run mypy
```

The database tests use Testcontainers, so they need Docker but never touch the running stack. Code run this way cannot reach the stack's database or Ollama, which are not published to the host.

## Docs

Build documentation is in [`build_docs/`](build_docs/): `STATE.md` and `STATUS.md` for where we are, `ARCHITECTURE.md`, `TECH_STACK.md`, and the specs and plans.
