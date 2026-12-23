# Session State

Read this first when starting a new session. It records where the work with the user stands, what has been decided, and what comes next.

Last updated: 2026-12-24

## Where we are

- Stage: **Build, Phase 1** (see `STATUS.md`). Branch `feature/v1-pipeline`, run subagent-driven with a gate after each phase.
- Design approved 2026-12-21; plan `plans/2026-12-21-pdf-summaries-plan.md` approved 2026-12-21; self-contained stack design `specs/2026-12-22-self-contained-stack-design.md` approved 2026-12-22.
- Tasks 0.1–0.3 are done and reviewed clean. Task 0.3 fix round 1 is d7b2496. **Gate 0 approved by the user (2026-12-23).** Phase 1 (file pipeline) is built: Tasks 1.1–1.7 are done and reviewed clean. **Gate 1 is waiting for the user.**
- The SDD ledger is `.superpowers/sdd/2026-12-21-pdf-summaries-plan/progress.md` (git-ignored). On resume, read it and `git log`.
- The user is new to building LLM systems: explain LLM ideas plainly.

## Next step

1. **Gate 1 is waiting for the user.** All Phase 1 tasks (1.1–1.7) are done and reviewed clean.
2. Open questions for the user, asked one at a time:
   - (a) Clean bring-up: approved by the user and done (2026-12-24).
   - (b) The user changes `LLM_PROVIDER` in their own `.env` from `ollama` to `fake` until Task 2.5.
   - (c) Answered by the user (2026-12-24): every encrypted PDF keeps failing, including those locked only against copying or printing.
   - (d) Answered by the user (2026-12-24): fake summaries are held back (`pending_review`, never published). Built in Task 1.7b (ea69dc0), reviewed clean.
   - (e) Answered by the user (2026-12-24): yes, shorten it. Task 1.7d merges `dev` into `compose.yaml`; the command becomes `docker compose --profile "*" down -v --remove-orphans`.
3. Bring-up, demo drops, Tasks 1.7b and 1.7c are done. **Gate 1 is ready.** Still to do: the user edits `.env` (`LLM_PROVIDER=fake`; `INPUT_DIR`, `PROCESSED_DIR`, `FAILED_DIR` to `./data/...`), presses F5 in VS Code (step 9), and approves Gate 1 once Task 1.7d is done.
4. Wait for the user's approval of Gate 1 before Phase 2.

## Decided by the user

- **The PDF folders sit under one parent folder:** `data/input`, `data/processed`, `data/failed`. Requested by the user 2026-12-24. Claude's call: the parent is `data/` by default and its host location is configurable (`PDF_DATA_DIR`). Task 1.7c.

- **Fake (stand-in) summaries are never published:** they are saved as `pending_review` with the reason `fake_summary`. Decided by the user 2026-12-24.

- **Every encrypted PDF fails** (`encrypted`), including those locked only against copying or printing (empty user password). Decided by the user 2026-12-24 (R14).

