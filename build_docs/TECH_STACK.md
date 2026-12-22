# PDF Summaries: Tech Stack

Every technology the project uses, and why. This is a living document: update it whenever a technology is added, swapped or upgraded.

Last updated: 2026-12-22

**Decided** means agreed with the user. **Proposed** means it's Claude's call and can still change until the plan is approved.

## Runtime and language

| Tech | Use | Status |
|---|---|---|
| Python 3.12+ | All application code. Chosen over Node/TypeScript for its stronger PDF tooling (pypdf, pypdfium2) and evaluation ecosystem. | **Decided** (user, 2026-12-21) |
| uv | Dependency management, virtualenv, lock file | Proposed |
| Docker + Docker Compose | Runs the worker and PostgreSQL, locally and in production | Proposed |

## LLM: two providers, chosen by `LLM_PROVIDER`

| Tech | Use | Status |
|---|---|---|
| **Anthropic Claude API** (`anthropic` SDK) | **Production.** The summary model is `claude-sonnet-5-5` and the judge model is `claude-opus-5-5`. PDFs are sent natively as `document` blocks (approach A). | Decided (approach A); models proposed |
| **Ollama** (`ollama` Python client) | **Local development.** Free models running on the developer's machine, with no API cost. | **Decided** |
| Local summary model: `qwen3.8:27b` (q4, about 18 GB) | Reads text and images, with a 256K context. Fits in this machine's 31 GB of RAM but runs slowly. | Proposed |
| Lighter local option: `bonsai-2:9b` | Faster when you need quick turns while developing; lower quality. **Proposed as the compose default** (CPU-only in Docker), see the 2026-12-22 stack design. | Proposed |
| Ollama Docker image (`ollama/ollama`, pinned tag) | The project's own local LLM server inside compose, with models in a named volume. Replaces a host install. | Proposed (2026-12-22 stack design) |
| Local judge model: same as the summary model | Saves pulling a second large model. | Proposed |

**How the providers differ:**
- **PDF input.** Ollama models can't take a PDF directly. With `LLM_PROVIDER=ollama`, the worker renders each page to an image and sends it with that page's text. It sends fewer pages per request (`OLLAMA_MAX_PAGES_PER_REQUEST`, default 10), so large documents are split more often.
- **Structured output.** Claude uses tool use or structured outputs. Ollama uses its `format` (JSON schema) option. Both are checked against the same schema.
- **Tracing.** Token counts come from each provider's response. Cost is recorded as 0 for Ollama.
- **Quality.** Local models are for building and testing the pipeline. **The evaluation gate always runs on the production provider (Claude).** A local eval run is for information only and can't approve a prompt or model change.

## PDF handling

| Tech | Use | Status |
|---|---|---|
| pypdf | Page count, splitting large PDFs, and text extraction for the numbers check | Proposed |
| pypdfium2 | Rendering pages to images for Ollama (local only) | Proposed |

## Data

| Tech | Use | Status |
|---|---|---|
| PostgreSQL 16+ | Documents, summaries, review state, the LLM call trace, evaluation results | Proposed |
| psycopg 3 | PostgreSQL driver | Proposed |
| SQLAlchemy 2 (Core) | Queries and table definitions | Proposed |
| Alembic | Database migrations | Proposed |

## Application libraries

| Tech | Use | Status |
|---|---|---|
| Pydantic v2 | Summary JSON schema and validation | Proposed |
| pydantic-settings | Configuration from environment variables / `.env` | Proposed |
| Typer | The `pdfsum` command-line tool | Proposed |
| tenacity | Retries with backoff for LLM calls | Proposed |
| PyYAML | Reading the `facts.yaml` test cases | Proposed |

## Observability

