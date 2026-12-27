# A guide to the Python code, for people new to Python

After reading this you should know how the app starts, what each folder and file is for, and why the code looks the way it does. You need no Python. If you know C# or JavaScript, the comparisons will help.

What the system does, its data and its settings are in [ARCHITECTURE.md](ARCHITECTURE.md). This guide is only about the code.

Last updated: 2026-12-27

**Short on time?** Read sections 1, 3, 4 and 5. Come back to section 2 when some syntax puzzles you.

## 1. The app in one minute

- It is a **command-line program** called `pdfsum`. There is no web page and no API.
- The most important command is `pdfsum run`. It starts the **worker**: a loop that looks in `data/input/` every 30 seconds, summarises each new PDF, checks the summary, saves it and files the PDF away.
- All the app's code is in **`src/pdfsum/`**: about 70 files in 9 folders.
- If you open only three files, open these:

| File | Why |
|---|---|
| [cli.py](../src/pdfsum/cli.py) | Where every command starts |
| [pipeline/worker.py](../src/pdfsum/pipeline/worker.py) | The loop, and the steps for one PDF |
| [config.py](../src/pdfsum/config.py) | Every setting |

## 2. Just enough Python to read this code

### 2.1 Files, folders and `__init__.py`

| Python word | Meaning | Similar to |
|---|---|---|
| **Module** | One `.py` file | A JavaScript module |
| **Package** | A folder of modules | A C# namespace |
| **Import** | Use something from another module | `using`, `import` |

```python
from pdfsum.pipeline.ids import parse_announcement_id
```

This reads: in the folder `pdfsum`, in the folder `pipeline`, in the file `ids.py`, take `parse_announcement_id`. The dots are folder separators.

**Why are there `__init__.py` files?** A file with this name marks its folder as a package. Python runs it the first time anything in the folder is imported. Ours are empty, or hold one line saying what the folder is for. That is deliberate: importing a folder should not cause surprises. Newer Python can manage without the file, but having it is clearer and keeps tools reliable. **You can ignore these files when reading the code.**

### 2.2 Underscores in names

Python has no `private` keyword. It uses naming habits instead:

| Name | Meaning | Example here |
|---|---|---|
| `name` | Public: other files may use it | `register_file` |
| `_name` | **Private: only for use inside this file or class** | `_decide` in `register.py`, `self._pause` in `Worker` |
| `NAME` | A fixed value (constant) | `TOO_MANY_PAGES` |
| `_NAME` | A private constant | `_BEAT_SECONDS` |
| `__name__` | Double underscores on both sides: a special name that Python itself uses | `__init__`, `__call__` |
| `_` alone | "I must receive this value but don't need it" | `_, document_id = register_file(...)` |

Python does not stop you from using a `_name` from outside. It is a signal: this may change at any time, don't rely on it.

**This helps you read.** In any file, look first at the names without an underscore. They are what the file offers. The `_names` are how it does it.

Special names you will meet:

| Name | When Python uses it |
|---|---|
| `__init__` | When an object is created: the constructor |
| `__call__` | When an object is used like a function: `summarise(...)` |
| `__name__` | Holds the module's name. It is `"__main__"` only in the file that was started directly |

### 2.3 Functions and types

```python
def parse_announcement_id(filename: str, pattern: str) -> IdResult:
    """Find the ID in `filename`."""
    found: list[str] = []
```

- `def` starts a function. There are no braces: **the indentation shows what is inside**.
- `filename: str` means it expects text. `-> IdResult` says what it returns.
- The text in `"""` is a **docstring**: the description of the function, class or file. In this project it is the best place to start reading.
- **Python does not check these types when it runs.** A separate tool, `mypy`, checks them beforehand, as a compiler would.

Type shapes you will see often:

