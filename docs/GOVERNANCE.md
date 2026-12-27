# Governance rules

**DRAFT: not approved.** Claude proposed these rules on 2026-12-27. They apply once the user approves them.

Last updated: 2026-12-27

Governance means: who decides, what the rules are, and how we can prove they were followed.

Each rule is marked:

- **In place:** the app already does this.
- **By hand:** a person must do it. The app does not enforce it.
- **Not built:** the app needs a change first.

## 1. Who is responsible

One person can hold several roles. Write a name next to each before real use.

| Role | Responsible for | Name |
|---|---|---|
| **Owner** | The app, its cost, these rules, and every published summary | *to decide* |
| **Reviewer** | Approving or rejecting held summaries | *to decide* |
| **Maintainer** | Code, prompts, models, updates, backups, access | *to decide* |

## 2. What may be published

| Rule | State |
|---|---|
| A summary contains only facts and figures from its PDF, with no opinion or advice | In place: checked for format, numbers and tone. The checks lower the risk but do not prove a summary is right |
| A summary that fails a check is held until a person decides | In place |
| A summary the judge scores 3 or below is taken down until a person decides | In place, for the summaries it grades (a sample, 5% by default) |
| A placeholder summary is never published | In place |
| Every summary shows that AI wrote it, and links to the original announcement | Not built: needed with the website |
| Summaries made by a local (free) model are not published | By hand. *To decide* |

## 3. Approving a held summary

1. Read the PDF, not only the summary.
2. Compare every key figure with the page it names.
3. Approve only if everything is right. If not, reject it or run it again.
4. Add a short note saying why.
5. Use your own login or name, never a shared one.

The app records who decided, when, and the note. Our Langfuse has one shared admin login today, so each reviewer needs a login of their own before real use.

## 4. Changing a prompt, a model or a check

| Rule | State |
|---|---|
| A prompt change is a new file (`prompts/summarise_vN.md`). Old versions are never edited | By hand |
| A new prompt or model must pass `pdfsum eval run` on Claude before it goes live | By hand: nothing blocks a change that skipped it |
| The owner approves each paid run and its cost first | By hand |
| The owner approves the change to go live | By hand |
| Lowering a pass mark needs the owner's approval and a written reason | By hand |
| Every summary records its model, prompt version and time | In place |

## 5. Correcting a wrong summary

1. **Take it down the same day** it is reported. Use `pdfsum review takedown <id> --reason "..." --by <name>`; the ASX announcement ID works too. In place: it is unpublished at once, and the name and the reason are kept.
2. Compare it with the PDF and write down what was wrong.
3. Run it again, or leave it unpublished.
4. Add the announcement to the test set if the mistake could happen again.
5. If readers may have relied on it, the owner decides whether to publish a correction.

## 6. Spending

| Rule | State |
|---|---|
| A test run stops at its own limit (US$20 unless set) | In place |
| Live work stops at US$5 a day and US$50 a month, Sydney time (approved by the user on 2026-12-27) | In place. A PDF already started is finished |
| The Claude account has its own monthly limit as a second safeguard | By hand, in the Claude Console |

## 7. Access and secrets

| Rule | State |
|---|---|
| Keys and passwords are only in `.env` or the host's secret store, never in git, chat or documents | `.env` is kept out of git; the rest is by hand |
| Only the maintainer can reach the server, the database and the keys | By hand |
| The website's API gets a database account that can only read published summaries | Not built |
| Access is removed the day someone leaves, and checked every three months | By hand |
| A key that may have leaked is revoked first and looked into afterwards | By hand |
| Claude Code cannot open `.env` with its file tools and asks before a push (`.claude/settings.json`) | In place. It does not stop every other way of reading the file |

## 8. How long things are kept

Nothing is deleted automatically today. Proposed:

| What | Keep for |
|---|---|
| PDFs and summaries | As long as the summary is published, then 12 months. *To decide* |
| Review decisions, check results and model call records | As long as the summary they belong to. *To decide* |
| Traces in Langfuse | 90 days, deleted by hand (automatic deletion needs a paid licence). *To decide* |
| Backups | 14 days. Not built. Test a restore every three months |

## 9. When something goes wrong

| Problem | First step |
|---|---|
| A wrong summary is live | Take it down (section 5) |
| A key has leaked | Revoke it, make a new one, check its usage |
| Cost jumps | Stop the worker (`docker compose stop worker`), then look at the model calls |
| Many documents fail | Run `pdfsum status` and read the reasons |
| Data is lost | Restore the latest backup |

Write down what happened, what was affected, what was done and how to prevent it.

## 10. Regular checks

- **Every working day:** run `pdfsum status` for failed and held documents.
- **Every month:** look at failures, held summaries, judge scores and cost. Read five published summaries against their PDFs.
- **Every three months:** check who has access, update libraries, test a restore and review these rules.

## 11. Legal questions to settle first

These need a lawyer or ASX, not a developer:

- May we store and republish summaries of ASX announcements?
- Could a summary count as financial advice, and what notice must the website show?
- Who is liable if a summary is wrong?

## 12. Approval

| Version | Approved by | Date |
|---|---|---|
| Draft 1 | *not approved* | |