- PDFs are picked up from an `input` folder.
- Each PDF is a DB row holding its path, status (success, failed, ...) and summary.
- On success the PDF moves to `processed`.
- No UI. A read-only API comes **later** and is not in v1.
- The PDFs are ASX company announcements, often long.
- Approach **A**: native PDF to Claude, splitting only documents too large for one request.
- Tracing and evaluations are in v1.
- **Flagged summaries are held back** until a person approves them (design §6.11). Answered 2026-12-21.
- **The website looks summaries up by the ASX announcement ID**, stored as the `asx_announcement_id` column, unique. Answered 2026-12-21.
- **The announcement ID is in the PDF's filename.** Answered 2026-12-21. Designer's calls: the default pattern (`ASX_ID_PATTERN`) is an 8-digit run not touching other digits, `(?<!\d)(\d{8})(?!\d)`; two different 8-digit runs fail as `ambiguous_announcement_id` (plan decision, built in Task 1.3); a file with no ID goes to `failed/`; the same ID with different content goes to `failed/` as a conflict.
- **Low volume; a few minutes per summary is fine.** One worker, one document at a time. Answered 2026-12-21.
- **Summary length scales with the document.** Up to 20 pages: headline, 3–6 points and key figures. Over 20 pages: the same, plus 3–7 sections of 2–5 points (design §6.3). Answered 2026-12-21.
- The test set's "must include" facts are **drafted by the model**, then checked by a person.
- Build docs live in `build_docs/` (specs in `specs/`, plans in `plans/`).
- `STATUS.md` and this `STATE.md` must be kept current.
- **Local development uses Ollama with free models**; production uses Claude. Answered 2026-12-21. Claude's calls: local model `qwen3.8:27b` (fits this machine's 31 GB RAM but is slow) or `bonsai-2:9b` (faster, lower quality); pages are sent to Ollama as images plus text, at most 10 per request; the eval gate counts only on Claude.
- A living `TECH_STACK.md` lists all technology; keep it current.
- **Language: Python**, chosen over Node/TypeScript after a pros-and-cons comparison. Answered 2026-12-21.
- **Langfuse for viewing traces and logs** (no longer optional). Answered 2026-12-21. **Self-hosted** (answered 2026-12-21). Docs, `.env.example` and the diagram are updated. Note: Langfuse's compose stack is 7 services and it recommends 16 GB of memory; it's tight next to the 18 GB local model, so use `bonsai-2:9b` while it runs. Production Langfuse hosting (Helm or cloud) is to be decided with production hosting.
- **Asked: how evaluation runs.** Explained the flow and proposed sending eval results to Langfuse as well (dataset plus experiment runs). **User said yes (2026-12-21):** the test set is mirrored as a Langfuse dataset, each `eval run` is a Langfuse experiment, and production check and judge scores go on traces. Pass/fail stays in our code and Postgres. Written into design §6.4, ARCHITECTURE §5 and §7, and TECH_STACK.
- **Human review moves to a Langfuse annotation queue; eval pass/fail is shown in Langfuse but decided in code** (user said yes, 2026-12-21). Decisions sync to Postgres every 60s; the CLI is a backup. Design §6.4 and §6.5, ARCHITECTURE, TECH_STACK, `.env.example` and both diagrams are updated.
- **`TRACING_AND_EVALUATIONS.md` created** at the user's request, holding the detailed proposal. New details in it that are Claude's proposals and not yet confirmed:
  - `must_not_include` traps in `facts.yaml`;
  - `pdfsum eval accept` to set the baseline;
  - tolerances against the baseline (0.1, coverage 0.02);
  - scanned PDFs always judged;
  - monthly eval runs and judge calibration against human decisions;
  - attaching the PDF to the trace as Langfuse media (to verify);
  - `config/` files for thresholds, the tone deny-list and prices.
  It is linked from the design (§6.4, §6.5), ARCHITECTURE §5 and CLAUDE.md.
- Architecture lives in a separate, living `ARCHITECTURE.md`, also kept current; dated design docs hold the why and the behaviour. Diagrams are draw.io SVGs in `diagrams/`, never text sketches.

- **Run-once jobs move to Task 1.7** (user chose option A, 2026-12-22): `migrate` and `ollama-init` arrive with the worker, which waits for both. Reason: `docker compose up --wait` fails when a run-once job has already finished unless a long-running service waits for it; any stand-in for the worker would be a workaround. Gate 0 has no model download and no migration (none exist yet).

- **Development happens in a dev container** (user chose option C, 2026-12-23): VS Code opens the project inside the stack's network to run, test and debug. Only Docker Desktop and VS Code (Dev Containers extension) are needed. It's built in Task 1.7 with the worker, and Gate 1 shows a breakpoint hit in the worker. Chosen over publishing Postgres and Ollama to the host. Host uv stays optional, for quick checks.

## Proposed by Claude, not objected to (confirm if in doubt)

- Stack: Python, PostgreSQL, a Docker worker polling every 30s, live processing (not batch).
- A `failed/` folder; the statuses pending/processing/success/failed/duplicate; SHA-256 dedupe.
- Summary format: headline, 3–6 key points and key figures, as JSON with Markdown rendered from it.
- Models: Sonnet 5.5 for summaries, Opus 5.5 as the judge.
- See design §9 for the smaller calls made by the designer.

## Log

