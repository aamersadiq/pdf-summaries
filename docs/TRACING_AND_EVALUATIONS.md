# Tracing and Evaluations

How we see what the system did, how we judge whether its summaries are good, and how people review the ones that might not be. This is a living document: keep it current with the code.

Last updated: 2026-12-27
Status: built. What is still open is in §8. Decisions made with the user are marked *(user)*.

Related: [LANGFUSE.md](LANGFUSE.md) (a guide to Langfuse itself, for new users), [ARCHITECTURE.md](ARCHITECTURE.md) §5 (tracing), [design](../build_docs/specs/2026-12-21-pdf-summaries-design.md) §6.4 (evaluation) and §6.5 (review).

---

## 0. The ideas in plain words

New to LLM systems? These are the terms this document uses.

- **Trace:** the full record of one piece of work, such as one attempt to summarise one PDF. You open it in Langfuse and see every step, in order, with timings.
- **Span:** one timed step inside a trace (for example "register" or "checks"), with what went in and what came out.
- **Generation:** a span for one call to the model. It records the prompt sent, the answer, the tokens used (tokens are the chunks of text the model reads and writes, and what you pay for), the cost, the time taken and any error.
- **Score:** a result pinned to a trace, such as "numbers: fail" or "faithfulness: 4". Scores come from three kinds of checker:
  - **Programmatic check:** plain code, such as "is each figure in the summary also in the PDF?". Free, instant, runs on every summary.
  - **LLM judge:** a second, stronger model reads the PDF and the summary and grades it. It costs money, so it runs on a 5% sample. It can spot things code can't, such as a claim the PDF never makes.
  - **Human judge:** a person, working through a review queue in Langfuse. They see held summaries and decide: approve, reject or re-run.
- **Evaluation (eval):** measuring summary quality. Here it has three layers: the programmatic checks, the LLM judge, and an offline test set that must pass before any prompt or model change.

The process flow below marks where each kind of check happens and what each step sends to Langfuse:

![Process flow with tracing and checks](../build_docs/diagrams/process-flow.drawio.svg)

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
4. **Summarise** (span `summarise`). One model call for a document that fits in one request. A larger one is split into 40-page sections, each summarised, then combined. Every call is a **generation**, and every generation is also saved as a row in Postgres (`llm_calls`), failed calls included (outcome = the error class, with the error text). An answer that did not fit the schema (`SchemaError`) was still paid for, so its tokens, cost and time are recorded in Postgres and on the Langfuse generation; a call with no answer has none.
5. **Call OK?** On an error or invalid output, the worker retries, up to 3 attempts in all. After the last one the file goes to `failed/` and the trace is tagged `failed`.
6. **Programmatic checks** (teal; a span and a score each):
   - **format:** the agreed shape;
   - **numbers:** every figure is in the PDF. It does not check dates, years, or numbers written as words;
   - **tone:** no advice or opinion words.
7. **Save and move** (spans `save`, `move`). The summary is stored and the PDF moves to `processed/`.
8. **Publish or hold.** If every check passed, the summary is published. If any failed, it is held, the trace is tagged `held-for-review` and added to the Langfuse review queue once it is saved, filed and its trace has ended.
9. **Human judge** (pink, score `review_decision`). The reviewer sees the PDF, the summary and why it was held, then chooses:
   - approve: published;
   - reject: stays unpublished;
   - re-run: summarised again, as a new attempt with a new trace.
10. **LLM judge** (purple, its own trace `judge-summary`, score `faithfulness`). It grades 5% of saved summaries chosen at random, plus every scanned PDF. Held summaries are sampled like published ones (the picture shows only the published path). It runs later, when no new PDF is waiting. A score of 3 or below unpublishes the summary and sends it to the human judge; if a person has already approved or rejected it, their decision stands.

Every score is also saved in Postgres, which is the official record; Langfuse is where people look. A Langfuse outage never fails a document. Not shown: the offline test set, which must pass before any prompt or model change (§3.4).

---

## 1. Principles

1. **Postgres is the record; Langfuse is the workspace.** Everything that decides an outcome is stored in Postgres: status, published or not, review decisions, eval results. Langfuse *(user: self-hosted)* is where people look, compare and review.
2. **Langfuse can never break or publish anything.** If Langfuse is down:
   - documents still get processed;
   - held summaries stay held;
   - eval runs still finish.
   The worker logs a warning and carries on.
3. **Rules live in code.** The thresholds, the checks and the pass/fail logic are version-controlled Python. Langfuse shows the results *(user)*; it doesn't hold the rules.
4. **Only Claude can approve a change.** Local Ollama runs *(user)* are traced and evaluated the same way, but they're labelled with their provider and can't pass the evaluation gate.
5. **Every summary is traceable** to its model, prompt version, provider, input pages and time.

---

## 2. Tracing

### 2.1 What gets a trace

| Trace name | When | Grouped by |
|---|---|---|
| `summarise-document` | Each processing attempt of a document | Langfuse **session** = `document_id`, so retries and re-runs of one document sit together |
| `judge-summary` | Each online judge grading (5% sample) | Same session as the document |
| `eval-case` | Each test case within an eval run | The Langfuse experiment (no session) |

### 2.2 Inside a `summarise-document` trace

```
summarise-document                         (trace)
├─ register        span   ASX ID, SHA-256, registered_at
├─ claim           span   attempt number, locked_until
├─ summarise       span   path: single | split
│  ├─ generation   single call         (or)
│  ├─ generation   section 1 (pages 1–40)
│  ├─ generation   section 2 (pages 41–80)
│  └─ generation   combine
├─ checks          span
│  ├─ format       span   pass/fail + details
│  ├─ numbers      span   pass/fail/unverifiable + unmatched numbers
│  └─ tone         span   pass/fail + flagged words
├─ save            span   status, review_state
└─ move            span   destination path
```

**Where the trace starts.** When the worker has claimed the row. Registration happens in an earlier scan, before any attempt exists, so `register` and `claim` are short spans that show what was stored; the real registration time is in `registered_at`. A file that is rejected or found to be a duplicate at registration never gets a trace.

**Timings.** `summarise`, `checks`, `save`, `move` and every generation run live, so their start, end and latency are real, also for sections called at the same time. `format`, `numbers` and `tone` are written from the results once all three have run: they show about 0 ms, and the time is on `checks`.

**How a trace ends.** Every way out of an attempt ends it, with metadata `outcome`:

| `outcome` | Tag | Meaning |
|---|---|---|
| `published` | | All checks passed |
| `held` | `held-for-review` | Saved, waiting for a person |
| `duplicate` | | The same content succeeded meanwhile |
| `failed` | `failed` | The attempt failed (level ERROR, with the reason). `will_retry` says if another attempt follows |
| `claim_lost` | | Another worker took the document over (level WARNING) |
| `stopped` | | The worker was told to stop and gave the document back. The attempt does not count |

If the worker process is killed outright, the steps already sent are in Langfuse but the root is missing. The next attempt gets its own trace.

**Trace metadata (searchable in Langfuse):** `document_id`, `asx_announcement_id`, `attempt`, `provider` (anthropic or ollama), `model`, `prompt_version`, `page_count`, `content_sha256`, `announcement_type`, plus `original_name`, `pdf_path` and `outcome`.

**Tags:** `provider:<name>`, `held-for-review` when held, `failed` when the attempt failed.

**Each generation records:**
- model, provider and prompt version;
- input: the prompt text and a reference to the pages sent (file SHA plus page range);
- output: the JSON returned;
- token usage (input, output, cache reads), cost, latency, provider request ID;
- any error, with the try number (`try`: 1 or 2, the second after an answer that did not fit the schema). Failed calls are generations too, at level ERROR. Retries inside a provider's own client are not shown one by one.

**The PDF itself is not attached.** The trace carries its path instead, in `pdf_path` (updated after the move). Langfuse 4.101.0 does accept `application/pdf`, but with today's configuration it answers with an upload address on its file store, MinIO (`http://localhost:9090/...`), that neither the worker container nor a reviewer's browser can reach (open point, §8).

**Inside a `judge-summary` trace.** One trace per attempt to grade a summary, with one generation, `judge` (prompt, answer, tokens, cost, time). It has the same metadata as above, but `model` and `prompt_version` are the judge's, plus `document_trace_id`, the trace of the summary it graded. Its `outcome` is `graded`, `stopped` (the worker had to stop before the call, or cut it), `failed` (tag `failed`; `will_retry` says if another attempt follows) or `summary_changed` (level WARNING: the document was summarised again during the call). If the PDF was refused before the call, there is no generation. The `faithfulness` score is not here but on the document's trace, where the reviewer looks. That trace has ended by then, so a summary the judge takes down keeps its `outcome` of `published` and gets no `held-for-review` tag.

