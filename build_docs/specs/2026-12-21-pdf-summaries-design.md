# PDF Summaries — Design

Date: 2026-12-21
Status: Ready for approval (all open questions answered)

## 1. Intent

ASX company announcements arrive as PDFs. A website lists these PDFs and will show an icon that opens a summary of each one. This project is the back end that produces those summaries. It picks up PDFs dropped in a folder, summarises each one with an LLM, stores the result in a database table and files the PDF away.

The readers are people browsing announcements who want to know quickly what an announcement says and whether it matters. Because the summaries face investors, **accuracy of facts and figures matters more than anything else**: a wrong number is the worst possible failure.

## 2. Goals, non-goals, anti-goals

**Goals**
- Pick up every PDF placed in `input/`, summarise it, and record the outcome in the database.
- Store, for each PDF: its current path, status, summary, and how the summary was produced.
- Move each PDF to `processed/` on success, or to `failed/` on failure.
- Handle the full range of announcements: one-page notices, 40-page quarterlies and 200-page annual reports, including tables, charts and scanned pages.
- Trace every LLM call (tokens, cost, latency, errors), so behaviour and spend can be explained.
- Evaluate summary quality offline (on a test set, before prompt or model changes) and online (checks on every summary, plus graded samples).

**Non-goals (v1)**
- No API and no user interface. The API comes later and will read the same table.
- No fetching announcements from the ASX. Files arrive in `input/` by other means.
- No formats other than PDF.
- No user accounts or permissions.

