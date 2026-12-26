# PDF Summaries Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. **Stop at every Gate**: a gate needs the user's explicit approval in chat before the next phase starts. Update `build_docs/STATUS.md` and `build_docs/STATE.md` at every task commit and every gate (CLAUDE.md).

**Goal:** A Python worker that summarises ASX announcement PDFs dropped in `input/`, stores the summaries in PostgreSQL, files the PDFs away, holds doubtful summaries for human review in Langfuse, and evaluates quality against a test set.

**Architecture:** One polling worker with steps discover → register → claim → summarise → checks → save → move. It talks to one LLM interface with two adapters (Claude in production, Ollama locally). Postgres is the record. Self-hosted Langfuse is where people view traces, review summaries and compare eval runs.

**Tech Stack:**
- Python 3.12+ and uv.
- PostgreSQL 16, SQLAlchemy 2 Core, psycopg 3 and Alembic.
- `anthropic` and `ollama` for the models.
- pypdf and pypdfium2 for PDFs.
- Pydantic v2, pydantic-settings, Typer, tenacity, structlog and the Langfuse Python SDK.
- pytest, Testcontainers, Ruff and mypy.
- Docker Compose.

**Spec:** [build_docs/specs/2026-12-21-pdf-summaries-design.md](../specs/2026-12-21-pdf-summaries-design.md) and, for the local stack, [build_docs/specs/2026-12-22-self-contained-stack-design.md](../specs/2026-12-22-self-contained-stack-design.md) (amended 2026-12-22: Task 0.3 redone, Dockerfile moved to 0.3). Read with [ARCHITECTURE.md](../../docs/ARCHITECTURE.md), [TECH_STACK.md](../../docs/TECH_STACK.md) and [TRACING_AND_EVALUATIONS.md](../../docs/TRACING_AND_EVALUATIONS.md).

## Phases and gates

| Phase | Builds | Gate: what the user approves |
|---|---|---|
| 0. Foundations | Project skeleton, config, app image, one self-contained compose stack (Postgres, Ollama, Langfuse) | `init` + one-command `up`/`down` on a clean machine; data survives `down`; tests and lint run |
| 1. File pipeline | Database, folders, register/dedupe/claim/move, worker loop with a fake summariser | Dropping PDFs gives the right rows and file moves, including failure cases |
| 2. Summarisation | Summary schema, prompts, both LLM adapters, single and split paths, retries, call tracing in Postgres | Real summaries of 3–5 real announcements, made locally on Ollama, look right |
| 3. Checks and review | Format, numbers and tone checks; hold/publish; CLI review | Bad summaries are held, good ones published; the CLI review works |
| 4. Langfuse | Traces, scores, review queue, decision sync | A held summary is reviewed in Langfuse and the decision lands in Postgres |
| 5. Evaluation | Online judge, test set tooling, eval run, gate, reports, Langfuse experiments | First Claude eval run on the real test set; thresholds confirmed |
| 6. Release readiness | Status command, graceful shutdown, README, docs final | Ready to run for real |

## Global Constraints

- Python `>=3.12`. The package is `pdfsum`, laid out under `src/`. The CLI entry point is `pdfsum`.
- All settings come from environment variables or `.env` via pydantic-settings, with the names and defaults in `.env.example`. Nothing is hard-coded: models, folders, limits and thresholds are all configuration.
- **Statuses:** `pending`, `processing`, `success`, `failed`, `duplicate`. **Review states:** `not_needed`, `pending_review`, `approved`, `rejected`. **Published** = `status='success' AND review_state IN ('not_needed','approved')`.
- **Defaults:**
  - Polling and timing: `POLL_INTERVAL_SECONDS=30`, `FILE_STABLE_SECONDS=10`, `LOCK_TTL_SECONDS=900`, `MAX_ATTEMPTS=3`, `MAX_CONCURRENCY=4`, `REVIEW_SYNC_SECONDS=60`.
  - Page limits: `MAX_PAGES_PER_REQUEST=100`, `OLLAMA_MAX_PAGES_PER_REQUEST=10`, `SECTION_PAGES=40`, `LONG_DOC_PAGES=20`.
  - Judge: `JUDGE_SAMPLE_RATE=0.05`.
