# Session State

Read this first when starting a new session. It records where the work with the user stands, what has been decided, and what comes next.

Last updated: 2026-12-21

## Where we are

- Stage: **Spec** (see `STATUS.md`).
- The design is drafted at `specs/2026-12-21-pdf-summaries-design.md` and reviewed by a builder check. It is **not yet approved** by the user.
- No code and no plan yet. The first commit (design, CLAUDE.md, STATUS, STATE, `.gitignore`, `.env.example`) is on `main`.

## Next step

1. Get the user's answers to the 4 open questions in design §8:
   1. Are flagged summaries held back until a person approves them, or shown anyway? (Recommended: held back.)
   2. What lookup key does the website hold for each PDF (ASX announcement ID, ticker, date, filename)?
   3. Volume at peak and per day, and the required turnaround?
   4. Summary length: fixed (headline, 3–6 points, key figures) or scaled to the document?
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
- The test set's "must include" facts are **drafted by the model**, then checked by a person.
- Build docs live in `build_docs/` (specs in `specs/`, plans in `plans/`).
- `STATUS.md` and this `STATE.md` must be kept current.

## Proposed by Claude, not objected to (confirm if in doubt)

- Stack: Python, PostgreSQL, a Docker worker polling every 30s, live processing (not batch).
- A `failed/` folder; the statuses pending/processing/success/failed/duplicate; SHA-256 dedupe.
- Summary format: headline, 3–6 key points and key figures, as JSON with Markdown rendered from it.
- Models: Sonnet 5.5 for summaries, Opus 5.5 as the judge.
- See design §9 for the smaller calls made by the designer.

## Log

- 2026-12-21: Installed the superpowers plugin. Brainstormed requirements, chose approach A, added tracing and evals, wrote the design, ran the builder check, moved docs to `build_docs/`, and created `CLAUDE.md`, `STATUS.md` and `STATE.md`. Added the user's working norms to `CLAUDE.md`: plain and short writing, one question at a time, confirm before destructive actions, keep locked decisions, no secrets in git. Added `.gitignore` (ignores `.env`, Python build files, the runtime folders and eval PDFs) and `.env.example` (all keys from design §6.8 plus `EVAL_DATASET_DIR`). Made the first commit on `main`.
