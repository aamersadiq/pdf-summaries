# PDF Summaries — Design

Date: 2026-12-21
Status: Draft for approval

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

- **Stack (proposed; the user has not objected):** Python 3.12+, PostgreSQL 16+, one worker process running in a Docker container.
- **LLM:** Anthropic Claude via the official `anthropic` Python SDK, using native PDF input. Model names are configuration, not code.
- **PDF limits (per the Claude docs, checked 2026-12-21):** at most 100 pages per request when the context window is under 1M tokens (600 with a 1M-context model); 128 MB request size. Each page costs about 1,500–3,000 text tokens plus up to about 1,568 image tokens. Dense PDFs can fill the context before reaching the page limit. Encrypted or password-protected PDFs are not supported.
- Folder locations are configuration. They may be local disk or a mounted share. The design must not rely on filesystem change notifications.
- Secrets (API key, DB credentials) come from environment variables.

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

## 6. Design

### 6.1 Processing flow

```
             ┌────────── every POLL_INTERVAL (30s) ──────────┐
input/*.pdf ─► discover ─► register row ─► claim ─► summarise ─► checks ─► save ─► move
                (stable)    (hash, dedupe)  (lock)   (single or     (format,   (status,   processed/
                                                       split+combine) numbers,  summary)   or failed/
                                                                      tone)
```

