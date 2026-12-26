# PDF Summaries — Self-contained local stack (design)

Date: 2026-12-22
Status: **Approved by the user (2026-12-22)**, including the designer's calls in §7
Builds on: [2026-12-21-pdf-summaries-design.md](2026-12-21-pdf-summaries-design.md). How the system is built now: [ARCHITECTURE.md](../../docs/ARCHITECTURE.md), updated when this is built.

## 1. Intent

Anyone with Docker can run the whole app, with everything it needs, from a fresh clone. It must not rely on anything else on the machine: no other project's containers, images, volumes or ports, and no tools installed by hand.

Why now: at Gate 0, the local LLM was going to be borrowed from another project's Ollama container. The user rejected that as a hack and set the standard: enterprise grade, self-contained, all in Docker Compose (CLAUDE.md, "Engineering standards").

## 2. Goals, non-goals, anti-goals

**Goals**
- **One command up, one command down.** These are the three documented commands:

  | Purpose | Command | Data |
  |---|---|---|
  | Start everything | `docker compose up -d --wait` | Kept from last time |
  | Stop everything | `docker compose down` | Kept |
  | Remove everything | `docker compose --profile "*" down -v --remove-orphans` (every profile, so the dev container's volume and `ollama-models` with the profile off go too; shortened in Task 1.7d, see §8) | Deleted: database, models, traces |

  On a fresh clone, run `docker compose run --rm init` once first (see §4.3).
- **No manual steps.** Models, the database schema, the Langfuse organisation, project, API keys, admin login, review queue and score config are all created automatically.
- **No host-port clashes.** Services talk over the compose network. Only what a person needs is published, on a configurable port.
- **Pinned versions** for every image, so a clone next year starts the same stack.

**Non-goals**
- Production hosting. Langfuse says its compose setup is for local use and single test machines. Production hosting (Helm or a cloud setup) is still decided with production hosting.
- GPU acceleration in Docker on this machine (see §5).

**Anti-goals**
- Anything shared with another project, even if it is already running.
- Secrets with known values committed to git.
- A clean-up command that deletes the user's PDFs.

## 3. Approaches considered

1. **One compose project, everything in it (chosen).** The app's compose file `include`s Langfuse's official compose file, which is pinned and kept in the repo. One project name, one network, one `up` and one `down`.
2. **Two compose stacks** (the app and Langfuse separately), as built in Task 0.3. Rejected: it needs two commands each way, two env files, and a shared host port to connect them.
3. **Host-installed tools** (Ollama, or Langfuse sign-up done by hand). Rejected: not self-contained, needs manual steps, and clashes with other projects on the same ports.

## 4. Design

![Self-contained local stack](../diagrams/local-stack.drawio.svg)

**How to read the diagram.** The large grey box is the one Docker Compose project, `pdfsum`. Everything inside it shares one private network.
- **Top row (dashed grey):** jobs that run once and exit. `init` writes `.env`, `migrate` builds the database tables, `ollama-init` downloads the local models, and `langfuse-setup` creates the review queue. `eval` runs only when asked: the test-set tools (`add`, `draft-facts`, `sync-dataset`, `run`, `rescore`, `runs`, `accept`), which use `postgres`, a model and Langfuse; its arrows are left out.
- **Middle row:** the parts that keep running. The `worker` (blue) polls `data/input`, writes to `postgres` (green) and calls a model. It calls `ollama` (orange) when `LLM_PROVIDER=ollama`, or the Claude API (red, outside) when `LLM_PROVIDER=anthropic`. The dashed `test, dev` box runs only when a developer asks: `test` runs the quality checks, and `dev` is the dev container used for debugging.
- **Bottom box (purple):** Langfuse's own services, from its official compose file. Only `langfuse-web` is reachable from outside, through one published port, which the reviewer's browser uses.
- **Bottom right (grey):** your database tool (DBeaver, pgAdmin) reaches `postgres` on `127.0.0.1:5433`, the only other published port. Both ports are loopback only and can be changed (`LANGFUSE_WEB_PORT`, `POSTGRES_HOST_PORT`).
- **Right side:** the PDF folders `data/input`, `data/processed` and `data/failed` are mounted into the worker. Their parent is `data/` by default; `PDF_DATA_DIR` moves it. Your PDFs live there and are never deleted by the clean-up command.
- **Footer:** `docker compose down` keeps the data in named volumes; `docker compose --profile "*" down -v --remove-orphans` deletes it.

### 4.1 Services (compose project `pdfsum`)

| Service | Image | Role | Runs |
|---|---|---|---|
| `postgres` | `postgres:16` | The app's database. Publishes `127.0.0.1:${POSTGRES_HOST_PORT:-5433}` (see §8) | Always; healthcheck `pg_isready` |
| `migrate` | the app image | `alembic upgrade head` | Once per `up`, after `postgres` is healthy. **Added in Task 1.7 with the worker** (see below) |
| `ollama` | `ollama/ollama:<pinned>` | Local LLM server, models kept in a named volume | When `LLM_PROVIDER=ollama` (compose profile `ollama`) |
| `ollama-init` | `ollama/ollama:<pinned>` | Pulls `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` when missing (`ollama show "$m" || ollama pull "$m"`) | Once per `up`; no registry call when already pulled. **Added in Task 1.7 with the worker** |
| Langfuse (6 services) | official, pinned v4.101.0 | Traces, review queue, evaluations | Always; included from `compose.langfuse.yaml` (AI Gateway removed; its Postgres is `langfuse-postgres`) |
| `langfuse-setup` | the app image | `pdfsum langfuse setup` (review queue + score config) | Once per `up`; safe to repeat. Added in Phase 4 with the command |
| `worker` | the app image | `pdfsum run` | Always; added in Phase 1 with the worker |
| `init` | the app image | Writes `.env` with random secrets | Only on `docker compose run --rm init` (profile `init`) |
| `test` | the app image, `dev` stage | Lint, format check, type check and tests: `ruff check`, `ruff format --check`, `mypy`, `pytest -m "not live"` | Only on `docker compose run --rm test` (profile `test`). Added 2026-12-22 (user) |
| `dev` | the app image, `dev` stage | The dev container: VS Code opens the code inside it and the debugger runs there | Only when a developer opens the dev container (profile `dev`, in `compose.yaml`). Added in Task 1.7 |

- **The app image:** one `Dockerfile` (Python 3.12 slim, multi-stage, `uv sync --frozen`, non-root user). This moves from Phase 6 to Phase 0, because `init` and `test` need it (`migrate` later). It has two final stages:
  - `runtime`: production libraries only (`--no-dev`). The worker, `migrate`, `init` and `langfuse-setup` use it.
  - `dev`: adds the development tools and the `tests/` folder. Only `test` uses it.
- **The `test` service (added 2026-12-22, user):** anyone with only Docker can run every quality check with one command, `docker compose run --rm test`. The same command will run in CI. Day-to-day development still uses uv on the developer's machine (TECH_STACK.md, "Development environment").
  - **Throwaway Postgres for tests:** the database tests use Testcontainers, which starts its own Postgres container. From inside `test` that needs the Docker engine, so `test` mounts the Docker socket (`/var/run/docker.sock`). It sets `TESTCONTAINERS_HOST_OVERRIDE=host.docker.internal`, with `extra_hosts: host.docker.internal:host-gateway`, so it can reach the containers Testcontainers starts.
  - **Why this is acceptable:** mounting the socket gives a container control of Docker. Only the opt-in `test` profile does it, never the worker or any long-running service.
  - **No secrets:** `test` needs no `.env`. Unit tests use the fake LLM client, and live tests stay off.
- **Start order** comes from `depends_on` conditions:
  - the worker waits for `postgres` healthy, `migrate` completed, `ollama-init` completed (`required: false`, so it is skipped when the `ollama` profile is off) and `langfuse-web` healthy;
  - **why `migrate` and `ollama-init` wait for Task 1.7 (user decision A, 2026-12-22):** `docker compose up -d --wait` (Compose v5.1.4) exits 1 when a one-shot container has already exited (even with code 0) and no service waits for it. It is reliable only when a long-running service depends on the one-shot with `service_completed_successfully`. That service is the worker, so `migrate` and `ollama-init` arrive with it in Task 1.7. Until then Phase 0 has no one-shot services, and the model is pulled by the worker's stack in Task 1.7;
  - `up --wait` returns only when every service is healthy or has finished.
- **The PDF folders** are bind mounts: `${PDF_DATA_DIR:-./data}/input`, `.../processed` and `.../failed` (by default `./data/input` etc.) map to `/data/...` in the worker. No compose command deletes them, because they hold the user's files.
- **Named volumes:** `pgdata`, `ollama-models` and Langfuse's own volumes. `down` keeps them; `docker compose --profile "*" down -v --remove-orphans` deletes them.

### 4.2 Langfuse without a sign-up

Langfuse's headless initialisation creates these on first start, from `.env`:
- the organisation;
- the "pdf-summaries" project and its API key pair;
- an admin user.

The keys are the same values the worker uses (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`), so nothing is copied by hand. Reviewers get more Langfuse logins later through its UI.

### 4.3 Secrets (designer's call: generated, never committed)

- `docker compose run --rm init` copies `.env.example` to `.env` and fills every secret with a random value: the database password, Langfuse's salt, encryption key and NextAuth secret, the ClickHouse, MinIO and Redis passwords, the Langfuse project keys, and the admin password.
- It never overwrites a value that is already set, so running it again is safe.
- It prints the Langfuse URL and the admin login once.
- `ANTHROPIC_API_KEY` stays empty for the user to fill in when they use Claude.
- The compose file parses without a `.env`. Services read secrets from it through `env_file`, and each one fails fast with a clear message if a secret is missing.
- `.env.example` documents every key with an empty or placeholder value. `.env.langfuse` and `.env.langfuse.example` are removed: there is one `.env`.

The alternative was fixed local-only values in `.env.example`, which would mean a plain copy and `up`. It was rejected because it puts known passwords in git.

### 4.4 Configuration changes

- **Inside compose:** `DATABASE_URL` uses host `postgres`, `OLLAMA_BASE_URL=http://ollama:11434` and `LANGFUSE_HOST=http://langfuse-web:3000`. The `host.docker.internal` defaults are removed.
- **New keys:** `LANGFUSE_WEB_PORT` (published UI port, default 3000), `COMPOSE_PROFILES` (default `ollama`), the `LANGFUSE_INIT_*` values, and the internal secrets listed in §4.3.
- **Running `pdfsum` commands:** use `docker compose run --rm worker pdfsum ...`, so they run with the same image and network. Unit and integration tests still run on the host with `uv run pytest`, and use Testcontainers, so they never touch the running stack.
- `scripts/check_local.py` is removed. Healthchecks and `up --wait` do its job.

### 4.5 Models (designer's call)

- Default local models: `bonsai-2:9b` for both summary and judge, because the CPU-only container (§5) would take minutes per document with `qwen3.8:27b`.
- `qwen3.8:27b` stays an option: set it in `.env`, and the next `up` pulls it.
- This changes the earlier default (qwen). It is a development-only setting, and the evaluation gate counts only on Claude.
- **Update 2026-12-24 (user decision):** the default is now `lfm3-vl:2b-q4_K_M`. `bonsai-2:9b` proved far too slow on this CPU-only machine (0.38 tokens a second written). See TECH_STACK.md.

## 5. Constraints and risks

- **CPU only.** Docker Desktop on Windows can't give the Intel Arc iGPU to containers. Ollama in compose therefore runs on the CPU. That's fine for a 9B model on short documents, but slow for long ones.
- **Memory.** Langfuse recommends 16 GB. Langfuse plus a 9B model fits in this machine's 31 GB; a 27B model plus Langfuse is tight.
- **First `up`** downloads about 1 GB of Langfuse images and, from Task 1.7 on, the local model (about 3 GB for `bonsai-2:9b`; `ollama-init` pulls it). This happens once: later starts reuse the volumes and download nothing.
- **Langfuse media in the browser.** If viewing PDF attachments in the Langfuse UI needs the browser to reach MinIO directly, MinIO is also published, bound to localhost on a configurable port. This is checked during the build (already listed in TRACING_AND_EVALUATIONS.md §8).

## 6. Plan changes

- **Task 0.3** is redone as "Self-contained compose stack":
  - the app image (`Dockerfile`, `.dockerignore`);
  - `compose.yaml` (`postgres`, `ollama`, `init`, `test`; `migrate` and `ollama-init` follow in Task 1.7) including `compose.langfuse.yaml`, with headless Langfuse init;
  - the `init` secrets command;
  - settings defaults for in-compose hosts;
  - the README's three commands, plus `docker compose run --rm test`;
  - the `test` service and the Dockerfile's `dev` stage.

  `docker-compose.yml`, `docker-compose.langfuse.yml`, `.env.langfuse.example` and `scripts/check_local.py` are replaced.
- **Task 1.7** adds the `worker` service, plus the dev container (user decision, 2026-12-23): `.devcontainer/`, a `dev` service (first in `compose.dev.yaml`, merged into `compose.yaml` in Task 1.7d; profile `dev`, no published ports) and VS Code launch configs, so code is run, tested and debugged inside the stack's network. **Task 4.2** adds the `langfuse-setup` service. **Task 6.1** keeps graceful shutdown and status; the Dockerfile has moved to 0.3.
- **Gate 0** shows these on a clean machine state:
  1. `docker compose down -v`;
  2. `docker compose run --rm init`;
  3. `docker compose up -d --wait`: every service healthy (the model pull comes with Task 1.7), Langfuse reachable with the project and keys already there;
  4. `docker compose down`, then `up` again: data kept;
  5. `uv run pytest -m "not live"` passing;
  6. `docker compose run --rm test` passing.

## 7. Calls made by the designer (check these)

1. Secrets are generated by `init` (§4.3), rather than fixed values in `.env.example`.
2. Local default model is `bonsai-2:9b` (§4.5).
3. Ollama runs under a compose profile, on by default through `COMPOSE_PROFILES=ollama` in `.env`. A Claude-only setup turns it off without editing compose.
4. Langfuse's official compose file is included with a few marked edits (`# pdfsum:`): pinned secrets and ports, the AI Gateway removed, and its Postgres renamed `langfuse-postgres`. It is not merged into ours, so upgrading Langfuse means swapping one file.
5. The `test` service mounts the Docker socket so the existing Testcontainers tests run unchanged (§4.1). The alternative, pointing tests at the compose `postgres`, would make tests behave differently in Docker and on a developer's machine.

## 8. Deviations and decisions made while building (2026-12-22)

- **Secrets by interpolation, not `env_file`.** Compose reads `.env` and fills `${VAR:-}` values into each service. An app service therefore gets only the values it needs, and not Langfuse's internal secrets. The files still parse with no `.env`; a test runs `docker compose config` with an empty env file.
- **AI Gateway removed** from Langfuse's compose: the app does not use it, and it published a port. Langfuse's six other services are kept.
- **Langfuse's `postgres` renamed `langfuse-postgres`**, because it clashed with the app's `postgres` when the files are included together. Its password is `LANGFUSE_POSTGRES_PASSWORD`, separate from the app's `POSTGRES_PASSWORD`.
- **`init` writes `.env` as root and hands it to the folder's owner.** The image runs as a non-root user (uid 10001), which cannot write into a repo folder owned by the host user on Linux. `init` runs as root only for this one-off command; `init-env` writes the file atomically with mode 0600 and chowns it to the owner of the mounted folder. This needs no host variables, and works on Linux and on Docker Desktop.
- **`test` stays root** (designer's call 5): the Docker socket's group id differs between hosts, and passing it with `group_add` would be a manual setting. Only this opt-in service runs as root.
- **`langfuse-web` is published on `127.0.0.1` only**, on a configurable port.
- **The worker runs as the project folder's owner (Task 1.7 fix round 1, ruling R15).** On a Linux host the bind-mounted PDF folders belong to the host user, and the image's user (10001) could not write them. `init` writes `APP_UID` and `APP_GID` (compose-only keys) from the folder's owner, or 10001 when the folder is owned by root (Docker Desktop shows bind mounts as root), and `worker` and `migrate` run as `${APP_UID:-10001}:${APP_GID:-10001}`. The image needs no writable home; the heartbeat lives in `/tmp`. `data/input/`, `data/processed/` and `data/failed/` are in git with a `.gitkeep`, so Docker never creates them as root. The dev container stays root (Docker socket); files it creates are root-owned on Linux, and the worker can still move them, because a move depends on the folder's permissions.
- **Worker healthcheck (ruling R16).** The worker touches a heartbeat file (`HEARTBEAT_FILE`, in `/tmp`) on every loop and while idle; `pdfsum healthcheck` is the compose healthcheck. So `up --wait` fails when the worker crash-loops, instead of reporting success.
- **Pinned bases:** `python:3.12.16-slim` by digest, and every image tag is exact (see TECH_STACK.md).

- **The PDF folders sit under one parent, `data/` (Task 1.7c, ruling R18, 2026-12-24).** `data/input`, `data/processed` and `data/failed` replace the three root folders. Their host location is the compose-only key `PDF_DATA_DIR` (default `./data`), so an operator can point them at another disk or a share. Container paths stay `/data/...`, so stored `file_path` values stay valid. The folders must be writable by `APP_UID`/`APP_GID`, which `init` takes from the project folder's owner (no code for a different owner yet).

- **The `dev` service moved into `compose.yaml`; `compose.dev.yaml` is gone (Task 1.7d, ruling by the user, 2026-12-24).** The remove-everything command was long because `down -v` only removes volumes of services in the loaded files, so it had to name both files. With one file it is `docker compose --profile "*" down -v --remove-orphans`. The service is unchanged (profile `dev`, no published ports), so plain `docker compose up -d --wait` still does not start it. `.devcontainer/devcontainer.json` lists only `../compose.yaml`.

- **`postgres` is published on the host's loopback (Task 1.7e, user decision, 2026-12-24).** The user wants to browse the app database with a desktop tool (DBeaver, pgAdmin, DataGrip). `postgres` publishes `127.0.0.1:${POSTGRES_HOST_PORT:-5433}:5432`: loopback only, never `0.0.0.0`, and 5433 by default so it cannot clash with another Postgres on 5432. `POSTGRES_HOST_PORT` is a compose-only key (empty means 5433). Services still talk over the Compose network (`postgres:5432`). This replaces the earlier rule that `langfuse-web` is the only published port; the two published ports are now `langfuse-web` and `postgres`.
