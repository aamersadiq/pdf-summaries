# PDF Summaries: Tech Stack

Every technology the project uses, and why. This is a living document: update it whenever a technology is added, swapped or upgraded.

Last updated: 2026-12-26

**Decided** means agreed with the user. **Proposed** means it's Claude's call and can still change until the plan is approved.

## Runtime and language

| Tech | Use | Status |
|---|---|---|
| Python 3.12+ | All application code. Chosen over Node/TypeScript for its stronger PDF tooling (pypdf, pypdfium2) and evaluation ecosystem. | **Decided** (user, 2026-12-21) |
| uv | Dependency management, virtualenv, lock file | Proposed |
| Docker + Docker Compose | Runs the whole local stack as one project (`compose.yaml`, which includes `compose.langfuse.yaml`) | **Decided**, built in Task 0.3 |
| `pdfsum-app` image (`Dockerfile`: `python:3.12.16-slim` pinned by digest `sha256:d3483490…0c14`, uv 0.11.31, built from `uv.lock`, non-root) | Runs `init-env`, and later migrations and the worker; its `dev` stage runs the `test` service | **Decided**, built in Task 0.3 |
| `postgres:16.16` | The app database | **Decided** |
| `ollama/ollama:0.40.25` | Local LLM server (see below) | **Decided** |
| Langfuse v4.101.0 images (`langfuse`, `langfuse-worker`), `clickhouse-server:26.3.62.3`, `postgres:17.12`, `redis:7.4.12`, `chainguard/minio` (by digest) | Langfuse's services, from its official compose file. Every image is pinned, so a clone next year starts the same stack. | **Decided** |

## LLM: two providers, chosen by `LLM_PROVIDER`

| Tech | Use | Status |
|---|---|---|
| **Anthropic Claude API** (`anthropic` SDK) | **Production.** The summary model is `claude-sonnet-5-5` and the judge model is `claude-opus-5-5`. PDFs are sent natively as `document` blocks (approach A). | Decided (approach A); models proposed |
| **Ollama** (`ollama` Python client) | **Local development.** Free models running on the developer's machine, with no API cost. | **Decided** |
| Local summary model option: `qwen3.8:27b` (q4, about 18 GB) | Reads text and images, with a 256K context. Fits in this machine's 31 GB of RAM but runs slowly, and more slowly still on a CPU. Set it in `.env`; the next `up` pulls it. | Option |
| Local default model: `lfm3-vl:2b-q4_K_M` (LiquidAI LFM3-VL 2B, Q4_K_M, about 1.5 GB, image and text input, 125K-token context) | Fast enough on CPU: on this machine it read 76 and wrote 19 tokens/s, and a 2-page summary took 127 s with correct figures. The default for both summary and judge. Trade-off: a 2B model writes rougher summaries (in a test it added a section to a 2-page document; the Phase 3 format check will hold that). Quality is judged on Claude, because the eval gate counts only Claude runs. The earlier default `bonsai-2:9b` (Q2_0) read 2.7 and wrote 0.38 tokens/s on this CPU, so one summary took tens of minutes or more. | **Decided** (user, 2026-12-24; replaces `bonsai-2:9b`, decided 2026-12-22) |
| Ollama Docker image `ollama/ollama:0.40.25` | The project's own local LLM server inside compose, with models in the `ollama-models` volume. Replaces a host install. 0.30.10 was too old to pull `bonsai-2:9b`, the earlier default model. | **Decided**, built in Task 0.3 |
| Local judge model: same as the summary model | Saves pulling a second large model. | Proposed |

**How the providers differ:**
- **PDF input.** Ollama models can't take a PDF directly. With `LLM_PROVIDER=ollama`, the worker renders each page to an image and sends it with that page's text. It sends fewer pages per request (`OLLAMA_MAX_PAGES_PER_REQUEST`, default 5), so large documents are split more often. Five, because on CPU a 5-page request takes about 3–5 minutes, safely inside the 600 s timeout (10 pages took 5–10 minutes). It also sends one request at a time (`OLLAMA_MAX_CONCURRENCY`, default 1), because one CPU-only Ollama works on one request at a time, and queued requests would time out.
- **Structured output.** Claude uses tool use or structured outputs. Ollama uses its `format` (JSON schema) option. Both are checked against the same schema.
- **Tracing.** Token counts come from each provider's response. Cost is recorded as 0 for Ollama.
- **Quality.** Local models are for building and testing the pipeline. **The evaluation gate always runs on the production provider (Claude).** A local eval run is for information only and can't approve a prompt or model change.

