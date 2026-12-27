# Build Status

**Current stage: Build done and merged into `main`**

Last updated: 2026-12-27

| Stage | State | Notes |
|---|---|---|
| Spec | **Approved** (2026-12-21) | Design `specs/2026-12-21-pdf-summaries-design.md` plus the living docs (ARCHITECTURE, TECH_STACK, TRACING_AND_EVALUATIONS). |
| Plan | **Approved** (2026-12-21) | `plans/2026-12-21-pdf-summaries-plan.md`: 7 phases (0–6), 22 tasks at the start (follow-up tasks were added), an approval gate after each phase. Run subagent-driven. |
| Build | **Done** (2026-12-26) | All 7 phases built, Gates 0–6 approved. Merged into `main` on 2026-12-26. |
| Test | Not started | |
| Release | Not started | |

## Build phases

| Phase | State | Gate |
|---|---|---|
| 0. Foundations | **Done**, Gate 0 approved by the user (2026-12-23) | Gate 0: local stack up |
| 1. File pipeline | **Done**, Gate 1 approved by the user (2026-12-24) | Gate 1: rows and file moves correct |
| 2. Summarisation | **Done; Gate 2 approved** by the user (2026-12-24) | Gate 2: real summaries look right |
| 3. Checks and review | Done; **Gate 3 approved 2026-12-25** | Gate 3: bad held, good published |
| 4. Langfuse | Done; **Gate 4 approved 2026-12-25** | Gate 4: review in Langfuse syncs back |
| 5. Evaluation | Done; **Gate 5 approved 2026-12-26** (33 approved answer keys; baseline is the re-scored second Claude run with prompt v2) | Gate 5: first Claude eval run |
| 6. Release readiness | Done; **Gate 6 approved 2026-12-26** | Gate 6: ready to run for real |

## Stage history

- 2026-12-21: Spec started. Approach A (native PDF to Claude) chosen; design drafted and reviewed by a builder check.
- 2026-12-21: All 4 open questions answered; spec awaiting approval.
- 2026-12-21: **Spec approved by the user.** Plan started.
- 2026-12-21: Plan written; awaiting the user's review and choice of how to run it.
- 2026-12-21: User chose subagent-driven; build started on `feature/v1-pipeline`. Task 0.1 (skeleton, settings, test tooling) done and reviewed.
- 2026-12-21: Task 0.2 (local Postgres in Docker, Alembic, DB test fixtures) done and reviewed; 13 tests pass.
- 2026-12-21: Task 0.3 done: Langfuse v4.101.0 runs locally from its own compose file; `scripts/check_local.py` added. Gate 0 reached.
- 2026-12-22: Gate 0 not approved. The user requires a self-contained stack: everything (Postgres, Ollama, Langfuse, worker) in one Docker Compose, up and torn down with one command each, nothing shared with other projects, no manual setup. Phase 0 reopened for a redesign (see STATE).
- 2026-12-22: Design written: `specs/2026-12-22-self-contained-stack-design.md`. Plan amended (Task 0.3 redone, Dockerfile moved to 0.3, worker and langfuse-setup services in 1.7 and 4.2, new Gate 0). Awaiting the user's approval.
- 2026-12-22: Self-contained stack design approved by the user. Task 0.3 is being redone.
- 2026-12-22: Task 0.3 redone: one self-contained Compose project (Postgres, Ollama, Langfuse, one-shot jobs, test runner), `docker compose run --rm init` then `up -d --wait`. Awaiting review, then Gate 0.
- 2026-12-22: Phase 0 tasks done (Task 0.3 redo fixed in d7b2496, re-review clean). Gate 0 shown to the user.
- 2026-12-23: Gate 0 approved by the user. Phase 1 started.
- 2026-12-23: Phase 1 tasks 1.1–1.7 done and reviewed clean. Gate 1 is waiting for the user's approval.
- 2026-12-24: Gate 1 checks run from a clean start (approved by the user): all passed. Waiting for the user's F5 check and approval.
- 2026-12-24: Follow-ups 1.7b and 1.7c done and reviewed. Gate 1 ready for the user.
- 2026-12-24: Follow-up 1.7d (shorter remove-everything command) done and reviewed. Gate 1 ready for the user.
- 2026-12-24: **Gate 1 approved by the user.** Phase 2 (summarisation) started.
- 2026-12-24: Phase 2 tasks 2.1–2.5 done and reviewed. Gate 2 blocked: the local model is too slow on this CPU-only machine.
- 2026-12-24: New default local model `lfm3-vl:2b-q4_K_M` (user decision); first real Ollama summary end to end. Gate 2 ready.
- 2026-12-24: Gate 2 run on five real ASX announcements. Added: processing of PDFs that open without a password (2.7), one Ollama request at a time (2.8), prompt feedback and a no-sections guard for short documents (2.9), `MAX_PAGES=10` (2.10, user decision), at most 6 key figures. Claude Sonnet 5.5 tried on three PDFs (about US$0.06). **Gate 2 ready for the user's approval.**
- 2026-12-24: **Gate 2 approved by the user.** Phase 3 (automatic checks) started.
- 2026-12-24: Phase 3 built (Tasks 3.1–3.5, all reviewed). **Gate 3 ready: waiting for the user's approval.**
- 2026-12-25: **Gate 3 approved by the user.** Phase 4 (Langfuse) started.
- 2026-12-25: Phase 4 built (Tasks 4.1 and 4.2, both reviewed). **Gate 4 ready: waiting for the user's approval.** The user's approval of a held summary in Langfuse was applied and published within a minute.
- 2026-12-25: **Gate 4 approved by the user.** Phase 5 (evaluation) started.
- 2026-12-26: **Gate 5 approved by the user.** Phase 6 (release readiness) started.
- 2026-12-26: Phase 6 built (Tasks 6.1, 6.1b, 6.1c, 6.2), full review of all the code done, its findings fixed and reviewed again. 2,346 tests pass. **Gate 6 ready: waiting for the user's approval.**
- 2026-12-26: **Gate 6 approved by the user. The build is complete.** Next: the user decides how to merge.
- 2026-12-26: Merged into `main` on this computer (user decision). 2,346 tests pass on `main`.
- 2026-12-26: `main` is on GitHub at f5dc531 (pushed from VS Code on this computer at 21:50).
- 2026-12-27: After v1: a daily and a monthly spending limit on live work, approved by the user and built.
- 2026-12-27: After v1: `pdfsum review takedown`, for a person to unpublish a summary.
