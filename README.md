# PDF Summaries

Summarises ASX announcement PDFs with Claude and stores the summaries in PostgreSQL.

## Local setup

You need Docker, [uv](https://docs.astral.sh/uv/) and Python 3.12+.

1. Copy `.env.example` to `.env`. Keep `LLM_PROVIDER=ollama` for local work.

2. Start the app's Postgres:

   ```powershell
   docker compose up -d postgres
   ```

3. Install Ollama and pull the local models:

   ```powershell
   winget install Ollama.Ollama
   ollama pull qwen3.8:27b
   ollama pull bonsai-2:9b
   ollama list
   ```

4. Start Langfuse (once; it keeps running in Docker). Its compose file is Langfuse's official one, pinned to a release. Copy `.env.langfuse.example` to `.env.langfuse` and fill in the random values first.

   ```powershell
   docker compose -f docker-compose.langfuse.yml --env-file .env.langfuse up -d
   ```

   It can take a few minutes the first time.

5. Open http://localhost:3000 (or the port in `LANGFUSE_WEB_PORT`), sign up (the first user becomes the admin), and create a project called `pdf-summaries`. Copy its API keys into `.env` as `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`. If you changed the port, set `LANGFUSE_HOST` in `.env` to match.

6. Check everything:

   ```powershell
   uv run python scripts/check_local.py
   ```

   You should see four `OK` lines. A `FAIL` line says what to fix.
