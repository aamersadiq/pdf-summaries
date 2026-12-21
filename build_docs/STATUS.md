# Build Status

**Current stage: Build (Phase 0)**

Last updated: 2026-12-21

| Stage | State | Notes |
|---|---|---|
| Spec | **Approved** (2026-12-21) | Design `specs/2026-12-21-pdf-summaries-design.md` plus the living docs (ARCHITECTURE, TECH_STACK, TRACING_AND_EVALUATIONS). |
| Plan | **Approved** (2026-12-21) | `plans/2026-12-21-pdf-summaries-plan.md`: 7 phases (0–6), 22 tasks, an approval gate after each phase. Run subagent-driven. |
| Build | **In progress** | Branch `feature/v1-pipeline`. See the phase table below. |
| Test | Not started | |
| Release | Not started | |

## Build phases

| Phase | State | Gate |
|---|---|---|
| 0. Foundations | **At Gate 0**: tasks done, waiting on user steps and approval | Gate 0: local stack up |
| 1. File pipeline | Not started | Gate 1: rows and file moves correct |
| 2. Summarisation | Not started | Gate 2: real summaries look right |
| 3. Checks and review | Not started | Gate 3: bad held, good published |
| 4. Langfuse | Not started | Gate 4: review in Langfuse syncs back |
| 5. Evaluation | Not started | Gate 5: first Claude eval run |
| 6. Release readiness | Not started | Gate 6: ready to run for real |

## Stage history

- 2026-12-21: Spec started. Approach A (native PDF to Claude) chosen; design drafted and reviewed by a builder check.
- 2026-12-21: All 4 open questions answered; spec awaiting approval.
- 2026-12-21: **Spec approved by the user.** Plan started.
- 2026-12-21: Plan written; awaiting the user's review and choice of how to run it.
- 2026-12-21: User chose subagent-driven; build started on `feature/v1-pipeline`. Task 0.1 (skeleton, settings, test tooling) done and reviewed.
- 2026-12-21: Task 0.2 (local Postgres in Docker, Alembic, DB test fixtures) done and reviewed; 13 tests pass.
- 2026-12-21: Task 0.3 done: Langfuse v4.101.0 runs locally on port 3001 (3000 is taken by another project); `scripts/check_local.py` added. Gate 0 reached.
