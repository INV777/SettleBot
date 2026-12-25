# Checks

[Back to the README](../../README.md)

A check compares your own files and says what to look at, in rupees, before you pay. It sits beside the runs: a run verifies payees and pays approved invoices, while a check never holds, approves, posts or pays anything.

Each check has its own page here, in this folder.

## Use one

In the console, choose **Checks** at the top. A check opens on its invented sample files, so there is something to see at once. Choose **Your files** to use your own. Open a line to see the papers side by side, why it was flagged and what to do next. Choose an amount at the top to see only those lines.

In a terminal:

```bash
python main.py check                          # the checks there are
python main.py check NAME --sample            # one check on its invented sample files
python main.py check NAME --help              # the files it takes
```

Every check also takes `--details` (say why under every line), `--excel out.xlsx`, `--json`, and `--as-of 2026-12-21` (count days up to that date instead of today).

## Your files

- Excel, CSV or text, read by the same offline reader as uploads to a run. Columns are found by their headings, in any order. The sample files show the headings.
- A needed column that is missing stops the check and is named. A cell that can't be read is said to be unreadable. It never counts as zero.
- Files are read in memory and dropped when the answer is ready. Nothing about them is stored. The public demo takes up to 0.5 MB a check, and is for made-up details only.

## Rates, limits and dates

They live in [`rules/`](../../rules), one file for each check. Every rule has its source, the date it came into force and the day someone last read the source, and each result lists the rules it used. A rule without a source or a date stops the check. When a law or a rate changes, change it there.

A check helps your accountant. It is not tax or legal advice.

## Add one

Put a module in `settlebot/checks/` that defines `CHECK`, as the others there do, its rules in `rules/<id>.yaml` and invented samples in `data/check_samples/<id>/`. The page, the command, the Excel file and the shared tests pick it up by themselves.