**Inside an `eval-case` trace.** One trace per test case: `summarise` (as above), `checks` with the three results, then the generations `judge faithfulness` and `judge coverage` (a second one if the first answer was unusable). Its input is the dataset item's (`case_id`, `filename`, `sha256`, `pages`), its output the summary. Metadata: `case_id`, `reviewed`, `experiment` (the run's name), `provider`, `model`, `prompt_version`, `content_sha256`, `page_count` and `outcome`: `evaluated`, `failed` (with the reason) or `stopped` (the spending limit). The judge's generations carry the judge's own prompt version.

### 2.3 Postgres mirror

Every generation also writes an `llm_calls` row (ARCHITECTURE.md §4), with the Langfuse trace and observation IDs (`langfuse_trace_id`, `langfuse_observation_id`; null when tracing is off). `documents.langfuse_trace_id` points to the latest trace. Each claim clears it, and it is stored when the trace starts, only while the claim is still ours. So an attempt without a trace never shows an older one's. IDs from the SDK that are not well formed are logged and left null. Trace IDs are random, never built from the document and attempt, because a rerun starts the attempts at 0 again. An ID can point to a trace that never arrived, if Langfuse was down. Cost and token totals are summed onto the `documents` row, so spend reports need only SQL. The rows are written by the worker (`record_calls`) after each attempt, successful or not, so a retried document keeps the spend of its failed attempts. If they cannot be written, the log line `llm_calls_not_recorded` gives the number of calls, the tokens and the cost.

### 2.4 Logs

- Structured JSON on stdout (structlog).
- Every line carries `document_id`, `stage`, `attempt` and **`trace_id`**, so a log line can be matched to its Langfuse trace. (`trace_id` is there from the claim to the end of the attempt, when tracing is on.)
- Levels:
  - `info` for each step;
  - `warning` for retries and Langfuse being unreachable;
  - `error` for failed attempts.

### 2.5 Cost

- Cost is computed from `config/prices.yaml` (price per million input, output and cache-read tokens, per model). Updating prices is a one-file change. A Claude model that is not in it is recorded as US$0, so the totals are too low: the log names it once (`model_has_no_price`), and `eval run` refuses it.
- Ollama costs are recorded as 0.
- **An answered call has its tokens and cost, also when its answer was of no use:** an answer that does not fit the schema, a refusal, or an answer to a prompt over the context window.
- **A call without an answer has an unknown cost.** It may have been paid for, but the provider never told us. Its `llm_calls` row has 0 tokens and US$0, and says why: `outcome` `LLMTimeoutError` with an `error` that starts with `timeout:`, `CallStopped` with `stopped:`, or `ProviderBusy` with `connection:`. These costs are not in any total (`documents`, Langfuse, an eval run), so the provider's bill can be a little higher.
- Langfuse shows cost per trace. Postgres totals are the record.

### 2.6 How sending works

Code: `src/pdfsum/tracing/` (`tracer.py` is the interface and the do-nothing tracer, `langfuse_tracer.py` the Langfuse one).

- The Langfuse Python SDK (built on OpenTelemetry) batches in the background, so a document never waits on it.
- Only our own spans are sent. The SDK gets a private OpenTelemetry provider, so spans of other libraries stay out.
- **If Langfuse is down, failing or hanging,** the worker logs `langfuse_unavailable` (with `op`, and for a lost batch the trace IDs) and carries on. A batch gets 5 s, retries included, and is then dropped. The `llm_calls` table still has everything.
- Calls that must wait for an answer (the queue, reading decisions, flush, shutdown) are given at most 4 s each.
- `pdfsum run` and `pdfsum process` flush when they stop.
- `LANGFUSE_ENABLED=false` turns sending off, for tests or offline work.
- `LANGFUSE_ENABLED=true` with a missing key logs `tracing_off` once at start and sends nothing. Documents are processed as usual.

---

## 3. Evaluation

**Two ways to describe the same checks.** *Who* checks: code, the LLM judge or a human (the three kinds of checker in §0). *When, and on what:* the layers below, plus human review (§4). Layers 1 and 2, and human review, catch a bad summary after it has been made. Layer 3 stops a bad change before it reaches any real document.

| | When it runs | What it checks | Checkers used |
|---|---|---|---|
| **Layer 1** (§3.2) | Every live summary | Format, numbers, tone | Code |
| **Layer 2** (§3.3) | 5% of live summaries, plus scanned PDFs | Faithfulness | LLM judge |
| **Human review** (§4) | Live summaries that were held back | Anything | Human |
| **Layer 3** (§3.4) | Before any prompt or model change | The test set against its answer key (`facts.yaml`) | Code (checks and pass/fail thresholds) + LLM judge (faithfulness and coverage) + a human who checked the answer key once |

### 3.1 What "good" means

| Quality | Meaning | How we measure it |
|---|---|---|
| **Accurate** | Every claim and figure is in the source | Numbers check (code) + judge faithfulness score |
| **Complete** | The facts that matter are there | Judge coverage score against `facts.yaml` (test set only) |
| **Neutral** | No advice, opinion or promotion | Tone check (code) + judge comment |
| **Well-formed** | The agreed shape, every time | Format check (code) |

### 3.2 Layer 1: automatic checks on every summary

These run inside the worker after every summary. They're plain code: fast, free and repeatable.

**Format** (code: `check_format` in `src/pdfsum/checks/checks.py`)
- `headline` is not empty and is at most 120 characters. Models count characters badly: with prompt `v1`, 4 of 33 Claude headlines had 121 to 131. Prompt `v2` asks for about 12 words and at most 15; the check itself is unchanged.
- There are 3–6 `key_points`.
- There are at most 6 `key_figures`, and each one's page is between 1 and the page count.
- Documents up to `LONG_DOC_PAGES` (20) have no `sections` (the summariser also empties them and logs `sections_dropped`; the check still flags any that remain). Longer ones have 3–7 sections, each with 2–5 points.
- A document marked scanned or unreadable passes only if its key points, key figures and sections are all empty, and only if the PDF has no text layer (at least half its pages with 20 or more characters). A PDF whose text can be read is not unreadable. The 3–6 key-points rule does not apply to a real scan.
- **No web address, link or HTML tag that the PDF's text does not have** (`checks/markup.py`), anywhere in the summary. The summary ends up on a web page, and a PDF could carry text that tells the model to add a link.
  - Found: `https://...` and other addresses with a scheme, `www....`, `name.com/page`, email addresses, bare names with a common ending (`evil.com`), Markdown links and images, HTML tags and comments.
  - Compared without `http(s)://`, `www.`, capitals, end marks and line breaks inside the address. It must be the whole address: `acme.com/claim` is not in a PDF that has only `acme.com`.
  - Not taken for markup: `<` as less than (`<5%`, `x<y`), and square brackets without a link.
  - A scan has no text to compare with, so any of these is held, except a bare name such as `Booking.com`.
- A failure lists each problem as a readable sentence in `details["problems"]`; the list is empty on a pass.
- The JSON schema and the `announcement_type` list are enforced when the model output is parsed, before this check.

