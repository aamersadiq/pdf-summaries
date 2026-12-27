# PDF Summaries

## ⚠️ Keep STATE, STATUS and all living docs current at all costs

- **At the start of every session:** read `build_docs/STATE.md` and `build_docs/STATUS.md` before doing anything else, and resume from STATE's "Next step". Read `docs/ARCHITECTURE.md` before changing anything about how the system is built.
- **`build_docs/STATUS.md`:** the build stage (Spec → Plan → Build → Test → Release). Update it the moment the stage changes or a stage's state changes.
- **`build_docs/STATE.md`:** where our interaction stands. It records what the user decided, what Claude proposed, open questions, the next step, and a dated log.
- **When to update STATE.md:**
  - after every user decision or answer;
  - after every completed step (a doc written, a task done, a commit);
  - before ending a turn in which anything changed.
- **`docs/TRACING_AND_EVALUATIONS.md`:** update it in the same change as anything that alters traces, checks, judge prompts, scores, thresholds or the review flow.
- **`docs/TECH_STACK.md`:** every technology in use and why. Update it in the same change that adds, swaps or upgrades a library, tool, service or model.
- **`docs/ARCHITECTURE.md`:** how the system is built *right now* (components, stack, data model, config, interfaces, diagrams). Update it, and the diagrams in `build_docs/diagrams/`, in the same change as anything that alters the system: a new component, table, column, setting or interface. Code and ARCHITECTURE.md must never disagree.
- **`docs/LANGFUSE.md`:** the guide to Langfuse for new users: what we use, what else it offers, the web pages, the commands and the API. Update it in the same change that starts or stops using a Langfuse feature or API call, or upgrades Langfuse.
- **`docs/PYTHON_GUIDE.md`:** explains the code to someone new to Python. Update it in the same change that adds, removes or renames a module or a command, or changes how the app starts.
- **`docs/AWS_DEPLOYMENT.md`:** the proposed AWS resources and their cost. Update it when a decision on hosting is made, or when the app needs a new service, store or secret.
- **`docs/GOVERNANCE.md`:** the rules for responsibility, approval, corrections, spending, access and data (a draft until the user approves it). Update it when the user decides a rule, or when a change to the app alters what is "In place" or "Not built".
- **Update `Last updated` in every living doc you touch.**
- Assume the session can end at any moment. If STATE.md isn't current, the next session starts blind. This rule takes priority over finishing the current step quickly.

## ⚠️ Engineering standards (enterprise grade, no shortcuts)

- **Build an enterprise-grade solution.** Follow the established best practices of the language and tools in use (for Python: typed code, a src layout, pinned dependencies, structured logging, tests, linting and type checks). No quick fixes or workarounds presented as solutions.
- **Self-contained.** The solution never depends on another project's containers, images, volumes, ports, services or files on this machine. If something it needs is missing, it brings its own.
- **Everything runs in Docker Compose.** Anyone with Docker can bring up the whole app, with every dependency it needs (database, local LLM, Langfuse, the worker), with **one command**, and remove all of it, including its data, with **one command**. Both commands are documented in the README.
- **No manual setup steps** beyond copying `.env.example` to `.env` (or one documented init command). Models, accounts, keys and schema are provisioned automatically.
- **Avoid host-port clashes:** services talk over the compose network. Publish only the ports a person needs, and make each published port configurable.
- If a requirement can only be met with a workaround, stop and raise it with the user instead of shipping the workaround.

A back-end pipeline that summarises ASX company announcement PDFs with Claude.

PDFs dropped into `input/` are summarised and recorded in a PostgreSQL table (path, status, summary). Each PDF is then moved to `processed/` on success or to `failed/` on failure. A website will later read the summaries through a read-only API; that API is **not** part of v1. There is no UI.

## Status

See `build_docs/STATUS.md` (stage) and `build_docs/STATE.md` (where we are, next step). The code is in `src/pdfsum/`.

## Documentation location

