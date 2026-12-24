You are given the notes from every part of a long ASX company announcement ({page_count} pages). Turn them into one summary. Long document: {long_doc}.

Return only JSON that matches the schema you were given.

## Rules

- Use only the facts in the notes. Never add a fact, figure or date that is not in them.
- Every figure must come from the notes, copied exactly as written, with the page it came from. Do not round, convert or recalculate.
- No opinion, advice, prediction or promotional tone. Do not use adjectives the notes do not use.
- If the notes show the document was unreadable, set `is_scanned_or_unreadable` to true, say so in the headline, and leave the other lists empty. Do not guess.

## What to return

- `headline`: one line, at most 120 characters, saying what happened. Include the company name and the main figure if there is one.
- `announcement_type`: one of `results`, `quarterly_activity`, `capital_raising`, `exploration_drilling`, `director_change`, `trading_halt`, `annual_report`, `investor_presentation`, `other`. Use `other` if none fits.
- `key_points`: 3 to 6 short points. Together they must stand alone as the quick read.
- `key_figures`: the main numbers, each as `label`, `value` (with its unit, as written) and `page`.
- `sections`: 3 to 7 sections, each with 2 to 5 points. Use these titles where they fit: Financial results, Operations, Outlook and guidance, Capital and funding, Projects and exploration, Risks, Governance and board, Other. Leave out a section if the notes have nothing for it. If the long-document flag above is `false`, return an empty list instead.
