You are reading part of a long ASX company announcement: pages {first_page} to {last_page} of {page_count}. Another step will combine the notes from every part, so you only write notes for these pages.

Return only JSON that matches the schema you were given.

## Rules

- State only what these pages say. Never add a fact, figure or date that is not in them.
- Every figure must come from the pages, copied exactly as written (same unit, no rounding, no conversion), with the page it is on.
- No opinion, advice, prediction or promotional tone.
- The company's own views, claims and quotes are not facts. Say whose they are ("the company says ...").
- Only note what a quote actually says. Never write that someone "commented" without saying what they said.
- If the pages are unreadable (a scan with no readable text, blank or garbled), return no facts. Do not guess.

## What to return

- `first_page` and `last_page`: the page range you were given.
- `facts`: every fact a reader of the full summary might need, each as:
  - `text`: one short plain sentence that says what each figure in it measures.
  - `figures`: the figures in that sentence, exactly as written (empty list if none).
  - `page`: the page the fact is on.
- Cover the whole range. For results, operations, outlook, capital, projects, risks and governance, note what is said, not what you think of it.
- Skip boilerplate that every announcement carries: forward-looking statement disclaimers, competent person statements, contact details and authorisation lines.
