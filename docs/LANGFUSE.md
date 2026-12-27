# A guide to Langfuse

What Langfuse is, what we use it for, what else it can do, and how to work with it: in the web pages, from the command line, and through its API. No earlier knowledge of LLM tools is needed.

Last updated: 2026-12-27. Written for Langfuse **4.101.0** and its Python library **5.3.0**, the versions we run.

**Which part do you need?**

| You want to | Read |
|---|---|
| Know what it is | §1 to §3 |
| See **what we use** | §4 |
| Use the web pages: read a trace, review a summary, look at a test run | §5 |
| Use the command line or the API | §6 and §7 |
| See **what else it offers**, such as running evaluations itself | §8 and §9 |
| Fix a problem | §10 |

The exact rules (what each check does, the pass marks, every edge case of a review) are in [TRACING_AND_EVALUATIONS.md](TRACING_AND_EVALUATIONS.md). This guide does not repeat them.

---

## 1. What Langfuse is

An app that uses an LLM (a large language model, such as Claude) is hard to see into. The same input can give a different answer, a wrong answer looks just as confident as a right one, and every call costs money.

Langfuse is an open-source web application that helps with this. It does four main jobs:

1. **Tracing:** records every step and model call, so you can see what happened.
2. **Evaluation:** records how good the answers were, whether code, another model or a person judged them.
3. **Prompt management:** stores and versions the instructions sent to the model.
4. **Metrics:** charts of cost, speed and quality.

We use the first two and part of the fourth. We do not use prompt management.

**It is not** the model, and it does not run our app. If you turn it off, PDFs are still summarised.

**Where it runs.** Langfuse sells a hosted version (Langfuse Cloud). We run our own copy, inside our Docker setup, so our data stays with us. The core is free under the MIT licence. A few features need a paid licence (§9).

---

## 2. The words you need

| Word | Meaning | Example here |
|---|---|---|
| **Organisation, project** | A project holds one app's data; an organisation holds projects | `pdfsum`, `pdf-summaries` |
| **Trace** | The full record of one piece of work | One attempt to summarise one PDF |
| **Observation** | One step inside a trace. Langfuse's general word for the next two | |
| **Span** | A timed step | `checks`, `move` |
| **Generation** | A step that is one model call, with its prompt, answer, tokens and cost | `single` |
| **Token** | The small chunks of text a model reads and writes, and what you pay for | |
| **Session** | A group of traces that belong together | All attempts for one PDF |
| **Score** | A result pinned to a trace: a number, a yes/no, or a label | `numbers: pass` |
| **Score config** | The allowed values of a score that people give | `approve`, `reject`, `rerun` |
| **Annotation queue** | A to-do list of traces for people to judge | `Summary review` |
| **Dataset** | A set of test cases: inputs with expected answers | `asx-summaries-eval` |
| **Experiment** | One run of the app over a dataset, with its scores. The API also says "dataset run" | One `pdfsum eval run` |
| **Evaluator, rule** | A check that Langfuse runs itself, and which traces it runs on | None: ours run in our code (§8) |
| **Environment** | A label that keeps kinds of data apart | `default` for real PDFs, `sdk-experiment` for test runs |
| **Tag, metadata** | Labels and extra facts, for filtering | `provider:anthropic`, `document_id` |

---

## 3. What it is made of