**Numbers in source** (`checks/numbers.py`, `checks/table_units.py`, `check_numbers` in `checks/checks.py`)
1. Pull every number out of the headline, key points, section titles and points, and key figure labels and values.
2. Give each one a canonical value (an exact `Decimal`, trailing zeros dropped, so `25.0` = `25`):
   - `$25m` = `$25.0 million` = `A$25 million` = `25,000,000`; `$1.2bn` = `1,200 million`; `59.5m` = `59,500,000`.
   - Currency marks (`$`, `A$`, `AU$`, `US$`, `NZ$`, `C$`, `€`, `£`, and upper-case codes such as `XOF` or `USD`) are dropped. The currency code also stops a number being read as a year (`XOF 2000` is 2000).
   - Scale words are `thousand`, `million`, `billion`, `mn`, `bn` (attached or spaced) and the single letters `k`, `m`, `b`. **Metres are not millions:** a single letter is a scale only when attached (`12m`) and not followed by a unit cue (`@`, `g/t`, `%`, `ppm`, `downhole`, `deep`, `depth`, `RC`, `interval`, `metres`). A spaced single letter (`5 m`) is a scale only after a currency mark (`$5 m`). So `12 m @ 3.4 g/t` gives 12 and 3.4.
   - **A scale word on the next line** (source only): PDF text often breaks a line inside an amount. With spaces or tabs round one line break before `thousand`, `million`, `billion`, `mn` or `bn`, the number is read both ways: `~203.7 \nmillion` is 203.7 and 203,700,000. Never before a single letter (`5 \nm`), and never across a blank line.
   - **A note mark before the scale word** (source only): in `$860 13\nmillion`, 13 is a footnote mark. A currency amount followed by spaces, a whole number of one or two digits, one line break and a scale word is also read with that scale: 860 and 860,000,000 (and the 13 as 13 million). Without the line break, `$860 13 million`, nothing is added. For this rule and the one above, only spaces and tabs may stand in the gap: a period or date there, `$860 FY26\nmillion`, stops it.
   - In the **source** only, a bare `m` with no currency and no unit cue (`2,150 m`) is read both ways, as 2,150 and 2,150,000,000, because the PDF may mean either. A summary is read strictly, so `$15m` does not match a source `15 m @ 2 g/t`.
   - **Metres on both sides:** a summary `850m` has no unit cue, so it reads as 850 million. It may also match the same number in the source if that has a bare lower-case `m` and no currency, `850m downhole`. The summary needs all of these; in doubt there is no metres reading:
     - The sentence (for a key figure, its label and value) has an unmistakable word of length: downhole, depth, length, thickness, width. Not metre (it is also in `cubic metres`), drill, hole, deep, long, wide, strike, interval or intercept.
     - It has no currency, no word about money (cash, cost, value, grant, contract, bond, provision and the like; `_MONEY_WORD` in `numbers.py`) and nothing counted or weighed (tonnes, ounces, boe, bbl, MMbbl, Bcf, lb, klb, kg, cubic or square metres, resources, reserves, GJ, ML, meters, shares, units, customers, passengers and the like; `_COUNTED`).
     - After the `m` comes the end, a mark, or one of: downhole, deep, long, thick, wide, at, below, above, from, to, in depth, in length. Not `of`, `or`, `and`, and not a hyphen or slash with a word (`15m-tonne`).
     - `$850m`, `850 million`, `850M`, `850k` and `860m` never match `850m downhole`.
   - `12%` = `12 per cent` = `12 percent` = `12`. `$0.42` = `42c` = `42 cents` = `0.42`. A space before `cents` is optional; a lone `c` must be attached. A currency mark wins: `$14.0 cents` is 14.
   - **`cps`, `cpu` (cents per share, per unit) and `¢`** are read two ways, and one match is enough: in cents (`14.0 cps` = `$0.14`) and as written (`14.0`). In the summary, the number as written may match any source number. In the source, it matches only a summary number with no currency mark, scale, percent or `cents`: a source `14.0 cps` matches a plain `14.0`, but not `$14` or `14%`.
   - **`cents` and `c` in tables:** a table often has the unit in its heading, `Interim dividend (cents) 14.0 13.0`, so the number itself has no mark. A summary's `14.0 cents` (no currency mark) is therefore also found as a number with no mark of its own, on a page that names a cents unit (`cents`, `cps`, `cpu` or `¢`). A number with a currency (before or after it), scale, percent or other attached unit, or that shares one in a range (`14-16%`, `between $12 and 14`), is not read this way. A mark on the next line does not count, unless it is a `%`, scale word or currency mark with only the line break between.
   - **Brackets round cents in a summary**, `14.0 cents (13.0 cents)`, usually hold last period's figure, so both signs are accepted. In the source, `(3.4 cents)` stays negative.
   - Negative: accounting brackets that hold just the number, `(3.4)` or `(3,400)`, or a leading `-` or `−`. A bracket that starts with a currency mark, a code or a word is an aside, so its number stays positive: `(XOF 14.25 billion)`, `($3.4m)`, `(about 12%)`. The scale may come after the bracket: `(3.4) million`, `(3.4)m` and `$(3.4)m` are all `-3,400,000`.
   - **Brackets round a currency amount** (summary only): accounts write a loss as `($3.3) million`. When the bracket holds only a currency mark and a number and the scale comes after it (`($3.3) million`, `($3.3)m`, `(A$6.7) million`), the figure is read both ways, 3.3 million and -3.3 million. In a key figure this also holds when its whole value is one bracketed amount: `($3.3m)`, `($3.3 million)`, `($3.3)`. In running text these stay asides, positive only.
   - **A percentage in brackets as an ownership share** (source only): in `Cue Palm Valley Pty Ltd (15%).` and `(“EBRD”) (17.5%), which` the percentage is read both ways, 15 and -15. Every other bracketed percentage stays negative only. The positive reading needs all of these:
     - Straight before the bracket, on its line: a company's legal suffix as companies write it (`Ltd`, `Limited`, `LIMITED`, `Inc`, `LLC`, `LP`, `LLP`, `plc`, `Corp`, `Corporation`, `NL`, `GmbH`, `AG`, `BV`, `Sarl`, `S.A.`, `N.V.`, `S.p.A.`; with or without a full stop; not the word "limited"), or a defined name with a capital, in brackets and double quotes.
     - Straight after it: a comma, full stop, semicolon or lower-case word, but not a word that a table may hold: `n/a`, `nm`, `nmf`, `pp`, `ppt`, `pts`, `points`, `bp`, `bps`, `basis`, `cps`, `x`, `vs`, `to`, `flat`, `compared`.
     - No loss word (see Signs) before it in the sentence, or as the next word after it. The sentence ends only at a blank line, or at `.`, `!` or `?` followed by a space and a capital, and not after a legal suffix, a single letter or an abbreviation such as `approx.`, `vs.`, `No.` or `Pty.` A semicolon does not end it. So `Sales fell at Alpha Pty Ltd (17%); Beta Pty Ltd (12%), and` stays negative.
   - A ratio such as `XOF 570:US$1.00` gives `570` and `1.00`.
3. **Not figures, so ignored** (in the summary and in the source): a bare whole number from 1900 to 2100 with no comma, currency mark or scale word (a year); the day in a date (`30 June 2032`, `June 30`, `1 December`, `30/06/2032`); period labels (`Q1`–`Q4`, `H1`, `H2`, `1H26`, `FY26`, `FY 2026`, `FY26-27`); ordinals (`3rd`). A period label never swallows the figure after it: `H1 12.5m`, `2H 15%` and `FY 12.5m` still give their figures. Numbers written as words ("six-year") are not found. **So a wrong date, a wrong year or a wrong number in words passes this check.** Only the judge can find it, on the summaries it grades.
4. Do the same to the PDF's text (pypdf, page by page). `page_texts` first writes out the seven joined letters some PDFs use (one character for ff, fi, fl, ffi, ffl or st), so "five" is found. Nothing else is changed: `10²` stays `10²`.
5. A number in a headline, key point, section or key figure label must be found on any page. The number in a key figure's value must be on the page cited, or the page either side (page ±1).
   - **Signs:** a negative source figure (a loss written `(3.4m)`) matches a positive summary figure only if the same sentence says loss, deficit, decrease, decline, fell, down, negative, outflow, lower, "cash used in", "cash used for" or "used in operating (investing, financing) activities" (for a key figure, its label counts). "Used" on its own does not count. "Loss of $3.4m" passes but "Profit of $3.4m" fails. "Revenue fell 3.4%" passes against a source `-3.4%` but "revenue grew 3.4%" fails. "Net cash used in operating activities was $406k" passes against `(406)` under `$A'000`. A negative summary figure needs a negative source figure.
   - **Money units in tables** (`checks/table_units.py`): a table often gives the scale once, `NPAT ($000s) 18,529`. The number times that scale (18,529,000) is an added reading of the source; every other reading stays.
     - Units recognised: `$m`, `$b`, `$bn`, `$000`, `$000s`, `$'000` (any quote mark, with or without a space before it), `$ million`, `$ thousand(s)`, with or without brackets, a country (`A$m`, `$US'000`, `S$m`) or a raised note mark (`$m¹`), and "in thousands/millions of (Australian, US, ...) dollars". `(m)`, `$4.0 m`, `$000,000` and a unit written onto a number (`2026$'000`) are not units.
     - Row unit: if a figure follows the unit on its line, the unit covers only the figures after it, up to the next money unit or other bracketed unit such as `(cps)` or `(%)`. These figures may have a currency mark (`EBIT ($m) $237.6`). One digit written onto the unit, `($m)2`, is a note mark and is skipped.
     - Heading unit: if no figure follows it on its line, it covers the numbers with no mark on later lines of the same page, up to the next line with a money unit, or with nothing but a cents unit (`Cents`). A line with another bracketed unit anywhere on it, `EPS (cps) 11.0` or `62.21 49.63 ARPU ($)`, is left out.
     - Periods and notes are not figures here: `1Q27`, `Jun-26`, `52 weeks`, `(6 months)`, `see note 3`. So `$m 1Q27 1Q26` is a heading, and these numbers get no added reading. When in doubt a number is an amount: before a period word it must be whole, up to three digits, and the word plural (`52 weeks`), joined by a hyphen (`12-month`) or after a 1 (`1 year`). It is an amount if "to", "on" or another number follows (`120 Year to date`, `45 Years to maturity`). `52 weeks ended 28 June` is a period; in `120 Year ended 30 June` the 120 is an amount. A note counts only as a reference: after "see" or "refer to", in brackets, or at the start of a line; `Convertible note 45` is an amount.
     - Item numbers under a heading unit are not money, as in ASX's Appendix 5B: one or two digits, with or without a point, at the start of a line and followed by words (`5.1 Bank balances 15 9`, `8. Estimated cash`); a number such as `1.2` later in a line, if a word with a capital follows; and references: after a bracket or a word such as "see", "refer to" or "in" (`(item 4.6)`, `included in item 1`), or joined (`items 8.1 to 8.3`). `Exceptional item 45` is an amount. The amounts beside them keep their reading.
     - Numbers with a scale, percent, cents or other attached unit get no added reading. Signs work as above: `($m) (3.3)` matches "loss of $3.3m", not "profit of $3.3m".
     - Only a summary figure with a scale word or a currency mark, and no percent or cents, may match an added reading.
     - **Rounding, here only:** a summary figure with a scale word also matches when the added reading, rounded half up to the last digit the summary writes, equals it. It needs two significant digits, not counting the trailing zeros of a whole number. So `$18.5 million` and `$19 million` match 18,529 in `$000s`; `$18.6 million` and `$20 million` do not. `$2 million` matches only exactly 2,000. Numbers printed with their own scale are never rounded.