| Written | Meaning |
|---|---|
| `str \| None` | Text, or nothing (`None` is Python's `null`) |
| `list[str]` | A list of texts |
| `dict[str, Any]` | A dictionary with text keys and any values |
| `tuple[Tracer, Engine, Worker]` | Exactly these three things together |
| `Callable[[], None]` | A function that takes nothing and returns nothing |
| `Literal["anthropic", "ollama", "fake"]` | One of exactly these values |

A lone `*` in a list of parameters means: **the ones after it must be given by name**. So `_fail(claimed, trace, error, permanent=True)` is allowed, but passing a bare `True` is not. It prevents mix-ups.

### 2.4 Classes, and the four kinds used here

A class groups data with the functions that work on it. `self` is the object itself, like `this`, but Python makes you write it.

| Kind | What it is for | Example |
|---|---|---|
| Ordinary class | Something that lives and acts | `Worker` |
| `@dataclass` or `NamedTuple` | A small bundle of values, no behaviour | `SavedSummary`, `IdResult` |
| Pydantic `BaseModel` | A bundle that **checks its values when created** | `Summary`, `Settings` |
| `Protocol` | A list of what something must be able to do: an interface | `LLMClient` |

A class does not have to say that it follows a `Protocol`. Having the right functions is enough, and `mypy` checks it.

### 2.5 Other things that look odd at first

| You see | It means |
|---|---|
| `@app.command()` above a function | A **decorator**: it adds something to the function below. This one makes it a `pdfsum` command |
| `@lru_cache` | Remember the answer, so the work is done only once |
| `@property` | A function you read like a value, without `()` |
| `with engine.begin() as conn:` | Open something, use it, and **always close it afterwards**, even after an error. Like C#'s `using`. For a database it also saves at the end, or undoes everything after an error |
| `try` / `except` / `finally` | `try` / `catch` / `finally` |
| `raise X from exc` | Throw a new error, and keep the original one as its cause |
| `yield` | Hand back a value and pause here. With `@contextmanager`, the code before it runs at the start of a `with`, the code after it at the end |
| `f"{count} pages"` | Text with values filled in |
| `[p.name for p in files]` | Build a list in one line: the name of every file |
| `if (left := x - y) > 0` | Work out a value, name it `left`, and test it, all at once |
| `Path("data") / "input"` | Join folder names. Here `/` is not division |
| `# noqa`, `# type: ignore` | "Tool, I know about this line; don't warn me" |

## 3. The project folder

| Folder or file | What it is | Similar to |
|---|---|---|
| `src/pdfsum/` | **The app** | |
| `tests/` | Automatic tests. Their folders match those of `src/pdfsum/` | |
| `migrations/` | Step-by-step changes to the database tables | EF Core migrations |
| `prompts/` | The instructions sent to the model, one file per version | |
| `config/` | Lists a person may edit: prices, words to avoid, pass marks | |
| `evals/` | The test set's answer keys and reports | |
| `docs/`, `build_docs/` | Documentation; project records | |
| `pyproject.toml` | The project's name, libraries and tool settings | `package.json`, `.csproj` |
| `uv.lock` | The exact version of every library | `package-lock.json` |
| `.venv/` | The installed libraries, for this project only. Not in git | `node_modules` |
| `Dockerfile` | How the app's image is built | |
| `compose.yaml` | Everything that runs together: app, database, Langfuse | |
| `.env` | Your settings and secrets. Not in git | |
| `alembic.ini` | Settings for the migration tool | |

**Why `src/`?** It keeps the app apart from everything else, so the tests use the app as it is installed, not loose files that happen to be nearby.

**`uv`** is the tool that installs libraries, like `npm` or `dotnet restore`.

## 4. How the app starts

### 4.1 From `docker compose up` to a running loop

| Step | What happens | Where |
|---|---|---|
| 1 | Docker starts the database and Langfuse and waits until they are healthy | `compose.yaml` |
| 2 | The `migrate` service runs `alembic upgrade head`, which brings the database tables up to date, then stops | `migrations/env.py` |
| 3 | The `worker` service starts. The image's start command is `pdfsum`, and Compose adds `run`, so it runs `pdfsum run` | `Dockerfile`, `compose.yaml` |
| 4 | Python looks up what `pdfsum` means and finds the `app` object in `cli.py` | `pyproject.toml` |
| 5 | Python reads `cli.py` from top to bottom. Every `@app.command()` adds a command to `app` | `cli.py` |
| 6 | The library **Typer** sees the word `run` and calls the function `run()` | `cli.py` |
| 7 | `run()` builds the parts (next section) and calls `worker.run_forever(stop)` | `cli.py` |
| 8 | The worker creates missing folders, repairs any file move that a crash interrupted, then starts its loop | `pipeline/worker.py` |

Step 4 comes from these two lines in `pyproject.toml`. They are the app's front door:

```toml
[project.scripts]
pdfsum = "pdfsum.cli:app"
```

They read: make a command `pdfsum` that runs `app` from `pdfsum/cli.py`.

There is a side door for the debugger, at the bottom of `cli.py`:

```python
if __name__ == "__main__":
    app()
```

It means: only if this file was started directly, run the app. VS Code starts it that way (`python -m pdfsum.cli run`). When another file merely imports `cli.py`, nothing starts.

### 4.2 Building the parts

`run()` calls `_worker()`, which creates every part and connects them. This is the one place to see how a running worker is put together:

| Order | Part | Made by | What it is |
|---|---|---|---|
| 1 | Logging | `configure_logging()` | Log lines as JSON |
| 2 | Settings | `get_settings()` | Reads `.env` and the environment once, and checks every value |
| 3 | Summariser | `make_summarise(settings)` | Picks Claude, Ollama or the fake one |
| 4 | Database engine | `_engine(settings)` | The connections to PostgreSQL |
| 5 | Tracer | `make_tracer(settings)` | Sends traces to Langfuse, or does nothing if it is off |
| 6 | Judge | `make_judge(settings)` | The second model that grades a sample |
| 7 | **Worker** | `Worker(settings, engine, summarise, tracer, judge=...)` | Receives all of the above |

If you know C#: this is **dependency injection** done by hand. The worker never creates its own database or model client; it is given them. That is why the tests can hand it a fake model.

If something is wrong here, such as a missing API key, the app stops at once with a clear message, not later in the middle of a PDF.

### 4.3 How it stops

`docker compose stop` sends the app a signal. `_stop_on_signal()` in `cli.py` turns it into a simple flag called `stop`. The worker looks at the flag between steps. It gets 90 seconds to finish the current PDF. After that the model call is cut and the PDF goes back in the queue.

## 5. What happens to one PDF

![Processing flow](../build_docs/diagrams/process-flow.drawio.svg)

**How to read the diagram.** It shows a PDF's way from the `input/` folder to `processed/` or `failed/`, with the checks, the judge and the human review on the way. The table below names the code behind each step. The full explanation of the picture is in [TRACING_AND_EVALUATIONS.md](TRACING_AND_EVALUATIONS.md).

Every 30 seconds the loop calls `Worker.tick()`. One tick does this:

| Step | In plain words | Code |
|---|---|---|
| 1. Discover | Find PDFs in `input/` that have finished copying | `Worker._discover` → `StabilityTracker` in `pipeline/files.py` |
| 2. Register | Work out the file's fingerprint (SHA-256) and announcement ID. Add a database row. Spot duplicates | `register_file` in `pipeline/register.py`, `parse_announcement_id` in `pipeline/ids.py` |
| 3. Claim | Take the next waiting row and lock it, so nobody else works on it | `claim_next` in `db/documents.py` |
| 4. Open | Is it the same file, does it open, is it short enough? | `Worker._process_claimed`, `page_count` in `pdf/tools.py` |
| 5. Summarise | Load the prompt, send it with the PDF, get a `Summary` object back | `summarise_document` in `summarise/summariser.py` |
| 6. Check | Format, numbers and tone. A failed check holds the summary for a person | `run_checks` in `checks/checks.py` |
| 7. Save | Write the summary, the costs and the check results in one go | `Worker._save` → `save_success` in `db/documents.py` |
| 8. Move | Move the PDF to `processed/` | `complete_move` in `pipeline/reconcile.py` |
| 9. Review | Put a held summary in the Langfuse queue, and read decisions back | `ReviewSync` in `review/sync.py` |
| 10. Judge | When no PDF is waiting, grade one saved summary, if one is due | `judge_next` in `evals/online.py` |

If a step goes wrong, `Worker._fail` decides: try again later (up to 3 times), or mark the document failed and move the PDF to `failed/`.

**Two rules explain much of the code:**
- **Database first, then the file.** The row is saved before the PDF moves. After a crash, the row says where the file belongs, and `pipeline/reconcile.py` finishes the move at the next start.
- **One bad PDF never stops the loop.** Errors are caught, logged and recorded on that document's row.

## 6. Every package and what is in it

### 6.1 Files directly in `src/pdfsum/`

| File | Job |
|---|---|
| `cli.py` | All commands: `run`, `process`, `retry`, `status`, `review`, `eval`, `langfuse` and others |
| `config.py` | The `Settings` class: every setting, its type and its default |
| `limits.py` | A few fixed time limits that several files share |
| `logging.py` | Sets up the JSON logs |
| `init_env.py` | Creates `.env` with random passwords |
| `person.py`, `text.py` | Tiny helpers: who made a decision, and shortening text |

### 6.2 `pipeline/`: moving a PDF through the steps

| File | Job |
|---|---|
| `worker.py` | The loop and the steps for one PDF. The heart of the app |
| `register.py` | Decides what a new file is: new, a duplicate, or a problem |
| `ids.py` | Finds the 8-digit announcement ID in the filename |
| `files.py` | Fingerprints files and moves them without ever overwriting |
| `reconcile.py` | Finishes moves that were interrupted |
| `pause.py` | Waits a while when the model provider has trouble |
| `spending.py` | Stops paid work when the daily or monthly spending limit is reached |

### 6.3 `summarise/`: making the summary

| File | Job |
|---|---|
| `summariser.py` | One model call if the PDF fits; otherwise one per section, then one to combine them |
| `schema.py` | The shape of a summary: `Summary`, `KeyFigure`, `Section` |
| `prompts.py` | Loads a prompt file, such as `prompts/summarise_v2.md` |
| `render.py` | Turns a `Summary` into Markdown. Code does this, not the model |

### 6.4 `llm/`: talking to a model

| File | Job |
|---|---|
| `base.py` | `LLMClient`, the interface every model client follows, and the kinds of error |
| `anthropic_client.py` | Claude |
| `ollama_client.py` | Ollama, the free local models |
| `fake.py` | A pretend model for tests |
| `factory.py` | Picks the client from `LLM_PROVIDER` |
| `answers.py`, `errors.py` | Reads the model's answer; sorts provider errors |
| `costs.py`, `deadline.py` | What a call cost; how long it may take |

### 6.5 `checks/`: is the summary all right?

| File | Job |
|---|---|
| `checks.py` | The three checks, and whether to hold the summary |
| `numbers.py` | Finds figures in text and compares them, so `$1.2m` equals `1,200,000` |
| `table_units.py` | Reads units a table gives once, such as `$'000` |
| `markup.py` | Finds web links the PDF does not have |

### 6.6 `db/`: the database

| File | Job |
|---|---|
| `schema.py` | The tables, described in Python |
| `engine.py` | Makes connections, with time limits |
| `documents.py` | Everything done to a document's row: add, claim, save, fail |
| `llm_calls.py` | One row per model call, with its cost |
| `status.py` | What `pdfsum status` shows |
| `spending.py` | Adds up what live work has cost today and this month |
| `evals.py`, `eval_runs.py`, `judging.py` | Check results, test-set runs, and the judge's queue |

Most database queries are in this folder. The `review/` folder has its own, and `cli.py` has two. They are written with **SQLAlchemy**, which builds SQL from Python. It is used here as a query builder, not as an object mapper like Entity Framework.

### 6.7 `review/`, `tracing/` and `pdf/`

| File | Job |
|---|---|
| `review/service.py` | Holds a summary and applies approve or reject |
| `review/sync.py` | Exchanges held summaries and decisions with Langfuse |
| `tracing/tracer.py` | The tracer interface, and a version that does nothing |
| `tracing/langfuse_tracer.py` | The real one, which sends to Langfuse |
| `tracing/langfuse_setup.py` | Creates the review queue |
| `pdf/tools.py` | Page count, text, splitting, and turning pages into images |

### 6.8 `evals/`: how good are the summaries?

This is the largest folder. The worker uses only the online judge. The rest runs when a person types `pdfsum eval ...`.

| Files | Job |
|---|---|
| `online.py`, `judge.py`, `judge_call.py` | The judge: a second model that grades summaries |
| `commands.py`, `gate_commands.py` | The `pdfsum eval` commands |
| `cases.py`, `add.py`, `draft.py` | The test set: its files, adding a PDF, drafting an answer key |
| `run.py`, `case_run.py` | Runs the whole test set, and one case of it |
| `gate.py`, `thresholds.py`, `baseline.py` | Pass or fail, the pass marks, and the comparison with the last accepted run |
| `rescore.py`, `report.py`, `sync.py` | Checks a run again for free, writes the report, copies the set to Langfuse |
| `budget.py`, `interrupt.py`, `recording.py` | Spending limit, safe stopping, and reporting unrecorded costs |

## 7. Patterns you will meet again and again

| Pattern | Where | Why |
|---|---|---|
| **One interface, several versions** | `LLMClient`: Claude, Ollama, fake. `Tracer`: Langfuse, or nothing | The rest of the code does not care which one is in use |
| **A function that picks the version** (`make_...`) | `make_llm_client`, `make_summarise`, `make_tracer` | The choice is made once, at the start |
| **Named errors that say what to do** | `TransientLLMError` (try again), `PermanentLLMError` (give up), `ProviderUnavailable` (wait, it is not the PDF's fault) | The worker decides by the kind of error, not by reading its text |
| **Time limits everywhere** | `deadline.py`, `engine.py`, `limits.py` | Nothing can hang forever |
| **Heartbeat** | `Worker._beat` | The worker touches a file regularly. If it stops, Docker marks the worker unhealthy |

## 8. The libraries that do the heavy lifting

| Library | Job here |
|---|---|
| Typer | Turns functions into commands |
| Pydantic | Checks settings and the model's answers |
| SQLAlchemy, psycopg | Builds SQL; talks to PostgreSQL |
| Alembic | Database migrations |
| anthropic, ollama | The two model clients |
| pypdf, pypdfium2 | Read PDFs; turn pages into images |
| structlog | JSON logs |
| langfuse | Traces |
| pytest, mypy, ruff | Tests; type checks; style checks. Development only |

The full list, with the reasons, is in [TECH_STACK.md](TECH_STACK.md).

## 9. Tests

- A test is a function whose name starts with `test_`, in a file whose name starts with `test_`. **pytest** finds and runs them. `assert` states what must be true.
- `conftest.py` holds **fixtures**: ready-made things a test asks for by name, such as a throwaway database.
- The tests use a fake model, so they are free. Those that call a real one are marked `live` and are off by default.

[tests/pipeline/test_ids.py](../tests/pipeline/test_ids.py) is a good first one to read: a list of filenames, and the ID expected from each.

## 10. A reading order

About an hour, in this order:

1. [pipeline/ids.py](../src/pdfsum/pipeline/ids.py): short and complete. Good practice for section 2.
2. [summarise/schema.py](../src/pdfsum/summarise/schema.py): what a summary is.
3. [config.py](../src/pdfsum/config.py): the settings.
4. [cli.py](../src/pdfsum/cli.py): only `_worker()` and `run()`.
5. [pipeline/worker.py](../src/pdfsum/pipeline/worker.py): `run_forever`, `_loop`, `tick`, then `_process_claimed`.
6. [summarise/summariser.py](../src/pdfsum/summarise/summariser.py): `summarise_document` and `_summarise`.
7. [checks/checks.py](../src/pdfsum/checks/checks.py): `run_checks`, near the end.

Then watch it run. The "Developing" part of the [README](../README.md#developing) explains the dev container. In VS Code, put a breakpoint in `_process_claimed` and start **Debug CLI: process file**.

## 11. Where do I change...?

| I want to change | Go to |
|---|---|
| A setting's value | `.env` (no code) |
| What the model is told | A **new** file in `prompts/`, then `PROMPT_VERSION`. It must pass `pdfsum eval run` |
| Words a summary may not use | `config/tone_denylist.txt` |
| Model prices | `config/prices.yaml` |
| The rules a summary must meet | `checks/checks.py` |
| How the Markdown looks | `summarise/render.py` |
| The database tables | `db/schema.py`, plus a new file in `migrations/versions/` |
| A new command | `cli.py`: a function with `@app.command()` |
| A new model provider | A new client in `llm/` that follows `LLMClient`, then `factory.py` and the choices in `config.py` |
