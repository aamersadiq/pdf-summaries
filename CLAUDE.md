# PDF Summaries

## ⚠️ Keep STATE and STATUS current at all costs

- **At the start of every session:** read `build_docs/STATE.md` and `build_docs/STATUS.md` before doing anything else, and resume from STATE's "Next step".
- **`build_docs/STATUS.md`:** the build stage (Spec → Plan → Build → Test → Release). Update it the moment the stage changes or a stage's state changes.
- **`build_docs/STATE.md`:** where our interaction stands. It records what the user decided, what Claude proposed, open questions, the next step, and a dated log.
- **When to update STATE.md:**
  - after every user decision or answer;
  - after every completed step (a doc written, a task done, a commit);
  - before ending a turn in which anything changed.
- **Update `Last updated` in both files** every time.
- Assume the session can end at any moment. If STATE.md isn't current, the next session starts blind. This rule takes priority over finishing the current step quickly.

A back-end pipeline that summarises ASX company announcement PDFs with Claude.

PDFs dropped into `input/` are summarised and recorded in a PostgreSQL table (path, status, summary). Each PDF is then moved to `processed/` on success or to `failed/` on failure. A website will later read the summaries through a read-only API; that API is **not** part of v1. There is no UI.

## Status

Design stage. No code yet.
- Design: `build_docs/specs/2026-12-21-pdf-summaries-design.md`, a draft. Section 8 lists open questions that must be answered before planning.
- The implementation plan will go in `build_docs/plans/`.

## Documentation location

All build documentation goes under `build_docs/`, **not** `docs/`:
- Specs and designs: `build_docs/specs/YYYY-MM-DD-<topic>-design.md`
- Implementation plans: `build_docs/plans/YYYY-MM-DD-<topic>-plan.md`

This overrides any skill's default location, such as superpowers' `docs/superpowers/...`.

## Key decisions (see the design for details)

- **Approach A:** send PDFs to Claude natively (text and page images). Only documents too large for one request are split into sections, and the section summaries are then combined.
- **Stack (proposed):** Python 3.12+, PostgreSQL 16+, Alembic migrations, the official `anthropic` SDK, and one worker in Docker that polls `input/` every 30s. It never relies on filesystem change events.
- **Statuses:** `pending` → `processing` → `success` | `failed`, plus `duplicate`. Duplicates are detected by SHA-256 of the file content.
- **Structured output:** the model returns JSON (headline, type, key points, key figures with page numbers). Code renders the Markdown version from it.
- **Tracing:** one `llm_calls` row per model call (tokens, cost, latency, errors), structured JSON logs, and OpenTelemetry GenAI spans. The OTLP exporter is off by default.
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
- Unit tests use a faked Claude client. Live API tests are opt-in.
- Eval PDFs live outside git (`EVAL_DATASET_DIR`). Only `facts.yaml` files and the manifest are committed under `evals/`.
