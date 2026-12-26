# PDF Summaries: Architecture

How the system fits together **right now**. This is a living document: update it, and the diagrams, whenever the system changes. The reasons behind each piece of work live in the dated design docs in `specs/`.

Last updated: 2026-12-26
Covers: v1 pipeline (design: [specs/2026-12-21-pdf-summaries-design.md](specs/2026-12-21-pdf-summaries-design.md)). The read-only API is planned, not built.

## 1. Overview

ASX announcement PDFs are dropped into a folder. A worker picks each one up, summarises it with Claude, checks the summary, stores it in PostgreSQL and files the PDF away. Summaries that fail a check are held back until a person approves them. A website will later read published summaries through a read-only API, looking them up by ASX announcement ID.

Diagrams are editable in draw.io: open the `.drawio.svg` file directly.

The architecture is drawn with the **C4 model**: the same system at three zoom levels, each a separate diagram. Level 1 shows the system as one box, with the people and systems around it. Level 2 opens that box into the separately running parts, which C4 calls *containers* (a running program or a data store, not necessarily a Docker container). Level 3 opens one container, the app, into its main code parts, called *components*.

Colours are the same at every level:
- **dark blue:** a person;
- **mid blue:** our system;
- **lighter blue:** a container;
- **light blue:** a component;
- **grey:** a system outside ours.

Dashed means later or local-only. Each box says its name, its type in [brackets], and what it does. Each arrow says what flows, with the technology in [brackets].

### 1.1 Level 1: system context

![C4 level 1: system context](diagrams/c4-1-context.drawio.svg)

**How to read the diagram.**
- **PDF Summaries** is the whole system, as one box.
- An **upstream process** (not part of this project) drops announcement PDFs into a shared folder.
- The system sends each PDF to the **Claude API** and gets the summary back as JSON. The Claude API is also used to grade a sample of summaries.
- **Two kinds of people** use the system:
  - the **operator / developer** starts and monitors it (Docker Compose and the `pdfsum` command line) and runs the quality tests;
  - a **reviewer** checks summaries that were held back, in Langfuse's web pages.
- A **website** will later read published summaries through a read-only API (dashed: not in v1).

### 1.2 Level 2: containers

![C4 level 2: containers](diagrams/c4-2-containers.drawio.svg)

**How to read the diagram.** The dashed boundary is our system. Everything inside it runs in one Docker Compose project. This is the self-contained stack from [specs/2026-12-22-self-contained-stack-design.md](specs/2026-12-22-self-contained-stack-design.md); §7 lists its services.
- **Worker:** the program that does the work. Every 30 seconds it looks in `input/`, then summarises, checks and files each new PDF.
- **PDF folders:** where PDFs arrive (`input/`) and where they end up (`processed/` or `failed/`). They sit under one parent folder, `data/` by default (§6, `PDF_DATA_DIR`).
- **Database (PostgreSQL):** the official record: each document, its summary and status, every model call, and every check result.
- **Langfuse:** where people look. It shows every step the worker took (traces), the check and judge results (scores), the review queue and test-set runs. The worker sends it data; the reviewer uses its web pages. It runs as several services of its own, shown as one box.
- **LLM:** the worker calls the **Claude API** in production. In local development it calls **Ollama** instead, a free local model runner (dashed: local only).
- **pdfsum CLI:** the same program as the worker, run as a command. The operator uses it for status, a review backup and test-set runs.
- **Later (dashed):** a **read-only API** will serve published summaries from the database to the **website**.

### 1.3 Level 3: components of the pdfsum app

![C4 level 3: components](diagrams/c4-3-components.drawio.svg)

