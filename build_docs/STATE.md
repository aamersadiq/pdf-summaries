# Session State

Read this first when starting a new session. It records where the work with the user stands, what has been decided, and what comes next.

Last updated: 2026-12-22

## Where we are

- Stage: **Spec** (see `STATUS.md`).
- The design is drafted at `specs/2026-12-21-pdf-summaries-design.md` and reviewed by a builder check. It is **not yet approved** by the user.
- No code and no plan yet. Two commits on `main`: the first set-up, then the answers, diagrams and living docs (ARCHITECTURE, TECH_STACK, TRACING_AND_EVALUATIONS).

## Next step

1. Get the user's answers to the 4 open questions in design §8:
   1. ~~Flagged summaries~~: answered, hold them back.
   2. ~~Lookup key~~: answered, the ASX announcement ID, read from the filename.
   3. ~~Volume~~: answered, low volume and minutes are OK.
   4. ~~Summary length~~: answered, **longer summaries for long documents** (option b, confirmed after an earlier "same shape" answer).
   All 4 questions are answered. **The design was approved by the user on 2026-12-21.** The plan is written: `plans/2026-12-21-pdf-summaries-plan.md`, with 7 phases, 22 tasks and a gate after each phase. The user chose **subagent-driven** (2026-12-21). The build is running on branch `feature/v1-pipeline`: a fresh agent per task, a review per task, and a stop at each gate for the user's approval. The ledger is at `.superpowers/sdd/2026-12-21-pdf-summaries-plan/progress.md` (git-ignored); on resume, read it and `git log`. **Done:** Tasks 0.1–0.3 (skeleton/settings, Postgres + Alembic, Langfuse compose + `scripts/check_local.py`). **Gate 0 was not approved (2026-12-22).** Reusing another project's Ollama was rejected as a hack. New standards are in CLAUDE.md ("Engineering standards"): enterprise grade, self-contained, everything in one Docker Compose, one command up and one down, no manual setup. **Now:** Claude proposes the self-contained compose design for the user's approval; then the plan's Phase 0 (and the Dockerfile task) is amended and Task 0.3 redone. Nothing of another project's is used or changed.
   Plan decision to flag: a filename with two different 8-digit numbers fails as `ambiguous_announcement_id` (the design and ARCHITECTURE get updated in Task 1.3). Nothing is committed since `50e579d`. Summary length: fixed (headline, 3–6 points, key figures) or scaled to the document?
2. Update the design with the answers, then ask the user to approve it.
3. Once it's approved, write the implementation plan in `plans/` (superpowers:writing-plans), then the tasks.

The user passed over these questions once without answering. Raise them again only as the step needed to finish the spec, not as a repeat nag.

## Decided by the user

- PDFs are picked up from an `input` folder.
- Each PDF is a DB row holding its path, status (success, failed, ...) and summary.
- On success the PDF moves to `processed`.
- No UI. A read-only API comes **later** and is not in v1.
- The PDFs are ASX company announcements, often long.
- Approach **A**: native PDF to Claude, splitting only documents too large for one request.
- Tracing and evaluations are in v1.
- **Flagged summaries are held back** until a person approves them (design §6.11). Answered 2026-12-21.
- **The website looks summaries up by the ASX announcement ID**, stored as the `asx_announcement_id` column, unique. Answered 2026-12-21.
- **The announcement ID is in the PDF's filename.** Answered 2026-12-21. Designer's calls: the default pattern is the first 8 digits (`ASX_ID_PATTERN`); a file with no ID goes to `failed/`; the same ID with different content goes to `failed/` as a conflict.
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

## Proposed by Claude, not objected to (confirm if in doubt)

- Stack: Python, PostgreSQL, a Docker worker polling every 30s, live processing (not batch).
- A `failed/` folder; the statuses pending/processing/success/failed/duplicate; SHA-256 dedupe.
- Summary format: headline, 3–6 key points and key figures, as JSON with Markdown rendered from it.
- Models: Sonnet 5.5 for summaries, Opus 5.5 as the judge.
- See design §9 for the smaller calls made by the designer.

## Log

- 2026-12-21: Installed the superpowers plugin. Brainstormed requirements, chose approach A, added tracing and evals, wrote the design, ran the builder check, moved docs to `build_docs/`, and created `CLAUDE.md`, `STATUS.md` and `STATE.md`. Added the user's working norms to `CLAUDE.md`: plain and short writing, one question at a time, confirm before destructive actions, keep locked decisions, no secrets in git. Added `.gitignore` (ignores `.env`, Python build files, the runtime folders and eval PDFs) and `.env.example` (all keys from design §6.8 plus `EVAL_DATASET_DIR`). Made the first commit on `main`. Asked the 4 open questions one at a time; all are answered. Added editable draw.io diagrams: `diagrams/architecture.drawio.svg` and `diagrams/process-flow.drawio.svg`. Linked both diagrams into the design: architecture in §6.0; the process flow in §6.1, replacing the old text sketch. Then, at the user's request, **split the architecture out** into the living `ARCHITECTURE.md`: components, stack, data model and statuses, tracing, config, operation, interfaces, key decisions and both diagrams. The design doc now holds the why and the behaviour only, renumbered to §6.1 flow, §6.2 summarisation, §6.3 errors, §6.4 evaluation, §6.5 review. `CLAUDE.md` now requires `ARCHITECTURE.md` to be kept current. Added Ollama for local development (design §3, §5, §6.2 and §6.4; ARCHITECTURE §2, §3, §6 and §9; the diagram; `.env.example`) and created `TECH_STACK.md`. Ollama is not installed on this machine yet. Added self-hosted Langfuse for traces, human review (annotation queue) and eval results, and created `TRACING_AND_EVALUATIONS.md`. Confirmed Python over Node. **Second commit** holds all of this. The design is still waiting for the user's approval.