- 2026-12-21: Installed the superpowers plugin. Brainstormed requirements, chose approach A, added tracing and evals, wrote the design, ran the builder check, moved docs to `build_docs/`, and created `CLAUDE.md`, `STATUS.md` and `STATE.md`. Added the user's working norms to `CLAUDE.md`: plain and short writing, one question at a time, confirm before destructive actions, keep locked decisions, no secrets in git. Added `.gitignore` (ignores `.env`, Python build files, the runtime folders and eval PDFs) and `.env.example` (all keys from design §6.8 plus `EVAL_DATASET_DIR`). Made the first commit on `main`. Asked the 4 open questions one at a time; all are answered. Added editable draw.io diagrams: `diagrams/architecture.drawio.svg` and `diagrams/process-flow.drawio.svg`. Linked both diagrams into the design: architecture in §6.0; the process flow in §6.1, replacing the old text sketch. Then, at the user's request, **split the architecture out** into the living `ARCHITECTURE.md`: components, stack, data model and statuses, tracing, config, operation, interfaces, key decisions and both diagrams. The design doc now holds the why and the behaviour only, renumbered to §6.1 flow, §6.2 summarisation, §6.3 errors, §6.4 evaluation, §6.5 review. `CLAUDE.md` now requires `ARCHITECTURE.md` to be kept current. Added Ollama for local development (design §3, §5, §6.2 and §6.4; ARCHITECTURE §2, §3, §6 and §9; the diagram; `.env.example`) and created `TECH_STACK.md`. Ollama is not installed on this machine yet. Added self-hosted Langfuse for traces, human review (annotation queue) and eval results, and created `TRACING_AND_EVALUATIONS.md`. Confirmed Python over Node. **Second commit** holds all of this. The design is still waiting for the user's approval.
- 2026-12-22: At the user's request, redrew `diagrams/process-flow.drawio.svg`: a key explaining trace, span, generation and score; a dashed box for the `summarise-document` trace; a tag on each step saying what it sends to Langfuse; the programmatic checks (format, numbers, tone), the LLM judge and the human judge each in their own colour. It also corrects the old diagram, which showed the judge on every published summary; it now runs only on the 5% sample (plus scanned documents). Added "§0 The ideas in plain words" to TRACING_AND_EVALUATIONS.md and pointers in ARCHITECTURE.md and design §6.1. The user said they have not built an LLM solution before, so LLM ideas are to be explained plainly. The self-contained stack design still awaits approval.
- 2026-12-22: Score catalogue (TRACING_AND_EVALUATIONS.md §5) now names the checker type for each score (programmatic check, LLM judge, human judge), matching §0 and the diagram.
- 2026-12-22: At the user's request, added a "How to read the diagram" text under every copy of the process-flow diagram (ARCHITECTURE §1, TRACING_AND_EVALUATIONS §0, design §6.1): shapes and colours, the Langfuse terms, and a step-by-step walk-through, so the diagram can be understood from the text alone. Keep the three copies the same when the diagram changes.
- 2026-12-22: The user found the architecture overview too detailed and asked for C4 diagrams. Replaced `diagrams/architecture.drawio.svg` with three C4 diagrams: `c4-1-context`, `c4-2-containers` and `c4-3-components` (the pdfsum app). ARCHITECTURE §1 is now 1.1–1.3 (one per C4 level, each with "How to read the diagram") and 1.4 (process flow). Level 2 shows the self-contained compose stack, noted as awaiting approval. CLAUDE.md and TECH_STACK now say architecture diagrams follow C4. The user passed over the question on .NET vs Python; Python stays.
- 2026-12-22: Answered the user's questions on LangChain, LangGraph, LangSmith, Langfuse and the other LLM tools, and on when LangGraph fits. At their request, recorded the answers in TECH_STACK.md under "Considered and not used", together with the .NET vs Python answer.
- 2026-12-22: Added to TRACING_AND_EVALUATIONS.md §3 a side-by-side table of Layers 1–3 and human review (when each runs, what it checks, which checkers it uses), after the user asked whether Layer 3 was one of the three checker types.
- 2026-12-22: The user asked whether to run Python in Docker for development as well. Recorded in TECH_STACK.md "Development environment": the app already runs in Docker; for development, Claude proposed uv on the host, plus a `test` compose service (`docker compose run --rm test`), with an optional dev container. **Resolved:** the user said to add it (see the next entry).
- 2026-12-22: User decided: add the `test` compose service. Added to the stack design (§4.1 table and notes, §6, designer's call 5: the Docker socket is mounted only in this opt-in service, so Testcontainers runs unchanged), to plan Task 0.3 (Dockerfile `dev` stage, the `test` service, a new test `test_only_test_service_mounts_docker_socket`, bring-up step 5, README) and to Gate 0. TECH_STACK marks it Decided. The stack design still awaits the user's approval before Task 0.3 is redone.
- 2026-12-22: User approved the self-contained stack design ("design approved, redo task 0.3"). Task 0.3 redo started.
- 2026-12-22: **Task 0.3 redone** (commit `self-contained compose stack with generated secrets`). One Compose project `pdfsum`: `postgres`, `migrate`, `ollama` + `ollama-init` (profile `ollama`, image `ollama/ollama:0.40.25`), `init`, `test`, and Langfuse v4.101.0 in `compose.langfuse.yaml` (six services; AI Gateway dropped; every edit marked `# pdfsum:`). New: `Dockerfile` (stages `runtime`, `dev`), `.dockerignore`, `pdfsum init-env`, README with the three commands. Old files removed: `docker-compose.yml`, `docker-compose.langfuse.yml`, `.env.langfuse.example`, `scripts/check_local.py`. Designer's calls inside the task: compose-only keys sit below a marker line in `.env.example`; the Postgres password exists only as `POSTGRES_PASSWORD` (Compose builds `DATABASE_URL`); the Langfuse project keys exist only as `LANGFUSE_PUBLIC_KEY`/`LANGFUSE_SECRET_KEY`; the default `DATABASE_URL` has host `postgres` and no password; Langfuse's web port is the only published port. The old Phase 0 containers and volumes (projects `langfuse` and `pdf-summaries`) were removed with the user's approval; nothing else was touched. Local `.env` sets `LANGFUSE_WEB_PORT=3001` because port 3000 is used by another program here (git-ignored).
- 2026-12-22: Task 0.3 redo implemented (commit 558a4ea): the stack comes up from clean, data survives down/up, 18 tests pass on the host and in `docker compose run --rm test`. Open concern under review: `up --wait` treats the one-shot `migrate` job as a failure unless a service depends on it, and the interim fix (`ollama` depends on `migrate`) may be a workaround. Review running; then Gate 0.
- 2026-12-22: Task 0.3 redo review: needs fixes. Main finding: Docker Compose `up --wait` fails whenever a run-once job (`migrate`, `ollama-init`) has already exited by the time it checks, even with success; it only passes if the job is still running (Claude reproduced this on a throwaway project). It is reliable only when a long-running service waits for the job, and the worker is that service, arriving in Task 1.7. The implementer's interim (`ollama` waits for `migrate`) is a workaround. **Asked the user:** move `migrate` and `ollama-init` to Task 1.7 with the worker (Claude's recommendation)? Other fixes (offline model check, Linux `init` file ownership, pinned Python base image, ARCHITECTURE §9, minors) go to the implementer in fix round 1 after the answer.