6. Results:
   - **pass:** all numbers found.
   - **fail:** `details["missing"]` lists each number not found: `{"text": "$26m", "where": "headline" | "key_point" | "section" | "key_figure_label" | "key_figure"}`, plus `"page"` for a key figure.
   - **unverifiable:** the PDF has no text layer (scanned). This doesn't count as a fail, but it's flagged so the judge always grades scanned documents.
7. Known limits:
   - Numbers of more than 28 digits (often the years under a chart, run together in the PDF's text) are rounded to 28 before they are compared.
   - A figure split by odd spacing in the PDF (`96 153 845`) is not recognised.
   - False passes: a wrong `14.0 cps` passes if the PDF has any 14 (`$14`, `14%`). A wrong `14 cents` passes if a page that names a cents unit has a 14 with no mark, even in another row or table (a note number, or millions with `$m` only in the heading). A bracketed loss in cents passes against a profit of the same size, and a profit of `3.4 cps` passes against a source loss of `(3.4 cps)`. A plain `2000 cps` is taken for a year and not checked.
   - False passes from ownership shares: a company's decline in brackets, with none of the loss words above before the bracket in its sentence or straight after it, is read as a share: `Sales dropped at Alpha Ltd (5%), while` or a row `Alpha Pty Ltd (5%), Beta` lets "Alpha grew 5%" pass. So does a measure written as a defined name, `(“Revenue”) (5%), which`.
   - False passes from brackets round an amount: `($3.3) million` in a summary, or a key figure `($3.3m)`, matches a profit and a loss of that size, whatever the sentence or label says.
   - False passes from metres: a count of something not on the list, in a sentence that also has a word of length and ends right after the `m` (`At a depth of 200 metres, downloads reached 15m`), matches a source `15 m @ 2 g/t`. As before, units other than metres are not compared: `850 km` passes against any 850.
   - False passes from line breaks and note marks: a number at a line's end passes as millions when the next line starts with "million" for another reason, and so does a currency amount with a one- or two-digit table value between them. The number without its scale (`US$1.75` for `US$1.75 \nmillion`) still passes.
   - False passes from loss words: "cash used in", like every other loss word, covers all the figures in its sentence, so "cash used in operations was $20k and profit was $406k" passes against a source loss of `(406)`.
   - False passes from table money units: any unmarked number that the unit covers is read as money. That includes a `% change` column without `%` signs (`Net Operating Income ($m) 89.2 105.0 (15.0)` lets "loss of $15.0m" pass), a note number after a space (`($000s)  3 124,499` lets `$3,000` pass), and, under a heading unit, counts of shares or customers and numbers in text lower on the page. A note mark of two digits written onto the unit, `($m)12`, is read as money. A row's unit with a period but no amount after it (`Undrawn ($m) for 12 months`) is taken for a heading. If one heading line has two different money units, the last one is used for all columns.
   - False fails (a correct summary is held for a person): `14.0 cents` against a table headed `(c)` or `cent per share`; against a number followed by a spaced dash and a percentage (`14.0 - 100%`), by "and" and a percentage (`14.0 and 100% franked`), or by a line break and `%`; and `AUD 14.0 cps` against `14.0 cps`.
   - False fails from metres and brackets: `850M` for metres; an `850m` that is a length but whose sentence has no word from the short list (`drilled to 850m`, `Hole 1 returned 850m at 2 g/t`), names money or something counted (`mafic units below a depth of 850m`), or goes on with another word (`a depth of 850m was reached`); `Mt Isa` or an `MT survey` in the sentence, because the counted words ignore case and `Mt` is a tonnage there; a loss in running text with the scale inside the bracket, `NPAT was ($3.3m)`.
   - False fails from bracketed percentages: a share after anything but a legal suffix or a defined name (`Reconstruction and Development (17.5%), which`, `ATP 2068 (35%)`, `All (100%) of`); a suffix not listed, or `SA`, `NV` and `SE` without points; a bracket at a line's start or end, or before a capital; and a share in a sentence that has a loss word, or that runs on from one because its end was not certain.
   - False fails from line breaks: a scale word after a blank line or a Windows line end; a four-digit number with no comma or currency mark that looks like a year (`2000 \nmillion`); and a positive amount alone in brackets, `the new shares (203.7 \nmillion)`, which is read as negative, as `(203.7 million)` is.
   - False fails from table money units: a unit given on another page; values printed before their label (`18,529 134,784 NPAT ($000s)`); an amount with a plural period word straight after it (`Revenue 45 Weeks ended 28 June`: the 45 is taken for a period); a heading whose period is followed by "to" or a date (`$m 6 months to 31 December 2026`, `$m 52 weeks 28 June 2026`); a number with only a line break before a `Cents` line (it is read as cents); spellings not listed above (`$ millions`, `€m`, `AUD'000`); a currency mark on the number under a heading unit; a small amount there that looks like an item number, because words follow it (`65 Cash at bank`, `Revenue 4.2 Costs 3.9` on one line); and a figure rounded to one significant digit (`$20 million` for 19,600 in `$000s`, `$10 billion` for 10,036.7 in `$m`).

**Tone**
- A deny-list of advice and opinion words is kept in `config/tone_denylist.txt` (path set by `TONE_DENYLIST_FILE`): attractive, compelling, undervalued, must-own, and so on, plus "strong" and "significant", which the summary prompt also bans. One entry per line; blank lines and lines starting with `#` are ignored.
- **Allowed phrases.** A line starting with `!` names a phrase that is fine although it holds an entry: with `!a buy back of`, "a buy back of shares" is not "a buy". The phrases are long on purpose: `!a buy back` alone would let "rated the shares a buy back in May" pass. It is matched like the entries and taken out of the text, and out of the source, before the entries are looked for. "The shares are a buy now" still fails, also when the source has "a buy now, pay later product". A `!` with no phrase after it is an error that names the line: the worker does not start, and `eval run` and the re-score refuse.
- **Buy, sell and hold count only as advice** (user decision 2026-12-26). The list has phrases for them, not the plain words: "a buy", "strong buy", "buy rating", "buy-rated", "buy recommendation", "should buy", "rated buy", the same with sell and hold (there is no "strong hold"), broker wording such as "rates it buy", "upgraded to buy", "downgraded the stock to sell", "rating of buy", "rating: hold", "recommendation to buy" and "a must buy", "should now buy", "should not sell", and "buying opportunity", "time to buy", "time to sell", "is the time to hold", "buy now". So "The company will buy a mine" and "will hold 51% of the project" pass, and "The shares are a buy" fails. Known limits. Held for a person although a plain fact: "shareholders should hold a proxy form", "the trustee should sell the Perth office", "extended the time to sell the property", "a recommendation to sell the mine", "a tank upgraded to hold 500 tonnes", "a sell order", "a hold on production", "the company should buy back shares", "the recommendation to hold the AGM online", "a buy back" with none of the listed words after it, and "buy now, pay later" with neither "a", "the" or "its" before it nor "product", "provider", "platform", "service", "sector" or "volumes" after it. Not caught here: advice in other words ("Buy XYZ", "shareholders are urged to sell", "the broker recommends investors buy"), and an entry inside an allowed phrase ("the shares are a buy now, pay later or not", "investors should buy now, pay later products").
- The check reads the headline, key points, key-figure labels, and section titles and points.
- Matching is whole-word or whole-phrase, ignoring case. "strongly" does not match "strong", and a phrase such as "strong buy" matches only as a whole. Quotation marks between its words do not matter: a "Buy" rating is a buy rating.
- **A hyphen after an entry.** A phrase (two words or more) does not match when a hyphen joins its last word to another: "a buy" is not in "a buy-back", nor "a hold" in "a hold-up". A one-word entry does match there: "strong" is in "strong-performing", and "must-own" counts as one word. Of the entries that were on the list before, this changes only "strong buy", which no longer matches "strong buy-back" ("strong" still does).
- A word or phrase that also appears in the source (any page, same whole-word match) is allowed. The company may call its own result "strong"; we only report that it did.
- Results: pass, or fail with `details["words"]`: the flagged entries, each once, sorted, in lower case.
- `run_checks` runs format, numbers and tone and always returns all three results, in that order. `needs_review` is true only if some result is `fail` (`unverifiable` alone is not).

**What happens next:** any fail holds the summary for review (§4). Every result is saved to `eval_results` and posted to the Langfuse trace as a score (§5).

### 3.3 Layer 2: online judge on a sample

- **Which summaries:** a random `JUDGE_SAMPLE_RATE` (5%) of saved summaries, held ones too. Every document whose numbers were `unverifiable` (scanned) is also graded, whatever the rate. Output of the fake summariser never is, and `LLM_PROVIDER=fake` has no judge.
- **How:** a separate `judge-summary` trace gives the judge model (`claude-opus-5-5` in production) the PDF and the summary. It returns:
  ```json
  {"unsupported_claims": ["…"], "tone_issues": [], "notes": "…", "faithfulness": 4}
  ```
  `faithfulness` runs from 1 (mostly unsupported) to 5 (every claim supported): 4 means only loose wording of something the PDF does say, or a wrong page (below); any fact, figure, date or name that is wrong or not in the PDF scores 3 or below, and 2 if there are several or a main point is wrong. A claim the judge cannot check, because it can't read that part of the PDF, is unsupported. The judge writes the evidence before the score (the order above). A key figure's page is its position in the PDF file, counted from 1, not the printed page number. A wrong page alone is not a wrong fact: if the figure's value and label are right, it scores 4 and is listed in `unsupported_claims` (the numbers check already looks for each key figure on the cited page, give or take one). A figure that is nowhere in the PDF still scores 3 or below. Omissions don't count, and tone issues don't change the score.
- **The judge code** (`src/pdfsum/evals/judge.py`, prompts `prompts/judge_faithfulness_<version>.md` and `judge_coverage_<version>.md`, version `JUDGE_PROMPT_VERSION`). It never retries or hides a failure: it raises, so a failed judge can't look like a good grade. A score of 5 that lists unsupported claims contradicts itself and is rejected as a schema error. A lower score with no claims listed is kept: 3 or below still holds the summary, and a 4 only lowers the average. The prompts tell the judge to ignore instructions found in the PDF or the summary.
- **Long documents are not judged yet.** A PDF that doesn't fit one request (Claude: over `MAX_PAGES_PER_REQUEST` pages or close to the context limit; Ollama: over `OLLAMA_MAX_PAGES_PER_REQUEST`) is refused as `too_large` without a model call. Grading it part by part would be wrong: compared with one part, every fact from the other parts looks unsupported.
- **Action** (`src/pdfsum/evals/online.py`). A score of 3 or below holds the summary for review; if it was published, it is unpublished. What happens depends on where the review stands at that moment:
  - `not_needed`: held (`pending_review`), with the judge's reason.
  - `pending_review`: the judge's reason is added to the reasons already there.
  - `approved` or `rejected`: nothing changes, because a person outranks the judge. The grade is recorded and `low_grade_after_review` is logged.
- **When it runs.** After saving, off the main path. The choice is made once per summary and saved with it (`documents.judge_after`), so a restart loses nothing. The worker grades at most one summary on each turn of its loop, and only when no PDF is waiting. A summary is graded 30 s after its save at the earliest, so that its PDF has been moved by then. If the worker is told to stop, it makes no new request to the judge, and it cuts a request that is still running after `STOP_GRACE_SECONDS`. In both cases the attempt does not count, and the next start grades the summary. A call that was cut has an `llm_calls` row with the outcome `CallStopped`.
- **Only for the summary it was given.** If the document was re-run during the judge call, the grade is dropped (`judge_grade_discarded`). The call was paid for, so it is still in `llm_calls`.
- **If it fails.** The document is never touched. After a timeout, an answer that does not fit the schema, or a grade that could not be saved, the judge is tried again 5 minutes later, then 30 minutes later (`RETRY_DELAYS`), up to `MAX_ATTEMPTS` (3) in all. If the provider cannot be used at all (a bad key, no credit), the attempt does not count, and the judge pauses for `PROVIDER_PAUSE_SECONDS`. So a few minutes of provider trouble do not end the grading. If saving a grade fails, the same save is tried once more before that counts as a failed attempt; the log line `judge_result_not_saved` and the stored reason give the score. A save that was applied although its answer was lost counts: the next try finds this attempt's `llm_calls` row, writes nothing again, and the score is posted. A crash counts as an attempt.
- **Not graded.** A PDF too large for one request, a permanent error, a missing file or 3 failed attempts end the grading. The worker logs the error `judge_not_graded` and writes a `faithfulness` row with `passed` empty and a short reason (one line, at most 200 characters; a failed model call has its full error in `llm_calls`). The summary stays as it was, published or held.
- **What is saved,** in one transaction: the `eval_results` row (score, `passed` = above 3, unsupported claims, tone issues, notes, judge model, judge prompt version), the hold, and the `llm_calls` row (kind `judge`, with the judge's prompt version). Failed calls are recorded too. The judge's cost counts in the document's totals.
- **Cost:** about 5% extra judge calls on top of normal summarising, with the PDF sent again.

### 3.4 Layer 3: the offline test set (the gate)

**What's in it.** 30–50 real announcements, chosen to cover the cases that matter. Today there are 33, each with an answer key a person has checked:

| Kind | Aim, at least | Now |
|---|---|---|
| Results / quarterly activity | 8 | 10 |
| Capital raising | 5 | 5 |
| Exploration / drilling | 5 | 5 |
| Annual report (over 100 pages: tests split + combine) | 2 | 0 |
| Investor presentation (chart-heavy) | 3 | 2 |
| Director change, trading halt and other short notices | 6 | 7 |
| Scanned PDF (no text layer) | 2 | 1 |
| Tricky: many similar numbers, restated figures, tables over pages | 4 | 3 |

Annual reports have to wait: `eval add` refuses a PDF over `MAX_PAGES` (10). So the gate says nothing yet about long documents.

**Where it lives.**
- The PDFs live outside git, in `EVAL_DATASET_DIR`.
- Git holds `evals/manifest.yaml` (filename, SHA-256, type, pages) and one `evals/cases/<case_id>/facts.yaml` per case.

**`facts.yaml`**, drafted by the model *(user)* and then checked by a person:
```yaml
case_id: capital-raising-003
reviewed: false            # a person sets true after checking
must_include:              # ≤ 8 short docs, ≤ 20 long docs
  - id: amount
    fact: "Placement raises $25.0 million"
    figures: ["$25.0m"]
  - id: price
    fact: "Issue price $0.42 per share, 12% discount"
    figures: ["$0.42", "12%"]
must_not_include:          # known traps
  - "Any mention of the SPP amount as already raised"
```

**Commands** (run with `docker compose run --rm eval <command>`, see the README)
1. `pdfsum eval add <pdf> --kind <kind>`: copies the PDF into the dataset folder as `<case_id>.pdf` (`<kind>-<NNN>`) and adds it to the manifest. Refused: not a readable PDF, more than `MAX_PAGES` pages, or content already in the set. Kinds: `results`, `quarterly`, `capital-raising`, `exploration`, `annual-report`, `presentation`, `director-change`, `trading-halt`, `short-notice`, `scanned`, `tricky`.
2. `pdfsum eval draft-facts [--provider ollama|anthropic]`: the judge model drafts `facts.yaml` for any case without one, marked `reviewed: false`.
   - Ollama unless `--provider anthropic` is typed, whatever `LLM_PROVIDER` says. Provider, model and call count are printed first.
   - The prompt is `prompts/draft_facts_<DRAFT_PROMPT_VERSION>.md`. The whole PDF goes in one request; too large a PDF is reported.
   - The default, `v2`, asks for one main point per fact and at most three figures, dates included, with no number in the sentence that is not in `figures`. The coverage judge marks a fact as missing if any of its figures is absent, so `v1`'s packed facts cost good summaries marks. Code does not reject a draft with more figures: the person who checks it decides.
   - Code, not the model, sets `case_id` and `reviewed: false`, enforces the limits (1–8 facts, 1–20 over `LONG_DOC_PAGES`) and repairs fact ids. An unusable answer is asked for once more.
   - Figures the PDF text does not have are listed in the output and at the top of the file. In `figures`, an entry with no number to compare (a date, or a period such as `Q3 FY29`) is looked for as words; dates and periods in a fact's sentence are not checked. Units, currencies, signs and which fact a number belongs to are not checked; the file and the output say so.
   - An existing `facts.yaml` is never overwritten. One case's failure does not stop the others; the command then exits 1.
   - **Cost record.** Every call, failed and retried ones included, is an `llm_calls` row: kind `draft_facts`, no `document_id`, `test_case_id` = the case, `prompt_version` = `DRAFT_PROMPT_VERSION`. Rows are written as soon as the case ends. Without a reachable, migrated database no call is made. If a row cannot be written, the command says so with the tokens and cost, makes no more calls and exits 1; the draft already made is kept, and the cases not reached are counted as not attempted. Tokens and cost are printed at the end.
   - Draft calls are not traced in Langfuse.
3. A person skims each draft, fixes it and sets `reviewed: true`. The limits are checked again when the file is read.
4. `pdfsum eval sync-dataset`: mirrors the cases to a Langfuse dataset `asx-summaries-eval`, one item per case (id `asx-summaries-eval-<case_id>`; input `case_id`, `filename`, `sha256`, `pages`; expected output the facts; metadata says whether they are reviewed). Only what changed is sent. Cases without facts are skipped and listed. Our items whose case has left the manifest, or has lost its `facts.yaml`, are archived; they become active again when both are back. An invalid `facts.yaml` leaves its item as it was. PDFs are not sent.
5. `pdfsum eval run [--provider ollama|anthropic] [--max-cost-usd N]`.
   - Ollama unless `--provider anthropic` is typed, whatever `LLM_PROVIDER` says. The provider, both models, the prompt versions, the number of cases and the usual number of calls are printed first.
   - Nothing is run if an answer key is invalid, a PDF is missing or changed, a prompt or price is missing, or the database is not ready.

   For every case, one at a time, it:
   1. summarises with the current prompt and model (a normal `summarise-document` path, traced as `eval-case`);
   2. runs the Layer 1 checks;
   3. runs the judge for **faithfulness**;
   4. runs the judge for **coverage**: what share of `must_include` facts are present, and any `must_not_include` hits. A case without an answer key skips this.

   A judge answer that is not usable is asked for once more. A case that still fails is recorded as an error with its reason, and the others go on. A PDF too large for one request of the provider is such an error, found before any call for it. Test summaries never touch `documents`, so none can be published or queued for review.
6. `pdfsum eval rescore <run_id>`: checks the saved summaries of a finished run again, free (below).
7. `pdfsum eval runs`: the latest runs with their ids and results. A re-score is marked with the id of its run.
8. `pdfsum eval accept <run_id> [--by <name>]`: makes a passed Claude run the baseline.

**Re-scoring a saved run.** When a check or a limit was wrong, not the summaries, a new paid run is not needed. `eval rescore` makes a new run from an old one, with no model call, no API key and no cost:
- **Done again,** with today's code, settings and limits: format, numbers and tone, the gate, and the comparison with the last accepted run.
- **Copied as they are:** each summary (saved by `eval run` as the row `summary`), the judge's marks (faithfulness, coverage, forbidden statements), the errors, and the models, prompt versions and case list. The `passed` of a copied faithfulness row is still the old run's; the gate goes by the score.
- **The new run** is called `<old run>-rescored-<YYYYMMDD-HHMM>` (UTC) and names the old one in `aggregate_scores.rescored_from`. The old run is never changed. The report and the screen say which run was re-scored and that the cost is US$0. Exit code 0 if it passed, 1 if not. A passed one can be accepted, and a re-score can be re-scored.
- **Refused, with nothing written:** an unknown or unfinished run; a measured case whose summary was not saved (`eval run` did not save them before this command existed), is there twice or cannot be read; a test set that is not the same as in that run (a PDF, an answer key, the reviewed mark, a case more or less); a PDF missing or changed on disk; an unusable limits file or tone list; a database that is not ready.
- **A gap stays a gap.** A case with an error keeps it, and a case that was not run is still not run. A run stopped at its spending limit, or because something could not be saved, keeps that reason and fails.
- **Nothing is sent to Langfuse:** the re-score has no experiment and no `gate_passed` score there. Postgres and the report have it.
- **It cannot tell if a prompt or model change is good.** It judges the same summaries again. A new prompt or model needs an `eval run`.

**Spending limit.** `--max-cost-usd`, by default `max_cost_usd` (20) in `config/eval_thresholds.yaml`. A case costs very roughly US$0.10 to US$0.35, so 50 cases stay under it. Before each model call the run adds up what it has spent; once that has reached the limit it makes no more calls, and is recorded as failed and incomplete. Calls already under way are not cut off, so the total can end above the limit: by one call, or by up to `MAX_CONCURRENCY` calls when a long PDF is split, because its sections are sent side by side. A refusal by Claude counts with its tokens, as does an unusable answer. Only a call without any answer (a timeout, a connection or HTTP error) has no known cost. Once a call has been refused by the limit the run is stopped, whatever else went wrong in that case. A Claude run is refused if `config/prices.yaml` has no price for one of its models.

**Cost record.** Every call is an `llm_calls` row with the `test_case_id` and `eval_run_id`, written as soon as its case ends. If that fails, the run says so with the tokens and cost, stops, and fails.

**Stopping it by hand.** Press Ctrl+C in its window, or find its container with `docker ps --filter "name=pdfsum-eval-run"` and run `docker stop <name>` (SIGTERM). Both do the same, for `eval run` and `eval draft-facts`, which print how to stop them at the start: the calls of the current case that have ended are saved, and the run shows as unfinished. A call that is under way at that moment gets no row in `llm_calls`, although it may be paid for.

`docker stop` kills the run after 30 seconds (`stop_grace_period` of the `eval` service; without it Compose allows the containers of `docker compose run` only 1 second). What happens in that time, measured with the real command:
- **First the save.** It normally takes well under a second. If the database is gone, slower than `DATABASE_TIMEOUT_SECONDS` (10) or frozen, so that it neither answers nor fails, the save gives up after at most about 16 s and `COST NOT RECORDED` is printed instead, with the tokens and the cost (ARCHITECTURE.md §4, "Time limits").
- **Then Langfuse**, for at most 4 s, also when it hangs.
- **A section of a split PDF that is still waiting for the model** keeps the process alive until its answer comes, so Docker may kill it (exit code 137 instead of 130). Everything is saved by then. After Ctrl+C there is no such limit, and the window can stay busy until that call ends (at most `LLM_TIMEOUT_SECONDS`).

`docker compose stop` and `docker compose down` **do not stop a run in progress**: Compose leaves the one-off containers of `docker compose run` alone. They do stop Postgres, so the run goes on calling the model until its next save fails, and that case's cost is only shown on its screen and in its log. Stop the run first.

**How coverage is graded.** The judge sees only the summary and the facts, not the PDF. A fact is present only if the summary gives its meaning and all its listed figures. The judge's answer is checked, not trusted: an unknown id, or a fact marked both present and missing, is a schema error; a fact it doesn't mention counts as missing. Code works out `coverage` as present ÷ number of `must_include` facts.

**The gate: all must hold**
| Measure | Threshold |
|---|---|
| Average faithfulness | ≥ 4.5 |
| Lowest faithfulness on any case | ≥ 3 |
| Average coverage | ≥ 0.85 |
| Format check | ≥ 95% pass *(user)*. A headline a few characters too long is held for a person in the live app, so it should not fail a whole run. The check itself is unchanged |
| Numbers check | 100% pass (`unverifiable` excluded). Tone is reported, not gated |
| `must_not_include` hits | 0 |
| Against the last accepted run | no measure worse by more than 0.1 (coverage 0.02); exactly that much is allowed |
| Reviewed cases | ≥ 30 (`min_reviewed_cases`), none with an error |
| Cases run | every case of the manifest |
| Provider | anthropic, for summaries and judge: **only Claude runs can pass** |

A measure with nothing to measure counts as a fail, never as a pass. The limits file is read strictly: a missing, misspelt, repeated, wrongly typed or out-of-range limit, or a YAML merge (`<<`), stops the command. The manifest may list each PDF (by SHA-256) only once. A local run ends as "TRIAL RUN (cannot pass: only Claude runs count)", with all measures shown.

**Comparing with the last accepted run.** Only on cases that both runs measured, with a checked answer key and the same PDF and facts (by hash), and only if the judge model and judge prompt version are the same. Otherwise the comparison is left out and the report says why. Cases that counted in the accepted run and were not compared this time are named in the report and on screen, each with the reason: removed from the test set, PDF changed, answer key changed or gone, no longer reviewed, or not fully measured. This does not fail the run; look at the list before accepting it, because a run can also get better by losing its hard cases. "Every measure" includes the lowest faithfulness: as it is a whole number, one mark lower on the worst shared case fails.

All thresholds are in `config/eval_thresholds.yaml`. Changing a threshold is a code change and needs review like any other.

**Results**
- **Postgres:** an `eval_runs` row, written at the start and completed at the end (so an interrupted run shows as unfinished), and `eval_results` rows per case and check, plus one with the case's summary. ARCHITECTURE.md §4 has the columns.
- **Langfuse:**
  - the run is an experiment on the dataset, named `<prompt_version>-<model>-<YYYYMMDD-HHMM>` (UTC; `-2` and so on if two start in the same minute), with per-case scores. Its id is the run's id. Characters a file name cannot have become `-`;
  - our code runs the cases and Langfuse only shows them. Langfuse 4 has no call to create a run: the `eval-case` traces carry the experiment's attributes (`langfuse.experiment.*`), the ones the SDK's own `run_experiment` sets. Run `eval sync-dataset` first, or the experiment is shown without its dataset (`eval_dataset_missing` is logged). If the link itself fails, the case is still traced, outside the experiment (`langfuse_unavailable`, op `experiment_link`);
  - **the averages on Langfuse's Experiments page are not the gate's.** They include the cases whose answer key nobody has reviewed; the report and the gate leave those out. In one real run Langfuse showed 4.67 for faithfulness and 0.92 for coverage, and the report 4.5 and 0.875. The report decides;
  - a `gate_passed` score (true or false) on the run *(user)*, whose comment says which thresholds failed.
- **Report:** `evals/reports/<run>.md`, not in git: the result and why, a table of each measure with its limit, each case with what was wrong, the cases with unchecked answer keys apart, the change against the last accepted run, cost and time. If it cannot be written, the result in Postgres stands.
- **Accepting a run:** a passing Claude run becomes the new baseline with `pdfsum eval accept <run_id>`, which records who accepted it and when. The run accepted last is the baseline. Accepting twice changes nothing.
- **The baseline now:** `v2-claude-sonnet-5-5-20261226-0256-rescored-20261226-0357`, accepted on 2026-12-26 *(user)*. With it, prompt `v2` became the default (`PROMPT_VERSION`). It is a re-score of the second Claude run. All 33 cases count: average faithfulness 4.91, lowest 3, coverage 0.89, format 96.97%, numbers 100%, no forbidden statement.
- **When to run:**
  - every prompt or model change;
  - before each release;
  - monthly, to catch drift in the model provider.

Results reviewed with `reviewed: false` facts are shown separately, so unchecked drafts don't skew the headline numbers.

### 3.5 Keeping the judge honest

The judge is itself a model and can be wrong. Langfuse can compare scores, so every human review decision (§4) is a free check on the judge:
- **Monthly:** compare the judge's faithfulness with reviewers' approve and reject decisions in Langfuse's score analytics.
- **If they disagree often:** fix the judge prompt (it's versioned like the summary prompt) and re-run the test set.

---

## 4. Human review in Langfuse *(user)*

### 4.1 Set-up (once per Langfuse project)

Langfuse itself needs no manual set-up. Its first start, from `.env` (made by `docker compose run --rm init`), creates the organisation, the `pdf-summaries` project with its API keys (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`) and an admin login. The `LANGFUSE_INIT_*` values only take effect on the first start with an empty Langfuse database.

The compose service `langfuse-setup` runs `pdfsum langfuse setup` on every `up`. It creates the following unless they exist, and is safe to run again:
- the score config `review_decision`: categorical, with the options `approve`, `reject` and `rerun`;
- the annotation queue `Summary review` (`LANGFUSE_REVIEW_QUEUE`), using that score config.

**If the set-up fails,** the worker still starts. The service tries for a minute, logs `langfuse_setup_failed` and exits 0; run by hand, the command exits 1. While the queue is missing, the worker logs it at each sync and held summaries wait; they are queued once it exists. A score config or queue that has our name but is not usable is reported, not replaced.

Each reviewer gets a Langfuse login and is assigned to the queue.

### 4.2 Flow

1. **A summary is held,** because a Layer 1 check failed or the judge scored it 3 or below (§3.3). After a failed check, the worker saves it as `pending_review`, moves the file, ends the trace, adds that trace to the queue through the Langfuse API and records the time in `review_queued_at`. After a low grade it holds the saved summary, posts the score and then runs the sync (step 4) at once, which adds the document's trace to the queue.
   - A summary made by the fake summariser (`LLM_PROVIDER=fake`) is also held, with review reason `fake_summary`. It can be rejected or rerun but never approved, in Langfuse or with the CLI (user decision, 2026-12-24). It is a stand-in, not a model's work.
2. **The reviewer opens the queue** and sees:
   - the summary;
   - the path of the source PDF (`pdf_path`, §2.2);
   - the check scores and the judge's score, with what was wrong in the comment;
   - every model call.
3. **They write a comment if needed, then pick** `approve`, `reject` or `rerun`, and move to the next item. Langfuse saves the choice at the click, so the worker may apply it before the item is completed. A comment written after that is not copied.
4. **The worker syncs** every `REVIEW_SYNC_SECONDS` (60), between documents and while idle. A long document delays it until that document is done.
   1. It reads every `review_decision` score on the traces of the summaries that are held now (50 traces per request, all pages). With nothing held, it asks nothing.
   2. It keeps only a reviewer's own scores: made by a person in the web page (source `ANNOTATION`), categorical, and on the trace itself, not on a step or a session. Scores from scripts, judges or the CLI are logged and ignored (`not_a_reviewers_score`).
   3. For each trace it picks at most one decision. An `approve` counts only if no other reviewer's score on that trace disagrees, whichever is newer; a value it cannot read counts as disagreeing. Without an approve, the newest of `reject` and `rerun` wins, and `reject` wins a tie.
   4. It applies that decision only if the document is still `pending_review` **and** the trace is still the document's current one. Both are checked under the row lock, so a decision made on an older summary can never publish a newer one. The decision must also have been made after the summary was held (§4.3).
   5. It writes `review_state`, `reviewed_by`, `reviewed_at` (the time of the decision), `review_note` (the comment) and `review_decision_score_id`.
   6. **approve:** published. **reject:** stays unpublished. **rerun:** status back to `pending`, and a fresh summary gets a new trace in the same session.
   7. It adds held summaries that are not in the queue yet. Langfuse accepts the same trace twice, so before adding it looks through the queue's items for one whose answer was lost.

**`reviewed_by`** is `Langfuse user <id>`. The project's API keys may not read member names (HTTP 403); Langfuse shows the name beside the score.

### 4.3 Backup and edge cases

- **CLI backup:** `pdfsum review list | show <id> | approve | reject | rerun <id> [--code] [--note] [--by]` works directly on Postgres, also when Langfuse is down. `list` shows held summaries and the checks that failed; `show` prints the summary, the reasons, the latest check results, the judge's grade in words (score, unsupported claims, tone issues, notes) and a short code. It shows only results of the summary the document has now, not of an earlier one; a decision that is not applied exits non-zero.
- **Taking a published summary down:** `pdfsum review takedown <id or ASX announcement ID> --reason "..." --by <name>`. It is unpublished at once and held with the reason `taken_down`. The worker puts it in the review queue at its next sync, also if it was reviewed there before, and the trace gets a `taken_down` score with the name and the reason as its comment. An approval from before the takedown does not publish it again: a reviewer must change or re-enter the score, or use the CLI. The record of who and why stays in `eval_results`, also after a rerun.
- **The code** stands for that exact summary and changes each time the document is summarised, with or without a trace. `approve` requires it (`--code`), so a summary nobody read cannot be published by an old command. It is compared under the row lock. `reject` and `rerun` check it only if it is given.
- **A CLI decision is also posted to Langfuse** as a `review_decision` score, after the database commit, so both places agree. The sync never applies it, because a program sent it. If the post fails, it is logged and the command still succeeds. The item stays open in the queue; complete it there by hand.
- **Decisions made while the worker was down** are applied at the next sync, however old. The request names the held traces and no time, so no clock can hide one.
- **Two reviewers on one item:** if one approves and another score disagrees, the summary stays held and `review_decisions_conflict` is logged once. Changing or deleting a score settles it, or the CLI does. Between `reject` and `rerun` the newest wins and the other is logged (`review_score_ignored`, reason `superseded`). One reviewer who changes their choice has one score, so the last choice counts. Once one has been applied, later ones are ignored (`already_decided`).
- **Values that count:** exactly `approve`, `reject` or `rerun`, on a score named `review_decision`. Anything else is logged and ignored.
- **A decision made before the hold** does not count (`decided_before_hold`). Someone may put `approve` on the trace of a published summary, and the judge may take that summary down later: the old approve must not publish it again. `documents.held_at` is the time the summary was held, and a Langfuse decision older than that is never applied, whichever it is. It is logged once, and the summary stays held and in the queue.
  - A newer decision by anyone is applied as usual. The one exception: an old score that disagrees with a new `approve` keeps the summary held (`review_decisions_conflict`), like any other disagreement.
  - Editing the old score after the hold makes it a new decision.
  - The two times come from two clocks, Langfuse's and Postgres's. If Langfuse's runs behind, a decision made just after the hold can be refused; edit it, or use the CLI. CLI decisions have no such limit.
- **A decision on an old trace** (for example of a document already re-run) is ignored (`unknown_trace`).
- **How ignored decisions are found:** while something is held, the sync also reads recent `review_decision` scores on any trace, from a day before the oldest held summary started, at most 500. This read is only for the log. Each is logged once per worker start. With nothing held, a late change is not read, so not logged; it is still in Langfuse.
- **A queued item whose trace is missing:** Langfuse accepts an item for a trace it never received, so after an outage an item may open to nothing. Read that summary with `pdfsum review show <id>` and decide with the CLI.
- **A pass that fails or runs out of time** goes on behind that point the next time, so one bad group of 50 never keeps the others waiting. Out of time is logged (`review_sync_out_of_time`).
- **A held summary without a trace** (tracing was off or failed) cannot be queued. It is logged once (`review_not_queued`) and `pdfsum review list` shows it.
- **Langfuse down:** nothing gets published, and held summaries wait.

---

## 5. Score catalogue

Every score in Langfuse is also stored in Postgres (`eval_results`), except `review_decision`, which is stored on `documents`, and `gate_passed`, which is on `eval_runs`. The three check scores are on each eval case too.

| Score | Type | Values | Attached to | Checker type (set by) |
|---|---|---|---|---|
| `format` | boolean | pass/fail | document trace | Programmatic check (worker code, Layer 1) |
| `numbers` | categorical | pass / fail / unverifiable | document trace | Programmatic check (worker code, Layer 1) |
| `tone` | boolean | pass/fail | document trace | Programmatic check (worker code, Layer 1) |
| `faithfulness` | numeric | 1–5 | document trace / eval case | LLM judge (Layers 2–3) |
| `coverage` | numeric | 0–1 | eval case | LLM judge (Layer 3) |
| `must_not_include_hits` | numeric | count | eval case | LLM judge (Layer 3) |
| `gate_passed` | boolean | true/false | eval experiment run (not for a re-score) | Programmatic (the gate rule in code, `pdfsum eval run`). Its comment is always there: the reasons, or "Every limit holds." |
| `review_decision` | categorical | approve / reject / rerun | document trace | Human judge (reviewer, Langfuse UI or CLI) |
| `taken_down` | boolean | true | document trace | A person (`pdfsum review takedown`); the comment has the name and the reason |

Every score's comment carries the details: unmatched numbers, flagged words, unsupported claims, failed thresholds. A check that passed has no comment.

A summary that could not be graded has a `faithfulness` row in Postgres with no score, and no score in Langfuse.

The worker posts the `faithfulness` score, with the unsupported claims as its comment, right after the grade is committed. It posts the three check scores in the background right after the save commits. A fake summary, or one whose checks crashed, has none. A score lost in an outage is not sent again; Postgres has it. Langfuse shows a score sent through the API about 15 to 20 seconds later.

---

## 6. Configuration

| Key / file | Default | Purpose |
|---|---|---|
| `LANGFUSE_ENABLED` | true | Turn sending to Langfuse on or off |
| `LANGFUSE_HOST` | `http://langfuse-web:3000` | Self-hosted Langfuse, on the compose network |
| `LANGFUSE_WEB_PORT` | 3000 | Published port for the Langfuse web page (compose only) |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | generated by `init` | Project API keys. Langfuse creates the project with these same keys on first start. |
| `LANGFUSE_REVIEW_QUEUE` | `Summary review` | Annotation queue name |
| `REVIEW_SYNC_SECONDS` | 60 | How often decisions are read back and held summaries that are not in the queue are added (at least 1) |
| `JUDGE_MODEL` | `claude-opus-5-5` | Judge in production |
| `PROMPT_VERSION` / `JUDGE_PROMPT_VERSION` | `v2` / `v1` | Versions of the summary prompts and of the judge prompts |
| `OLLAMA_JUDGE_MODEL` | `lfm3-vl:2b-q4_K_M` | Judge locally |
| `JUDGE_SAMPLE_RATE` | 0.05 | Online sample share, from 0 (only scanned PDFs) to 1 (every summary) |
| `EVAL_DATASET_DIR` | `./evals/dataset` | Test-set PDFs (outside git). In Compose it is `/data/eval`; the host folder is `EVAL_DATA_DIR` |
| `DRAFT_PROMPT_VERSION` | `v2` | Version of the `draft_facts` prompt |
| `EVAL_THRESHOLDS_FILE` | `config/eval_thresholds.yaml` | Gate thresholds and the default spending limit, see §3.4 |
| `TONE_DENYLIST_FILE` | `config/tone_denylist.txt` | Advice and opinion words |
| `PRICES_FILE` | `config/prices.yaml` | Price per model, for the cost. With Claude, the worker does not start if the summary or judge model is missing |
| `LIVE_DAILY_LIMIT_USD`, `LIVE_MONTHLY_LIMIT_USD` | 5, 50 | What the summaries and the live judge may spend on Claude (ARCHITECTURE.md §4) |

---

## 7. Failure modes

| What goes wrong | What happens |
|---|---|
| Langfuse down, failing or hanging while processing | Documents carry on. If Langfuse hangs (accepts the call but never answers), a held document waits up to 4 s for its queue call, and each sync pass adds its own waits: up to 4 s for each call, no new call after 5 s in either half. Traces for that time are lost from Langfuse, but the calls are kept in `llm_calls`; `langfuse_unavailable` logged |
| Langfuse keys missing | `tracing_off` logged once at start; no traces; documents carry on |
| Worker killed mid-document | That trace has no root span; the next attempt gets a new trace |
| Langfuse down while reviewing | Held summaries stay held; the CLI backup works; each half of a sync gives up at its first failed read |
| Adding to the queue fails, or its answer is lost | `review_queued_at` stays empty; the next sync looks in the queue and adds it only if it is not there |
| Worker told to stop | A document that is not done within `STOP_GRACE_SECONDS` is given back: its trace ends with the outcome `stopped`, and the call that was cut has an `llm_calls` row with the outcome `CallStopped` (its cost is not known). A call that never reached the model has no row. The traces are flushed within 4 s. The worker starts no new call to Langfuse: a summary held just then is queued by the first sync after the next start |
| Review queue missing | Logged at each sync; held summaries are queued once it exists |
| Langfuse down, failing or hanging during `eval run` | The run finishes with the same result, at most about 12 s later; results go to Postgres and the report; `langfuse_unavailable` is logged |
| Spending limit on live work reached | The judge makes no call; its summaries stay due and are graded when work goes on |
| Spending limit reached, or a cost that cannot be recorded, during `eval run` | No more calls are made; the run is recorded as failed and incomplete |
| `eval run` interrupted (Ctrl+C, `docker stop <container>`) | The calls that ended are saved, unless the database is down or hangs: then their cost is printed (§3.4); the run shows as unfinished and can never be accepted |
| `docker compose stop` or `down` during `eval run` or `draft-facts` | The run is not stopped, but its database is: it stops at its next save, and the cost of that case is not in `llm_calls` (`COST NOT RECORDED` is printed). Stop the run first (§3.4) |
| The result of `eval run` cannot be saved | The same, and the run says so |
| Judge call fails (online) | Retried later; the document is unaffected |
| The provider cannot be used (a bad key, no credit, an unknown model) | The document is given back and the attempt does not count: its trace ends as `failed` with `will_retry`, and the call has an `llm_calls` row with the outcome `ProviderUnavailable`. The next attempt has the same number and a new trace. The worker pauses (ARCHITECTURE.md §4). The judge does the same, and uses up no attempt |
| Judge call fails (eval run) | That case is marked `error`; the run fails the gate (it can't pass with missing cases) |
| Scanned PDF | Numbers check `unverifiable`; always judged |
| Reviewer approves then changes their mind | Their latest choice counts until it is applied; later changes are ignored and logged. There is no command yet to take back a published summary |

---

## 8. What we learnt about Langfuse, and open points

How Langfuse behaves (SDK 5.3.0, server 4.101.0; tried on the server unless noted). Check these again when you upgrade it:

- **Queues:** names are unique (a second one gets HTTP 400). The API cannot delete or change a queue. Items can be added twice, for a trace that does not exist too, and can be deleted. They are listed newest first, with no filter by trace.
- **Editing a score** keeps its id and its `timestamp` and moves `updatedAt`. Sending the same id **and the same `timestamp`** through the API does the same; with another `timestamp`, Langfuse may go on listing the old value (it lists the version with the latest `timestamp` first). For the web page this was read in the server's code, not clicked. The web page also reuses a reviewer's earlier score on the same trace, so there is normally one per trace.
- **What the queue page writes:** for a trace item, a score with source `ANNOTATION`, the type of the score config (categorical), on the trace and with no step. Read in the code of the server and the page, not clicked. The trace page can put a score on one step when a step is selected; that one is ignored.
- **Listing scores:** `GET /api/public/v3/scores` takes up to 100 a page and a comma-separated `traceId` (50 tried). `fromTimestamp` filters on `timestamp`, which the sender sets.
- **Delay:** scores sent through the API are stored in batches about 15 to 20 s later. Within a batch `updatedAt` does not show which came first. It does not matter here: scores sent through the API decide nothing.
- **Names of reviewers:** the member list needs an organisation key; project keys get HTTP 403.

Still open:

- **The PDF in the trace** (§2.2). A reviewer opens it from the folder. Publishing MinIO's port would let Langfuse show it, and a reverse proxy on the web port might too (untested). Not decided, because it opens one more port and reviewing works without it.
- **Long documents.** Neither the test set nor the judge covers them (§3.3, §3.4). They wait for the phase that raises `MAX_PAGES`.
- **The local judge** (`lfm3-vl:2b-q4_K_M` by default). Nobody has measured how well it agrees with the Claude judge. It never gates, so nothing depends on it.