## PDF handling

| Tech | Use | Status |
|---|---|---|
| pypdf | Page count, encrypted/corrupt detection, splitting large PDFs, and text extraction for the numbers check | **In use** (Task 1.6, `src/pdfsum/pdf/tools.py`) |
| pypdfium2 | Rendering pages to images for Ollama (local only). Ships no type stubs, so mypy has a scoped `ignore_missing_imports` for it | **In use** (Task 1.6) |
| Pillow | Turns pages rendered by pypdfium2 into PNG images for Ollama. A runtime dependency: it was dev-only at first, which broke the worker image (found 2026-12-24); `tests/test_dependencies.py` now checks every import in `src/` is a runtime dependency | **In use** |
| cryptography | Needed by pypdf to open AES-encrypted PDFs (every real ASX announcement is AES-encrypted with an empty password). pypdf does not install it itself; without it such files crashed as `unexpected_error`. A runtime dependency; `tests/test_dependencies.py` checks it | **In use** (Task 2.7) |
| httpx | HTTP client used directly by the Ollama adapter for timeout and connection errors, and to build the Ollama HTTP client (per-step timeouts, keep-alive off, the request hook of the per-call time limit; also used by the `ollama` package) | **In use** (Task 2.3) |
| httpx2 | The `anthropic` SDK's own HTTP client (a fork of httpx; it came with the SDK). Declared as a direct dependency since Task 3.5, because the Claude adapter now builds the SDK's HTTP client itself (`httpx2.Timeout`, `httpx2.Limits`) for the per-call time limit. No new package was installed | **In use** (Task 3.5) |

## Data

| Tech | Use | Status |
|---|---|---|
| PostgreSQL 16+ | Documents, summaries, review state, the LLM call trace, evaluation results | Proposed |
| psycopg 3 | PostgreSQL driver. Its `Connection.wait` (with a time limit, 3.3.10 or later) is what gives up on a database that never answers | Proposed |
| SQLAlchemy 2 (Core) | Queries and table definitions | Proposed |
| Alembic | Database migrations | Proposed |

## Application libraries