![Langfuse's parts and how pdfsum uses them](../build_docs/diagrams/langfuse.drawio.svg)

**How to read the diagram.** Blue is our app, yellow is Langfuse's own two programs, green is where data is kept, grey is people. Follow the numbers:

1. Our worker, and our test runs (`pdfsum eval`), send traces and scores to **langfuse-web**.
2. Web saves the raw data in **minio** (file storage).
3. It puts a job in **redis**, the queue.
4. **langfuse-worker** takes the job from the queue.
5. It reads the raw data from minio.
6. It writes the finished traces and scores to **clickhouse**, a database made for searching millions of rows quickly.
7. A person opens a page in the browser. Our worker also asks web for the reviewers' decisions, over the same line as 1.
8. Web reads the traces and scores from clickhouse.
9. Web keeps users, projects, API keys, queues and datasets in **langfuse-postgres**.
10. Separately, our app saves summaries, results and decisions in **our own Postgres**. That is the official record.

| Container | What it is |
|---|---|
| `langfuse-web` | The web pages and the API. The only one you can reach from your computer |
| `langfuse-worker` | Background processing |
| `langfuse-postgres` | Langfuse's main database. Not the app's `postgres` |
| `clickhouse` | Traces, steps and scores |
| `redis` | Queue, and a cache (short-lived copies of often-used data) |
| `minio` | Raw events, attachments and exports |

There is also `langfuse-setup`, a small job of ours that runs on each `docker compose up`. It creates the review queue and its score if they are missing, then stops.

Because of the queue, new data can take a few seconds to appear. Scores took 15 to 20 seconds when we measured it.

Settings: [compose.langfuse.yaml](../compose.langfuse.yaml). On AWS: [AWS_DEPLOYMENT.md](AWS_DEPLOYMENT.md).

---

## 4. What we use

| Langfuse feature | What we do with it | Our code |
|---|---|---|
| **Traces, spans, generations** | One trace per summarising attempt, per judge grading and per test case | [langfuse_tracer.py](../src/pdfsum/tracing/langfuse_tracer.py) |
| **Sessions** | Group all attempts for one PDF | same |
| **Tags, metadata, levels** | Find failed or held summaries, or one PDF | same |
| **Tokens and cost** | We send both. The cost comes from our own price list, not Langfuse's | [prices.yaml](../config/prices.yaml) |
| **Scores through the API** | Our checks, our judge and our pass/fail gate send their results | same tracer |
| **Score config and annotation queue** | People approve, reject or rerun held summaries | [langfuse_setup.py](../src/pdfsum/tracing/langfuse_setup.py), [review/sync.py](../src/pdfsum/review/sync.py) |
| **Dataset** | A copy of our test set (33 cases; the PDFs are not sent) | [evals/sync.py](../src/pdfsum/evals/sync.py) |
| **Experiments** | Each `pdfsum eval run` is shown as one | same tracer |
| **Home page charts, comparing experiments, score analytics** | Ready-made pages that work on the data we send | None needed |

**The most important point: Langfuse shows our evaluations, it does not run them.** The checks, the judge calls and the pass/fail rule are in our Python code. §8 explains why, and what running them in Langfuse would take.

### 4.1 The traces we send

| Trace | When | Steps inside |
|---|---|---|
| `summarise-document` | Each attempt at a PDF | `register`, `claim`, `summarise` (with the model calls), `checks` (with `format`, `numbers`, `tone`), `save`, `move` |
| `judge-summary` | When the judge grades a live summary (a 5% sample, plus scanned PDFs) | `judge` |
| `eval-case` | Each case of a test run | `summarise`, `checks`, `judge faithfulness`, `judge coverage` |

**The PDF is not in the trace,** and neither is its text: only its path, its page numbers and a fingerprint of the file.

### 4.2 The scores we send

| Score | Values | Who decides |
|---|---|---|
| `format`, `tone` | true / false | Code |
| `numbers` | pass / fail / unverifiable | Code |
| `faithfulness` | 1 to 5: is everything in the summary supported by the PDF? | Judge model |
| `coverage` | 0 to 1: how many of the must-have facts are there? | Judge model, test runs only |
| `must_not_include_hits` | A count of forbidden statements | Judge model, test runs only |
| `gate_passed` | true / false for a whole test run | Code |
| `review_decision` | approve / reject / rerun | A person |
| `taken_down` | A person unpublished this summary; the comment says who and why | A person, with `pdfsum review takedown` |

When something is wrong, the score's **comment** says what, for example which number was not found.

### 4.3 If Langfuse is down

PDFs are still summarised, and the results are still saved in our Postgres. Held summaries stay held. Traces from that time are lost, and the log says `langfuse_unavailable`.

---

## 5. Using the web pages

### 5.1 Sign in

1. Open `http://localhost:<port>`. The port is `LANGFUSE_WEB_PORT` in `.env`, 3000 unless you changed it.
2. Sign in with `LANGFUSE_INIT_USER_EMAIL` and `LANGFUSE_INIT_USER_PASSWORD` from `.env`.
3. Choose the project `pdf-summaries`.

**Only the computer that runs it can open it.** The port is not open to the network, on purpose.

**Check the time range first.** Most pages start at "Past 1 day" (top right). An empty page often only means the range is too short.

### 5.2 The menu

| Group | Page | What it is for | Do we use it? |
|---|---|---|---|
| | **Home** | Charts of traffic, cost, tokens and speed | Yes |
| | **Dashboards** | Your own charts | Not yet |
| Observability | **Tracing** | Every trace and step | **Yes, the main page** |
| | **Sessions** | Traces grouped by PDF | Yes |
| | **Users** | Activity per end user | No: we send no users |
| | **Topics** | Groups similar traces by theme | No |
| | **Alerts** | A message when a number passes a limit | No |
| Context management | **Skills**, **Prompts** | Versioned instructions for models | No: our prompts are files in `prompts/` |
| Evaluation | **Playground** | Try a prompt by hand | No: needs a model connection |
| | **Scores** | Every score, plus **Analytics** | Yes |
| | **Evaluators** | Checks that Langfuse runs itself | No (§8) |
| | **Human annotation** | The review queues | **Yes** |
| | **Datasets** | Test cases | Yes |
| | **Experiments** | Test runs, side by side | Yes |
| Infrastructure | **AI Gateway** | One entry point for all model calls | No: not installed |
| | **Settings** | Keys, members, score configs, exports | When needed |

### 5.3 Read a trace

1. Open **Tracing**. Each row is one trace, because the filter `isRootObservation:true` is on. Remove it to see every step.
2. Click a row. Along the top are the total time, cost, tokens, tags and scores.
3. On the left are the steps. **Tree** shows them nested, **Timeline** shows how long each took, and **Graph** draws the flow.
4. Click a step to see it on the right:

| Tab | Shows |
|---|---|
| **Preview** | What went in and what came out. On `summarise-document` the output is the summary; on a model call it is the prompt and the raw answer |
| **Metadata** | Our extra facts: `document_id`, `asx_announcement_id`, `model`, `prompt_version`, `pdf_path`, `outcome` and more |
| **Scores** | Each check's result, with its comment |
| **Log View** | All steps as one long list |

The **Session** button shows the other attempts for the same PDF.

### 5.4 Find something

Type in the search bar on **Tracing**, or use the filters on the left.

| To find | Use |
|---|---|
| Failed attempts | The filter **Trace Tags**: `failed` |
| Summaries held for review | **Trace Tags**: `held-for-review` |
| Only Claude's work | **Trace Tags**: `provider:anthropic` |
| Test runs only, or real PDFs only | **Environment**: `sdk-experiment` or `default` |
| One PDF | **Metadata**: `asx_announcement_id` or `document_id` |
| Every step that went wrong | Remove `isRootObservation:true`, then type `level:ERROR` |

The log gives a document's id, and so does `pdfsum review list` for held summaries. Every log line of an attempt also has its `trace_id`: put that in the filter **Trace ID**.

### 5.5 Review a held summary

A summary that fails a check is not published until a person approves it.

1. Open **Human annotation**. **Pending Items** shows how many wait in **Summary review**. `pdfsum review list` can show more, because a summary made without a trace cannot be in this queue. Decide those with the command line (§6).
2. Click **Process queue**.
3. Read the summary (the trace's output) and the failed scores. Open the PDF itself from `data/processed/`; `pdf_path` gives its name.
4. Write a comment first, if you want one.
5. Choose `approve`, `reject` or `rerun`. **The choice counts as soon as you click.**
6. Complete the item and go to the next.

The worker applies the decision within about a minute. `approve` publishes the summary, `reject` keeps it unpublished, and `rerun` summarises the PDF again.

- **The numbers check does not cover dates, years or numbers in words.** Check those yourself.
- Only a choice made by a person, on the trace as a whole, counts.
- Press `?` in the queue for the keyboard shortcuts.

If two reviewers disagree, or an item opens empty, see [Reviewing held summaries](../README.md#reviewing-held-summaries) in the README.

### 5.6 Look at a test run

1. Open **Experiments**. Each row is one `pdfsum eval run`, named `<prompt version>-<model>-<date>-<time>`.
2. The columns show the average scores, the cost, and `gate_passed`.
3. Click a run to see its cases, or tick two runs to compare them.

**The averages here can differ from our report,** because they include cases whose answer key nobody has checked. The report in `evals/reports/` decides. A free re-score (`pdfsum eval rescore`) is not shown here at all, so the run we accepted as our baseline is only in the report and in Postgres.

The test cases are under **Datasets**, in `asx-summaries-eval`. **Do not edit them there:** the next `pdfsum eval sync-dataset` writes our files over them.

### 5.7 See trends, and check the judge

- **Home:** cost and speed per model.
- **Scores → Analytics:** pick one score to see its spread over time, or two to see how far they agree. Comparing `faithfulness` with `review_decision` shows whether the judge agrees with people.

### 5.8 Settings

| Page | For |
|---|---|
| **API Keys** | Ours were made by `init`. Changing them means changing `.env` as well |
| **Members** | Add reviewers and set their role: Owner, Admin, Member (can score) or Viewer (can only look) |
| **Scores Configs** | The choices of `review_decision`. Do not change them: our code expects exactly these three |
| **LLM Connections** | Keys for models that Langfuse calls itself. Empty |
| **Exports** | Files made with a table's export button. **These do not work with our setup:** see §10 |

---

## 6. Using the command line

Our own commands do most of the work. None of them needs the web page.

| Command | What it does |
|---|---|
| `docker compose run --rm langfuse-setup` | Creates the review queue and its score, if missing |
| `docker compose exec worker pdfsum review list` | Lists held summaries |
| `docker compose exec worker pdfsum review show <id>` | Shows one, why it was held, and its code |
| `docker compose exec worker pdfsum review takedown <id> --reason "..." --by <name>` | Unpublishes a published summary and puts it in the review queue. Shown on its trace as the score `taken_down` |
| `docker compose exec worker pdfsum review approve <id> --code <code> --by <name>` | Publishes it. `reject` and `rerun` work the same way and need no code |
| `docker compose run --rm eval sync-dataset` | Copies the test set to Langfuse |
| `docker compose run --rm eval run` | Runs the test set with the free local model and shows it as an experiment |

The `review` commands also work while Langfuse is down.

**With Claude, `eval run --provider anthropic` costs money:** the last two full runs cost about US$3.30 each.

---

## 7. Using the API

Everything Langfuse holds can be read or changed through its web API (addresses that programs call). The version we run has its own reference page: **`http://localhost:<port>/api/docs`**.

### 7.1 Keys

A project has a **public key** (starts with `pk-lf-`) and a **secret key** (`sk-lf-`). They are `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` in `.env`, made by `docker compose run --rm init`. Whoever has the secret key can read and change the whole project, so never commit it or paste it anywhere.

### 7.2 The calls our app makes

We use Langfuse's Python library (its SDK), which makes these calls for us.

| What for | Address (all start with `/api/public`) | In our code |
|---|---|---|
| Send traces | `POST /otel/v1/traces` | `start_as_current_observation`, `start_observation`, `update`, `end` |
| Set session, tags and trace name | Part of the same call | `propagate_attributes` |
| Send a score | `POST /scores` | `create_score` |
| Read the reviewers' decisions | `GET /v3/scores` | `api.scores.get_many` |
| Find or create the review score | `GET`, `POST /score-configs` | `api.score_configs.get`, `.create` |
| Find or create the review queue | `GET`, `POST /annotation-queues` | `api.annotation_queues.list_queues`, `.create_queue` |
| Add to the queue, read its items | `POST`, `GET /annotation-queues/{id}/items` | `.create_queue_item`, `.list_queue_items` |
| Find or create the dataset | `GET /v2/datasets/{name}`, `POST /v2/datasets` | `api.datasets.get`, `.create` |
| Read and write test cases | `GET`, `POST /dataset-items` | `api.dataset_items.list`, `.create` |

- **Traces use OpenTelemetry,** a common standard for this kind of data, so other tools can send to Langfuse too.
- **There is no call to create an experiment.** A trace joins one through extra labels on its steps. We set the same labels as Langfuse's own `run_experiment`.
- **Sending happens in the background,** so a document does not wait for it.

### 7.3 Try it: read data

These only read. They run inside the worker container, which already has the keys, so you never handle them.

The five newest scores:

```powershell
docker compose exec worker python -c "from langfuse import get_client; [print(s.timestamp, s.name, s.value) for s in get_client().api.scores.get_many(limit=5).data]"
```

The five newest traces:

```powershell
docker compose exec worker python -c "from langfuse import get_client; [print(o.start_time, o.name, o.trace_id) for o in get_client().api.observations.get_many(is_root_observation=True, limit=5).data]"
```

### 7.4 Send your own trace

This is the smallest useful example. In our app, use the [tracer](../src/pdfsum/tracing/tracer.py) instead: it adds the time limits and keeps a Langfuse fault away from the documents.

```python
from langfuse import get_client

langfuse = get_client()  # reads the keys and the address from the environment

with langfuse.start_as_current_observation(
    name="my-first-trace", as_type="span", input={"file": "test.pdf"}
) as root:
    with root.start_as_current_observation(
        name="ask-model", as_type="generation", model="my-model", input="the prompt"
    ) as call:
        call.update(output="the answer", usage_details={"input": 120, "output": 30})
    root.update(output="done")
    langfuse.create_score(trace_id=root.trace_id, name="my-check", value=True, data_type="BOOLEAN")

langfuse.flush()  # send what is waiting before the program ends
```

### 7.5 Old examples on the internet

Many show calls that version 4 no longer has. `GET /api/public/traces` answers "not found" on ours; use `GET /api/public/v2/observations`. Trust the reference page of your own copy.

### 7.6 Other ways in (not used here, not tried)

| Way | What it is |
|---|---|
| **JavaScript/TypeScript SDK** | The same as the Python one, for Node and web apps |
| **Langfuse CLI** (`npx @langfuse/cli`) | The whole API from a terminal. Needs Node |
| **MCP server** (`/api/public/mcp`) | Lets an AI assistant work with the project. **It can change data as well as read it,** unless you limit it |
| **Ready-made integrations** | For LangChain, the OpenAI library and many others. They trace without extra code |
| **Export to file storage** | A regular copy of the data to S3 or similar |

The web pages describe the CLI and MCP under **Settings → MCP & CLI**.

---

## 8. Letting Langfuse run evaluations

Langfuse can judge traces by itself. **We do not use this today:** there are no evaluators, rules or model connections in our project.

### 8.1 What it offers

| Kind | How it works | Good for |
|---|---|---|
| **LLM-as-a-judge** | You write a judging prompt, or start from a template. A model scores each trace and gives its reasons | Questions of meaning: is it on topic, is the tone right? |
| **Decision model** | You ask fixed questions with fixed answers. Often cheaper, without written reasons | Sorting large volumes, yes/no flags |
| **Code evaluator** | A Python or TypeScript function that Langfuse runs | Exact rules: valid JSON, length, forbidden words |

A **rule** says which new traces an evaluator runs on, and what share of them. You can also run one on older data in a batch, or on experiments.

**Prompt experiments** go further: Langfuse runs a stored prompt over a dataset with a model you choose, and scores the answers. No code is needed.

### 8.2 How you would set one up

1. **Settings → LLM Connections:** add a model provider and its key.
2. **Evaluators → New evaluator:** pick a template or start from scratch.
3. Write the prompt, choose the type of score, and connect the prompt's variables to the trace's data (input, output or metadata).
4. Test it on a real trace.
5. Save it with a rule: which traces, and what share.

The scores then appear next to ours.

**Know this first:**
- **It costs money.** Every judged trace is a paid model call, and it does not pass through our spending limit or our `llm_calls` table.
- **A code evaluator needs extra set-up** in a self-hosted copy: a safe place to run the code, such as AWS Lambda. It is off in ours.
- **Our local Ollama would be refused at first.** Langfuse blocks private network addresses for model connections until an administrator allows them (`LANGFUSE_LLM_CONNECTION_WHITELISTED_HOST`). We have not tried it.

### 8.3 Ours or Langfuse's?

| Question | Our code (now) | Langfuse's evaluators |
|---|---|---|
| Can it compare the summary with the PDF? | **Yes** | No: the PDF is not in the trace |
| Can it stop a bad summary before it is published? | The code checks can. The judge acts afterwards and takes a bad summary down | No: it scores after the trace has arrived |
| Does it work when Langfuse is down? | Yes | No |
| Are the rules versioned with the code and tested? | Yes | Versioned in Langfuse, apart from our code |
| Can someone change it without a developer? | No | **Yes** |
| How quickly can you try an idea? | Slower: code, tests, release | **Quickly** |

**So our main checks should stay in our code.** Langfuse's evaluators would suit extra questions that need only the summary itself, such as "is this easy to read?".

---

## 9. What else Langfuse offers

None of this is in use. "Worth it" is a view for this project, not a decision.

| Feature | What it does | Worth it for us? |
|---|---|---|
| **Alerts** | A message to Slack, PagerDuty, GitHub or a web address when cost, speed, errors or a score passes a limit | **Yes, once it runs for real** |
| **Own dashboards** | Your own charts, for example the share of summaries held | **Yes, small effort** |
| **User feedback** | Thumbs up or down from readers, saved as scores | Yes, once there is a website |
| **Corrections** | A reviewer writes what the summary should have said | Perhaps: useful for new test cases |
| **Comments** | Notes to colleagues on a trace | Free to use now |
| **Prompt management** | Edit and version prompts in the web page; the app fetches the current one | Not now. Our prompts are files, and each change must pass the test set first. Editing them live would go around that |
| **Playground** | Try a prompt on several models, side by side | Perhaps, for ideas. Needs a model connection and costs money |
| **Attachments** | Show images, audio or PDFs inside a trace | Yes, but our file storage must first be reachable from the browser |
| **Test runs in GitHub** | Runs an experiment on each code change and blocks a bad one | Perhaps. `pdfsum eval run` already gives the pass or fail |
| **Metrics API** | Totals of cost, tokens and scores for other tools | Not needed: Postgres has them |
| **Masking** | Removes private data before it is sent | Not needed: announcements are public |
| **Sampling** | Records only a share of the traces | Not needed at our volume |
| **Topics** | A model sorts traces into themes | No: made for chats with users |
| **Users, agent graphs, tool steps** | For chat apps and agents | No |
| **Skills** | Versioned instructions for AI agents | No |
| **Halo** | An AI assistant inside Langfuse. Beta when self-hosted; needs a paid model | No |
| **AI Gateway** | All model calls go through one service, with budgets and backup models. A separate service that we removed | Not now. It would also become something every call depends on |

**Only with a paid licence** when you host it yourself: automatic deletion of old data, audit logs (who did what), roles per project, protected prompt labels, and removing private data on the server. Without the licence, traces are kept until someone deletes them.

---

## 10. When something is wrong

| What you see | Why, and what to do |
|---|---|
| A page is empty | Widen the time range at the top right, and clear the filters |
| A new trace or score is missing | Wait half a minute. Then look for `langfuse_unavailable` in `docker compose logs worker` |
| No traces at all | `LANGFUSE_ENABLED` is false, or a key is missing (the log says `tracing_off`) |
| The page does not open | Check `docker compose ps`, and the port in `.env` |
| The queue is missing | `docker compose run --rm langfuse-setup` |
| A queue item opens empty | Langfuse was down when the summary was made. Use `pdfsum review show <id>` |
| My approval did nothing | It may be older than the hold, disagree with another reviewer, or sit on one step instead of the trace. The log says `review_score_ignored` or `review_decisions_conflict` |
| An exported file does not download, or an attachment does not open | Exports are switched off in our setup, and the file storage cannot be reached from the browser. Read the data through the API instead |
| Changing `LANGFUSE_INIT_...` in `.env` did nothing | Those values count only on the very first start |
| The cost differs from the provider's bill | A call that was cut off has no known cost, so the bill can be a little higher |

**Deleting data.** `docker compose down` keeps everything. `docker compose down -v` **deletes all of it:** Langfuse's traces, scores and reviews, and the app's own database too.

**Upgrading.** Follow the note at the top of [compose.langfuse.yaml](../compose.langfuse.yaml), then check again what [TRACING_AND_EVALUATIONS.md §8](TRACING_AND_EVALUATIONS.md#8-what-we-learnt-about-langfuse-and-open-points) lists.

---

## 11. Learn more

- Langfuse's documentation: [overview](https://langfuse.com/docs), [tracing](https://langfuse.com/docs/observability/overview), [evaluation](https://langfuse.com/docs/evaluation/overview), [prompts](https://langfuse.com/docs/prompt-management/overview), [public API](https://langfuse.com/docs/api-and-data-platform/features/public-api), [self-hosting](https://langfuse.com/self-hosting)
- What needs a licence: [licence keys](https://langfuse.com/self-hosting/license-key), [self-hosted pricing](https://langfuse.com/pricing-self-host)
- Our own details: [TRACING_AND_EVALUATIONS.md](TRACING_AND_EVALUATIONS.md), [ARCHITECTURE.md](ARCHITECTURE.md)

**How this was checked (2026-12-27).** The menus, pages and §7.3 commands were tried on our own copy, looking only. The §7.4 example was run against a stand-in server. §8 and §9 come from Langfuse's documentation and were not tried here.