The docs about how the app works and runs live in `docs/` (user decision, 2026-12-26). All other build documentation goes under `build_docs/`:
- `docs/ARCHITECTURE.md`: a living doc describing how the whole system is built now.
- `docs/TECH_STACK.md`: a living list of every technology in use, marked decided or proposed.
- `docs/TRACING_AND_EVALUATIONS.md`: a living doc covering tracing, Langfuse, the evaluation layers and gate, the score catalogue and human review.
- `docs/LANGFUSE.md`: a guide to Langfuse for new users: what we use and what else it offers.
- `docs/PYTHON_GUIDE.md`: the code explained for people new to Python.
- `docs/GOVERNANCE.md`: the governance rules (draft, not approved yet).
- `docs/AWS_DEPLOYMENT.md`: the AWS resources proposed for running it (not approved yet).
- `build_docs/diagrams/`: editable draw.io SVGs (`*.drawio.svg`). Use these for diagrams, never text sketches. Architecture diagrams follow the C4 model (level 1 context, level 2 containers, level 3 components). Put a plain "How to read the diagram" text under each diagram, so it can be understood from the text alone. Update that text (every copy) in the same change as the diagram.
- Specs and designs (dated, one per piece of work; the why and the agreed behaviour): `build_docs/specs/YYYY-MM-DD-<topic>-design.md`. They link to ARCHITECTURE.md rather than repeating structure.
- Implementation plans: `build_docs/plans/YYYY-MM-DD-<topic>-plan.md`

This overrides any skill's default location, such as superpowers' `docs/superpowers/...`.

## Key decisions (details in ARCHITECTURE.md and the design)

- **Approach A:** send PDFs to Claude natively (text and page images). Only documents too large for one request are split into sections, and the section summaries are then combined.
- **Stack (full list in TECH_STACK.md):** **Python 3.12+ (decided)**, PostgreSQL 16+, Alembic migrations, and one worker in Docker that polls `input/` every 30s. It never relies on filesystem change events.
- **LLM providers:** Claude (`anthropic` SDK) in production. **Ollama with free models for local development** (`LLM_PROVIDER=ollama`); pages go in as images plus text. The evaluation gate only counts on Claude.
- **Statuses:** `pending` → `processing` → `success` | `failed`, plus `duplicate`. Duplicates are detected by SHA-256 of the file content.
- **Structured output:** the model returns JSON (headline, type, key points, key figures with page numbers). Code renders the Markdown version from it.
- **Tracing:** one `llm_calls` row per model call (tokens, cost, latency, errors) in Postgres, which is the source of truth, plus structured JSON logs. Traces are viewed in **self-hosted Langfuse**, sent through its OpenTelemetry-based SDK. A Langfuse outage never fails a document.
- **Evaluation:**
  - Automatic checks on every summary: format, numbers found in the source, and tone.
  - A model judge grades a 5% sample.
  - An offline test set of 30–50 announcements, with "must include" facts drafted by the model and then checked by a person. It gates every prompt or model change.
- Model names, prompt version, folders and limits are configuration (env vars), never hard-coded.

## Non-negotiables

- Never put a figure or fact in a summary that isn't in the source document.
- No opinion, advice or promotional tone in summaries.
- No file may silently disappear or silently stay unprocessed.
- Every summary must be traceable: record its model, prompt version and timestamp.
- Prompts live in versioned files (`prompts/summarise_vN.md`). Any change to a prompt or model must pass `pdfsum eval run`.

## Working norms

- **Write like a human, and keep it short.** Use plain words and avoid jargon, in replies and in docs.
  If a technical term is needed, explain it in a few words the first time.
- **Ask one question at a time.** Wait for the answer before asking the next.
- Confirm before destructive or hard-to-reverse actions.
- Keep the locked decisions (STATE.md, "Decided by the user") unless the user explicitly revisits them.
- Never commit secrets; `.env` is git-ignored, `.env.example` documents the keys.

## Conventions

- Secrets (`ANTHROPIC_API_KEY`, `DATABASE_URL`) come from the environment only. Never commit them.
- When developing locally, use Ollama (`LLM_PROVIDER=ollama`), not the paid Claude API, unless the user asks otherwise.
- Unit tests use a faked LLM client. Live tests (Ollama or Claude) are opt-in.
- Eval PDFs live outside git (`EVAL_DATASET_DIR`). Only `facts.yaml` files and the manifest are committed under `evals/`.
