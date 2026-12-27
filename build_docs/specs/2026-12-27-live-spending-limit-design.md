# Spending limit on live work: design

**Approved by the user on 2026-12-27** (design and amounts). How the system is built now is in [ARCHITECTURE.md](../../docs/ARCHITECTURE.md).

## Why

A test run stops at its own spending limit. The worker had none, so a folder full of PDFs could run up any Claude bill.

**Goal:** live Claude spend stops at a daily and a monthly limit, no PDF fails or is lost for it, and a person can see why the work stopped.

**Not a goal:** limits per company or per document, emails or alerts, a change to the test runs' limit.

## Approaches

| Way | For and against |
|---|---|
| **Add up the saved costs in Postgres (chosen by the user)** | Survives a restart, shows in `pdfsum status`, holds for every worker on the database |
| Count in memory, as a test run does | Simple, but back to zero at every restart |
| Only the limit in the Claude Console | Covers the whole account, test runs too, and cannot show what is waiting. Still advised as a second safeguard |

## What it does

- **Settings:** `LIVE_DAILY_LIMIT_USD=5` and `LIVE_MONTHLY_LIMIT_USD=50`, both above 0. To stop spending altogether, stop the worker.
- **What counts:** every `llm_calls` row with a `document_id`: the summaries and the live judge, failed calls included. Test runs have no `document_id` and do not count.
- **Day and month** are calendar ones in Sydney time, by the database's clock.
- **When it is checked:** before each document is claimed, and before each judge call. Only when the provider costs money: with Ollama nothing is checked.
- **At the limit** (spent is equal or more): no document is claimed. They stay `pending`, no attempt is used, `last_error` is not touched. Everything that needs no model goes on.
- **After it:** work goes on by itself on the next day or month, or once the limit is raised and the worker restarted.
- **Log:** one error, `spending_limit_reached`, when it stops; one info line, `spending_limit_over`, when it goes on.
- **`pdfsum status`** shows both amounts and limits. At the limit it says so, and `--exit-code` gives 1.
- **`pdfsum process <file>`** keeps the limit too, and says so.
- **No price, no start:** with Claude, the worker does not start if the summary or judge model is missing from `PRICES_FILE`. Its calls would be counted as US$0.
- **If the spend cannot be read,** nothing is started.

## Known limits

- A document already started is finished, so the spend can end a little above the limit: at most one document and one judge call for each worker.
- A call that got no answer has no known cost, and a call whose row could not be saved is only in the log (`llm_calls_not_recorded`). Neither is counted.

## Tasks

1. `db/spending.py`: `read_live_spend(conn) -> LiveSpend(today_usd, month_usd)` and `LiveSpend.reached(daily, monthly) -> "daily" | "monthly" | None` (monthly wins). Tests: the Sydney day and month borders, test runs not counted, equal to the limit is reached.
2. Settings, with compose and `.env.example`. Tests: defaults, 0 and below refused.
3. `pipeline/spending.py`: `SpendingLimit.allows()`, used by the worker before each claim and each judge call. Tests: stops between two documents with nothing lost, goes on when lifted, survives a restart, logs once, Ollama is not limited, the judge stops too.
4. No price, no start. Tests: the summary model and the judge model.
5. `pdfsum status` and `pdfsum process`. Tests: amounts, message, exit code.
6. Living docs.
