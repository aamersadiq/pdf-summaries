# Build Status

**Current stage: Plan**

Last updated: 2026-12-21

| Stage | State | Notes |
|---|---|---|
| Spec | **Approved** (2026-12-21) | Design `specs/2026-12-21-pdf-summaries-design.md` plus the living docs (ARCHITECTURE, TECH_STACK, TRACING_AND_EVALUATIONS). |
| Plan | **Awaiting approval** | `plans/2026-12-21-pdf-summaries-plan.md`: 7 phases (0–6), 22 tasks, an approval gate after each phase. |
| Build | Not started | See the phase table below. |
| Test | Not started | |
| Release | Not started | |

## Build phases

| Phase | State | Gate |
|---|---|---|
| 0. Foundations | Not started | Gate 0: local stack up |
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