**Anti-goals: these would make it a failure even if it "works"**
- A figure or fact in a summary that isn't in the announcement.
- Opinion, advice or promotional tone ("attractive", "buy", "strong result" where the document doesn't say it).
- A file that silently disappears, or that silently stays unprocessed.
- A summary whose origin can't be traced: which model, which prompt, when.

## 3. Constraints and assumptions

- **Stack:** **Python 3.12+ (decided by the user, 2026-12-21, over Node/TypeScript)**, PostgreSQL 16+, one worker process running in a Docker container. Details are in ARCHITECTURE.md §3.
- **LLM:** Anthropic Claude via the official `anthropic` Python SDK, using native PDF input. Model names are configuration, not code.
- **PDF limits (per the Claude docs, checked 2026-12-21):** at most 100 pages per request when the context window is under 1M tokens (600 with a 1M-context model); 128 MB request size. Each page costs about 1,500–3,000 text tokens plus up to about 1,568 image tokens. Dense PDFs can fill the context before reaching the page limit. Encrypted or password-protected PDFs are not supported.
- Folder locations are configuration. They may be local disk or a mounted share. The design must not rely on filesystem change notifications.
- Secrets (API key, DB credentials) come from environment variables.
- **Local development uses Ollama with free models** (decided by the user, 2026-12-21). Production uses Claude. See 6.2, "Local development provider".
- **Self-contained** (the user, 2026-12-22): the whole app and everything it needs run in one Docker Compose project, with one command up and one down, sharing nothing with other projects. See [2026-12-22-self-contained-stack-design.md](2026-12-22-self-contained-stack-design.md).

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | Send the PDF to the model natively (text and page images). Split only documents too large for one request, summarise sections, then combine. | Best accuracy on tables, charts and scans, and the least code. Most expensive per page (about 3–4.5k tokens). Tied to a PDF-capable model. |
| B | Extract text locally (PDF library plus OCR for scans) and send text only. | About half the cost, any provider. Tables scramble, charts are lost, more moving parts. |
| C | Hybrid: text first, page images only for pages flagged as scanned or table-heavy. | Cost near B, accuracy near A. Most complex, and misrouting silently drops figures. |

**Chosen: A, by the user.** Accuracy of figures is the top priority, and A gives it with the least code. If cost matters later: switch to the Batch API (about 50% cheaper, asynchronous), or use a cheaper model for short documents. Neither needs a redesign.

## 5. Decisions made in conversation

- PDFs are picked up from `input/`.
- Each PDF has a database row holding its path, status and summary.
- On success the PDF moves to `processed/`.
- There is no UI now; a read-only API will follow later.
- Approach A.
- Tracing and evaluation are in scope for v1.
- The test set's "must include" facts are **drafted by the model** and then quickly checked by a person; nobody writes them from scratch.
- Local development runs on **Ollama with free models**, not the Claude API.
- **Python** is the language (Node/TypeScript was considered and not chosen).
- Traces are viewed in **Langfuse, self-hosted** (see ARCHITECTURE.md §5).

## 6. Design

This section covers how the pipeline **behaves**. How the system is built, and the current state of the parts this section names, is in [ARCHITECTURE.md](../../docs/ARCHITECTURE.md): components, tech stack, data model and statuses, tracing, configuration, operation and the later API. That document is kept current; this one records the design as agreed.

### 6.1 Processing flow

One PDF from arrival to done, with every decision point. The diagram also marks what each step sends to Langfuse and where the three kinds of check happen: programmatic checks (code), the LLM judge and the human judge.

![Process flow](../diagrams/process-flow.drawio.svg)

**How to read the diagram.**

*Shapes and colours:*
- **Yellow pill:** a PDF arrives.
- **Blue boxes and diamonds:** the worker's own steps and decisions.
- **Orange:** a call to the model, or a summary held back or unpublished.
- **Red pills:** the file ends in `failed/`.
- **Green pills and boxes:** a good outcome (a duplicate recorded, a summary published, done).
- **Teal:** a **programmatic check**. Plain code with no model involved; free and instant, and it runs on every summary.
- **Purple:** the **LLM judge**. A second, stronger model reads the PDF and grades the summary. It runs on a 5% sample.
- **Pink:** the **human judge**. A person working through the review queue in Langfuse.
- **Dark tags:** what that step sends to Langfuse.
- **Dashed outline:** one **trace**, the full record of one attempt, which you open in Langfuse.

*Langfuse terms used on the tags:*
- **span:** one timed step inside a trace, with its inputs and results.
- **generation:** a span for one model call. It holds the prompt, the answer, the tokens (the chunks of text the model reads and writes, and what is paid for), the cost, the time and any error.
- **score:** a result pinned to a trace by a check, the judge or a person.
- **trace tag:** a label for filtering traces, such as `failed` or `held-for-review`.

*Walking through it:*
1. **Arrival** (not traced, log line only). The worker waits until the file has stopped changing: its size and modified time are the same at two scans at least `FILE_STABLE_SECONDS` (10) apart. Only the top level of `input/` is scanned, and names starting with `.` or `~` (hidden, Office lock and macOS `._` files) are skipped. A file that does not end in `.pdf` is not read: it stays in `input/`, and once it has stopped changing one warning in the log names it (`not_a_pdf`; again after a restart).
2. **Register** (span `register`). The trace itself starts when the row is claimed, one `summarise-document` trace per attempt, and ends after "Move". Registration happened in an earlier scan, before there was an attempt, so its span is short and shows what was stored, with the real time in `registered_at`. A file rejected or found to be a duplicate at registration has no trace, only a log line and its row. All attempts for the same PDF are grouped by `document_id`. The worker reads the ASX ID from the filename and fingerprints the file (SHA-256). It then rejects the file (no ID, more than one different ID, or an ID already used for different content), records it as a duplicate (with its own ID, if no other row holds that), or inserts a `pending` row. Re-dropping a failed file retries it.
3. **Claim** (span `claim`). The worker locks the row and counts the attempt. A PDF with more than `MAX_PAGES` (10) pages then fails at once as `too_many_pages`, so on Claude nothing is split in step 4 by default. The local model takes 5 pages at a time, so there a PDF of 6 to 10 pages is split into 5-page sections.
4. **Summarise** (span `summarise`). One model call for a document that fits in one request. A larger one is split into 40-page sections, each summarised, then combined. Every call is a **generation**, and every generation is also saved as a row in Postgres (`llm_calls`).
5. **Call OK?** On an error or invalid output, the worker retries, up to 3 attempts in all. After the last one the file goes to `failed/` and the trace is tagged `failed`.
6. **Programmatic checks** (teal; a span and a score each):
   - **format:** the agreed shape;
   - **numbers:** every figure is in the PDF. It does not check dates, years, or numbers written as words;
   - **tone:** no advice or opinion words.
7. **Save and move** (spans `save`, `move`). The summary is stored and the PDF moves to `processed/`.
8. **Publish or hold.** If every check passed, the summary is published. If any failed, it is held, the trace is tagged `held-for-review` and added to the Langfuse review queue.
9. **Human judge** (pink, score `review_decision`). The reviewer sees the PDF, the summary and why it was held, then chooses:
   - approve: published;
   - reject: stays unpublished;
   - re-run: summarised again, as a new attempt with a new trace.
10. **LLM judge** (purple, its own trace `judge-summary`, score `faithfulness`). It grades 5% of saved summaries chosen at random, plus every scanned PDF. Held summaries are sampled like published ones (the picture shows only the published path). It runs later, when no new PDF is waiting. A score of 3 or below unpublishes the summary and sends it to the human judge; if a person has already approved or rejected it, their decision stands.

Every score is also saved in Postgres, which is the official record; Langfuse is where people look. A Langfuse outage never fails a document. Not shown: the offline test set, which must pass before any prompt or model change ([TRACING_AND_EVALUATIONS.md](../../docs/TRACING_AND_EVALUATIONS.md) §3.4).

The numbered steps below give the full rules behind each box.

1. **Discover.** List `*.pdf` (case-insensitive) in `input/`. Only take a file once its size and modified time are unchanged across two consecutive scans, so half-copied files are never read. A file with another ending stays where it is and is named once in the log (revised 2026-12-26).
2. **Register.** First read the ASX announcement ID from the filename (decided by the user). It is matched with the configurable `ASX_ID_PATTERN`, which defaults to `(?<!\d)(\d{8})(?!\d)`: a run of exactly 8 digits, e.g. `02791234.pdf` or `BHP_02791234.pdf` (a 9-digit run is not an ID); the pattern is the designer's call. Matching is ASCII-only, so non-ASCII digits (Arabic-Indic, full-width) never count. If the pattern has a capture group, the first group is the ID (later groups are ignored); otherwise the whole match is. The same ID twice is fine. If no ID is found, the file goes straight to `failed/` with reason `no_announcement_id`. If the filename holds **more than one different** match (for example a date `20261221` plus an ID), it goes to `failed/` with reason `ambiguous_announcement_id`; the worker never guesses. In both cases the row's `asx_announcement_id` is NULL. If the ID already belongs to a row whose file has **different** content, the new file goes to `failed/` with reason `announcement_id_conflict`, so an existing summary is never silently overwritten. **Every file gets a row, so none vanishes silently.** A file rejected for any of these three reasons is recorded as a `failed` row with `asx_announcement_id` NULL and the reason in `last_error` (`no_announcement_id`, `ambiguous_announcement_id`, or `announcement_id_conflict: <id>`); the existing row is not touched. The row is written and committed first, with `file_path` set to the file's final path, and then the file is moved (named `<document_id>_<original_name>`). If the process dies between the two, startup reconciliation finds the file in `input/` by name and SHA-256 and finishes the move. A file whose path already has a row is skipped, because a `pending` file stays in `input/` and is seen again on the next scan. Registration is serialised per content hash (a Postgres advisory lock), so identical bytes dropped at once give one original and one duplicate. Then compute the file's SHA-256 and act on what the table already holds for that hash:
   - **No row:** insert a row with status `pending`.
   - **A `success`, `pending` or `processing` row:** insert a row with status `duplicate` and `duplicate_of` pointing to that row, then move the file to `processed/`. The duplicate row stores its own announcement ID if no other row holds that, so the summary is found under both IDs; otherwise it is NULL (revised 2026-12-26). No LLM call is made. A lookup on a duplicate row resolves through `duplicate_of` to the original's summary. *(Builder's call.)*
   - **A `failed` row:** treat the re-drop as a retry. Reset that row to `pending` with `attempts=0`, point it at the new file, and delete the old copy in `failed/` once the new row is committed (it has the same SHA-256, so nothing is lost). The new file stays in `input/` until it is claimed. *(Builder's call.)*
3. **Claim.** Take one `pending` row (or a `processing` row whose lock has expired) with `SELECT … FOR UPDATE SKIP LOCKED`, then set `status=processing`, `locked_until=now()+LOCK_TTL` and `attempts += 1`. This is safe with several workers, even though v1 runs one.
4. **Summarise.** See 6.2.
5. **Checks.** Run the automatic checks (6.4). If any check fails, set `needs_review=true`, set `review_state=pending_review` and record why. The summary is saved but **not published** (6.5).
6. **Save.** Write the summary JSON and Markdown, the model, the prompt version and `completed_at`, and set `status=success`.
7. **Move.** Move the file to `processed/<document_id>_<original_name>.pdf` and update `file_path`. The ID prefix prevents name collisions. The database is updated first, then the file is moved. If the move fails, the row is updated to record the error, and on startup a reconciliation step repairs any row whose path does not exist (ARCHITECTURE.md §4).

### 6.2 Summarisation (approach A)

- **Fits in one request** (page count ≤ `MAX_PAGES_PER_REQUEST`, default 100, and the token count from the token-counting endpoint is within budget): one call with the PDF as a `document` block, placed before the instructions.
- **Too large:** split the PDF into page ranges of `SECTION_PAGES` (default 40) with `pypdf`. Summarise each section into section notes (facts and figures, with page numbers), then make one **combine** call that turns the section notes into the final summary. Section calls can run in parallel, up to `MAX_CONCURRENCY`.
- **Structured output:** the model returns JSON matching a schema, via tool use or structured outputs, rather than free text:
  ```json
  {
    "headline": "XYZ raises $25m via placement at $0.42",
    "announcement_type": "capital_raising",
    "key_points": ["…", "…"],
    "key_figures": [{"label": "Amount raised", "value": "$25.0m", "page": 1}],
    "sections": [
      {"title": "Financial results", "points": ["…", "…"]}
    ],
    "is_scanned_or_unreadable": false
  }
  ```
  `key_points` holds 3–6 items.
  **Summary length scales with the document (decided by the user):**
  - **Short documents** (`page_count` ≤ `LONG_DOC_PAGES`, default 20): headline, key points and key figures only. `sections` is empty.
  - **Long documents** (over 20 pages): the same top part, then 3–7 `sections`, each with 2–5 points. Titles are taken from a suggested list where they fit: Financial results, Operations, Outlook and guidance, Capital and funding, Projects and exploration, Risks, Governance and board, Other. Sections are omitted when the document has nothing for them. The top part must still stand alone as the quick read; the sections are for readers who want more.
  - Markdown renders the sections as `###` headings with bullets under the key figures line, so the website can show the top part first and the rest below it. `announcement_type` comes from a fixed list (results, quarterly_activity, capital_raising, exploration_drilling, director_change, trading_halt, annual_report, investor_presentation, other). The Markdown version is rendered from the JSON by code, not by the model:
  ```
  **XYZ raises $25m via placement at $0.42**
  - Placement to institutional investors, 12% discount to last close
  - Funds for Stage 2 drilling at Mt Example and working capital
  **Key figures:** $25.0m raised · $0.42/share · 59.5m new shares
  ```
- **Prompt rules:** state only what the document says. Every figure must come from the document, with its page. No opinion, advice or adjectives the document doesn't use. If the document is unreadable, say so rather than guess.
- Prompts live in versioned files (`prompts/summarise_v1.md` and so on). `PROMPT_VERSION` is stored on every row and every call.
- **Models (my call, configurable):** `SUMMARY_MODEL=claude-sonnet-5-5` for summaries, `JUDGE_MODEL=claude-opus-5-5` for grading. The judge is deliberately a different, stronger model than the summariser.
- **Local development provider (decided by the user):** with `LLM_PROVIDER=ollama`, the same pipeline runs on free local models through Ollama.
  - Ollama models can't read PDFs directly, so each page is rendered to an image and sent with its extracted text.
  - Requests are capped at `OLLAMA_MAX_PAGES_PER_REQUEST` (default 10), so the split-and-combine path runs more often.
  - The same JSON schema is enforced through Ollama's `format` option.
  - Prompts are shared. Provider-specific wording, if ever needed, lives in the prompt file, not in code.

### 6.3 Errors and retries

| Error | Handling |
|---|---|
| Bad key, no credit, no permission, unknown model (added 2026-12-26) | The attempt does not count: the row goes back to `pending` and no file is moved. The worker logs what to do and starts no document for `PROVIDER_PAUSE_SECONDS` (default 300), then tries again. |
| Rate limit, overloaded, 5xx, timeout | Retry inside the attempt with exponential backoff and jitter (the SDK's retries plus our own cap). If the attempt still fails, the row goes back to `pending` until `MAX_ATTEMPTS` (default 3) is reached, then `failed`. Except for a timeout, the worker then waits before it starts another document: 5 minutes, then 30 (added 2026-12-26). |
| Password-protected, corrupt or zero-page PDF | `failed` immediately; move to `failed/`. (revised 2026-12-24 by the user: PDFs that open without a password are processed.) The row gives up its announcement ID, so a good or unlocked copy with that ID can be processed (user, 2026-12-26). |
| Request too large even after splitting | Split smaller (halve `SECTION_PAGES`) once, then `failed`. |
| Model output doesn't match the schema | Re-ask once with the validation error, then count it as a failed attempt. |
| File vanished from `input/` before processing | `failed` with reason `file_missing`. |

Every failure records `last_error` (type and message) on the row. Failed files go to `failed/<document_id>_<name>.pdf`. To reprocess, an operator runs a CLI command (`pdfsum retry <id>`), which moves the file back and resets the row.

### 6.4 Evaluation

> **Full detail is in [TRACING_AND_EVALUATIONS.md](../../docs/TRACING_AND_EVALUATIONS.md)**: the checks, the judge, the test set, the gate thresholds, the score catalogue and the failure modes. Where the two differ, that document is the more detailed and current one.

**Automatic checks: every summary, in production**
1. **Format:** the JSON is valid against the schema, `key_points` has 3–6 items, and the headline is at most about 120 characters. Long documents have 3–7 sections of 2–5 points each; short documents have none. A summary marked unreadable fails if the PDF has text, and so does a web address, link or HTML tag that the PDF's text does not have (added 2026-12-26). The numbers and tone checks cover the section points too.
2. **Numbers appear in the source:** every figure in the summary, key figure labels included (normalised: `$25m` ≈ `25,000,000` ≈ `25.0 million`; percentages; per-share values) must be found in the PDF's extracted text (via `pypdf`). If the document has no text layer (scanned), the check is recorded as `unverifiable`, not as a pass. Dates, years and numbers written as words are not checked.
3. **Tone:** a deny-list of advice and opinion terms, plus no superlatives the source doesn't use.

A failed check sets `needs_review=true`, records the reason in `review_reasons`, and writes an `eval_results` row.

**Model-as-grader**
- The judge sees the source PDF and the summary. It scores **faithfulness** (every claim supported; 1–5, with the unsupported claims listed) and **coverage** (the share of "must include" facts present, when a fact list exists).
- **Online:** a random `JUDGE_SAMPLE_RATE` (default 5%) of successful summaries is graded after saving. This happens off the main path, and a judge failure never fails the document. A faithfulness score of 3 or below sets `needs_review`.

**Offline test set**
- `evals/dataset/`: 30–50 real announcements spread across the `announcement_type` list, including at least one scanned PDF and one document over 100 pages. Each test case is a PDF plus `facts.yaml`.
- `facts.yaml` lists the "must include" facts and figures. It is **drafted by the model** (a `pdfsum eval draft-facts` command using `JUDGE_MODEL`) and marked `reviewed: false` until a person has checked it and set `reviewed: true`. Reports show results for reviewed cases separately.
- `pdfsum eval run` summarises every test case with the current prompt and model, runs the automatic checks and the judge, and stores an `eval_runs` row and a report (Markdown). Passing means: average faithfulness ≥ 4.5, no case below 3, average coverage ≥ 0.85, and a 100% pass rate on format and numbers. All thresholds are configurable. (Note, 2026-12-26: format is 95% since then, by the user's decision; numbers stay at 100%.)
- **This is the gate:** a change to the prompt or model is accepted only if `eval run` passes and is no worse than the last accepted run. **The gate counts only on the production provider (Claude).** Eval runs on Ollama are recorded with their provider and are for information only.

**Results in Langfuse (decided by the user, 2026-12-21)**
- **Dataset.** The test set is mirrored to a Langfuse dataset. Each test case becomes an item holding its PDF reference and its `facts.yaml`. `pdfsum eval sync-dataset` uploads new or changed cases, keyed by test case ID, so running it again doesn't create duplicates.
- **Experiment runs.** Each `pdfsum eval run` becomes a Langfuse experiment run named `<prompt_version>-<model>-<timestamp>`, so runs can be compared side by side, case by case. Each case's trace carries the scores: `faithfulness`, `coverage`, `format`, `numbers`, `tone`.
- **Production scores.** The automatic checks on every summary and the 5% judge scores are attached to that document's trace.
- **Who decides.** The pass/fail decision and the thresholds stay in our code, under version control, and results are stored in Postgres (`eval_runs`, `eval_results`). The result is **also written into Langfuse** as a `gate_passed` score on the experiment run (decided by the user, 2026-12-21), with the reasons in the score's comment: which thresholds failed, and whether the run was worse than the last accepted one. So pass/fail is visible in Langfuse next to the scores. If Langfuse is unavailable, `eval run` still finishes and reports, with a warning.

### 6.5 Review of flagged summaries (decided by the user)

> Full detail, including the reviewer's view, sync rules and edge cases, is in [TRACING_AND_EVALUATIONS.md](../../docs/TRACING_AND_EVALUATIONS.md) §4.

A summary that fails any automatic check, or gets a judge faithfulness score of 3 or below, is **held back**: it is not published until a person approves it.

**Review happens in a Langfuse annotation queue** (decided by the user, 2026-12-21).
1. **Queue.** When a summary is held back, the worker adds its trace to the Langfuse queue `LANGFUSE_REVIEW_QUEUE` (default "Summary review") through the Langfuse API. The trace already shows the PDF reference, the summary and the model calls. The worker also attaches the failed checks and judge reasons as scores and comments, so the reviewer sees why it was held.
2. **Decide.** The reviewer works through the queue in the Langfuse UI. They set the `review_decision` score, a categorical score config with three options (`approve`, `reject`, `rerun`), and can add a comment as the note.
3. **Sync back.** Every `REVIEW_SYNC_SECONDS` (default 60) the worker reads new `review_decision` scores from the Langfuse API. It writes `review_state`, `reviewed_by` (the Langfuse user), `reviewed_at` and `review_note` to Postgres, where publishing is decided. The future API never talks to Langfuse.
   - **approve:** published.
   - **reject:** stays unpublished.
   - **rerun:** the row goes back to `pending` for a fresh summary. The previous summary and its review stay in the `llm_calls` and `eval_results` history, and in Langfuse.
4. **Safety.**
   - Sync is idempotent: each decision is applied once, keyed by score ID. Only the latest decision per document counts.
   - A decision for a document that is no longer `pending_review` is logged and ignored.
   - If Langfuse is down, held summaries simply stay unpublished. Nothing is published by mistake, and nothing fails.

**Backup: the CLI.** The `pdfsum review list | show | approve | reject | rerun` commands still work against Postgres, for when Langfuse is unavailable. A CLI decision is also posted to Langfuse as a `review_decision` score, so both places agree. The reviewer's name comes from `--by` or the OS user.

If the online judge flags a summary that was already published, it is unpublished (`review_state=pending_review`) and queued for review in the same way.

## 7. Left to the builder

- Project layout, module boundaries, and choice of supporting libraries (DB driver, ORM or plain SQL, CLI framework).
- Exact prompt wording within the rules in 6.2.
- Details of the number-normalisation rules.
- Test strategy: unit tests with a faked Claude client; a small number of opt-in live tests.
- Handling PDFs whose page count can't be read before upload (fall back to the token count).

## 8. Open questions (the user's to answer before planning)

1. ~~**Flagged summaries**~~: **answered 2026-12-21: hold them back** until a person approves them (see 6.5).
2. **Lookup key for the website:** **answered 2026-12-21: the ASX announcement ID, read from the filename** (see 6.1 step 2).
3. **Volume and turnaround:** **answered 2026-12-21: low volume, and a few minutes per summary is fine.** One document at a time with one worker is enough, and no extra throughput work is needed in v1. Running several workers stays possible thanks to the row locking in 6.1 step 3.
4. **Summary length:** **answered 2026-12-21: longer summaries for long documents** (see 6.2). Short documents get the headline, key points and key figures; documents over 20 pages add 3–7 sections. Designer's call: `facts.yaml` holds up to 8 facts for short documents and up to 20 for long ones, and coverage is measured against the whole summary.

All open questions are answered. The design is ready for the user's approval.

## 9. Calls made by the designer (check these)

- **Duplicates and re-drops** (6.1 step 2): re-dropping a failed file retries it; any other match is recorded as a `duplicate` that points to the original.
- **Test set source:** collected by hand from public ASX announcements. The PDFs live outside git, under `EVAL_DATASET_DIR`; `facts.yaml` files and a manifest (filename, SHA-256, type, pages) are kept in git under `evals/`.
- **No alerting in v1:** failures and flagged summaries show only in logs and `pdfsum status`. `pdfsum status --exit-code` returns non-zero when there are new failures or flags, so any scheduler or monitor can hook into it later.