**How to read the diagram.** The dashed boundary is the pdfsum app (the worker and the CLI share one codebase). Each light-blue box is a Python package under `src/pdfsum/`, named in [brackets].
- **Worker loop:** the centre. On each scan it asks **Scanner and register** to find new, fully copied PDFs and record them. It then takes one waiting document at a time and runs the steps.
- **Summariser:** builds the prompt from a versioned prompt file (`prompts/<name>_<version>.md`, loaded by `summarise/prompts.py`; the summary models are in `summarise/schema.py` and the Markdown is rendered by `summarise/render.py`) and sends the PDF through **LLM clients**. It splits large PDFs, then combines the parts. It returns structured JSON, from which it renders Markdown. The code is `summarise/summariser.py`: `summarise_document(pdf_path, n_pages, client, model, settings, on_progress)` returns a `SummaryOutcome` (summary, Markdown, model, prompt version and one `CallRecord` per model call, failed calls included). If `fits_single_request` is true it makes one `single` call. Otherwise (or if that call raises `too_large`) it cuts the PDF into sections of `min(SECTION_PAGES, client.max_pages)` pages, summarises them in parallel (a pool of `min(MAX_CONCURRENCY, client.max_concurrency)` workers, so Ollama runs one request at a time by default, `OLLAMA_MAX_CONCURRENCY=1`; results kept in page order), and sends the section notes as JSON to one `combine` call. If a section is `too_large`, all sections are redone once at half the size; a second `too_large` is raised. A `SchemaError` is re-asked once with the error appended to the prompt; a second one raises `TransientLLMError`. Prompt templates are filled only with their own placeholders (`page_count`, `long_doc`, `first_page`, `last_page`); the notes and error text are appended after. A short document (`n_pages <= LONG_DOC_PAGES`) must have no `sections`: the code empties them on the returned summary whichever path produced it (and logs a `sections_dropped` warning with the count); the raw model text in `llm_calls` is unchanged. Key figures are rendered as `Label: value (p. N)` joined by ` · `, or `value (p. N)` when the label is empty or repeats the value. `on_progress` is called before every model call. If the summariser finally raises, the error carries the records of the calls that ended (`exc.calls`). An interrupt (Ctrl+C) does not wait for sections under way: the finished ones are kept, the others are not sent, and a call under way has no record.
- **LLM clients:** the only code that talks to a model: Claude in production, Ollama locally, and a fake one in unit tests. They all follow one interface (`llm/base.py`: `LLMClient.generate(kind, prompt, schema, model, pdf)` returns an `LLMResult` with the parsed object, raw text, token `Usage`, latency, model, provider and request id; `fits_single_request` says if a PDF fits one request; `max_pages` is the most pages one request may carry; `max_concurrency` is the most requests to send at once). Errors: `TransientLLMError` (retry later), `PermanentLLMError` (fail now; carries a `.reason` such as `too_large`, and for a refusal `call`, the `CallMeta` of the paid call) and `SchemaError` (the answer did not fit the schema; keeps `raw`, `error` and `call`, a `CallMeta` with the usage, model, provider, latency and request id of the paid call; the summariser keeps it on the `CallRecord` and on the failed Langfuse generation). `llm/fake.py` is a scripted client for tests (returns or raises its script in order, records `.calls`; a script item may be a ready `LLMResult`, returned as-is). The adapters are `llm/anthropic_client.py` (`AnthropicClient`) and `llm/ollama_client.py` (`OllamaClient`). `llm/factory.py` (`make_llm_client(settings, role)`) returns the client and the model name for `LLM_PROVIDER` and the role (`summary` or `judge`); it refuses `fake`. Both adapters share one error map and one retry layer (tenacity: 3 tries, exponential backoff with jitter, transient errors only; the SDKs' own retries are off). A timeout is not retried inside the adapter (`LLMTimeoutError`, a `TransientLLMError`): the worker's attempt counter retries it on a later scan. **`LLM_TIMEOUT_SECONDS` is a total limit per model call** (one `generate` or `count_tokens`, all its tries together), enforced by `llm/deadline.py` (`CallDeadline`): httpx timeouts only limit each connect, read and write, so a server that sends a byte now and then would never time out (one Ollama call took about 20 minutes in the Gate 2 run). While a call runs, an httpx request hook (`deadline.attach`) adds httpcore's `trace` extension to each request, which reports the socket of every connection it opens (after TLS too). A timer thread fires at the limit and shuts those sockets down, which wakes a blocked read in any thread and tells the server the client has gone (Ollama then stops generating). The error that follows becomes `LLMTimeoutError`; no try starts after the limit and a retry backoff never sleeps past it; the timer thread is joined before the call returns. Both adapters build their own HTTP clients for this: keep-alive off (so every request opens a connection the hook sees), connect timeout 5 s (`CONNECT_TIMEOUT_SECONDS`, a connect in progress cannot be cut), read/write timeout `LLM_TIMEOUT_SECONDS`. So a call ends within the limit plus at most 5 s, plus the DNS lookup, which cannot be cut. If the limit passes during a try that opened no socket the hook saw (for example an injected client without the hook), nothing can be cut: the deadline logs the error `llm_deadline_unenforced`. A try that ends more than 5 s after the limit logs the error `llm_deadline_overrun`. The constants `CONNECT_TIMEOUT_SECONDS` and `LOCK_RENEW_SECONDS` live in `limits.py`, which imports nothing, so `config.py` can use them. The Ollama adapter sends `think=False` and `num_ctx`/`num_predict`; if the prompt tokens plus the output cap exceed `OLLAMA_NUM_CTX` the input may have been cut, so it raises `PermanentLLMError("too_large")`; `done_reason=length` → `SchemaError`. Rate limit, 5xx (including 529), timeout or connection error → `TransientLLMError`. HTTP 413 or a 400 about size → `PermanentLLMError("too_large")`. Other 4xx → `PermanentLLMError("http_<status>")`. Claude `stop_reason` `refusal` → `PermanentLLMError("refusal")`; `max_tokens`, or JSON that does not fit the schema → `SchemaError` (with the raw text). `llm/costs.py` turns token counts into dollars using the price table `config/prices.yaml`.
- **The three kinds of checker:**
  - **programmatic checks** (plain code: format, numbers, tone);
  - the **LLM judge** (a second model grades a 5% sample);
  - **human review** (holds failed summaries, queues them in Langfuse, and syncs the reviewer's decisions back).
- **Offline test set:** run from the CLI. Its tools (`evals/cases.py`, `add.py`, `draft.py`, `sync.py`) add announcements to the set, draft their answer keys with the judge model and mirror them to Langfuse. `eval run` (`run.py`, `case_run.py`, `gate.py`, `report.py`) reuses the summariser, the checks and the judge on that fixed set, and passes or fails a prompt or model change. `eval rescore` (`rescore.py`) checks the saved summaries of a run again without a model. The arrows from the tools to the LLM clients, Repositories and Langfuse are left out.
- **Repositories** (all the SQL) and the **Tracer** (everything sent to Langfuse) are used by every component. Those lines are left out so the picture stays readable.

### 1.4 Process flow

How one PDF moves through the system, with every decision point. It also marks what each step sends to Langfuse, and where the programmatic checks, the LLM judge and the human judge come in (details in the design, §6.1, and [TRACING_AND_EVALUATIONS.md](TRACING_AND_EVALUATIONS.md)):

![Process flow](diagrams/process-flow.drawio.svg)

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
1. **Arrival** (not traced, log line only). The worker waits until the file has stopped changing: its size and modified time are the same at two scans at least `FILE_STABLE_SECONDS` (10) apart. Only the top level of `input/` is scanned, and names starting with `.` or `~` (hidden, Office lock and macOS `._` files) are skipped.
2. **Register** (span `register`). Register takes a Postgres advisory lock on the file's SHA-256 for the length of its transaction, so two workers never decide on identical content at once. A path that already has a row (a `pending` file stays in `input/` and is seen again on the next scan) is left alone. The trace itself starts when the row is claimed, one `summarise-document` trace per attempt, and ends after "Move". Registration happened in an earlier scan, before there was an attempt, so its span is short and shows what was stored, with the real time in `registered_at`. A file rejected or found to be a duplicate at registration has no trace, only a log line and its row. All attempts for the same PDF are grouped by `document_id`. The worker reads the ASX ID from the filename and fingerprints the file (SHA-256). It then rejects the file (no ID, more than one different ID, or an ID already used for different content), records it as a duplicate, or inserts a `pending` row. Re-dropping a failed file retries it.
3. **Claim** (span `claim`). The worker locks the row and counts the attempt. It then counts the pages: a PDF with more than `MAX_PAGES` (10) pages fails at once as `too_many_pages` and never reaches the summariser (see §4, failures). `pdfsum retry` re-reads the file, so a raised `MAX_PAGES` lets it through.
4. **Summarise** (span `summarise`). One model call for a document that fits in one request. A larger one is split into 40-page sections, each summarised, then combined. Every call is a **generation**, and every generation is also saved as a row in Postgres (`llm_calls`), failed calls included: the worker writes the calls of a finished summary and their totals in the **same transaction** as the summary, so nothing is published without its calls (if they cannot be written, the document is not saved and the attempt fails as transient, `llm_calls_not_recorded`; if the save finds the claim lost, the calls are written on their own, because the model was paid for). The calls of a failed summary (carried on the exception as `exc.calls`) are written, best effort, before the document is failed or retried. Totals (input and output tokens, cost) are added onto the `documents` row, so a retried document keeps the spend of its earlier attempts. While it runs, the summariser calls the worker's `on_progress` before every model call: it beats the heartbeat and renews the document's lock (see Worker).
5. **Call OK?** On an error or invalid output, the worker retries, up to 3 attempts in all. After the last one the file goes to `failed/` and the trace is tagged `failed`.
6. **Programmatic checks** (teal; a span and a score each):
   - **format:** the agreed shape: headline 1–120 characters, 3–6 key points, at most 6 key figures with pages inside the document, and sections by length (none up to `LONG_DOC_PAGES`, otherwise 3–7 with 2–5 points each). A scanned or unreadable document must have all of these lists empty. Each problem is listed as a sentence;
   - **numbers:** every number is in the PDF (`checks/numbers.py`). Numbers are normalised first (`$25m` = `25,000,000`, `42c` = `$0.42`; `42 cps` is read both as 0.42 and as 42), and years, dates and period labels such as `FY26` or `30 June` are ignored. Headline, key point and section numbers may be on any page; a key figure's must be on its page or the page either side. A single letter `m` is millions only when attached and with no unit cue (`15 m @ 2 g/t` is metres); a source `m` that could be either is read both ways, and a summary `850m` also matches a source `850m downhole` if its own sentence or label is about a length and not about money. A summary figure in cents also matches the same number without any mark on a page that names a cents unit, as in a table headed `(cps)`. A bracket holding just a number, `(3.4m)`, is negative; a bracket that starts with a currency or a word is an aside and stays positive, but in a summary `($3.3) million`, or a key figure that is just `($3.3m)`, is read both ways. In the source, a percentage in brackets straight after a company's name, `Cue Pty Ltd (15%), which`, is an ownership share and is read both ways. A source loss written `(3.4m)` matches a positive summary figure only when the sentence says loss or decline. A scanned PDF gives `unverifiable`. Details in [TRACING_AND_EVALUATIONS.md](TRACING_AND_EVALUATIONS.md);
   - **tone:** no advice or opinion words from `config/tone_denylist.txt` (whole word or phrase, ignoring case) in the headline, key points, key-figure labels or sections, unless the source uses the same word. `run_checks` returns all three results (format, numbers, tone) and `needs_review` is true only if one failed;
7. **Save and move** (spans `save`, `move`). The summary is stored and the PDF moves to `processed/`.
8. **Publish or hold.** If every check passed, the summary is published. If any failed, it is held, the trace is tagged `held-for-review` and added to the Langfuse review queue once it is saved, filed and its trace has ended.
9. **Human judge** (pink, score `review_decision`). The reviewer sees the PDF, the summary and why it was held, then chooses:
   - approve: published;
   - reject: stays unpublished;
   - re-run: summarised again, as a new attempt with a new trace.
10. **LLM judge** (purple, its own trace `judge-summary`, score `faithfulness`). It grades 5% of saved summaries chosen at random, plus every scanned PDF. Held summaries are sampled like published ones (the picture shows only the published path). It runs later, when no new PDF is waiting. A score of 3 or below unpublishes the summary and sends it to the human judge; if a person has already approved or rejected it, their decision stands.

Every score is also saved in Postgres, which is the official record; Langfuse is where people look. A Langfuse outage never fails a document. Not shown: the offline test set, which must pass before any prompt or model change (TRACING_AND_EVALUATIONS.md §3.4).

## 2. Components

| Component | What it does | Status |
|---|---|---|
| **Folders** `input/`, `processed/`, `failed/` | The three sit under one parent folder on the host: `data/` in the project folder by default, or wherever the compose-only `PDF_DATA_DIR` points (§6). In the containers they are always `/data/input`, `/data/processed` and `/data/failed`, so stored `file_path` values never change. If `PDF_DATA_DIR` points elsewhere, its three folders must be writable by `APP_UID`/`APP_GID` (`init` reads those from the project folder's owner, not from `PDF_DATA_DIR`). `input/` is where PDFs arrive. Each PDF ends up in `processed/` or `failed/`, renamed `<document_id>_<original_name>.pdf`. Local disk or a mounted share. **Moves never overwrite a file** (`pipeline/files.py`): the worker hard-links the PDF to its new name, which fails atomically if the name is taken, then deletes the original. Where hard links are not allowed (some network shares and bind mounts), it copies into a new file created exclusively and flushes it to disk before deleting the original. A move retried after a crash finishes cleanly. With a hard link, the original and the target are then the same file. With the copy (the normal path in Compose, where the three folders are separate bind mounts and hard links between them always fail), the next start (the startup reconcile) sees a complete target with the source's SHA-256, written after the source, and removes the leftover source (§4, Consistency). | v1 |
| **Worker** (`pipeline/worker.py`, `pdfsum run`) | A Python process that polls `input/` every 30s and runs each PDF through the steps: discover → register → claim → summarise → checks → save → move. It handles one document at a time; sections of a large document can run in parallel (up to the client's `max_concurrency`; one at a time on Ollama). On start it runs the **startup reconcile** (§4, Consistency) before its first scan. Each **tick**: (1) scan `input/` and register every stable file that no row names yet; (2) claim and process each claimable row **once** (a transient failure waits for the next tick, about 30s, rather than using every attempt at once); (3) retry the move of any finished row whose file is still in `input/`; (4) let the online judge grade at most one saved summary. Each database step is its own short transaction. A failing tick is logged and the loop goes on. The summariser is chosen by `LLM_PROVIDER` (`make_summarise`): `anthropic` and `ollama` give `LLMSummariser` (the client from `make_llm_client`, the price table loaded once at start, `summarise_document`), which saves `summary.model_dump()`, the Markdown, the announcement type, the model and prompt version with review state `not_needed`; **checks and hold-or-publish (fails closed):** the checks run for every summariser except the fake one (recognised by its model name `fake`), whatever review state the summariser claims; `SavedSummary` defaults to `pending_review`, so a summary no check has released is never published. After summarising, the worker reads the PDF's page text (`page_texts`), validates the saved JSON back into a `Summary` and runs `run_checks` (format, numbers, tone) with the tone denylist loaded once at start. If any check fails the summary is saved `pending_review` with one `review_reasons` entry per failed check (`{"check", "detail"}`), otherwise `not_needed`. If a check crashes (a bug) the summary is held with reason `{"check": "checks", "detail": {"error": "Type: message"}}`, logged, never published. One `eval_results` row per check (all three, any status) is written in the same transaction as the summary and its `llm_calls` rows (`save_check_results`, `db/evals.py`): if that transaction fails, nothing is published and the attempt fails as transient; `fake` is a fixed placeholder summary saved `pending_review` with reason `fake_summary`, so it is never published. The worker stops at start, with a message, if the provider cannot be used (Claude with an empty `ANTHROPIC_API_KEY`, or an unreadable price table or tone denylist). **Lock renewal:** the `on_progress` callback renews the document's lock (`locked_until = now + LOCK_TTL_SECONDS`, fenced by the claimed `attempts` like the save), at most every 30 s (`LOCK_RENEW_SECONDS` in `limits.py`), under a mutex (the split path calls it from several threads), in its own short transaction. If the renewal finds the row is no longer ours, it raises `LostClaim`, the summariser stops before spending more, the calls already made are recorded, and nothing is saved or moved. A database error during renewal is only logged. | v1 |
| **LLM provider** | Chosen by `LLM_PROVIDER`. **Production: Claude API.** The summary model takes PDFs natively; the judge model grades summaries. **Local development: Ollama** with free models: pages go in as images plus text, at no cost. Model names are configuration. | v1 |
| **PostgreSQL** | The app's own container (`postgres:16.16`, volume `pgdata`, no host port). Holds documents, summaries, review state, the LLM call trace and evaluation results. It is the single source of truth. | v1 |
| **Judges** (`evals/judge.py`) | Two functions that ask the judge model to grade a summary. `judge_faithfulness(client, model, pdf_path, n_pages, summary, *, prompt_version, prompts_dir, before_call)` sends the whole PDF and the summary in one call (a PDF too large for one request raises `PermanentLLMError("too_large")` without a call). `judge_coverage(client, model, summary, facts, *, prompt_version, prompts_dir, before_call)` is text only: the model answers with ids (`CoverageAnswer`), which the code checks and turns into `Coverage`. Both return an `LLMResult`, raise on any failure and never retry. `Facts` (the answer key of a test case) is in `evals/cases.py`. The online judge uses the first; `eval run` uses both. Both make the call through `call_judge` (`evals/judge_call.py`), which opens and ends the Langfuse generation and returns the result or the error with its `CallRecord`; trying again is up to `eval run`, and the stop check up to the worker. Grading rules: TRACING_AND_EVALUATIONS.md §3.3 and §3.4. | v1 |
| **Online judge** (`evals/online.py`, queue in `db/judging.py`) | Grades a sample of saved summaries off the main path. `should_judge` decides once per summary (the sample rate, or always when the numbers were `unverifiable`) and `save_success` stores the decision with the summary (`judge_after`). At the end of a tick, when no document is left to claim and no stop was asked for, the worker calls `judge_next`: it claims at most one due summary, calls the judge model and stores the result (`judge_saved_document`). The call, the grade and the hold commit together; only then does the score go to Langfuse. A score of 3 or below holds the summary, unless a person has already approved or rejected it. It never raises and never changes a document's status. Right before each of its two requests (the size check and the grading) the heartbeat beats and `stop` is checked; once it is set, no request is made and the attempt is given back. `make_judge` returns none for `LLM_PROVIDER=fake`. Claiming and fencing: §4, Consistency. Rules: TRACING_AND_EVALUATIONS.md §3.3. | v1 |
| **Operator CLI** (`pdfsum`) | Runs the worker; retry and status; evaluation; review commands as a **backup** for when Langfuse is down. | v1 |
| **Review service** (`review/service.py`; CLI `pdfsum review`) | `apply_decision` approves, rejects or reruns a `pending_review` summary in one transaction, locking the row. It does nothing (returns False, logs) if the document is not `pending_review`; if `expected_trace_id` is given and is not the row's current `langfuse_trace_id` (the reviewer saw another summary); if `expected_code` is given and is not the code of the summary held now (`summary_code`: 8 characters of a hash over the document id, `completed_at` and the Markdown, so every save changes it); if a Langfuse decision was made before the summary was held (`held_at`); if the score was already applied or is older than the last decision; or if it would approve output of the fake summariser (`model = fake`). Approve and reject set `review_state`; rerun sets `status=pending`, `review_state=not_needed`, `attempts=0` and clears the reasons, and the worker re-reads the PDF from `processed/` (the earlier calls and check rows stay). The reviewer, note and time go to `reviewed_by`, `review_note` and `reviewed_at`. `save_success` clears those three when a new summary is saved (so a re-summarised document shows no reviewer who never saw it) but keeps `review_decision_score_id`, which the sync uses to recognise a decision it already applied. `hold_for_review` marks a document `pending_review`. CLI: `review list` (id, file name, completed time, failed checks), `review show <id>` (headline, Markdown, reasons, the latest check rows and judge grade of the summary held now, the code) and `review approve\|reject\|rerun <id> [--code] [--note] [--by]` (`approve` requires `--code`, the others check it if given; `--by` defaults to the OS user; exit 1 if not applied). After the commit, a CLI decision is also posted to Langfuse as a score, which the sync ignores because a program sent it; if that fails, it is only logged. | v1 |
| **Review sync** (`review/sync.py`, `ReviewSync`) | Puts held summaries in the Langfuse queue and brings decisions back. The worker calls `queue(id)` after each document and `run()` every `REVIEW_SYNC_SECONDS`, between documents and while idle, and at once when the judge has taken a summary down. `run()` asks Langfuse for the decisions on the traces of the rows held now, applies at most one for each through `apply_decision` (an approve only if no other reviewer's score on that trace disagrees), then queues held rows that have no `review_queued_at`. Only scores a person made in the web page, on the trace itself, count. With nothing held it calls nothing. One worker at a time (a Postgres session lock on a connection of its own; no transaction is open during a call to Langfuse). A pass is limited: 4 s per call, no new call after 5 s in either half, the heartbeat beats before each call, and each half ends at its first failed read, so an outage costs one call in each. The next pass starts behind the group that failed. A stopping worker starts no new call. Details: TRACING_AND_EVALUATIONS.md §4. | v1 |
| **Test-set tools** (`evals/cases.py`, `add.py`, `draft.py`, `sync.py`; CLI `pdfsum eval`, commands in `evals/commands.py`) | `cases.py` reads and writes `evals/manifest.yaml` and `evals/cases/<case_id>/facts.yaml` (checked on load, and one PDF cannot be two cases; writes are atomic) and `verify_dataset` finds missing or changed PDFs. `eval add` copies a PDF into the dataset folder as `<case_id>.pdf`. `eval draft-facts` has the judge model draft the missing answer keys (`prompts/draft_facts_<DRAFT_PROMPT_VERSION>.md`, the whole PDF in one call, Ollama unless `--provider anthropic`); code sets `reviewed: false`, the limits and the ids, and lists figures not in the PDF text. Every draft call is written to `llm_calls` (kind `draft_facts`, with the `test_case_id`) as soon as its case ends; nothing is called unless the database is reachable and migrated, and a row that cannot be written stops the run. Draft calls are not traced in Langfuse. `eval sync-dataset` mirrors the cases to the Langfuse dataset `asx-summaries-eval` (item id `asx-summaries-eval-<case_id>`), sends only what changed and archives its own items whose case has left the manifest or has no `facts.yaml`. | In use (Task 5.3) |
| **Offline evaluation** (`evals/run.py`, `case_run.py`, `gate.py`, `thresholds.py`, `budget.py`, `baseline.py`, `report.py`, `rescore.py`, `db/eval_runs.py`; commands in `evals/gate_commands.py`) | `eval run` runs the test set through the current prompt and model, one case at a time, and gates any prompt or model change. `problems_before` finds missing PDFs, prompts or prices before any call. `run_eval` writes the `eval_runs` row, then for each case: `CaseRunner` calls `summarise_document`, `run_checks` and the two judges (one more try after a `SchemaError`), and the calls and results are saved. It never touches `documents`. `BudgetedClient` wraps both model clients, counts the cost and refuses a call once the limit is reached. It remembers that it did, and the run is then stopped whatever error the case ended with. `thresholds.py` reads the limits strictly: no `yes` or `030` for a number, no repeated key or `<<` merge, no value out of range. SIGTERM (`docker stop <container>`) acts like Ctrl+C (`evals/interrupt.py`, also for `draft-facts`): the calls that ended are saved, or their cost is printed if the database is down or hangs (TRACING_AND_EVALUATIONS.md §3.4), and the run stays unfinished. The `eval` service has `stop_grace_period: 30s` for this (Compose's default for a `docker compose run` container is 1 s). `docker compose stop` and `down` do not reach the one-off container of a run: stop the run first. `evaluate_gate` is pure and takes the measures of the reviewed cases, the limits from `EVAL_THRESHOLDS_FILE` and the last accepted run on the cases both share (`share_cases`, which also names the accepted run's cases that were not compared, and why). The provider it checks is the one the clients name, not a setting. Then, in this order: the row is completed, the report is written, Langfuse gets `gate_passed`; the last two cannot change the result. `rescore` reads a finished run, checks its saved summaries again with `run_checks`, copies the judge's rows and uses the same `decide` (measures, comparison, gate) and `save_report` as `run_eval`. It refuses a run whose test set or saved rows are not complete and the same, writes the new run in one transaction, and calls no model and no Langfuse. `eval accept` makes a passed Claude run the baseline. Rules: TRACING_AND_EVALUATIONS.md §3.4. | In use (Task 5.4) |
| **Tracing** (`tracing/tracer.py`, `tracing/langfuse_tracer.py`) | `llm_calls` rows, JSON logs, and one Langfuse trace per attempt (`document_trace`), plus one per judge attempt (`judge_trace`, same session) and one per test case of an eval run (`eval_case_trace`, linked to the run's `experiment`). `Tracer` is the interface; `make_tracer(settings)`, called only by the CLI, returns `LangfuseTracer` or, when tracing is off or a key is missing, `NoopTracer`. The worker opens the trace after the claim and passes the handle to the summariser, so calls made in threads nest under the right step. A tracer method never raises, and none waits more than 4 s. The worker posts one score per check right after the save commits. `tracing/langfuse_setup.py` creates the score config and the queue (`pdfsum langfuse setup`). | v1 |
| **Langfuse (self-hosted)** | Where people work. **Traces:** one per document, with every step and model call (prompt, output, tokens, cost, time) and the check and judge scores. **Human review:** the "Summary review" annotation queue, where reviewers approve, reject or re-run held summaries. **Evaluation:** the test-set dataset and experiment runs, with pass/fail. Runs as six services of the same Compose project (`compose.langfuse.yaml`, Langfuse's official file, pinned to v4.101.0). Its organisation, project, API keys and admin login are created on first start from `.env`. | v1 |
| Read-only API | Looks up a summary by ASX announcement ID and returns it only when published. | later |
| Website | Shows a summary icon per PDF, using the API. | later, not ours |

## 3. Tech stack

The full list, with versions and the reason for each, is in [TECH_STACK.md](TECH_STACK.md). In short:
- Python 3.12+, PostgreSQL 16+, and Docker Compose. The app runs from one image (`Dockerfile`), and the whole stack is one Compose project.
- **LLM:** Claude in production, Ollama locally. The worker talks to one LLM interface with two adapters:

| | Claude adapter (production) | Ollama adapter (local development) |
|---|---|---|
| PDF input | Native `document` block | Pages rendered to images (pypdfium2) plus page text |
| Pages per request | `MAX_PAGES_PER_REQUEST` (100) **and** the token count (`count_tokens`) under 80% of `SUMMARY_CONTEXT_TOKENS` | `OLLAMA_MAX_PAGES_PER_REQUEST` (5; on CPU a 5-page request takes about 3–5 minutes, safely inside the 600 s timeout) |
| Structured output | Structured outputs (`output_config.format`, JSON schema; we validate the text ourselves and check `stop_reason` first) | `format` JSON schema |
| Cost recorded | From the price table | 0 |
| Can approve a prompt or model change | **Yes**: the evaluation gate runs here | No: local eval runs are for information only |

## 4. Data model (PostgreSQL)

### Statuses

- **`status`:** `pending` → `processing` → `success` | `failed`, plus `duplicate`. `duplicate` is a final status for a file whose content was already summarised.
- **`review_state`:** `not_needed` | `pending_review` → `approved` | `rejected`.
- **Published:** a summary is published (`is_published`) only when `status=success` and `review_state` is `not_needed` or `approved`. The worker sets the review state and reasons (`review_reasons`) from the checks (LLM path) or the fake summariser's fixed reason. A fake summary (`LLM_PROVIDER=fake`) is saved `pending_review` with reason `fake_summary`, so it is never published (user decision, 2026-12-24).

### documents

| column | type | notes |
|---|---|---|
| id | uuid PK | |
| asx_announcement_id | text null | **the lookup key the website uses**; read from the filename; unique where not null (a file with no ID, an ambiguous one, or an ID already used by different content stores NULL in its `failed` row, with the reason in `last_error`; a `duplicate` row also stores NULL, because the original keeps the ID) |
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
| review_state | enum | not_needed, pending_review, approved, rejected |
| reviewed_by / reviewed_at / review_note | text / timestamptz / text | null until reviewed; from Langfuse (`Langfuse user <id>`, the time of the decision, the comment) or the CLI |
| langfuse_trace_id | text null | the latest attempt's Langfuse trace: a random id, cleared by each claim, then stored when the trace starts and only while the claim is ours |
| review_queued_at | timestamptz null | when this summary's trace was put in the Langfuse review queue; null: not there yet, so the sync tries again. Cleared by each claim (migration `0004`) |
| review_decision_score_id | text null | last Langfuse score applied, so it is not applied twice; null after a CLI decision |
| held_at | timestamptz null | when the summary last went into `pending_review` (at its save, or when the judge took it down). A reason added to a held row does not change it. A Langfuse decision older than this is refused. Cleared by each claim. Migration `0005` fills it for rows held before, with `completed_at`: until then only the save could hold a summary |
| judge_after | timestamptz null | when the online judge may grade this summary; null: nothing to do. Set with the summary, moved forward by each judge attempt and after a failed one, null again when graded or given up. Cleared by each claim (migration `0005`) |
| judge_attempts | int | how often the judge was tried on this summary; an attempt cut short by a stop is given back; back to 0 with each claim (migration `0005`) |
| is_published | bool, generated | see Statuses |
| model | text null | |
| prompt_version | text null | |
| total_input_tokens / total_output_tokens | int | summed over all calls |
| total_cost_usd | numeric(10,4) | |
| created_at / started_at / completed_at | timestamptz | |

### Other tables

- **llm_calls:** one row per model call.
  - A call made for the offline test set has no `document_id`; `test_case_id` (text, migration `0006`) names its case and `eval_run_id` (uuid, foreign key to `eval_runs`, migration `0007`) its run; the run is null for `draft_facts`. Written by `record_case_calls`, which builds the same row as `record_calls`. `prompt_version` is the summary's or the judge's, depending on the call.
  - Columns: id, document_id, kind (single, section, combine, judge, draft_facts), section_index, page_range, model, prompt_version, input_tokens, output_tokens, cache_read_tokens, cost_usd, latency_ms, outcome (ok or error type), error, provider_request_id, langfuse_trace_id, langfuse_observation_id, test_case_id, eval_run_id, created_at.
  - `langfuse_trace_id` and `langfuse_observation_id` (text, null when nothing was traced; migration `0003`) name the call's generation in Langfuse.
  - Types: `kind`, `outcome` are plain text, not enums. `cost_usd` is numeric(10,6).
  - Written by `db/llm_calls.py` `record_calls`. A failed call has `outcome` set to the error class (`TransientLLMError`, `PermanentLLMError`, `SchemaError`) and its `error` text. A `SchemaError` call and a refusal by Claude were answered and paid for, so they also have their tokens, cost, latency and request id, and they count in the document's totals; other failed calls have no tokens and no cost. `page_range` is `first-last`. Cost uses the call's provider, so Ollama calls cost 0.
- **eval_runs:** one row per `eval run`, written when it starts and completed when it ends (`db/eval_runs.py`). `eval rescore` adds a complete row at once.
  - Columns: id, kind (plain text: offline or online_sample), dataset_version (not used), model, prompt_version, started_at, finished_at, aggregate_scores jsonb, passed bool, and from migration `0007`: run_name (unique), provider, judge_model, judge_prompt_version, report_path, thresholds jsonb, cases jsonb, reasons jsonb, accepted_by, accepted_at.
  - `finished_at` and `passed` stay null until the end, so a run that was cut off shows as unfinished, never as passed. One stopped by the spending limit is finished, with `passed` false and the reason in `reasons`.
  - `cases` lists what each case was then: `{"case_id", "reviewed", "pdf_sha256", "facts_sha256"}`. A later run is compared only on cases where all of it is the same.
  - `thresholds` are the limits used. `aggregate_scores` = `{"reviewed", "unreviewed", "baseline"}`: the measures of each group, and the comparison (`run_id`, `note`, `now`, `before`, and `left_out`: `case_id` and `reason` of each case of the accepted run that was not compared). A re-score also has `rescored_from`, the id of the run it was made from.
  - The baseline is the passed anthropic run with the latest `accepted_at`.
- **eval_results:** id, eval_run_id null, document_id null, test_case_id null, check_name, score numeric, passed bool, details jsonb, created_at.
  - Online judge (`save_grade`): one row with `check_name` `faithfulness` per graded summary, with `score` 1–5, `passed` = above 3, and `details` = `{"status", "unsupported_claims", "tone_issues", "notes", "judge_model", "judge_prompt_version"}`. A summary that could not be graded has `score` and `passed` null, `status` `not_graded` and the `reason`.
  - Test cases (`db/eval_runs.py` `save_case`): `eval_run_id` and `test_case_id` set, `document_id` null. One row each for `format`, `numbers`, `tone` (as for live checks), `faithfulness` (`score` 1–5), `coverage` (`score` 0–1, `present_ids` and `missing_ids`), `must_not_include_hits` (`score` = count, `hits`), and `error` (`reason`) if the case was not fully measured. `summary` keeps the case's summary (`details` = the summary's JSON, `score` and `passed` null) for `eval rescore`; it is no result, and whatever reads results skips it. What was not reached has no row.
  - Live checks (`db/evals.py` `save_check_results`): one row per check (`format`, `numbers`, `tone`) per summary, with `document_id` set, `eval_run_id` and `test_case_id` null, `passed` true / false / null for `pass` / `fail` / `unverifiable`, and `details` = `{"status": ..., ...check details}`. Written in the same transaction as the summary and its `llm_calls`.

### Indexes

| index | on | purpose |
|---|---|---|
| `uq_documents_asx_announcement_id` | documents(asx_announcement_id), unique | lookup key for the website; NULLs are allowed and not compared |
| `ix_documents_content_sha256` | documents(content_sha256) | find a file by content (duplicate check) |
| `uq_documents_content_sha256_success` | documents(content_sha256), unique, where `status='success'` | one summary per content; failed or duplicate rows may share a SHA |
| `ix_documents_claimable` | documents(status, locked_until), where `status IN ('pending','processing')` | the claim query: finds pending rows and expired locks without scanning finished rows |
| `ix_documents_judge_after` | documents(judge_after), where `judge_after IS NOT NULL` | the online judge's claim query: only the few summaries waiting to be graded |
| `ix_llm_calls_document_id` | llm_calls(document_id) | list a document's model calls and sum its cost |
| `ix_llm_calls_eval_run_id` | llm_calls(eval_run_id) | sum the cost of one eval run |
| `ix_eval_results_eval_run_id` | eval_results(eval_run_id) | list the results of one eval run |
| `uq_eval_runs_run_name` | eval_runs(run_name), unique | two runs that start in the same minute get different names |

### Consistency

- **Claiming work:** one statement picks a `pending` row, or a `processing` row whose lock has expired, with `SELECT … FOR UPDATE SKIP LOCKED`, and sets `processing`, `locked_until` (database clock, `now()` + `LOCK_TTL_SECONDS`) and `attempts + 1`. Several workers would be safe. A claimable row with no announcement ID is failed for good (`missing_announcement_id`, logged).
- **Crashed or slow workers:** before claiming, an expired `processing` row that has already used `MAX_ATTEMPTS` becomes `failed` with `last_error='lock_expired'` and is never handed out. A reclaim below the cap also records `last_error='lock_expired'`.
- **Fencing token:** `attempts` is the token. `Claimed.attempts` is passed back to `save_success` and `record_failed_attempt`, which only act on a `processing` row whose `attempts` still match. If the row was reclaimed meanwhile, the late call raises `LostClaim` and changes nothing. A second success with the same content raises `DuplicateSuccess`.
- **Claiming a summary to judge** (`db/judging.py`): one statement picks a `success` row with `judge_after <= now()`, with `FOR UPDATE SKIP LOCKED`, counts the attempt and moves `judge_after` forward by the lock time. That commits before the model call, so a crash counts as an attempt and two workers never grade one row at once. The lock time (`judge_lock_seconds`) is `LOCK_TTL_SECONDS`, or 2 × (`LLM_TIMEOUT_SECONDS` + 5) + 30 s if that is longer (1240 s by default), because the judge sends two requests and its lock is not renewed. The result is stored under the row lock, and only if the row still holds the same summary (`status`, `completed_at`, trace) and the same claim (`judge_attempts`); if not, only the model call is recorded. A failed attempt is due again after 5 minutes, then after 30 (`RETRY_DELAYS`). A new summary is due 30 s after its save (`SETTLE_SECONDS` in `limits.py`, which is also how long the review sync leaves a new row alone). A row whose last attempt never reported back is closed as not graded (`attempts_used_up`).
- **Order of operations:** the database is updated before a file is moved.
- **Time limits** (`db/engine.py`, every engine the app makes; the one setting is `DATABASE_TIMEOUT_SECONDS`, 10 by default). No database call waits for ever:
  - Postgres ends a statement after 10 s (`statement_timeout`), or a wait for a lock after 8 s (`lock_timeout`, 80% of it).
  - The app gives up on an answer after 12 s (2 s more) and closes the connection. Only this helps against a frozen database: it cannot end its own statements, and its kernel still confirms what arrives, so no TCP limit notices.
  - A connect gets 4 s for each address. Keepalives (after 5 s idle, 3 tries 2 s apart) and `tcp_user_timeout` (12 s, on Linux) notice a lost machine or network.
  - The pipeline's own locks are held for a few short statements (milliseconds); no transaction is open while the app waits for a model, Langfuse or a file move. A tick that hits a limit is logged (`tick_failed`) and the next one tries again.
  - Migrations make their own engine and have none of these limits.
- **What each failure does to a claimed row** (`pipeline/worker.py`):
  - `PdfUnreadable` (encrypted, corrupt, no pages): failed at once, `last_error` is the reason, the model is never called. "Encrypted" means the PDF needs a password to open. PDFs locked only against copying or printing (empty password, as all real ASX files are) are decrypted in memory and processed (revised 2026-12-24); pages sent to a model are always re-written or rendered, never the raw encrypted bytes.
  - More pages than `MAX_PAGES` (default 10): failed at once, `last_error='too_many_pages'`, logged as `document_too_long` with `pages` and `max_pages`; the model is never called and the file moves to `failed/`. Long-document summarising (split and combine) is built but switched off by `MAX_PAGES` until a later phase.
  - File gone after the claim: failed at once, `last_error='file_missing'`.
  - `OSError` while reading the PDF (a lock, a share hiccup) and `TransientLLMError`: counts an attempt; failed after `MAX_ATTEMPTS`. An unexpected error from the summariser is logged with its traceback and counts the same way.
  - `PermanentLLMError`: failed at once.
  - `LostClaim` (another worker reclaimed the row): a warning, and this worker drops its work.
  - `DuplicateSuccess` (the same content was summarised meanwhile): the row becomes `duplicate`, `duplicate_of` the success row, and keeps its announcement ID; the file goes to `processed/`.
  - On success the summary and the file's final path are saved in one transaction, then the file is moved. A finished row's file goes to `processed/` (success, duplicate) or `failed/`; a file already in that folder (a retry read from `failed/`) is not moved or renamed again.
- **Startup reconcile** (`pipeline/reconcile.py`, runs before the first scan). Because the database is always updated first, a crash can only leave a row that names a file's final place while the file is still where it was. Reconcile repairs each case, logs every step, and never lets one bad file stop the rest:
  - **(a) Row committed, file not moved** (register or save, then a crash): the file is found in `input/` by original name and SHA-256, or in the other folder as `<document_id>_<name>`, and the move is finished. Of several rows with the same name and content, the one whose file is missing is repaired. The scan does the same check before registering a file no row names, so such a file is never registered twice.
  - **(c) Retry reset committed, old copy not deleted:** a `failed/` file that no row names is deleted only when its SHA-256 equals its row's content and that row's own file exists. Any other unnamed file in `processed/` or `failed/` is logged at warning as an orphan and left alone.
  - **(d) A move failed** and the row points back at `input/`: the move is retried at start and on every tick; each failure is logged as an error. Rows that `claim_next` failed (`missing_announcement_id`, `lock_expired`) are filed the same way.
  - **Copy finished, source not yet removed** (the crash came after the copy fallback's flush). **Only at startup:** the row's target exists with the input file's SHA-256 and the row's original name, and the input file existed before the target was written (its ctime is not later than the target's). The move is treated as finished and the input copy is removed (`leftover_copy_removed`, a warning naming both paths), so it is never registered as a new document. Such a leftover exists only because a worker died, and every start reconciles before its first scan, so the scan never removes a file: there an identical file under the same name is a person's re-drop and gets its own `duplicate` row as usual. If the ctime check fails or cannot be made, the file is registered too; the guard never falls back to deleting.
  - **(e) A partial file at the target** (a hard crash during the copy fallback): the move refuses to overwrite it (`move_blocked`, an error naming both paths) and the source stays in `input/`, with the row pointing at it.
  - A row whose file cannot be found anywhere is logged as an error (`document_file_missing`) at every start.
- **Clearing a blocked move (operator).** The log line `move_blocked` names the `source` (in `input/`) and the `target` (`processed/` or `failed/<document_id>_<name>`). Check the target: if it is shorter than the source or does not open, it is a partial copy. Delete the target; the worker finishes the move on its next scan (about 30s). Never delete the source.

## 5. Tracing and logs

The full detail is in [TRACING_AND_EVALUATIONS.md](TRACING_AND_EVALUATIONS.md): trace structure, score catalogue, review sync and failure modes.

- **One `llm_calls` row per model call.** Cost is computed from a configured price table per model and, for a document's calls, summed onto the document row.
- **Logs** are structured JSON on stdout. Each line carries `document_id`, `stage`, `attempt` and, when traced, `trace_id`.
- **Langfuse (self-hosted)** is where traces are viewed. The worker sends one trace per attempt through the Langfuse Python SDK, which is built on OpenTelemetry. The attempts of one document share a Langfuse session.
  - The trace has a span per step and a generation per model call.
  - It carries `document_id`, `asx_announcement_id`, the provider, the model and the prompt version.
  - Check and judge results are attached as scores.
- **Evaluation in Langfuse.** The offline test set is mirrored as a Langfuse dataset, and each `pdfsum eval run` is a Langfuse experiment run, so prompt and model versions can be compared case by case. Our code decides pass/fail and writes it to Postgres **and** to Langfuse as a `gate_passed` score (design §6.4).
- **Human review in Langfuse.**
  - Held summaries are added to the "Summary review" annotation queue through the Langfuse API, and `review_queued_at` records it. A failed add is tried again on each sync.
  - Reviewers set the `review_decision` score (`approve`, `reject` or `rerun`).
  - The worker copies decisions into Postgres every 60s (`REVIEW_SYNC_SECONDS`), between documents. A decision counts only for the trace it was made on, checked under the row lock.
  - Publishing is decided only in Postgres. If Langfuse is down, held summaries just stay unpublished (design §6.5).
- **Postgres stays the source of truth** for documents, publishing and review state. The `llm_calls` table is written whatever happens. If Langfuse is down, failing or hanging, the worker logs `langfuse_unavailable` and carries on; tracing never fails a document. If Langfuse hangs, a held document waits up to 4 s for its queue call.
- `LANGFUSE_ENABLED=false` turns sending off, for example in tests. `LANGFUSE_ENABLED=true` without both keys logs `tracing_off` once at start and sends nothing.

## 6. Configuration (environment variables)

All configuration comes from the environment. `.env.example` documents every key, and `.env` is git-ignored.

| Group | Keys |
|---|---|
| Secrets | `ANTHROPIC_API_KEY`, `DATABASE_URL` |
| Database | `DATABASE_TIMEOUT_SECONDS=10` (at least 1): the most one statement may take (§4, Consistency, "Time limits") |
| Folders | `INPUT_DIR`, `PROCESSED_DIR`, `FAILED_DIR` (host runs default to `./data/input` etc.; Compose sets `/data/...`), `EVAL_DATASET_DIR` (test-set PDFs; host default `./evals/dataset`, Compose sets `/data/eval`) |
| Announcement ID | `ASX_ID_PATTERN` (default `(?<!\d)(\d{8})(?!\d)`: exactly 8 ASCII digits in the filename; only the first capture group is used; more than one different match fails the file as `ambiguous_announcement_id`) |
| Worker | `POLL_INTERVAL_SECONDS=30`, `FILE_STABLE_SECONDS=10`, `MAX_CONCURRENCY=4`, `MAX_ATTEMPTS=3`, `LOCK_TTL_SECONDS=900`, `HEARTBEAT_FILE=/tmp/pdfsum-worker.heartbeat` |
| LLM provider | `LLM_PROVIDER` (`anthropic` \| `ollama` \| `fake`; default `ollama`; `fake` writes a fixed placeholder summary (held back as `pending_review`, never published), for tests and demos), `OLLAMA_BASE_URL`, `OLLAMA_SUMMARY_MODEL`, `OLLAMA_JUDGE_MODEL`, `OLLAMA_MAX_PAGES_PER_REQUEST=5`, `OLLAMA_MAX_CONCURRENCY=1` (one CPU-only Ollama works on one request at a time; the summariser runs `min(MAX_CONCURRENCY, client.max_concurrency)` section calls at once), `OLLAMA_NUM_CTX=32768` (Ollama context window; its default 4096 is too small for page images), `LLM_TIMEOUT_SECONDS=600` (a total limit per model call, all tries included, both providers; a call ends within it plus at most 5 s, plus the DNS lookup, which cannot be cut, see LLM clients; startup fails unless `LLM_TIMEOUT_SECONDS` + the 5 s connect timeout + the 30 s lock renewal interval (`LOCK_RENEW_SECONDS`) is less than `LOCK_TTL_SECONDS`, so a model call never outlives the document's lock; the defaults give 635 < 900), `LLM_MAX_OUTPUT_TOKENS=8000` (Claude `max_tokens`, Ollama `num_predict`) |
| Models and prompts | `SUMMARY_MODEL`, `JUDGE_MODEL` (Claude), `PROMPT_VERSION` (default `v2`: the `summarise`, `section` and `combine` prompts, which share one version. `v2` differs from `v1` only in asking for a shorter headline; accepted by the user on 2026-12-26), `JUDGE_PROMPT_VERSION` (default `v1`: the version of the two judge prompts, apart from the summary's), `DRAFT_PROMPT_VERSION` (default `v2`: the `draft_facts` prompt, apart from the judges', so changing it does not touch live grading), `PROMPTS_DIR` (default `prompts`: where `prompts/<name>_<version>.md` is read from; the app image copies the folder to `/app/prompts`), `PRICES_FILE` (default `config/prices.yaml`: USD per million tokens, `input`, `output` and `cache_read`, per Claude model; the image copies `config/` to `/app/config`). Cost = tokens × price ÷ 1,000,000, rounded to 6 places; an unlisted model or any Ollama model costs 0. `TONE_DENYLIST_FILE` (default `config/tone_denylist.txt`: advice and opinion words for the tone check, one per line, `#` comments allowed) |
| Page limit | `MAX_PAGES=10` (PDFs with more pages fail as `too_many_pages`; longer documents come in a later phase) |
| Large documents | `MAX_PAGES_PER_REQUEST=100`, `SUMMARY_CONTEXT_TOKENS=1000000` (Claude's context window; a PDF is one request only under 80% of it), `SECTION_PAGES=40`, `LONG_DOC_PAGES=20` |
| Evaluation | `JUDGE_SAMPLE_RATE=0.05` (0 to 1; startup fails outside that). The online judge also uses `JUDGE_PROMPT_VERSION`, `MAX_ATTEMPTS` (3 attempts per summary) and the provider's judge model. `EVAL_THRESHOLDS_FILE` (default `config/eval_thresholds.yaml`, copied into the image with `config/`): the gate's limits and the default spending limit of one `eval run`; a missing, misspelt or out-of-range limit stops the command |
| Langfuse | `LANGFUSE_ENABLED`, `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_REVIEW_QUEUE` (default "Summary review"), `REVIEW_SYNC_SECONDS=60` (at least 1) |

**Defaults inside Compose.** `DATABASE_URL` defaults to host `postgres`, `OLLAMA_BASE_URL` to `http://ollama:11434`, `LANGFUSE_HOST` to `http://langfuse-web:3000`, and both local models to `lfm3-vl:2b-q4_K_M`. The default `DATABASE_URL` has no password: Compose builds the real one for each app service from `POSTGRES_PASSWORD`, so the password exists in one place only.

**Compose-only keys.** They sit below the line `# ==== Docker Compose only (not read by the app) ====` in `.env.example`. The app ignores them; a test checks that every variable used in the compose files is documented there.

| Key | Use |
|---|---|
| `COMPOSE_PROFILES` | `ollama` starts our own Ollama; empty for a Claude-only setup |
| `APP_UID`, `APP_GID` | The user `worker` and `migrate` run as. `init` writes the project folder's owner, or 10001 (the image's user) when the folder is owned by root, as on Docker Desktop; empty means 10001 |
| `PDF_DATA_DIR` | Host folder holding `input/`, `processed/` and `failed/`; bind-mounted to `/data/...` in `worker` and `dev`. Empty means `./data`. `init` leaves it empty |
| `EVAL_DATA_DIR` | Host folder of the test-set PDFs (the dataset folder, with `incoming/`); bind-mounted to `/data/eval` in `eval` and `dev`. Empty means `./evals/dataset` |
| `LANGFUSE_WEB_PORT` | Published port of the Langfuse web page (`127.0.0.1` only); default 3000 |
| `POSTGRES_HOST_PORT` | Published port of the app database (`127.0.0.1` only), so a desktop database tool can connect; empty means 5433. `init` leaves it empty |
| `POSTGRES_PASSWORD` | The app database password (the only copy) |
| `LANGFUSE_POSTGRES_PASSWORD`, `CLICKHOUSE_PASSWORD`, `MINIO_ROOT_PASSWORD`, `REDIS_AUTH`, `NEXTAUTH_SECRET`, `SALT`, `ENCRYPTION_KEY` | Langfuse's own secrets. MinIO's password is also its S3 secret. |
| `LANGFUSE_INIT_*` | The organisation, project, admin email, name and password created on Langfuse's first start. The project's API keys are `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`. |

`docker compose run --rm init` (`pdfsum init-env`) copies `.env.example` to `.env` and fills every empty secret with a random value. It never overwrites a value that is set.

## 7. Operation

- **Services (Compose project `pdfsum`):**

| Service | What it is | Runs |
|---|---|---|
| `postgres` | The app database, volume `pgdata`, healthcheck. Published on `127.0.0.1:${POSTGRES_HOST_PORT:-5433}` | Always |
| `ollama` | `ollama/ollama:0.40.25`, volume `ollama-models`, CPU only | Profile `ollama` (on by default) |
| `langfuse-setup` | App image: `pdfsum langfuse setup --retry-seconds 60 --exit-zero`. Creates the `review_decision` score and the review queue unless they exist, then exits. After a minute without success it logs an error and still exits 0. Waits for `langfuse-web` healthy | Every `up` (one-shot) |
| Langfuse: `langfuse-web`, `langfuse-worker`, `clickhouse`, `minio`, `redis`, `langfuse-postgres` | Official compose file, pinned v4.101.0; headless first-start set-up | Always |
| `migrate` | App image (as `APP_UID:APP_GID`), `alembic upgrade head`, then exits. Waits for `postgres` healthy | Every `up` (one-shot) |
| `ollama-init` | `ollama/ollama:0.40.25`: pulls `OLLAMA_SUMMARY_MODEL` and `OLLAMA_JUDGE_MODEL` into the `ollama-models` volume only when missing (`ollama show … \|\| ollama pull …`), then exits. The first `up` downloads the model; later ones do not | Profile `ollama` (one-shot) |
| `worker` | App image, `pdfsum run`, as `${APP_UID:-10001}:${APP_GID:-10001}` (never root). Healthcheck `pdfsum healthcheck`: healthy while the heartbeat file is newer than `max(2 × POLL_INTERVAL_SECONDS, LLM_TIMEOUT_SECONDS) + 60` s, that is, longer than any one model call may take. The worker beats at every model call (so at every section too) as well as every loop, but not from a background thread, which would hide a stuck loop. `pdfsum run` deletes the file before anything else (and `run_forever` again before its startup), because a restarted container keeps its `/tmp` and an old beat would make a worker that fails at start look healthy (`start_period` 120 s covers the startup reconcile), so `up --wait` fails when the worker cannot start. Bind mounts `./input`, `./processed`, `./failed` at `/data/...` (`INPUT_DIR` etc. point there). Waits for `postgres` healthy, `migrate` and `ollama-init` completed (`required: false`, so it starts without the `ollama` profile), `langfuse-web` healthy and `langfuse-setup` completed (`required: false`, so a failed set-up never stops it). `restart: unless-stopped` | Always |
| `eval` | App image, `pdfsum eval <command>` (`add`, `draft-facts`, `sync-dataset`, `run`, `rescore`, `runs`, `accept`), as `APP_UID:APP_GID`. The worker's environment; mounts `./evals` at `/app/evals` and the dataset folder at `/data/eval`. Waits for `postgres` healthy, `migrate` done, `langfuse-web` healthy and, with the `ollama` profile, `ollama-init`. `evals/cases/`, `evals/reports/`, `evals/dataset/` and `incoming/` come with the clone (`.gitkeep`), so Docker never creates them as root | `docker compose run --rm eval <command>` (profile `eval`, one-shot) |
| `init` | App image, run as root: `pdfsum init-env` writes `.env` (mode 0600, owned by the folder's owner) with random secrets | `docker compose run --rm init`, once |
| `test` | App `dev` image: ruff, mypy, pytest. Mounts the Docker socket so database tests can start a throwaway Postgres. Runs as root: Docker Desktop's socket is owned by root, and on Linux the `docker` group id varies by host | `docker compose run --rm test` |
| `dev` (`compose.yaml`) | App `dev` image, `sleep infinity`: the dev container (below). Same environment and folder mounts as `worker`, plus the Docker socket (root, as for `test`). No published ports | Profile `dev`, opened by VS Code |

  `migrate`, `ollama-init` and `langfuse-setup` live with the worker because `docker compose up -d --wait` (Compose v5.1.4) exits 1 when a one-shot container has already exited (even with code 0) and no service waits for it. It is reliable only when a long-running service depends on the one-shot with `service_completed_successfully`. That service is the worker.
- **The worker's settings.** Compose sets `DATABASE_URL` (from `POSTGRES_PASSWORD`), the three folders and `EVAL_DATASET_DIR`; every other app setting is listed with no value (`x-app-environment` in `compose.yaml`), so Compose passes it through from `.env` when it is set there, and the app default applies when it is not. A test checks that the list covers every setting and that the `dev` service has the same environment.
- **Ports:** two are published, both on `127.0.0.1` only: `langfuse-web` on `${LANGFUSE_WEB_PORT:-3000}` and `postgres` on `${POSTGRES_HOST_PORT:-5433}` (container port 5432), so a desktop database tool can browse the app database (user decision, 2026-12-24). Services talk over the Compose network (`postgres:5432`).
- **Start:** `docker compose up -d --wait`. **Stop, keep data:** `docker compose down`. **Remove everything, including data:** `docker compose --profile "*" down -v --remove-orphans`. `down -v` only removes the volumes of services in active profiles, so the command names every profile; then it also takes the dev container, `dev-venv` (declared in `compose.yaml`) and `ollama-models` when the profile is off. Plain `down` with the dev container running leaves it and the network ("Resource is still in use"); `--remove-orphans` stops it too. On a fresh clone, run `docker compose run --rm init` first. The PDF folders are bind mounts and are never deleted. They are in git with a `.gitkeep` each (contents ignored), so a clone creates them owned by the host user; Docker would create missing ones as root on Linux.
- **Quality checks with only Docker:** `docker compose run --rm test`.
- **Dev container** (developers only, never production). `.devcontainer/devcontainer.json` opens the project in the `dev` service (`compose.yaml`, `workspaceFolder` `/workspace`). It starts `postgres`, `migrate`, `ollama`, `ollama-init`, `langfuse-web` and `dev`, but not `worker`, so the worker run under the debugger is the only one taking files (stop the compose worker with `docker compose stop worker` if it is running). The dev container runs as root (the Docker socket); on a Linux host the files it creates are root-owned, which does not stop the worker (as the host user) from moving them, since a move depends on the folder's permissions. The repo is bind-mounted at `/workspace`; a named volume `dev-venv` holds `/workspace/.venv` (the host's `.venv` has Windows builds), filled by `uv sync --frozen` when the container is created. VS Code's launch configs (`.vscode/launch.json`) are "Debug worker", "Debug CLI: process file" and "Debug current test". `shutdownAction` is `none`, so closing VS Code leaves the stack running.
- **The app image:** `Dockerfile`, Python 3.12 slim, built from `uv.lock`, non-root user. Base `python:3.12.16-slim` pinned by digest. Stage `runtime` has production libraries; stage `dev` adds the dev tools and `tests/`.
- **Memory and CPU:** Ollama runs on the CPU here, because Docker Desktop on Windows cannot pass the GPU to containers.
- **CLI commands:**
  - `pdfsum run`: the worker. SIGINT and SIGTERM stop it after the current document.
  - `pdfsum process <file>`: register one file and process it now, without the stability wait; it is filed in `processed/` or `failed/` like any other. Exits 1 if it failed.
  - `pdfsum retry <id>`: a `failed` row goes back to `pending` with `attempts=0`; its file is read from where it is (usually `failed/`) and is not renamed again. Refused for a row with no announcement ID (rename the file and drop it again) or whose file is missing.
  - `pdfsum status`: counts by status, recent failures and items needing review. With `--exit-code` it exits non-zero when there are new failures or flags.
  - `pdfsum review list | show | approve | reject | rerun`: a backup for reviewing in Langfuse. Decisions are also posted to Langfuse. `approve` needs the `--code` that `show` prints and refuses output of the fake summariser (exit 1).
  - `pdfsum langfuse setup`: creates the `review_decision` score config and the review queue in a new Langfuse project. Running it again is safe. It exits 1 on failure; `--retry-seconds N` keeps trying and `--exit-zero` hides the failure from the exit code (compose uses both).
  - `pdfsum eval add <pdf> --kind <kind> | draft-facts [--provider ollama\|anthropic] | sync-dataset`: the test set (the `eval` service). `draft-facts` exits 1 if any case failed.
  - `pdfsum eval run [--provider ollama\|anthropic] [--max-cost-usd N]`: runs the test set and the gate. Ollama unless anthropic is typed. Exits 0 if it passed, 1 if not (a local run always 1). `pdfsum eval rescore <run_id>` checks a finished run's saved summaries again with today's checks and limits, without a model, and makes a new run; same exit codes, and 1 with nothing written if it is refused. `pdfsum eval runs` lists the latest 20 with their ids. `pdfsum eval accept <run_id> [--by]` makes a passed Claude run the baseline (`--by` defaults to the OS user); accepting twice changes nothing.
- **Shutdown:** on SIGTERM the worker finishes what it is doing, a running model call included, and starts nothing new. Compose sets no `stop_grace_period` for the worker, so Docker kills it after 10 s, and a model call usually takes longer. Nothing is lost, but the call is made again and its cost is in no `llm_calls` row:
  - **a summary call:** the row stays `processing` until its lock ends (up to `LOCK_TTL_SECONDS`, 15 minutes), then it is claimed again. The cut attempt counts;
  - **a judge call:** the summary stays as it was and is graded again when the judge's lock ends (about 21 minutes). The cut attempt counts.
- **No alerting** in v1; monitoring can hook into `pdfsum status --exit-code`.

## 8. Interfaces

- **In:** a PDF file in `input/`, whose filename contains the ASX announcement ID.
- **Out (v1):** rows in PostgreSQL.
- **Out (later): read-only API.**
  - It looks up `documents` by `asx_announcement_id`, following `duplicate_of` for duplicate rows.
  - It returns `status`, `summary_markdown` and `summary_json` only when `is_published` is true. Otherwise it reports that no summary is available yet.
  - The v1 data model already supports this, so nothing needs to change.

## 9. Key technical decisions

| Decision | Why | Where decided |
|---|---|---|
| Send PDFs to Claude natively; split only large ones | Best accuracy on tables, charts and scans | design §4 (approach A) |
| Poll the folder, never rely on filesystem change events | Change events are unreliable on network shares and in containers | design §3 |
| Postgres row locks for claiming work | Safe to run several workers later | design §6.1 |
| Structured JSON output; code renders the Markdown | Predictable format that can be checked | design §6.2 |
| Hold back summaries that fail checks | No unchecked wrong figure reaches investors | design §6.5 |
| Human review in Langfuse annotation queues; decisions synced to Postgres | Reviewers see the full trace; publishing never depends on Langfuse being up | user, 2026-12-21 / design §6.5 |
| Eval pass/fail decided in code, shown in Langfuse | One version-controlled rule; visible where people compare runs | user, 2026-12-21 / design §6.4 |
| Secrets are generated by `init`, kept in `.env` (mode 0600, git-ignored) and passed to services by interpolation, not `env_file`; the Postgres password and the Langfuse project keys each have one source | No known passwords in git; no service sees secrets it does not need; one copy of each | stack design, 2026-12-22 (user approved) |
| Langfuse's official compose is included, with marked edits: AI Gateway removed, its Postgres renamed `langfuse-postgres`, only the web port published (of Langfuse's services; the app's `postgres` also publishes on loopback, Task 1.7e) | Upgrading Langfuse means swapping one file; nothing it does not need is exposed | stack design §8 |
| `migrate` and `ollama-init` live with the worker (Task 1.7) | `up --wait` only treats a one-shot job as done when a long-running service waits for it | user decision A, 2026-12-22 |
| A dev container (the `dev` service in `compose.yaml`, `.devcontainer/`) for running, testing and debugging inside the stack's network | Only Docker and VS Code needed; no extra ports published to the host | user, 2026-12-23 (option C) |
| The worker's settings pass through from `.env` by name, except the database URL and folders | `.env` always applies, an unset key keeps the app default, and values with `{` `}` (the ID pattern) need no escaping | Task 1.7 |
| Ollama with free models for local development; Claude in production | No API cost while developing; the eval gate stays on Claude | user, 2026-12-21 |
| Own tracing tables in Postgres **plus** self-hosted Langfuse for viewing | Postgres is the record that can't be lost; Langfuse is the screen people look at; self-hosting keeps data on our machine | user, 2026-12-21 / this doc §5 |
