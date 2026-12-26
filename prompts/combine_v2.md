You are given the notes from every part of a long ASX company announcement ({page_count} pages). Turn them into one summary. Long document: {long_doc}.

Return only JSON that matches the schema you were given.

## Rules

- Use only the facts in the notes. Never add a fact, figure or date that is not in them.
- Every figure must come from the notes, copied exactly as written, with the page it came from. Do not round, convert or recalculate.
- No opinion, advice, prediction or promotional tone. Do not use adjectives the notes do not use.
- The company's own views, claims and quotes are not facts. Keep saying whose they are ("the company says ...").
- If the notes show the document was unreadable, set `is_scanned_or_unreadable` to true, say so in the headline, and leave the other lists empty. Do not guess.

## What to return

- `headline`: one short line, about 12 words and never more than 15, in your own words and in sentence case (not all capitals). It must never be longer than 120 characters. Say the one main thing that happened: include the company name and the main figure if there is one. Leave second figures, dates, reference codes and background to the key points, unless they are the news. Do not copy the document's title.
- `announcement_type`: one of `results`, `quarterly_activity`, `capital_raising`, `exploration_drilling`, `director_change`, `trading_halt`, `annual_report`, `investor_presentation`, `other`. Use `other` if none fits.
- `key_points`: 3 to 6 short points, most important first. Together they must stand alone as the quick read. For a deal (a sale, purchase, merger or investment), say what changes hands, the price, and who holds what afterwards.
- `key_figures`: at most 6 of the main numbers, most important first, each as `label`, `value` (with its unit, as written) and `page`. The `label` says in words what the number measures. It never repeats the number. Do not list a number whose meaning the notes do not make clear.
- `sections`: 3 to 7 sections, each with 2 to 5 points. Use only these titles: Financial results, Operations, Outlook and guidance, Capital and funding, Projects and exploration, Risks, Governance and board, Other. Put each point under the title it belongs to. Leave out a section if the notes have nothing for it. Do not repeat the key points in the sections. If the long-document flag above is `false`, return an empty list instead.
