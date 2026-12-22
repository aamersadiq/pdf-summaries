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

   The first start downloads about 1 GB of images, so it takes a few minutes. Later starts are quick. The local model is pulled automatically once the worker arrives (Task 1.7); until then, pull it by hand with `docker compose exec ollama ollama pull bonsai-2:9b`.

3. Open Langfuse at http://localhost:3000 and sign in with the admin login. The `pdf-summaries` project and its API keys are already there.

## The three commands

| What | Command | Your data |
|---|---|---|
| Start | `docker compose up -d --wait` | Kept from last time |
| Stop | `docker compose down` | Kept: database, models and traces |
| Remove everything | `docker compose down -v --remove-orphans` | **Deleted**: database, models and traces. Your PDFs in `input/`, `processed/` and `failed/` stay. |

## Check the code

```powershell
docker compose run --rm test
```

This runs ruff, the format check, mypy and pytest, with only Docker installed. The database tests start their own throwaway Postgres, so the test service has access to the Docker socket. It is opt-in and never runs with the app.

## Settings

All settings are in `.env` (see `.env.example`; the keys below the "Docker Compose only" line are read by Compose, not by the app).

- **Port 3000 busy?** Set `LANGFUSE_WEB_PORT` in `.env`. It is the only port the stack publishes.
- **Use Claude instead of Ollama:** set `LLM_PROVIDER=anthropic`, `ANTHROPIC_API_KEY=...` and `COMPOSE_PROFILES=` (empty) in `.env`.
- **A bigger local model:** set `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` (for example `qwen3.8:27b`). The worker's next `up` pulls it (Task 1.7). Ollama runs on the CPU in Docker, so big models are slow.

## Develop on your machine

Day-to-day work uses [uv](https://docs.astral.sh/uv/) and Python 3.12+:

```powershell
uv sync
uv run pytest -m "not live"
uv run ruff check . ; uv run ruff format --check . ; uv run mypy
```

The database tests use Testcontainers, so they need Docker but never touch the running stack.

## Docs

Build documentation is in [`build_docs/`](build_docs/): `STATE.md` and `STATUS.md` for where we are, `ARCHITECTURE.md`, `TECH_STACK.md`, and the specs and plans.