- **Summary shape:** a headline of at most 120 characters and 3–6 `key_points`. Documents of 20 pages or fewer have 0 `sections`; longer ones have 3–7 sections of 2–5 points each. `announcement_type` is one of: `results`, `quarterly_activity`, `capital_raising`, `exploration_drilling`, `director_change`, `trading_halt`, `annual_report`, `investor_presentation`, `other`.
- **File naming:** a processed or failed file is named `<document_id>_<original_name>`. The database is updated **before** a file is moved.
- **Langfuse never fails or publishes anything.** Every Langfuse call is wrapped. On error the worker logs a warning and continues.
- **Only `LLM_PROVIDER=anthropic` eval runs can pass the gate.**
- **Gate thresholds:**
  - Faithfulness: average ≥ 4.5, every case ≥ 3.
  - Coverage: average ≥ 0.85.
  - Format and numbers: 100% (`unverifiable` excluded). (Note, 2026-12-26: format is 95% since then, by the user's decision; numbers stay at 100%.)
  - `must_not_include` hits: 0.
  - Against the accepted baseline: no worse by more than 0.1, or 0.02 for coverage.
- **Plan decision, refining design §6.1 step 2:**
  - The ASX ID pattern default is `(?<!\d)(\d{8})(?!\d)`.
  - If a filename has **more than one** distinct 8-digit match (for example a date `20261221` plus an ID), the file fails with reason `ambiguous_announcement_id`, rather than the worker guessing.
  - *Update the design and ARCHITECTURE when Task 1.3 lands.*
- Unit tests never call a real LLM or Langfuse. Tests that need Docker are marked `@pytest.mark.integration`. Tests that call a real model are marked `@pytest.mark.live` and are off by default.
- Writing in docs, logs and CLI output: plain words, short (CLAUDE.md working norms).

## Review Focus

1. **A PDF still being copied into `input/`.** It must not be read until its size and modified time are unchanged across two scans, at least `FILE_STABLE_SECONDS` apart. → test in Task 1.4.
2. **A filename with a date and an ID** (`BHP_20261221_02791234.pdf`). The ID must never be taken from the wrong number; the file fails `ambiguous_announcement_id`. → test in Task 1.3.
3. **Encrypted, corrupt or zero-page PDFs** fail at once with a clear reason, without using up 3 attempts or calling the LLM. → test in Task 1.6.
4. **The worker is killed mid-document.** The row is reclaimed after the lock expires, and on restart every row's `file_path` exists or is repaired. → tests in Tasks 1.5 and 1.7.
5. **Number formats in financial text:** `A$25m`, `$1.2bn`, `1,200 million`, `(3.4)` for a negative, `42c`, `12 per cent`, a figure split across thousands separators. Matching must be neither fooled by format nor too loose. → tests in Task 3.2.

---

## File structure

```
pyproject.toml                  uv project, deps, ruff/mypy/pytest config
compose.yaml                    the whole local stack (project `pdfsum`); includes compose.langfuse.yaml
compose.langfuse.yaml           Langfuse's official compose (pinned tag), included unchanged apart from marked edits
Dockerfile, .dockerignore       the app image (init, test; later worker, migrate, langfuse-setup)
src/pdfsum/init_env.py          `pdfsum init-env`: writes .env with random secrets
alembic.ini, migrations/        Alembic env + versions
config/prices.yaml              $ per million tokens per model
config/tone_denylist.txt        advice/opinion words, one per line
config/eval_thresholds.yaml     gate thresholds (Global Constraints)
prompts/                        summarise_v1.md, section_v1.md, combine_v1.md,
                                judge_faithfulness_v1.md, judge_coverage_v1.md, draft_facts_v1.md
src/pdfsum/
  config.py                     Settings
  logging.py                    structlog JSON setup
  db/engine.py                  engine/connection factory
  db/schema.py                  SQLAlchemy Core tables + enums
  db/documents.py               document repository (register, claim, save, fail, review)
  db/llm_calls.py               llm_calls + cost totals
  db/evals.py                   eval_runs / eval_results
  pipeline/ids.py               announcement ID parsing
  pipeline/files.py             hashing, stable-file detection, moving
  pipeline/register.py          register outcome logic
  pipeline/reconcile.py         startup path repair
  pipeline/worker.py            the loop: one document end to end
  pdf/tools.py                  page count, split, text per page, render pages
  llm/base.py                   LLMClient protocol, request/result types
  llm/anthropic_client.py       Claude adapter
  llm/ollama_client.py          Ollama adapter
  llm/fake.py                   scripted fake for tests
  llm/costs.py                  price table
  summarise/schema.py           Summary, SectionNotes models
  summarise/prompts.py          load versioned prompts
  summarise/summariser.py       single vs split+combine
  summarise/render.py           JSON → Markdown
  checks/numbers.py             number extraction + normalisation
  checks/checks.py              format, numbers, tone, run_checks
  review/service.py             apply decisions (shared by CLI and sync)
  review/sync.py                Langfuse → Postgres decision sync
  tracing/tracer.py             Tracer protocol, NoopTracer
  tracing/langfuse_tracer.py    Langfuse implementation
  evals/cases.py                manifest + facts.yaml models
  evals/judge.py                faithfulness / coverage judges
  evals/online.py               5% sampling judge
  evals/run.py                  eval run orchestration
  evals/gate.py                 thresholds → pass/fail
  evals/report.py               Markdown report
  cli.py                        Typer app
tests/                          mirrors src/pdfsum; tests/fixtures/pdfs.py builds PDFs
evals/manifest.yaml, evals/cases/<case_id>/facts.yaml, evals/reports/
```

---

## Phase 0: Foundations

### Task 0.1: Project skeleton, settings and tooling

**Files:**
- Create: `pyproject.toml`, `src/pdfsum/__init__.py`, `src/pdfsum/config.py`, `src/pdfsum/logging.py`, `src/pdfsum/cli.py`, `tests/conftest.py`, `tests/test_config.py`, `tests/fixtures/pdfs.py`
- Modify: `.env.example` (only if a key is missing)

**Interfaces:**
- Produces:
  - `Settings` (pydantic-settings), with one field per `.env.example` key and those defaults. Types: paths are `Path`, `llm_provider: Literal["anthropic","ollama","fake"]` (`fake` is for tests and demos only; it is never valid for an eval run), and `asx_id_pattern: str = r"(?<!\d)(\d{8})(?!\d)"`.
  - `get_settings() -> Settings` (cached).
  - `configure_logging(level: str = "INFO") -> None`.
  - A Typer `app` with a `version` command.
- Test fixtures in `tests/fixtures/pdfs.py`:
  - `make_text_pdf(path: Path, pages: list[str]) -> Path` (reportlab);
  - `make_scanned_pdf(path: Path, pages: int) -> Path` (image-only pages via Pillow);
  - `make_encrypted_pdf(path: Path) -> Path` (pypdf `encrypt`);
  - `make_corrupt_pdf(path: Path) -> Path` (random bytes with a `.pdf` name).

- [ ] **Step 1:** `uv init --package --name pdfsum`. Set `requires-python = ">=3.12"`.
  - Add runtime deps: `anthropic ollama pypdf pypdfium2 sqlalchemy psycopg[binary] alembic pydantic pydantic-settings typer tenacity structlog pyyaml langfuse`.
  - Add dev deps: `pytest testcontainers[postgres] reportlab pillow ruff mypy`.
  - Configure pytest markers `integration` and `live`, and `addopts = -m "not live"`.
- [ ] **Step 2: Write failing tests** in `tests/test_config.py`:
  - `test_defaults_match_env_example`: `Settings(_env_file=None)` has `poll_interval_seconds == 30`, `max_attempts == 3`, `long_doc_pages == 20`, `judge_sample_rate == 0.05`, `llm_provider == "ollama"`.
  - `test_env_overrides`: with `monkeypatch.setenv("MAX_ATTEMPTS","5")`, `Settings().max_attempts == 5`.
- [ ] **Step 3:** Run `uv run pytest tests/test_config.py -v`. Expected: FAIL (module missing).
- [ ] **Step 4:** Implement `Settings`, `get_settings`, `configure_logging` (JSON renderer and ISO timestamps) and the CLI `version` command. Add the four PDF fixture builders.
- [ ] **Step 5:** Run `uv run pytest -v && uv run ruff check . && uv run mypy src`. Expected: all pass.
- [ ] **Step 6:** Commit `add project skeleton, settings and test fixtures`.

### Task 0.2: Local Postgres and Alembic baseline

**Files:**
- Create: `docker-compose.yml` (service `postgres:16`, volume, healthcheck), `alembic.ini`, `migrations/env.py`, `src/pdfsum/db/engine.py`, `tests/db/conftest.py`, `tests/db/test_engine.py`

**Interfaces:**
- Produces:
  - `make_engine(url: str) -> Engine`;
  - the pytest fixture `pg_url` (session scope; a Testcontainers Postgres 16 with migrations applied to head);
  - the fixture `conn` (a transaction rolled back after each test).

- [ ] **Step 1: Write failing test** `test_can_connect` (integration): `SELECT 1` through `make_engine(pg_url)` returns 1.
- [ ] **Step 2:** Run `uv run pytest tests/db -m integration -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `make_engine`, Alembic env reading `DATABASE_URL`, and the fixtures.
- [ ] **Step 4:** Run the same command. Expected: PASS. Then run `docker compose up -d postgres`, then `uv run alembic upgrade head`. Expected: no error.
- [ ] **Step 5:** Commit `add postgres compose, alembic and db test fixtures`.

### Task 0.3: Self-contained compose stack (redone 2026-12-22)

Design: [specs/2026-12-22-self-contained-stack-design.md](../specs/2026-12-22-self-contained-stack-design.md). It replaces the first Task 0.3 (two stacks plus host Ollama and a manual Langfuse sign-up), which was rejected at Gate 0.

**Files:**
- Create: `Dockerfile` (Python 3.12 slim, multi-stage, non-root user; final stages `runtime` (`uv sync --frozen --no-dev`, entrypoint `pdfsum`) and `dev` (`uv sync --frozen` with dev tools, plus `tests/`)), `.dockerignore`, `compose.yaml`, `compose.langfuse.yaml`, `src/pdfsum/init_env.py`, `tests/test_init_env.py`, `tests/test_compose.py`
- Modify: `src/pdfsum/cli.py` (add `init-env`), `src/pdfsum/config.py` and `.env.example` (in-compose defaults and new keys), `.gitignore`, `README.md`
- Delete: `docker-compose.yml`, `docker-compose.langfuse.yml`, `.env.langfuse.example`, `scripts/check_local.py`

**Interfaces:**
- Produces:
  - `compose.yaml`, with top-level `name: pdfsum` and `include: [compose.langfuse.yaml]`. Services:
    - `postgres` (`postgres:16`, volume `pgdata`, healthcheck, no host port);
    - `ollama` (`ollama/ollama:<pinned stable tag>`, volume `ollama-models`, healthcheck, profile `ollama`, no host port);
    - `init` (app image, profile `init`, `user: root`, runs `pdfsum init-env`, bind-mounts the repo root so it can write `.env`; `init-env` writes the file atomically with mode 0600 and gives it to the owner of the mounted folder, so it works on Linux and on Docker Desktop);
    - `migrate` and `ollama-init` are **not** here. They move to Task 1.7 (user decision A, 2026-12-22): `docker compose up -d --wait` (Compose v5.1.4) exits 1 when a one-shot container has already exited (even with code 0) and no service waits for it. It is reliable only when a long-running service depends on the one-shot with `service_completed_successfully`. That service is the worker, so `migrate` and `ollama-init` arrive with it in Task 1.7.
    - `test` (app image `dev` stage, profile `test`, `user: root` (the socket's group id differs between hosts), runs `ruff check . && ruff format --check . && mypy && pytest -m "not live"`; mounts `/var/run/docker.sock`; sets `TESTCONTAINERS_HOST_OVERRIDE=host.docker.internal` with `extra_hosts: ["host.docker.internal:host-gateway"]`; no `env_file`). See design §4.1 for why the socket mount is limited to this opt-in service.
  - `compose.langfuse.yaml`: Langfuse's official compose at tag v4.101.0. Every edit is marked `# pdfsum:` (secrets from `.env` by interpolation, not `env_file`; only `langfuse-web` is published, on `127.0.0.1:${LANGFUSE_WEB_PORT:-3000}`; the AI Gateway service is removed; Langfuse's `postgres` is renamed `langfuse-postgres`; headless init via `LANGFUSE_INIT_*`).
  - `pdfsum init-env [--path .env]`:
    - copies `.env.example` and fills every empty secret key with a random value (`secrets.token_urlsafe`; the Langfuse keys get `pk-lf-`/`sk-lf-` prefixes; the encryption key is 64 hex characters);
    - never overwrites a value that is already set;
    - prints the Langfuse URL and admin login once, and never prints other secrets.
  - Settings defaults for in-compose hosts: `DATABASE_URL` host `postgres`, `OLLAMA_BASE_URL=http://ollama:11434`, `LANGFUSE_HOST=http://langfuse-web:3000`. `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` default to `bonsai-2:9b`. New keys: `LANGFUSE_WEB_PORT`, `COMPOSE_PROFILES=ollama`, `LANGFUSE_INIT_*`, `POSTGRES_PASSWORD`, and the Langfuse internal secrets. Each is documented in `.env.example` with an empty value or a placeholder.
- The compose files must parse with no `.env` present (`docker compose config` succeeds). Secrets reach services by interpolation (`${VAR:-}`), so an app service gets only what it needs and not Langfuse's internal secrets. A service whose secret is missing stops with a clear message where the image allows it.

- [ ] **Step 1: Write failing tests:**
  - `test_init_env_fills_missing_secrets` (all secret keys non-empty, unique, Langfuse keys prefixed);
  - `test_init_env_keeps_existing_values`;
  - `test_init_env_never_prints_secrets` (capsys contains no generated value except the admin password line);
  - `test_env_example_documents_every_compose_variable`: every `${VAR}` used in `compose.yaml` and `compose.langfuse.yaml` is a key in `.env.example`;
  - `test_only_test_service_mounts_docker_socket`: in `compose.yaml`, `test` has profile `test`, and no other service mounts `/var/run/docker.sock`.
- [ ] **Step 2–4:** FAIL → implement `init_env.py`, the Dockerfile and both compose files → PASS.
- [ ] **Step 5: Bring-up check, from a clean state:**
  1. `docker compose down -v --remove-orphans`, then remove the old Phase 0 containers and volumes from the first Task 0.3 (project `langfuse` and the old `pdf-summaries` project: ours only).
  2. Run `docker compose run --rm init`, then `docker compose up -d --wait`. Expected: exit 0; `docker compose ps` shows `postgres`, `ollama` and the Langfuse services healthy, with no one-shot services yet. Then run again with `COMPOSE_PROFILES=` (empty): exit 0.
  3. `curl -u $PK:$SK http://localhost:${LANGFUSE_WEB_PORT}/api/public/projects` returns the "pdf-summaries" project.
  4. `docker compose down`, then `up -d --wait` again: Langfuse still has the project.
  5. `docker compose run --rm test`: exit 0, with ruff, mypy and pytest output showing the Testcontainers database tests ran (not skipped).
- [ ] **Step 6:** Write the README with the three commands (start, stop and keep data, remove everything), the one-time `init`, and `docker compose run --rm test` (all quality checks with only Docker). Update ARCHITECTURE.md (§2, §3, §6, §7, §9 and the architecture diagram), TECH_STACK.md (Ollama image, models, Local setup) and TRACING_AND_EVALUATIONS.md (§4.1 set-up, §6 config) in the same commit. Commit `self-contained compose stack with generated secrets`.

### 🚦 Gate 0: Foundations approved

Show the user, from a clean state:
- `docker compose down -v`, then `docker compose run --rm init`, then `docker compose up -d --wait`: every service healthy (the model pull comes with Task 1.7);
- Langfuse open at `http://localhost:${LANGFUSE_WEB_PORT}`, logged in with the generated admin, with the "pdf-summaries" project already there;
- `docker compose down` then `up`: data kept;
- `uv run pytest -m "not live"` passing, and ruff and mypy clean;
- `docker compose run --rm test` passing, with no Python on the host needed.

Update STATUS (Build: Phase 0 done) and STATE. **Wait for the user's approval before Phase 1.**

---

## Phase 1: File pipeline (no LLM yet)

### Task 1.1: Database schema

**Files:**
- Create: `src/pdfsum/db/schema.py`, `migrations/versions/0001_initial.py`, `tests/db/test_schema.py`

**Interfaces:**
- Produces:
  - SQLAlchemy Core `Table`s `documents`, `llm_calls`, `eval_runs` and `eval_results`, exactly as in ARCHITECTURE.md §4, including `langfuse_trace_id`, `review_decision_score_id` and the generated column `is_published`;
  - Postgres enums `doc_status` and `review_state`;
  - a unique index on `asx_announcement_id`, an index on `content_sha256`, and a partial unique index on `content_sha256` where `status='success'`.

- [ ] **Step 1: Write failing tests** (integration):
  - `test_is_published_generated`: insert `status='success', review_state='not_needed'` → `is_published` is true; `review_state='pending_review'` → false; `status='failed'` → false.
  - `test_asx_id_unique`: a second insert with the same `asx_announcement_id` raises `IntegrityError`.
  - `test_sha_unique_among_success_only`: two `failed` rows may share a SHA; two `success` rows may not.
- [ ] **Step 2:** Run `uv run pytest tests/db/test_schema.py -m integration -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the tables, plus the migration that creates them with the generated column `GENERATED ALWAYS AS (status = 'success' AND review_state IN ('not_needed','approved')) STORED`.
- [ ] **Step 4:** Run again. Expected: PASS. Commit `add database schema and initial migration`.

### Task 1.2: File helpers: hashing, stability, moving

**Files:**
- Create: `src/pdfsum/pipeline/files.py`, `tests/pipeline/test_files.py`

**Interfaces:**
- Produces:
  - `sha256_file(path: Path) -> str` (lower hex, 64 characters).
  - `class StabilityTracker: def stable_files(self, input_dir: Path, now: float, stable_seconds: int) -> list[Path]`. It returns `*.pdf` files (case-insensitive) whose `(size, mtime)` were unchanged at an earlier scan at least `stable_seconds` ago. It forgets files that disappear.
  - `move_into(src: Path, dest_dir: Path, document_id: UUID) -> Path`. It moves to `dest_dir / f"{document_id}_{src.name}"` and returns the new path. It never overwrites; it raises `FileExistsError`.

- [ ] **Step 1: Write failing tests:**
  - `test_sha256_known_value` (hash of `b"abc"` == `ba7816bf…15ad`);
  - `test_new_file_not_stable_on_first_scan`;
  - `test_file_stable_after_unchanged_interval` (two scans, `now` +10);
  - `test_growing_file_not_stable` (append bytes between scans → not returned) *(Review Focus 1)*;
  - `test_uppercase_extension_found` (`A.PDF`);
  - `test_move_into_prefixes_id`;
  - `test_move_into_refuses_overwrite`.
- [ ] **Step 2:** Run `uv run pytest tests/pipeline/test_files.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement. `StabilityTracker` keeps a dict `path -> (size, mtime, first_seen_at)`.
- [ ] **Step 4:** Run. Expected: PASS. Commit `add file hashing, stability tracking and moves`.

### Task 1.3: Announcement ID parsing

**Files:**
- Create: `src/pdfsum/pipeline/ids.py`, `tests/pipeline/test_ids.py`
- Modify: `build_docs/specs/2026-12-21-pdf-summaries-design.md` §6.1 step 2, and `build_docs/ARCHITECTURE.md` §6 (the ambiguous-ID rule and the default pattern)

**Interfaces:**
- Produces:
  - `class IdResult(NamedTuple): asx_id: str | None; reason: str | None`, where `reason` is one of `no_announcement_id` or `ambiguous_announcement_id`;
  - `parse_announcement_id(filename: str, pattern: str) -> IdResult`.

- [ ] **Step 1: Write failing tests:**
  - `"02791234.pdf"` → `("02791234", None)`;
  - `"BHP_02791234.pdf"` → `"02791234"`;
  - `"BHP_02791234_02791234.pdf"` → `"02791234"` (same value twice is fine);
  - `"BHP_20261221_02791234.pdf"` → `(None, "ambiguous_announcement_id")` *(Review Focus 2)*;
  - `"report.pdf"` → `(None, "no_announcement_id")`;
  - `"x_123456789.pdf"` → no match (nine digits is not an ID).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement with `re.findall` and de-duplication. **Step 4:** Run → PASS.
- [ ] **Step 5:** Update the design and ARCHITECTURE wording, plus their `Last updated` lines. Commit `add announcement ID parsing with ambiguity check`.

### Task 1.4: Register: outcome per new file

**Files:**
- Create: `src/pdfsum/db/documents.py` (register part), `src/pdfsum/pipeline/register.py`, `tests/pipeline/test_register.py`

**Interfaces:**
- Consumes: `parse_announcement_id`, `sha256_file`, `move_into`, and the `documents` table.
- Produces:
  - `class RegisterOutcome(StrEnum): NEW, DUPLICATE, RETRY_RESET, NO_ID, AMBIGUOUS_ID, ID_CONFLICT`.
  - `register_file(conn, path: Path, settings: Settings) -> tuple[RegisterOutcome, UUID | None]`. It applies design §6.1 step 2 in this order: ID → conflict → hash match.
    - **NO_ID / AMBIGUOUS_ID / ID_CONFLICT:** insert a `failed` row with that `last_error`, if the ID is known and free; otherwise log it. Then move to `failed/`.
    - **NEW:** a `pending` row.
    - **DUPLICATE:** a `duplicate` row with `duplicate_of`, then move to `processed/`.
    - **RETRY_RESET:** the existing failed row goes back to `pending`, `attempts=0`, and points at the new file; the old file in `failed/` is deleted.

- [ ] **Step 1: Write failing tests** (integration, with a tmp folder setup):
  - `test_new_file_inserts_pending`;
  - `test_same_content_as_success_is_duplicate_and_moved`;
  - `test_same_content_as_pending_is_duplicate`;
  - `test_same_content_as_failed_resets_row` (attempts 0, old failed file gone);
  - `test_same_id_different_content_fails_conflict` (the existing summary is untouched);
  - `test_no_id_goes_to_failed`;
  - `test_ambiguous_id_goes_to_failed`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. Each register is one transaction. The DB is written first, then the file is moved. **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `add file registration with dedupe, retry and conflict rules`.

### Task 1.5: Claim, success and failure transitions

**Files:**
- Modify: `src/pdfsum/db/documents.py`
- Create: `tests/db/test_documents_lifecycle.py`

**Interfaces:**
- Produces:
  - `class Claimed(NamedTuple): id: UUID; file_path: Path; asx_id: str; attempts: int; page_count: int | None`.
  - `claim_next(conn, lock_ttl_seconds: int, max_attempts: int) -> Claimed | None`. It uses `FOR UPDATE SKIP LOCKED` on `status='pending' OR (status='processing' AND locked_until < now())`, then sets `processing`, `locked_until`, `attempts+1` and `started_at`. First, expired `processing` rows with `attempts >= max_attempts` become `failed` (`last_error='lock_expired'`) and are not returned; a reclaim below the cap also records `lock_expired`. `Claimed.attempts` is the fencing token for the two calls below.
  - `save_success(conn, doc_id: UUID, *, claimed_attempts: int, summary_json: dict, summary_markdown: str, announcement_type: str, page_count: int, model: str, prompt_version: str, review_state: str, review_reasons: list[dict]) -> None`.
  - `record_failed_attempt(conn, doc_id: UUID, error: str, max_attempts: int, permanent: bool, *, claimed_attempts: int) -> Literal["pending","failed"]`.
  - `set_file_path(conn, doc_id: UUID, path: Path) -> None`.

- [ ] **Step 1: Write failing tests** (integration):
  - `test_claim_takes_pending_and_increments_attempts`;
  - `test_two_claims_never_return_same_row` (two connections);
  - `test_expired_processing_row_is_reclaimed` *(Review Focus 4)*;
  - `test_transient_failure_returns_to_pending_until_max` (attempts 1, 2 → pending; 3 → failed);
  - `test_permanent_failure_fails_immediately`;
  - `test_save_success_sets_completed_at_and_review_state`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. **Step 5:** Commit `add claim and lifecycle transitions`.

### Task 1.6: PDF tools

**Files:**
- Create: `src/pdfsum/pdf/tools.py`, `tests/pdf/test_tools.py`

**Interfaces:**
- Produces:
  - `class PdfUnreadable(Exception)`, with a `reason` attribute: `encrypted`, `corrupt` or `no_pages`.
  - `page_count(path: Path) -> int`. It raises `PdfUnreadable`.
  - `page_texts(path: Path) -> list[str]`, one string per page (empty for a scanned page).
  - `has_text_layer(texts: list[str]) -> bool`, true when at least half the pages have 20 or more non-space characters.
  - `split_ranges(n_pages: int, section_pages: int) -> list[tuple[int, int]]`, giving 1-based inclusive ranges.
  - `extract_pages(path: Path, first: int, last: int) -> bytes`, a new PDF of just those pages.
  - `render_pages_png(path: Path, first: int, last: int, scale: float = 1.5) -> list[bytes]`, using pypdfium2.

- [ ] **Step 1: Write failing tests:**
  - `test_page_count_text_pdf` (3);
  - `test_encrypted_raises_unreadable_encrypted`, `test_corrupt_raises_unreadable_corrupt` *(Review Focus 3)*;
  - `test_split_ranges(95, 40) == [(1,40),(41,80),(81,95)]`;
  - `test_extract_pages_count`;
  - `test_scanned_has_no_text_layer`;
  - `test_render_returns_png_bytes` (starts with `b"\x89PNG"`).
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement. **Step 4:** Run → PASS. **Step 5:** Commit `add pdf tools`.

### Task 1.7: Worker loop with a fake summariser, and startup reconcile

**Files:**
- Create: `src/pdfsum/pipeline/worker.py`, `src/pdfsum/pipeline/reconcile.py`, `tests/pipeline/test_worker.py`, `tests/pipeline/test_reconcile.py`
- Create (dev container): `.devcontainer/devcontainer.json`, `compose.dev.yaml` (later merged into `compose.yaml`, Task 1.7d), `.vscode/launch.json`, `.vscode/settings.json`.
- Modify: `src/pdfsum/cli.py` (`run`, `process` commands), `compose.yaml` (add `migrate`, `ollama-init` and `worker`, with the definitions given under "Compose services added here" below; `worker`: app image, `command: run`, bind mounts `./input`, `./processed` and `./failed` to `/data/...`, `INPUT_DIR` and the other folder settings pointing there, `depends_on` `postgres` healthy, `migrate` completed, `ollama-init` completed (`required: false`, so it is optional when the `ollama` profile is off) and `langfuse-web` healthy, `restart: unless-stopped`)

**Compose services added here.** They moved from Task 0.3 (user decision A, 2026-12-22): `docker compose up -d --wait` (Compose v5.1.4) exits 1 when a one-shot container has already exited (even with code 0) and no service waits for it. It is reliable only when a long-running service depends on the one-shot with `service_completed_successfully`. That service is the worker, so `migrate` and `ollama-init` arrive with it in Task 1.7. When the worker depends on a one-shot with `required: false`, Compose ignores that dependency if the service is off (checked on Compose v5.1.4: with the profile off, `up -d --wait` exits 0 without it; with the profile on, it waits for the job and exits 0).
- `migrate`: the `pdfsum-app` image (`<<: *app-image`), `entrypoint: ["alembic"]`, `command: ["upgrade", "head"]`, `restart: "no"`, `environment: DATABASE_URL: postgresql://pdfsum:${POSTGRES_PASSWORD:-}@postgres:5432/pdfsum`, `depends_on: postgres: {condition: service_healthy}`.
- `ollama-init`: image `ollama/ollama:0.40.25`, `profiles: [ollama]`, `restart: "no"`, `environment: OLLAMA_HOST: http://ollama:11434, OLLAMA_SUMMARY_MODEL: ${OLLAMA_SUMMARY_MODEL:-bonsai-2:9b}, OLLAMA_JUDGE_MODEL: ${OLLAMA_JUDGE_MODEL:-bonsai-2:9b}`, `depends_on: ollama: {condition: service_healthy}`, and this entrypoint, which asks the registry only for a model that is missing:
  `sh -c 'set -e; for model in "$$OLLAMA_SUMMARY_MODEL" "$$OLLAMA_JUDGE_MODEL"; do ollama show "$$model" >/dev/null 2>&1 || ollama pull "$$model"; done'`
- `worker` `depends_on`: `postgres` (`service_healthy`), `migrate` (`service_completed_successfully`), `ollama-init` (`service_completed_successfully`, `required: false`) and `langfuse-web` (`service_healthy`).
- Add to the Step-1 tests of this task a compose bring-up check: `docker compose up -d --wait` exits 0 with the default profiles and with `COMPOSE_PROFILES=` empty; after `down` and `up`, the model is not downloaded again.

**Dev container added here** (user decision, 2026-12-23: option C, chosen over publishing Postgres and Ollama to the host). A developer with only Docker Desktop and VS Code (Dev Containers extension) runs, tests and debugs the code inside the stack's network. No Python on the host and no extra published ports.
- `.devcontainer/devcontainer.json`: `dockerComposeFile` lists `../compose.yaml` (it first listed a second file, `compose.dev.yaml`, merged into `compose.yaml` in Task 1.7d); `service: dev`; `workspaceFolder: /workspace`; `runServices` covers the stack the worker needs; `postCreateCommand: uv sync --frozen`; extensions `ms-python.python`, `ms-python.debugpy`, `charliermarsh.ruff`, `ms-python.mypy-type-checker`; the interpreter at `/workspace/.venv/bin/python`.
- `compose.dev.yaml`, the `dev` service (later merged into `compose.yaml`; the file was deleted, Task 1.7d):
  - built from the Dockerfile `dev` stage, `profiles: [dev]`, `command: sleep infinity`;
  - `.:/workspace` bind mount;
  - a named volume `dev-venv` on `/workspace/.venv`, because the host `.venv` holds Windows builds that can't run in Linux;
  - the Docker socket and `TESTCONTAINERS_HOST_OVERRIDE`/`extra_hosts`, as for `test`, and `user: root` for the same recorded reason;
  - the same environment as `worker` (service-name URLs: `postgres`, `ollama`, `langfuse-web`);
  - `depends_on` `postgres` healthy and `migrate` completed;
  - no published ports.
- `.vscode/launch.json`: "Debug worker" (`module: pdfsum.cli`, `args: ["run"]`), "Debug CLI: process file" (`args: ["process", "${input:pdf}"]`) and "Debug current test" (pytest, `justMyCode: false`). `.vscode/settings.json` points the test runner at pytest. `.gitignore` currently ignores `.vscode/`: change it to `.vscode/*` with `!.vscode/launch.json` and `!.vscode/settings.json`, so these two files are committed and personal editor files are not.
- The dev container is a developer tool only: never in production, and it publishes no ports.
- Tests: `test_compose.py` gains `test_dev_service_is_profile_only_and_publishes_no_ports`, and the socket test accepts `dev` alongside `test`. `test_devcontainer_json_names_existing_service_and_files` checks that the service, compose files and launch config match.
- Verify by hand, with the steps in the report:
  - open the folder in a dev container (or `devcontainer up` from `@devcontainers/cli`, if VS Code isn't available to the implementer);
  - run `uv run pytest -m "not live"` inside it;
  - start "Debug worker" and stop at a breakpoint in `Worker.tick`.
- README "Developing" section: how to open the folder in the dev container and debug, and that host uv is the alternative.

**Startup reconcile** (Ruling R12, 2026-12-23, from the Task 1.4 review). Register (Task 1.4) commits the row with its final `file_path`, then moves the file. Reconcile runs **before the first scan** and repairs every crash window:
- **(a) Row committed, file not moved** (NO_ID, AMBIGUOUS_ID, ID_CONFLICT, DUPLICATE): the row's `file_path` is in `failed/` or `processed/`, but the file is still in `input/`. Match by `original_name` and `content_sha256`; several rows may share both (for example, two no-ID drops), so pick the row whose `file_path` is missing. Finish the move with `move_into`, which is idempotent after a crash.
- **(b)** The test above covers (a). The old wording, "file moved but row not updated", can't happen with this order.
- **(c) RETRY_RESET committed, crash before the old copy was deleted:** a `<id>_<name>` file is left in `failed/` with no row pointing at it, while the row points at the new file. Delete it only if its SHA-256 equals the row's `content_sha256`. Otherwise log it as an orphan at warning and leave it.
- **(d) The move failed and `file_path` was restored to `input/`** (a terminal `failed` or `duplicate` row pointing at `input/`): retry the move on reconcile and on each tick. If it still fails, log an error. It never becomes silent.
- **(e) A partial target after a hard crash mid-copy** (the `move_into` no-hard-link fallback): `move_into` raises `FileExistsError`. Catch it, log an error naming both paths, and leave the source in place. Document in ARCHITECTURE and the README how an operator clears it.
- **Discover skips paths that already have a row** (register also returns `ALREADY_REGISTERED` on its own).
- **Tests:** one integration test for each of (a), (c), (d) and (e).

**Interfaces:**
- Consumes: Tasks 1.2–1.6.
- Produces:
  - `class SavedSummary(NamedTuple): summary_json: dict; markdown: str; announcement_type: str; model: str; prompt_version: str`, defined in `worker.py`. It's what the worker saves; Task 2.5 builds it from `SummaryOutcome`.
  - `class SummariseFn(Protocol): def __call__(self, claimed: Claimed, pdf_path: Path, n_pages: int) -> SavedSummary`. For Phase 1, `fake_summarise` returns a fixed valid summary (used when `LLM_PROVIDER=fake`).
  - `class Worker: def __init__(self, settings, engine, summarise: SummariseFn, tracer: Tracer | None = None)`, with `def tick(self) -> int` (one scan plus processing of every claimable row; returns the number processed) and `def run_forever(self, stop: threading.Event) -> None`.
  - `reconcile_paths(conn, settings) -> int`, the number of rows repaired.
  - CLI: `pdfsum run`, `pdfsum process <file>`, and `pdfsum retry <id>`. Retry applies to `failed` rows only: it resets them to `pending` with `attempts=0`, and the file is read from `failed/` where it is.
  - The move step skips a file that is already in its destination folder (a re-run or retry of a file already in `processed/` or `failed/` is not renamed twice).
- Behaviour:
  - Handles `PdfUnreadable` (permanent).
  - Records `page_count`.
  - Moves to `processed/` after save.
  - On final failure, moves to `failed/` and updates `file_path`.

- [ ] **Step 1: Write failing tests** (integration):
  - `test_tick_processes_stable_pdf_end_to_end` (row `success`, file in `processed/`, `file_path` updated);
  - `test_encrypted_pdf_fails_without_calling_summariser` (the fake asserts it was never called) *(Review Focus 3)*;
  - `test_transient_error_retries_then_fails_after_3` (the fake raises `TransientLLMError` each time; after 3 ticks the status is `failed` and the file is in `failed/`);
  - `test_reconcile_finishes_move_when_row_updated_but_file_not_moved` *(Review Focus 4)* (register commits the row with its final `file_path` before moving; see "Startup reconcile" below);
  - `test_reconcile_logs_missing_file`.
  - `test_file_missing_fails_with_file_missing` (the file is deleted after claim → `failed`, `last_error='file_missing'`).
  - `test_retry_command_resets_failed_row_and_processes_from_failed_dir`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3:** Implement. Define `class TransientLLMError(Exception)` and `class PermanentLLMError(Exception)` in `src/pdfsum/llm/base.py` now (Task 2.2 adds the rest of the file).
- [ ] **Step 4:** Run → PASS.
- [ ] **Step 5:** Commit `add worker loop, startup reconcile and run/process commands`.

### 🚦 Gate 1: File pipeline approved

Demo with the fake summariser (`LLM_PROVIDER=fake` dev setting; the fake writes a fixed summary):
1. Drop `BHP_02791234.pdf` → `success` row, file in `processed/`.
2. Drop the same file renamed → `duplicate` row.
3. Drop `report.pdf` and `BHP_20261221_02791234.pdf` → both in `failed/` with their reasons.
4. Drop an encrypted PDF → `failed` immediately.
5. Open the project in the dev container, start "Debug worker", drop a PDF and stop at a breakpoint.

Show the `documents` table. Update STATUS and STATE. **Wait for approval.**

---

## Phase 2: Summarisation

### Task 2.1: Summary schema, Markdown rendering and prompts

**Files:**
- Create: `src/pdfsum/summarise/schema.py`, `src/pdfsum/summarise/render.py`, `src/pdfsum/summarise/prompts.py`, `prompts/summarise_v1.md`, `prompts/section_v1.md`, `prompts/combine_v1.md`, `tests/summarise/test_schema.py`, `tests/summarise/test_render.py`

**Interfaces:**
- Produces:
  - `AnnouncementType = Literal[...]` (the nine values).
  - `class KeyFigure(BaseModel): label: str; value: str; page: int`.
  - `class Section(BaseModel): title: str; points: list[str]`.
  - `class Summary(BaseModel): headline: str; announcement_type: AnnouncementType; key_points: list[str]; key_figures: list[KeyFigure]; sections: list[Section]; is_scanned_or_unreadable: bool`. The schema only validates types; the shape rules are the Task 3.1 check, so a wrong shape is saved and held, never lost.
  - `class Fact(BaseModel): text: str; figures: list[str]; page: int` and `class SectionNotes(BaseModel): first_page: int; last_page: int; facts: list[Fact]`.
  - `render_markdown(summary: Summary) -> str`: a bold headline, `- ` bullets, `**Key figures:** a · b · c`, then each section as `### Title` with bullets.
  - `load_prompt(name: str, version: str) -> str`, reading `prompts/{name}_{version}.md`. It raises `FileNotFoundError` if missing.
- Prompt content follows design §6.2:
  - state only what the document says;
  - every figure comes with its page;
  - no opinion or advice;
  - the long-document section rules, with the suggested titles;
  - say when a document is unreadable rather than guess;
  - `{page_count}` and `{long_doc}` placeholders.

- [ ] **Step 1: Write failing tests:**
  - `test_summary_round_trip_json`;
  - `test_render_short_summary` (exact expected Markdown for the XYZ placement example in design §6.2);
  - `test_render_long_summary_has_section_headings`;
  - `test_load_prompt_missing_version_raises`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Implement and write the three prompts. **Step 4:** Run → PASS. **Step 5:** Commit `add summary schema, markdown rendering and v1 prompts`.

### Task 2.2: LLM interface, fake client and cost table

**Files:**
- Modify: `src/pdfsum/llm/base.py`
- Create: `src/pdfsum/llm/fake.py`, `src/pdfsum/llm/costs.py`, `config/prices.yaml`, `tests/llm/test_costs.py`, `tests/llm/test_fake.py`

**Interfaces:**
- Produces:
  - `CallKind = Literal["single","section","combine","judge"]`.
  - `class PdfInput(NamedTuple): path: Path; first_page: int; last_page: int`.
  - `class Usage(NamedTuple): input_tokens: int; output_tokens: int; cache_read_tokens: int`.
  - `class LLMResult(Generic[T]): parsed: T; raw: str; usage: Usage; latency_ms: int; model: str; provider: str; request_id: str | None`.
  - `class LLMClient(Protocol)`:
    - `provider: str`;
    - `def generate(self, *, kind: CallKind, prompt: str, schema: type[T], model: str, pdf: PdfInput | None = None) -> LLMResult[T]`;
    - `def fits_single_request(self, pdf_path: Path, n_pages: int) -> bool`.
  - Errors: `TransientLLMError`, `PermanentLLMError`, `SchemaError(raw: str, error: str)`.
  - `FakeLLMClient(script: list[BaseModel | Exception], max_pages: int = 100)`. It returns the scripted results in order and records its calls in `.calls`.
  - `cost_usd(model: str, usage: Usage, prices: dict) -> Decimal` (0 for an unknown or ollama model); `load_prices(path: Path) -> dict`.
- `config/prices.yaml`: fill in the current per-million-token prices for `claude-sonnet-5-5` and `claude-opus-5-5`, **taken from Anthropic's pricing documentation at build time** (do not guess). Add a comment with the date they were checked.

- [ ] **Step 1: Write failing tests:**
  - `test_cost_from_table` (with a test price table: 1M in at $3 and 1M out at $15, usage (1_000_000, 0, 0) → 3);
  - `test_cost_unknown_model_is_zero`;
  - `test_fake_returns_script_in_order_and_records_calls`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add llm interface, fake client and cost table`.

### Task 2.3: Claude and Ollama adapters

**Files:**
- Create: `src/pdfsum/llm/anthropic_client.py`, `src/pdfsum/llm/ollama_client.py`, `src/pdfsum/llm/factory.py`, `tests/llm/test_anthropic_client.py`, `tests/llm/test_ollama_client.py`, `tests/llm/test_live.py`

**Interfaces:**
- Produces:
  - `AnthropicClient(settings)`. It sends `extract_pages(...)` as a base64 `document` block **before** the text prompt, and gets JSON through structured output or a forced tool. `fits_single_request` is `n_pages <= MAX_PAGES_PER_REQUEST` **and** the token-count endpoint is below the model's context minus 20%.
  - `OllamaClient(settings)`. It sends `render_pages_png` images plus each page's text (labelled `--- page N ---`), and sets `format` to the schema's JSON schema. `fits_single_request` is `n_pages <= OLLAMA_MAX_PAGES_PER_REQUEST`.
  - `make_llm_client(settings, role: Literal["summary","judge"]) -> tuple[LLMClient, str]`, returning the client and the model name for that role and provider.
- Error mapping, for both adapters:
  - rate limit, overloaded, 5xx, timeout or connection error → `TransientLLMError`;
  - 400 "request too large" → `PermanentLLMError("too_large")`;
  - JSON that fails validation → `SchemaError`.
  - Retries happen inside the adapter: tenacity, 3 tries, exponential backoff with jitter, only on transient errors.

- [ ] **Step 1: Write failing tests** with mocked HTTP (`respx` or the SDK's injectable HTTP client):
  - `test_anthropic_puts_document_before_text`;
  - `test_anthropic_maps_529_to_transient`;
  - `test_anthropic_invalid_json_raises_schema_error`;
  - `test_ollama_sends_images_and_page_text`;
  - `test_ollama_uses_format_schema`;
  - `test_factory_picks_provider_and_model`.
  - `test_live.py` (marked `live`): one real call per provider on a 2-page fixture, which parses to `Summary`.
- [ ] **Step 2–4:** FAIL → implement → PASS (the unit tests).
- [ ] **Step 5:** Run the live Ollama test once: `uv run pytest tests/llm/test_live.py -m live -k ollama -v`. Expected: PASS (slow).
- [ ] **Step 6:** Commit `add claude and ollama adapters`.

### Task 2.4: Summariser: single and split + combine

**Files:**
- Create: `src/pdfsum/summarise/summariser.py`, `tests/summarise/test_summariser.py`

**Interfaces:**
- Consumes: `LLMClient`, `split_ranges`, `load_prompt`, `render_markdown`.
- Produces:
  - `class CallRecord(NamedTuple): kind: CallKind; section_index: int | None; page_range: tuple[int,int] | None; result: LLMResult | None; error: str | None`.
  - `class SummaryOutcome(NamedTuple): summary: Summary; markdown: str; calls: list[CallRecord]; model: str; prompt_version: str`.
  - `summarise_document(pdf_path: Path, n_pages: int, client: LLMClient, model: str, settings: Settings) -> SummaryOutcome`.
- Rules:
  - When `client.fits_single_request` is true, make one `single` call. Otherwise make `section` calls over `split_ranges(n_pages, SECTION_PAGES)`, in parallel up to `MAX_CONCURRENCY`, then one `combine` call fed the section notes as JSON.
  - On `PermanentLLMError("too_large")`, halve `SECTION_PAGES` once, then re-raise.
  - On `SchemaError`, re-ask once with the error appended to the prompt, then raise `TransientLLMError` (it counts as a failed attempt).

- [ ] **Step 1: Write failing tests** with `FakeLLMClient`:
  - `test_small_doc_single_call`;
  - `test_large_doc_sections_then_combine` (95 pages with max 40 → 3 section calls and 1 combine, page ranges as in Task 1.6);
  - `test_too_large_halves_sections_once`;
  - `test_schema_error_reasks_once_then_succeeds`;
  - `test_schema_error_twice_raises_transient`;
  - `test_long_doc_flag_passed_in_prompt` (`{long_doc}` filled as true when n_pages > 20).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add summariser with split and combine`.

### Task 2.5: Wire summarisation into the worker; record llm_calls

**Files:**
- Create: `src/pdfsum/db/llm_calls.py`, `tests/db/test_llm_calls.py`
- Modify: `src/pdfsum/pipeline/worker.py`, `tests/pipeline/test_worker.py`

**Interfaces:**
- Produces: `record_calls(conn, doc_id: UUID, calls: list[CallRecord], prompt_version: str, prices: dict) -> tuple[int, int, Decimal]`. It inserts one `llm_calls` row per call (including failed ones) and returns the input tokens, output tokens and cost, which are summed onto `documents`.
- Switch the default `LLM_PROVIDER` back from `fake` to `ollama` in `Settings` and `.env.example` (fix round 1 of Task 1.7, ruling R16), and update `test_defaults_match_env_example`. `tests/test_stack.py::test_up_wait_fails_when_the_worker_cannot_start` uses `LLM_PROVIDER=ollama` as the provider that cannot start: give it another failing case then.
- **Worker health during long documents** (from the Task 1.7 review). Today the heartbeat goes stale after about 70 s, so one long document marks the worker unhealthy. Don't add a background-thread beat: it would hide a stuck loop. Instead:
  - beat at each LLM call and at each section boundary;
  - set the stale limit to `max(2 × POLL_INTERVAL_SECONDS, the LLM request timeout) + margin`, so "stale" means "longer than any single call may take";
  - test both rules.
- The worker's real `SummariseFn` calls `summarise_document` through `make_llm_client(settings, "summary")`, records the calls, and returns a `SavedSummary` (`summary.model_dump()`, markdown, type, model, prompt version). `save_success` gets `review_state="not_needed"` and `claimed_attempts=claimed.attempts` (the fencing token from Task 1.5); Phase 3 changes the review state.

- [ ] **Step 1: Write failing tests:**
  - `test_calls_recorded_with_cost`;
  - `test_failed_call_recorded_with_error`;
  - `test_worker_end_to_end_with_fake_llm_saves_markdown` (integration).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `wire summariser into worker and record llm calls`.

### 🚦 Gate 2: Summaries approved

The user supplies 3–5 real announcements, including one over 20 pages and one over 10 pages, so the Ollama split path runs. Run them locally with `LLM_PROVIDER=ollama` and show each summary's Markdown next to the PDF. The user judges them:
- Are the shape and length right?
- Is the wording neutral?
- Are the figures right?

Prompt changes from the feedback go into `prompts/*_v1.md` (no eval gate exists yet). Update STATUS and STATE. **Wait for approval.**

---

## Phase 3: Checks and review

### Task 3.1: Format check

**Files:**
- Create: `src/pdfsum/checks/checks.py` (format part), `tests/checks/test_format.py`

**Interfaces:**
- Produces:
  - `class CheckResult(NamedTuple): name: Literal["format","numbers","tone"]; status: Literal["pass","fail","unverifiable"]; details: dict`.
  - `check_format(summary: Summary, n_pages: int, long_doc_pages: int) -> CheckResult`.

- [ ] **Step 1: Write failing tests:**
  - pass for the short example;
  - fail for: 2 key points; 7 key points; a 121-character headline; a short doc with sections; a long doc with 2 sections; a section with 6 points; a key figure on page 0 or page > n_pages.
  - `details["problems"]` lists each problem as a readable string.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add format check`.

### Task 3.2: Number normalisation and numbers check

**Files:**
- Create: `src/pdfsum/checks/numbers.py`, `tests/checks/test_numbers.py`
- Modify: `src/pdfsum/checks/checks.py`

**Interfaces:**
- Produces:
  - `extract_numbers(text: str) -> list[Decimal]`, every number in the text in canonical form.
  - `check_numbers(summary: Summary, texts: list[str]) -> CheckResult`.
- Normalisation rules (each pinned by a test):

| Text | Canonical |
|---|---|
| `$25m`, `$25.0m`, `A$25 million`, `25,000,000` | `25000000` |
| `$1.2bn`, `$1.2 billion`, `1,200 million` | `1200000000` |
| `12%`, `12 per cent`, `12 percent` | `12` |
| `$0.42`, `42c`, `42 cents` | `0.42` |
| `(3.4)` in a number context | `-3.4` |
| `59.5m shares` | `59500000` |
| `FY26`, `2026`, `Q3` | ignored (years and period labels aren't figures) |

- The numbers check matches as follows:
  - Every number in `key_points`, `sections` and the headline must be found anywhere in the source.
  - A key figure's value must be found on its `page` or the page either side.
  - Results: `fail`, with the missing numbers in `details`; `unverifiable` when `has_text_layer` is false; otherwise `pass`.

- [ ] **Step 1: Write failing tests:**
  - one test per table row *(Review Focus 5)*;
  - `test_check_passes_when_all_found`;
  - `test_check_fails_lists_missing` (`$26m` is not in the source);
  - `test_key_figure_wrong_page_fails` (found only 3 pages away);
  - `test_scanned_source_unverifiable`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add number normalisation and numbers check`.

### Task 3.3: Tone check and run_checks

**Files:**
- Create: `config/tone_denylist.txt`, `tests/checks/test_tone.py`
- Modify: `src/pdfsum/checks/checks.py`

**Interfaces:**
- Produces:
  - `check_tone(summary: Summary, source_text: str, denylist: list[str]) -> CheckResult`. Matching is whole-word and case-insensitive. A word that also appears in the source is allowed.
  - `load_denylist(path: Path) -> list[str]`.
  - `run_checks(summary, n_pages, texts, settings) -> list[CheckResult]`.
  - `needs_review(results: list[CheckResult]) -> bool`, true if any result is `fail`.
- Starting `tone_denylist.txt`: buy, sell, hold, attractive, compelling, undervalued, overvalued, recommend, bargain, must-own, exciting, outstanding, impressive, stellar, strong buy.

- [ ] **Step 1: Write failing tests:**
  - `test_tone_flags_attractive`;
  - `test_tone_allows_word_present_in_source` ("strong" when the source says "strong result");
  - `test_whole_word_only` ("holding" doesn't match "hold");
  - `test_needs_review_only_on_fail` (`unverifiable` alone → false).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add tone check and check runner`.

### Task 3.4: Hold or publish in the worker, and the review service plus CLI backup

**Files:**
- Create: `src/pdfsum/review/service.py`, `src/pdfsum/db/evals.py` (only `save_check_results` for now), `tests/review/test_service.py`
- Modify: `src/pdfsum/pipeline/worker.py`, `src/pdfsum/cli.py`, `tests/pipeline/test_worker.py`

**Interfaces:**
- Produces:
  - `save_check_results(conn, doc_id, results: list[CheckResult]) -> None`, writing `eval_results` rows with `check_name`, `passed` and `details`.
  - `Decision = Literal["approve","reject","rerun"]`.
  - `apply_decision(conn, doc_id: UUID, decision: Decision, reviewer: str, note: str | None, score_id: str | None, at: datetime) -> bool`. It returns False and logs if the document is not `pending_review`, or if `score_id` equals the stored `review_decision_score_id`.
    - **approve:** `review_state='approved'`.
    - **reject:** `review_state='rejected'`.
    - **rerun:** `status='pending'`, `review_state='not_needed'`, `attempts=0`. The file stays in `processed/` and is re-read from there (the worker reads `file_path` wherever it is; Task 1.7 skips the move when it's already in place). The previous summary stays in history through `llm_calls`, `eval_results` and Langfuse.
  - `hold_for_review(conn, doc_id, reasons: list[dict]) -> None`.
  - CLI: `pdfsum review list`, `review show <id>`, `review approve|reject|rerun <id> [--note] [--by]`. `--by` defaults to the OS user.
- The worker runs `run_checks` after summarising. If `needs_review`, it saves with `review_state='pending_review'` and the reasons; otherwise with `not_needed`.

- [ ] **Step 1: Write failing tests:**
  - `test_failed_check_holds_summary_unpublished` (integration; `is_published` false);
  - `test_clean_summary_published`;
  - `test_approve_publishes`;
  - `test_reject_stays_unpublished`;
  - `test_rerun_resets_to_pending_and_reprocesses_from_processed_dir`;
  - `test_decision_on_not_pending_review_ignored`;
  - `test_same_score_id_applied_once`;
  - `test_cli_review_list_shows_reasons` (Typer `CliRunner`).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `hold failed summaries for review and add review service and cli`.

### 🚦 Gate 3: Checks and review approved

Demo:
- one clean summary → published;
- one forced bad summary (fake LLM with a wrong figure) → held, with `numbers` listing the missing figure;
- `pdfsum review list`, `show` and `approve` → published.

Update STATUS and STATE. **Wait for approval.**

---

## Phase 4: Langfuse

### Task 4.1: Tracer interface and the Langfuse tracer

**Files:**
- Create: `src/pdfsum/tracing/tracer.py`, `src/pdfsum/tracing/langfuse_tracer.py`, `tests/tracing/test_noop.py`, `tests/tracing/test_langfuse_tracer.py`
- Modify: `src/pdfsum/pipeline/worker.py`, `src/pdfsum/summarise/summariser.py`, `src/pdfsum/logging.py` (add `trace_id` to the log context)

**Interfaces:**
- Produces: `class Tracer(Protocol)` with:
  - `def document_trace(self, *, document_id: UUID, asx_id: str, attempt: int, provider: str, model: str, prompt_version: str, page_count: int, sha256: str) -> ContextManager[TraceHandle]` (session = `document_id`);
  - `TraceHandle.span(name: str, **metadata) -> ContextManager[None]`;
  - `TraceHandle.generation(record: CallRecord, prompt: str, cost_usd: Decimal) -> None`;
  - `TraceHandle.attach_pdf(path: Path) -> None`;
  - `TraceHandle.trace_id: str`;
  - `def score(self, *, trace_id: str, name: str, value: float | str | bool, comment: str | None = None) -> None`;
  - `def add_to_review_queue(self, trace_id: str) -> None`;
  - `def review_decisions_since(self, since: datetime) -> list[ReviewScore]`, where `ReviewScore(score_id, trace_id, value: Decision, author: str, comment: str | None, created_at: datetime)`;
  - `def flush(self) -> None`.
  - `NoopTracer` implements everything as no-ops. `make_tracer(settings) -> Tracer` returns `LangfuseTracer` when `LANGFUSE_ENABLED`, otherwise `NoopTracer`.
- `LangfuseTracer` wraps **every** SDK and API call in `try/except Exception` → `log.warning("langfuse_unavailable", op=...)`, never raising. The span tree, metadata and tags follow TRACING_AND_EVALUATIONS.md §2.2. `documents.langfuse_trace_id` is set when a trace starts.
- **To verify while implementing** (TRACING_AND_EVALUATIONS §8): PDF media attachments (if unsupported, set `attach_pdf` to add metadata `pdf_path` instead, and note it in that doc), and the API routes for queue items and score listing.

- [ ] **Step 1: Write failing tests:**
  - `test_noop_tracer_accepts_all_calls`;
  - `test_langfuse_errors_never_raise` (the SDK client is mocked to raise on every call; the worker still completes a document) *(principle 2)*;
  - `test_trace_metadata_and_span_names` (the SDK is mocked; assert the names `summarise-document`, `register`, `claim`, `summarise`, `checks`, `save`, `move`).
  - `test_live_trace_visible` (marked `live`; against local Langfuse): fetch the trace back by ID.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Run one document locally and open its trace in the UI. **Step 6:** Commit `add tracer with langfuse implementation`.

### Task 4.2: Check scores, `langfuse setup`, review queue and decision sync

**Files:**
- Create: `src/pdfsum/review/sync.py`, `tests/review/test_sync.py`
- Modify: `src/pdfsum/pipeline/worker.py`, `src/pdfsum/cli.py`, `src/pdfsum/review/service.py`, `compose.yaml` (add the one-shot `langfuse-setup` service: app image, `command: langfuse setup`, after `langfuse-web` is healthy; the `worker` waits for it to complete)

**Interfaces:**
- Produces:
  - The worker posts a `format`, `numbers` and `tone` score per summary (values as in the TRACING_AND_EVALUATIONS §5 catalogue; details in the comment). When held, it calls `tracer.add_to_review_queue(trace_id)`.
  - `pdfsum langfuse setup`: creates the score config `review_decision` (categorical: approve, reject, rerun) and the queue `LANGFUSE_REVIEW_QUEUE`, unless they exist. Safe to run again.
  - `sync_review_decisions(engine, tracer, since: datetime) -> int` maps `trace_id → document` through `documents.langfuse_trace_id` and calls `apply_decision` per score in `created_at` order. It returns the number applied. The worker runs it every `REVIEW_SYNC_SECONDS` in its loop.
  - CLI decisions also call `tracer.score(trace_id, "review_decision", decision, note)`.

- [ ] **Step 1: Write failing tests:**
  - `test_held_summary_added_to_queue` (spy tracer);
  - `test_sync_applies_approve`;
  - `test_sync_latest_decision_wins`;
  - `test_sync_ignores_unknown_trace`;
  - `test_sync_survives_tracer_error` (returns 0, logs a warning, nothing published);
  - `test_cli_decision_posts_score`.
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Commit `add review queue, decision sync and langfuse setup`.

### 🚦 Gate 4: Langfuse approved

Demo:
1. Run `pdfsum langfuse setup`.
2. Process one clean and one bad document.
3. In Langfuse, show both traces (spans, generations, cost, scores, PDF).
4. The user approves the held one **in the Langfuse queue**. Within 60s `pdfsum review list` is empty and the summary is published.
5. Stop Langfuse, process a document: it still completes.

Update STATUS and STATE. **Wait for approval.**

---

## Phase 5: Evaluation

### Task 5.1: Judges

**Files:**
- Create: `src/pdfsum/evals/judge.py`, `prompts/judge_faithfulness_v1.md`, `prompts/judge_coverage_v1.md`, `tests/evals/test_judge.py`

**Interfaces:**
- Produces:
  - `class Faithfulness(BaseModel): faithfulness: int = Field(ge=1, le=5); unsupported_claims: list[str]; tone_issues: list[str]; notes: str`. Out of range → validation error → `SchemaError` in the adapter.
  - `class Coverage(BaseModel): present_ids: list[str]; missing_ids: list[str]; must_not_include_hits: list[str]`, with `coverage` computed as `len(present)/len(must_include)`.
  - `judge_faithfulness(client, model, pdf_path, n_pages, summary: Summary) -> LLMResult[Faithfulness]`. The PDF goes in via `PdfInput`; documents over the single-request limit are judged section by section, then the scores are combined: the minimum faithfulness and the union of claims.
  - `judge_coverage(client, model, summary: Summary, facts: Facts) -> LLMResult[Coverage]`, a text-only call.

- [ ] **Step 1: Write failing tests** with `FakeLLMClient`:
  - `test_faithfulness_parsed`;
  - `test_out_of_range_score_rejected`;
  - `test_coverage_ratio` (4 of 5 → 0.8);
  - `test_large_doc_judged_by_section_takes_min`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add faithfulness and coverage judges`.

### Task 5.2: Online judge (5% sample)

**Files:**
- Create: `src/pdfsum/evals/online.py`, `tests/evals/test_online.py`
- Modify: `src/pdfsum/pipeline/worker.py`

**Interfaces:**
- Produces:
  - `should_judge(rng: random.Random, sample_rate: float, numbers_status: str) -> bool`. It is always true when `numbers_status == "unverifiable"`.
  - `judge_saved_document(engine, tracer, client, model, doc_id) -> None`. It runs **after** save, from a small in-process queue drained in the loop. It writes `eval_results` (`faithfulness`), posts the score with the unsupported claims as the comment to the document trace, and opens a `judge-summary` trace in the same session. If faithfulness ≤ 3, it calls `hold_for_review` (unpublishing if it was published) and queues the trace for review.
  - Failures are logged and retried on the next loop, at most 3 times, and never touch the document's status.

- [ ] **Step 1: Write failing tests:**
  - `test_sample_rate_respected` (seeded rng, 1000 draws → 40–60 true at 0.05);
  - `test_unverifiable_always_judged`;
  - `test_low_score_unpublishes_and_queues`;
  - `test_judge_failure_leaves_document_untouched`.
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add online judge sampling`.

### Task 5.3: Test-set files, draft-facts and sync-dataset

**Files:**
- Create: `src/pdfsum/evals/cases.py`, `prompts/draft_facts_v1.md`, `evals/manifest.yaml` (empty list), `tests/evals/test_cases.py`
- Modify: `src/pdfsum/cli.py`

**Interfaces:**
- Produces:
  - `class FactItem(BaseModel): id: str; fact: str; figures: list[str]`.
  - `class Facts(BaseModel): case_id: str; reviewed: bool; must_include: list[FactItem]; must_not_include: list[str]`. Limits: at most 8 `must_include` for documents of 20 pages or fewer, and at most 20 for longer ones.
  - `class EvalCase(BaseModel): case_id: str; filename: str; sha256: str; kind: str; pages: int`.
  - `load_manifest(path) -> list[EvalCase]`, `load_facts(case_id) -> Facts | None`, `save_facts(facts) -> None`.
  - `verify_dataset(cases, dataset_dir) -> list[str]`, listing problems: a missing file or a SHA mismatch.
  - CLI:
    - `pdfsum eval add <pdf> --kind <kind>`: copies the PDF into `EVAL_DATASET_DIR` and appends to the manifest.
    - `pdfsum eval draft-facts`: drafts with the judge model, for cases without facts.
    - `pdfsum eval sync-dataset`: creates or updates the Langfuse dataset `asx-summaries-eval`, one item per case keyed by `case_id`, with the input `{case_id, filename, sha256, pages}` and the expected output = facts.

- [ ] **Step 1: Write failing tests:**
  - `test_facts_limit_enforced` (9 items on a 10-page case → error);
  - `test_verify_dataset_detects_sha_mismatch`;
  - `test_draft_facts_writes_unreviewed_yaml` (fake LLM);
  - `test_sync_dataset_upserts_by_case_id` (spy tracer or client; running twice gives the same item IDs).
- [ ] **Step 2–4:** FAIL → implement → PASS. **Step 5:** Commit `add eval test-set tooling`.

### Task 5.4: Eval run, gate, report and accept

**Files:**
- Create: `src/pdfsum/evals/run.py`, `src/pdfsum/evals/gate.py`, `src/pdfsum/evals/report.py`, `config/eval_thresholds.yaml`, `tests/evals/test_gate.py`, `tests/evals/test_run.py`
- Create: `migrations/versions/0002_eval_accept.py` (adds `eval_runs.run_name`, `report_path`, `accepted_by`, `accepted_at`; update ARCHITECTURE.md §4 in the same commit)
- Modify: `src/pdfsum/db/evals.py`, `src/pdfsum/cli.py`

**Interfaces:**
- Produces:
  - `class CaseResult(BaseModel): case_id: str; reviewed: bool; format: str; numbers: str; tone: str; faithfulness: int | None; coverage: float | None; must_not_include_hits: int; error: str | None`.
  - `class RunAggregate(BaseModel): avg_faithfulness: float; min_faithfulness: int; avg_coverage: float; format_pass_rate: float; numbers_pass_rate: float; must_not_include_hits: int; errors: int; provider: str`.
  - `aggregate(results: list[CaseResult]) -> RunAggregate`. Headline numbers use reviewed cases only; unreviewed ones are reported separately.
  - `class GateResult(NamedTuple): passed: bool; reasons: list[str]`.
  - `evaluate_gate(agg: RunAggregate, baseline: RunAggregate | None, thresholds: dict) -> GateResult`. It applies every Global Constraints threshold, `errors == 0`, and `provider == "anthropic"`.
  - `run_eval(settings, engine, tracer, provider: str) -> tuple[UUID, GateResult]`. It runs every case through `summarise_document`, `run_checks`, `judge_faithfulness` and `judge_coverage`, traced as `eval-case` items of a Langfuse experiment named `<prompt_version>-<model>-<YYYYMMDD-HHMM>`. It saves `eval_runs` and `eval_results`, posts the `gate_passed` score with the reasons as the comment, and writes `evals/reports/<run_name>.md`.
  - CLI: `pdfsum eval run [--provider]` (exits 1 when the gate fails) and `pdfsum eval accept <run_id>` (only a passed anthropic run; records who and when; becomes the baseline).

- [ ] **Step 1: Write failing tests** for the gate (pure):
  - `test_passes_at_exact_thresholds`;
  - `test_fails_avg_faithfulness_449`;
  - `test_fails_any_case_below_3`;
  - `test_fails_coverage_084`;
  - `test_fails_any_numbers_fail`;
  - `test_unverifiable_excluded_from_numbers_rate`;
  - `test_fails_must_not_include_hit`;
  - `test_fails_worse_than_baseline_by_more_than_tolerance` (faithfulness −0.11 fails, −0.1 passes; coverage −0.021 fails);
  - `test_ollama_never_passes`;
  - `test_errors_fail_gate`.
- [ ] **Step 2:** Write failing tests for the run: `test_run_eval_with_fake_llm_writes_db_report_and_score` (integration; 3 tiny cases); `test_accept_rejects_failed_run`.
- [ ] **Step 3–5:** FAIL → implement → PASS. **Step 6:** Commit `add eval run, gate, report and accept`.

### 🚦 Gate 5: Evaluation approved

Needs from the user:
- 30–50 real announcements, per TRACING_AND_EVALUATIONS §3.4 (`pdfsum eval add …`);
- a person to check the drafted facts (`reviewed: true`);
- an `ANTHROPIC_API_KEY` with credit, and a go-ahead for the API spend.

Run, in order: `eval draft-facts` → review → `eval sync-dataset` → `eval run --provider anthropic`. Show the report and the Langfuse experiment. The user decides whether the thresholds hold or need changing, and whether to `eval accept` the run as the baseline. Update STATUS and STATE. **Wait for approval.**

---

## Phase 6: Release readiness

### Task 6.1: Status command and graceful shutdown

**Files:**
- Create: `tests/test_cli_status.py`
- Modify: `src/pdfsum/cli.py`, `src/pdfsum/pipeline/worker.py`, `compose.yaml` (`stop_grace_period` for the worker, long enough to finish one call)

**Interfaces:**
- Produces:
  - `pdfsum status [--exit-code]`, which prints:
    - counts by status;
    - the number waiting for review and the age of the oldest;
    - failures in the last 24h, with their reasons.
    - With `--exit-code` it exits 1 when there are new failures or reviews older than 24h.
  - On SIGTERM or SIGINT the worker sets `stop`, finishes the current call (or releases its lock by setting `locked_until=now()`), then calls `tracer.flush()`.

- [ ] **Step 1: Write failing tests:**
  - `test_status_counts`;
  - `test_status_exit_code_on_failures`;
  - `test_stop_event_releases_lock` (integration).
- [ ] **Step 2–4:** FAIL → implement → PASS.
- [ ] **Step 5:** Run `docker compose up -d --build --wait`, drop a PDF and see it processed; `docker compose stop worker` mid-document releases the lock. **Step 6:** Commit `add status command and graceful shutdown`.

### Task 6.2: Docs final pass

**Files:**
- Modify: `README.md` (setup, run, review, eval, troubleshooting), `build_docs/ARCHITECTURE.md`, `build_docs/TECH_STACK.md` (mark every proposed item that was built as decided, with versions from `uv.lock`), `build_docs/TRACING_AND_EVALUATIONS.md` (resolve §8), both diagrams (if anything changed), `CLAUDE.md` (real commands)

- [ ] **Step 1:** Check every doc against the code: config keys versus `Settings`, tables versus migrations, CLI commands versus `pdfsum --help`. List the differences and fix them.
- [ ] **Step 2:** Run `uv run pytest -m "not live" && uv run ruff check . && uv run mypy src`. Expected: all pass.
- [ ] **Step 3:** Commit `final docs pass`.

### 🚦 Gate 6: Release readiness

Show:
- a green test run;
- `pdfsum status`;
- the docs.

The user decides what's next: production hosting (where the worker, Postgres and Langfuse run for real), and when the read-only API starts. STATUS moves to **Test / Release** as the user decides. Update STATE.