- 2026-12-22: User chose A: move `migrate` and `ollama-init` to Task 1.7 with the worker. Fix round 1 for Task 0.3 dispatched with all review findings. STATE "Where we are" and "Next step" rewritten (they were stale).
- 2026-12-22: Task 0.3 fix round 1 (d7b2496): `migrate` and `ollama-init` moved to the Task 1.7 plan text, the offline model check, `init` writing `.env` atomically with mode 0600 and owned by the folder owner, the Python base pinned by digest, Langfuse bound to 127.0.0.1, ARCHITECTURE §7 and §9 updated. Re-review: all addressed. Claude verified it from clean: `down -v`; `up -d --wait` exit 0 with Ollama on and off; all services healthy; Langfuse health 200 and the "pdf-summaries" project present; data kept across down/up; host and `docker compose run --rm test` both 20 passed, 2 skipped; ruff and mypy clean. Gate 0 shown to the user.
- 2026-12-23: The user asked for an overview of the files, then whether the layout is standard. Claude proposed a git-ignored `data/` folder for the PDFs, with prompts and rules moved inside the package; the user passed over that question, so it is not decided. The user then asked how to run and debug locally. Claude found that host debugging can't reach the stack (only Langfuse is published) and gave options A (publish ports), B (attach to the container) and C (dev container). **User chose C, added to Task 1.7** (plan, TECH_STACK, stack design updated). Gate 0 approval is still pending.
- 2026-12-23: **Gate 0 approved by the user.** Phase 1 started with Task 1.1.
- 2026-12-23: Task 1.1 (database schema and first migration) built in 2be36a2 and reviewed: the code is approved; a docs fix (list every index in ARCHITECTURE §4) is with the implementer.
- 2026-12-23: Task 1.1 complete (1731e23..01ab8d9): four tables, the first migration, ARCHITECTURE §4 lists every index. Task 1.2 (file helpers) started.
- 2026-12-23: Task 1.2 complete (4d01d7f..0498935): file hashing, the stability check (top level only, hidden and lock names skipped) and a no-overwrite move that survives a crash and works without hard links. Docs updated in all three copies of the process-flow text. Task 1.3 (announcement ID parsing) started.
- 2026-12-23: Task 1.3 complete (96ff1e6..a54b877): announcement ID parsing (ASCII digits only; two different IDs fail as ambiguous); settings reject an invalid ID pattern at startup. Task 1.4 (register) started.
- 2026-12-23: Task 1.4 complete (5bed733..ea8aa19): register gives every file a row (new, duplicate, retry, or failed for no, ambiguous or conflicting ID), skips paths it already knows, prefers the success row for duplicates, and locks per content hash so two workers cannot both process the same bytes. Task 1.7 plan now lists every crash window the startup reconcile must repair. Task 1.5 (claim and lifecycle) started.
- 2026-12-23: Task 1.5 complete (710ce64..35a6904): claim one document at a time (`SKIP LOCKED`), a fencing token so a slow worker cannot overwrite a reclaimed document, `lock_expired` failure after the attempt cap, guarded success and failure transitions, a claim index (migration 0002). Task 1.6 (PDF tools) started.
- 2026-12-23: Task 1.6 complete (28a7312..8c2b45d): PDF tools (page count, text, split, extract, render); only real PDF damage counts as corrupt, file-access errors propagate so they can be retried. Open question for Gate 1: should PDFs encrypted only against copying or printing (no password needed to open) be accepted? Today every encrypted PDF fails, as the design says. Task 1.7 (worker, reconcile, compose jobs, dev container) started.
- 2026-12-23: Task 1.7 built (8b1561a..986e9d4): worker loop, startup reconcile, `migrate`/`ollama-init`/`worker` services, dev container. Under review. Known open points: the clean `down -v` start needs the user's OK (it deletes the stack's data); `.env` has `LLM_PROVIDER=ollama`, which the Phase 1 worker refuses.
- 2026-12-23: Task 1.7 review: needs fixes (fix round 1 running). Claude's rulings: the default `LLM_PROVIDER` is `fake` until Task 2.5, plus a worker healthcheck so `up --wait` is honest (R16); `init` records the project folder's owner as `APP_UID`/`APP_GID` and the worker runs as that user, so the PDF folders work on Linux (R15); `dev-venv` is declared in `compose.yaml` so one `down -v` removes everything; reconcile treats an identical finished copy as a completed move. **For the user at Gate 1:** change `LLM_PROVIDER` in their `.env` to `fake`; the clean bring-up (`down -v`, which deletes the stack data) needs their OK; whether to accept PDFs encrypted only against copying or printing; fake summaries currently count as published.
- 2026-12-23: Task 1.7 is complete (8b1561a..1a28bbf, two fix rounds, review clean). Ruling R17: an identical leftover copy is removed only at startup, with a ctime guard; a re-drop gets a `duplicate` row. Claude checked the running stack: 197 tests pass on the host and in `test`; the worker is healthy as uid 10001 with 0 restarts; a new drop (`CBA_02790001.pdf`) went to `success` and `processed/` within a minute. The local-stack diagram now shows `test` and `dev`, and has a "How to read" text. Gate 1 is ready; it is waiting on the user's OK for the clean bring-up.
- 2026-12-24: The user approved the clean bring-up and Claude ran it. `down -v` (both files, every profile) left no pdfsum containers, volumes or network, and `processed/` and `failed/` were emptied. `LLM_PROVIDER=fake up -d --wait`: rc 0 in 176 s; the model downloaded again; `migrate` and `ollama-init` exited 0; the worker was healthy as 10001:10001 with 0 restarts; Langfuse returned 200 with the project `pdf-summaries`. A restart pulled nothing, and the no-profile start had rc 0 with no ollama. Demo drops: `BHP_02791234.pdf` success (2 pages, published, fake); the renamed copy a duplicate; `report.pdf` no_announcement_id; `BHP_20261221_02791234.pdf` ambiguous_announcement_id; `RIO_02795555.pdf` encrypted; `WES_02796666.pdf` corrupt. Every file was moved and `input/` is empty.
- 2026-12-24: The user decided that every encrypted PDF keeps failing, including copy- or print-locked ones (R14 closed). The current code already does this.
- 2026-12-24: The user decided to hold back fake summaries (never published). This is a small follow-up, Task 1.7b, built subagent-driven.
- 2026-12-24: The user asked for the PDF folders to sit under a parent folder. Claude ruled `data/` (configurable with `PDF_DATA_DIR`) and added it as Task 1.7c, built after 1.7b by the same implementer.
- 2026-12-24: Tasks 1.7b (fake summaries are held back) and 1.7c (PDF folders under `data/`, `PDF_DATA_DIR`) are done and reviewed clean (ae907fe..f07bac6). The diagrams and reading texts show `data/` (cfb6997). Claude checked: 204 passed, 6 skipped; the worker is healthy with mounts `data/input`, `data/processed` and `data/failed`; a new drop was saved `pending_review` and not published. The older BHP demo row, made before the change, is still marked published. **Gate 1 is ready.**
- 2026-12-24: The user chose the shorter remove-everything command. Task 1.7d was dispatched to merge `compose.dev.yaml` into `compose.yaml`.