1. **Discover.** List `*.pdf` (case-insensitive) in `input/`. Only take a file once its size and modified time are unchanged across two consecutive scans, so half-copied files are never read.
2. **Register.** Compute the file's SHA-256, then act on what the table already holds for that hash:
   - **No row:** insert a row with status `pending`.
   - **A `success`, `pending` or `processing` row:** insert a row with status `duplicate` and `duplicate_of` pointing to that row, then move the file to `processed/`. No LLM call is made. A lookup on a duplicate row resolves through `duplicate_of` to the original's summary. *(Builder's call.)*
   - **A `failed` row:** treat the re-drop as a retry. Reset that row to `pending` with `attempts=0`, point it at the new file, and delete the old copy in `failed/`. *(Builder's call.)*
3. **Claim.** Take one `pending` row (or a `processing` row whose lock has expired) with `SELECT … FOR UPDATE SKIP LOCKED`, then set `status=processing`, `locked_until=now()+LOCK_TTL` and `attempts += 1`. This is safe with several workers, even though v1 runs one.
4. **Summarise.** See 6.3.
5. **Checks.** Run the automatic checks (6.6). If any check fails, set `needs_review=true` and record why. The summary is still saved.
6. **Save.** Write the summary JSON and Markdown, the model, the prompt version and `completed_at`, and set `status=success`.
7. **Move.** Move the file to `processed/<document_id>_<original_name>.pdf` and update `file_path`. The ID prefix prevents name collisions. The database is updated first, then the file is moved. If the move fails, the row is updated to record the error, and on startup a reconciliation step repairs any row whose path does not exist (6.5).

### 6.2 Statuses

`pending` → `processing` → `success` | `failed`. Also `duplicate`, a terminal status for files whose content was already summarised.

### 6.3 Summarisation (approach A)

- **Fits in one request** (page count ≤ `MAX_PAGES_PER_REQUEST`, default 100, and the token count from the token-counting endpoint is within budget): one call with the PDF as a `document` block, placed before the instructions.
- **Too large:** split the PDF into page ranges of `SECTION_PAGES` (default 40) with `pypdf`. Summarise each section into section notes (facts and figures, with page numbers), then make one **combine** call that turns the section notes into the final summary. Section calls can run in parallel, up to `MAX_CONCURRENCY`.
- **Structured output:** the model returns JSON matching a schema, via tool use or structured outputs, rather than free text:
  ```json
  {
    "headline": "XYZ raises $25m via placement at $0.42",
    "announcement_type": "capital_raising",
    "key_points": ["…", "…"],
    "key_figures": [{"label": "Amount raised", "value": "$25.0m", "page": 1}],
    "is_scanned_or_unreadable": false
  }
  ```
  `key_points` holds 3–6 items. `announcement_type` comes from a fixed list (results, quarterly_activity, capital_raising, exploration_drilling, director_change, trading_halt, annual_report, investor_presentation, other). The Markdown version is rendered from the JSON by code, not by the model:
  ```
  **XYZ raises $25m via placement at $0.42**
  - Placement to institutional investors, 12% discount to last close
  - Funds for Stage 2 drilling at Mt Example and working capital
  **Key figures:** $25.0m raised · $0.42/share · 59.5m new shares
  ```
- **Prompt rules:** state only what the document says. Every figure must come from the document, with its page. No opinion, advice or adjectives the document doesn't use. If the document is unreadable, say so rather than guess.
- Prompts live in versioned files (`prompts/summarise_v1.md` and so on). `PROMPT_VERSION` is stored on every row and every call.
- **Models (my call, configurable):** `SUMMARY_MODEL=claude-sonnet-5-5` for summaries, `JUDGE_MODEL=claude-opus-5-5` for grading. The judge is deliberately a different, stronger model than the summariser.

### 6.4 Errors and retries

| Error | Handling |
|---|---|
| Rate limit, overloaded, 5xx, timeout | Retry inside the attempt with exponential backoff and jitter (the SDK's retries plus our own cap). If the attempt still fails, the row goes back to `pending` until `MAX_ATTEMPTS` (default 3) is reached, then `failed`. |
| Encrypted, corrupt or zero-page PDF | `failed` immediately; move to `failed/`. |
| Request too large even after splitting | Split smaller (halve `SECTION_PAGES`) once, then `failed`. |
| Model output doesn't match the schema | Re-ask once with the validation error, then count it as a failed attempt. |
| File vanished from `input/` before processing | `failed` with reason `file_missing`. |

Every failure records `last_error` (type and message) on the row. Failed files go to `failed/<document_id>_<name>.pdf`. To reprocess, an operator runs a CLI command (`pdfsum retry <id>`), which moves the file back and resets the row.

### 6.5 Data model (PostgreSQL)

**documents**

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| original_name | text | |
| file_path | text | current location; always kept in step with moves |
| content_sha256 | char(64) | indexed; unique among `success` rows |
| page_count | int | |
| status | enum | pending, processing, success, failed, duplicate |
| duplicate_of | uuid FK null | |
| attempts | int | |
| locked_until | timestamptz null | |
| last_error | text null | |
| summary_json | jsonb null | |
| summary_markdown | text null | |
| announcement_type | text null | |
| needs_review | bool | |
| review_reasons | jsonb | list of failed check names and details |
| model | text null | |
| prompt_version | text null | |
| total_input_tokens / total_output_tokens | int | summed over all calls |
| total_cost_usd | numeric(10,4) | |
| created_at / started_at / completed_at | timestamptz | |

**llm_calls**: one row per model call. Columns: id, document_id, kind (single, section, combine, judge), section_index, page_range, model, prompt_version, input_tokens, output_tokens, cache_read_tokens, cost_usd, latency_ms, outcome (ok or error type), error, provider_request_id, created_at.

**eval_runs**: id, kind (offline or online_sample), dataset_version, model, prompt_version, started_at, finished_at, aggregate_scores jsonb, passed bool.

**eval_results**: id, eval_run_id null, document_id null, test_case_id null, check_name, score numeric, passed bool, details jsonb, created_at.

Migrations are managed with Alembic. On startup the worker reconciles: any row whose `file_path` doesn't exist is checked against the other folders and fixed, or flagged in the logs.

### 6.6 Evaluation

**Automatic checks: every summary, in production**
1. **Format:** the JSON is valid against the schema, `key_points` has 3–6 items, and the headline is at most about 120 characters.
2. **Numbers appear in the source:** every number in the summary (normalised: `$25m` ≈ `25,000,000` ≈ `25.0 million`; percentages; per-share values) must be found in the PDF's extracted text (via `pypdf`). If the document has no text layer (scanned), the check is recorded as `unverifiable`, not as a pass.
3. **Tone:** a deny-list of advice and opinion terms, plus no superlatives the source doesn't use.

A failed check sets `needs_review=true`, records the reason in `review_reasons`, and writes an `eval_results` row.

**Model-as-grader**
- The judge sees the source PDF and the summary. It scores **faithfulness** (every claim supported; 1–5, with the unsupported claims listed) and **coverage** (the share of "must include" facts present, when a fact list exists).
- **Online:** a random `JUDGE_SAMPLE_RATE` (default 5%) of successful summaries is graded after saving. This happens off the main path, and a judge failure never fails the document. A faithfulness score of 3 or below sets `needs_review`.

**Offline test set**
- `evals/dataset/`: 30–50 real announcements spread across the `announcement_type` list, including at least one scanned PDF and one document over 100 pages. Each test case is a PDF plus `facts.yaml`.
- `facts.yaml` lists the "must include" facts and figures. It is **drafted by the model** (a `pdfsum eval draft-facts` command using `JUDGE_MODEL`) and marked `reviewed: false` until a person has checked it and set `reviewed: true`. Reports show results for reviewed cases separately.
- `pdfsum eval run` summarises every test case with the current prompt and model, runs the automatic checks and the judge, and stores an `eval_runs` row and a report (Markdown). Passing means: average faithfulness ≥ 4.5, no case below 3, average coverage ≥ 0.85, and a 100% pass rate on format and numbers. All thresholds are configurable.
- **This is the gate:** a change to the prompt or model is accepted only if `eval run` passes and is no worse than the last accepted run.

### 6.7 Tracing and logs

- Every LLM call writes an `llm_calls` row (6.5). Cost is computed from a configured price table per model.
- Logs are structured JSON on stdout. Each line carries `document_id`, `stage` and `attempt`.
- Spans follow the OpenTelemetry GenAI conventions. An OTLP exporter is **off by default** and can be enabled by config to send traces to Langfuse, Phoenix or a similar tool later. No outside observability service is needed in v1.

### 6.8 Configuration (env vars)

`DATABASE_URL`, `ANTHROPIC_API_KEY`, `INPUT_DIR`, `PROCESSED_DIR`, `FAILED_DIR`, `POLL_INTERVAL_SECONDS=30`, `FILE_STABLE_SECONDS`, `SUMMARY_MODEL`, `JUDGE_MODEL`, `PROMPT_VERSION`, `MAX_PAGES_PER_REQUEST=100`, `SECTION_PAGES=40`, `MAX_CONCURRENCY=4`, `MAX_ATTEMPTS=3`, `LOCK_TTL_SECONDS=900`, `JUDGE_SAMPLE_RATE=0.05`, `OTEL_EXPORTER_OTLP_ENDPOINT` (optional).

### 6.9 Operation

- `docker compose up` runs the worker and Postgres. The folders are mounted as volumes.
- CLI: `pdfsum run` (the worker), `pdfsum process <file>` (one-off), `pdfsum retry <id>`, `pdfsum status` (counts by status, recent failures, items needing review), `pdfsum eval draft-facts`, `pdfsum eval run`.
- Graceful shutdown on SIGTERM: finish the current call or release the lock.

### 6.10 Later API (not built now; the design must allow it)

The API will read `documents` by ID or path and return `status`, `summary_markdown` and `summary_json`. Nothing in v1 needs to change for it.

## 7. Left to the builder

- Project layout, module boundaries, and choice of supporting libraries (DB driver, ORM or plain SQL, CLI framework).
- Exact prompt wording within the rules in 6.3.
- Details of the number-normalisation rules.
- Test strategy: unit tests with a faked Claude client; a small number of opt-in live tests.
- Handling PDFs whose page count can't be read before upload (fall back to the token count).

## 8. Open questions (the user's to answer before planning)

1. **Flagged summaries:** is a summary that fails a check held back until a person approves it, or shown anyway? The designer recommends holding it back. That adds review fields and approve/reject/re-run CLI commands.
2. **Lookup key for the website:** which identifier does the website hold for each PDF (ASX announcement ID, ticker, date, filename)? Is it in the filename, and is it unique? It needs to be stored as a column from v1.
3. **Volume and turnaround:** how many PDFs arrive, at peak and per day, and how soon must a summary be ready? High volume means processing several documents at once and a spending cap.
4. **Summary length:** a fixed headline, 3–6 points and key figures for every document, or longer summaries that scale with the document (for example section by section for annual reports)?

## 9. Calls made by the designer (check these)

- **Duplicates and re-drops** (6.1 step 2): re-dropping a failed file retries it; any other match is recorded as a `duplicate` that points to the original.
- **Test set source:** collected by hand from public ASX announcements. The PDFs live outside git, under `EVAL_DATASET_DIR`; `facts.yaml` files and a manifest (filename, SHA-256, type, pages) are kept in git under `evals/`.
- **No alerting in v1:** failures and flagged summaries show only in logs and `pdfsum status`. `pdfsum status --exit-code` returns non-zero when there are new failures or flags, so any scheduler or monitor can hook into it later.