| Tech | Use | Status |
|---|---|---|
| Pydantic v2 | Summary JSON schema and validation | Proposed |
| pydantic-settings | Configuration from environment variables / `.env` | Proposed |
| Typer | The `pdfsum` command-line tool | Proposed |
| tenacity | Retries with backoff and jitter for LLM calls (3 tries, transient errors only; the SDKs' own retries are off) | Decided |
| PyYAML | Reading the price table (`config/prices.yaml`, Task 2.2) and the `facts.yaml` test cases | Decided |

## Observability

| Tech | Use | Status |
|---|---|---|
| structlog | Structured JSON logs on stdout | Proposed |
| **Langfuse, self-hosted** (Docker Compose) | **Traces**: for each PDF, every step and model call with its prompt, output, tokens, cost, time and scores. **Human review**: annotation queue. **Evaluation**: dataset and experiment runs with pass/fail. Runs on our machine; nothing leaves it. | **Decided** |
| Langfuse Python SDK (built on OpenTelemetry) + Langfuse public API | Sends traces and scores; manages the eval dataset and experiment runs; adds held summaries to the review queue and reads review decisions back | **In use** for traces, check scores, the review queue and review decisions (SDK 5.3.0, Tasks 4.1 and 4.2) the eval dataset (Task 5.3) and experiments, one per `eval run` (Task 5.4) |
| OpenTelemetry (`opentelemetry-api`, `-sdk`, `-exporter-otlp-proto-http`) | What the Langfuse SDK is built on. Used directly for a private provider (so only our spans are sent) and to log failed sends. Model calls use Langfuse's own attributes, not the GenAI conventions. | **In use** (Task 4.1) |

**Langfuse's footprint.** Its official Docker Compose setup runs 7 services: web, worker, AI Gateway, ClickHouse, MinIO (file storage), Redis and its own Postgres. We run six: the AI Gateway is removed, because the app does not use it. That's about 1 GB of images, and Langfuse recommends 16 GB of memory for a machine running it. On this 31 GB machine, Langfuse plus the 18 GB `qwen3.8:27b` model is tight. The default local model is small for that reason: `lfm3-vl:2b-q4_K_M` is about 1.5 GB (the earlier default, `bonsai-2:9b`, was about 6 GB).

**Production.** Langfuse says its Docker Compose setup is for local use and single test machines only. Production needs its Kubernetes (Helm) or cloud-provider setup, which will be decided with production hosting (not yet in scope).

## Quality and testing

| Tech | Use | Status |
|---|---|---|
| pytest | Unit and integration tests. Tests use a faked LLM client; live tests are opt-in. | Proposed |
| Testcontainers (PostgreSQL) | Real Postgres for integration tests | Proposed |
| Ruff | Linting and formatting | Proposed |
| mypy | Type checking | Proposed |
| debugpy | The Python debugger behind VS Code's launch configs (`.vscode/launch.json`); also `python -m debugpy --listen …` for attaching by hand. A dev dependency only | Decided (Task 1.7) |

## Tools

| Tech | Use | Status |
|---|---|---|
| Git | Version control | Decided |
| Dev Containers (VS Code extension; `@devcontainers/cli` for the command line) | Opens the project in the `dev` service of the compose stack (`.devcontainer/devcontainer.json`, the `dev` service in `compose.yaml`) | Decided (user, 2026-12-23); built in Task 1.7 |
| draw.io | Diagrams, saved as editable `.drawio.svg` in `build_docs/diagrams/`. Architecture uses the C4 model (levels 1–3: context, containers, components) | Decided |

## Development environment

**Running the app: in Docker.** The app image (Dockerfile, Python 3.12, built from the lock file, non-root user) runs the worker, the `pdfsum` CLI, the database migration and the Langfuse setup inside compose. Nobody needs Python installed to run the app (2026-12-22 stack design, Task 0.3).

**Developing (writing code, running tests): two options were compared.**

| | uv on the developer's machine | Python inside a Docker dev container |
|---|---|---|
| How it works | uv (a fast Python package manager) installs the exact Python version and the exact library versions from the lock file into a project folder | VS Code or JetBrains opens the project inside a container that already has Python, uv and the tools |
| Same setup for everyone? | Yes: `.python-version` and `uv.lock` pin everything, and uv downloads Python 3.12 itself | Yes, and the operating system is identical too |
| Speed and editor support | Fastest; the editor works natively | A bit slower on Windows (file access across the Docker boundary); the editor runs through the container |
| Tests that start their own Postgres (Testcontainers starts a throwaway Postgres in Docker for each test run) | Work as they are | Need Docker access passed into the container; works, but one more moving part |
| Needs Python on the machine? | uv only; it fetches Python | No, only Docker |

| Choice | Status |
|---|---|
| **uv on the developer's machine**, for quick lint and type checks and for unit tests | Optional alternative (Claude, 2026-12-22). It can't reach the running stack, since no stack service but Langfuse is published |
| A **`test` compose service**, so anyone with only Docker runs the tests, lint and type checks with one command (`docker compose run --rm test`). The same command will run in CI later. Details: [stack design](specs/2026-12-22-self-contained-stack-design.md) §4.1 | **Decided** (user, 2026-12-22); built in Task 0.3 |
| A **dev container** (`.devcontainer/`, a `dev` service in `compose.yaml`, VS Code launch configs): VS Code (Dev Containers extension) opens the project inside the stack's network, to run, test and debug with only Docker and VS Code installed. Chosen over publishing Postgres and Ollama to the host. | **Decided** (user, 2026-12-23); built in Task 1.7 |

The developer's own Python version doesn't matter. For example, this machine has 3.14, and uv reads `.python-version` and uses 3.12.

## Considered and not used

Tools that came up and were turned down, with the reason, so the question isn't reopened without cause. LLM tools fall into two groups. Some help you **build** an LLM app. Others help you **watch and grade** it once it runs. The shared "Lang" in several names is mostly coincidence: Langfuse is an independent project, not part of LangChain.

### Build frameworks: none used

| Tool | What it is | Why not used |
|---|---|---|
| **LangChain** | A library of ready-made pieces for LLM apps: prompt templates, connectors to many models, document loaders and search. | Our pipeline is a short, fixed series of steps. Calling Claude directly with Anthropic's own library is simpler, easier to debug and has no extra layer to keep up to date. |
| **LangGraph** | From the LangChain team. A library for **agents**, apps where the model decides the next step. The work is drawn as a graph of steps, with loops, saved state, pauses for a human, and resuming after a crash. | Our path is always the same: read PDF → summarise → check → save. Our code decides every step, so there is no agent. |
| **Langflow** | A drag-and-drop visual editor for wiring LLM steps together. | We need version-controlled, tested code, not a visual editor. |
| **Microsoft Agent Framework** (.NET and Python) | Microsoft's agent library, the successor to Semantic Kernel and AutoGen (1.0 released April 2026). | Same reason as LangGraph: there is no agent. See ".NET instead of Python" below. |
| **LlamaIndex** | A library for search over your own documents (retrieval). | We send whole documents to the model; we don't search a document store. |

**When an agent framework such as LangGraph would fit.** Use one when the model picks the next step, often over many steps. Typical signs:
- the model chooses which tool to call, looks at the result, and decides whether to call another;
- "try, check, try again" loops;
- memory across many turns;
- a run that pauses for a person's approval and resumes later;
- several agents handing work to each other;
- long jobs that must survive a crash.

Examples are a support agent, a research assistant and a coding agent. For this project it could fit a later **question-answering assistant** over announcements ("What did BHP say about guidance this year?"), which decides what to fetch and read before answering.

### Watch and grade: Langfuse, not LangSmith

| Tool | What it is | Decision |
|---|---|---|
| **Langfuse** | Open source. Traces, scores, review queues, test datasets and prompt management. Works with any framework, or none. | **Used** (user, 2026-12-21). It is free to self-host inside our own Docker Compose, so PDFs and summaries stay on our machines. That fits the self-contained rule in CLAUDE.md. |
| **LangSmith** | The LangChain company's paid platform for the same jobs. | Not used. It is mainly a hosted service, and self-hosting it needs their enterprise plan. |
| Arize Phoenix, Braintrust | Other tools for the same jobs. | Not evaluated in depth. Langfuse already meets every need. |

### .NET instead of Python

Asked 2026-12-22. Python stays, as decided on 2026-12-21. .NET would work, with these gaps:
- **Claude:** Anthropic's official C# library exists. One page of its documentation (the German one) still calls it beta; the English pages don't.
- **Langfuse:** it has no official .NET library. Traces could still be sent through OpenTelemetry, the open standard for sending traces that Langfuse accepts. But scores, the review queue, datasets and experiments would need our own client code or unofficial community packages. Our evaluation and review design depends on those.
- **Agent Framework:** not needed, as explained above. Plain .NET with Anthropic's library would be the .NET route.

A reason to revisit: the team that maintains this system works in .NET.

## Local setup (summary)

Everything runs in one Docker Compose project. You need Docker and nothing else (details in the README).

```powershell
docker compose run --rm init          # once: writes .env with random secrets
docker compose up -d --wait           # start everything; the first run downloads about 1 GB (the model comes with Task 1.7)
docker compose down                   # stop, keep data
docker compose down -v --remove-orphans   # remove everything, including data
docker compose run --rm test          # ruff, mypy and pytest, with only Docker
```

- **Langfuse** opens at `http://localhost:3000` (or `LANGFUSE_WEB_PORT`). Its organisation, `pdf-summaries` project, API keys and admin login are created on first start; `init` prints the admin login once. The `langfuse-setup` service then creates the review queue (`pdfsum langfuse setup`). Give each reviewer a Langfuse login.
- **Ollama** runs in the compose project (`ollama/ollama:0.40.25`, CPU only), and from Task 1.7 `ollama-init` pulls `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` (default `lfm3-vl:2b-q4_K_M`), only when missing. Until then, pull a model by hand with `docker compose exec ollama ollama pull lfm3-vl:2b-q4_K_M`. For a Claude-only setup, set `COMPOSE_PROFILES=` and `LLM_PROVIDER=anthropic` in `.env`.
- **Inside compose** the services reach each other by name: `postgres`, `ollama:11434` and `langfuse-web:3000`.
- Run `pdfsum` commands with `docker compose run --rm <service> pdfsum ...` once the worker service exists (Task 1.7). Daily development uses `uv` on the host (see "Development environment").