| Tech | Use | Status |
|---|---|---|
| structlog | Structured JSON logs on stdout | Proposed |
| **Langfuse, self-hosted** (Docker Compose) | **Traces**: for each PDF, every step and model call with its prompt, output, tokens, cost, time and scores. **Human review**: annotation queue. **Evaluation**: dataset and experiment runs with pass/fail. Runs on our machine; nothing leaves it. | **Decided** |
| Langfuse Python SDK (built on OpenTelemetry) + Langfuse public API | Sends traces and scores; manages the eval dataset and experiment runs; adds held summaries to the review queue and reads review decisions back | Proposed |
| OpenTelemetry GenAI conventions | Span naming, so traces stay portable to other tools | Proposed |

**Langfuse's footprint.** Its official Docker Compose setup runs 7 services: web, worker, AI Gateway, ClickHouse, MinIO (file storage), Redis and its own Postgres. That's about 1 GB of images, and Langfuse recommends 16 GB of memory for a machine running it. On this 31 GB machine, Langfuse plus the 18 GB `qwen3.8:27b` model is tight. Use `bonsai-2:9b` while Langfuse is running, or start Langfuse only when you need to look at traces.

**Production.** Langfuse says its Docker Compose setup is for local use and single test machines only. Production needs its Kubernetes (Helm) or cloud-provider setup, which will be decided with production hosting (not yet in scope).

## Quality and testing

| Tech | Use | Status |
|---|---|---|
| pytest | Unit and integration tests. Tests use a faked LLM client; live tests are opt-in. | Proposed |
| Testcontainers (PostgreSQL) | Real Postgres for integration tests | Proposed |
| Ruff | Linting and formatting | Proposed |
| mypy | Type checking | Proposed |

## Tools

| Tech | Use | Status |
|---|---|---|
| Git | Version control | Decided |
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
| **uv on the developer's machine** as the main way to develop | **Proposed** (Claude, 2026-12-22) |
| A **`test` compose service**, so anyone with only Docker runs the tests, lint and type checks with one command (`docker compose run --rm test`). The same command will run in CI later. Details: [stack design](specs/2026-12-22-self-contained-stack-design.md) §4.1 | **Decided** (user, 2026-12-22); built in Task 0.3 |
| A full **dev container** (`.devcontainer/`) | Optional. Add it if the team standardises on dev containers |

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

> **Being replaced.** The steps below are how Phase 0 was first built. The approved-pending design ([specs/2026-12-22-self-contained-stack-design.md](specs/2026-12-22-self-contained-stack-design.md)) replaces them with `docker compose run --rm init` once, then `docker compose up -d --wait`, `docker compose down`, and `docker compose down -v --remove-orphans`.

```powershell
winget install Ollama.Ollama
ollama pull qwen3.8:27b
ollama pull bonsai-2:9b   # lighter; use it while Langfuse is running
```

Start Langfuse (once; it keeps running in Docker). Its compose file is kept in this repo as `docker-compose.langfuse.yml`, copied from Langfuse's official one (pinned to v4.101.0). Its secrets live in `.env.langfuse` (git-ignored; copy `.env.langfuse.example` and fill in random values):

```powershell
docker compose -f docker-compose.langfuse.yml --env-file .env.langfuse up -d
```

Open http://localhost:3000 (or the port set by `LANGFUSE_WEB_PORT` in `.env.langfuse`), sign up (the first user becomes the admin), create a project and copy its API keys into `.env` (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`). Then run `pdfsum langfuse setup` once to create the review queue and its `review_decision` score. Give each reviewer a Langfuse login.

Then, in `.env`, set `LLM_PROVIDER=ollama`, and run `docker compose up`. The worker reaches Ollama at `OLLAMA_BASE_URL` (default `http://host.docker.internal:11434`) and Langfuse at `LANGFUSE_HOST` (default `http://host.docker.internal:3000`). When running `pdfsum` or `scripts/check_local.py` directly on the host, set both to `localhost` addresses in `.env` instead.

Check everything is up with `uv run python scripts/check_local.py` (Postgres, Ollama and the model, Langfuse health, Langfuse keys).
