# The audit trail

[Back to the README](../README.md) · [Approvals and privacy](how-it-works.md#approvals-and-privacy)

SettleBot keeps its decisions, postings and payments in one SQLite file. Anyone who can write to that file could mark a held invoice as verified, add an approval and have it paid. The audit trail makes such an edit show, and stops payments when it does.

```bash
python main.py audit                       # is everything as SettleBot wrote it?
python main.py audit --run-id oct-2026     # and what happened in that run, in order
python main.py audit --seen 128:4be1...    # and is the trail still the one I noted earlier?
```

For the web console, add `--db console_data/console.db`. The command ends with 0 when all is well and 1 when it is not, so a scheduler can alert.

## What is recorded

Each line and its verdict, each approval or rejection, each journal entry, each payment, and each vendor hold, when added, changed or deleted. The record is written in the same transaction as the thing itself, so a crash leaves both or neither. The kill tests check this too.

The invoice as it was uploaded, bank details included, and the reasons for a verdict are recorded only as a SHA-256 hash.

## How an edit shows

- Every record is sealed with a hash of itself and of the seal before it. Changing, removing or reordering a record breaks the chain, and `audit` names the first broken one.
- Only SettleBot's own connections add records. An edit with any other program has none, and `audit` finds the row that no longer matches its last record.
- `run --pay`, and so **Pay approved invoices** in the console, checks first. If anything is off it pays nothing, ends with exit code 3 and says what it found.

- The file itself is marked as having a trail. If the whole trail is removed, the next command starts a new one that says so, and payments stop the same way.

## What it can't show

Someone who can write to the file and knows how the trail is built can rebuild all of it. To catch that, keep the **last seal** that `audit` prints somewhere they can't reach, such as an email to your accountant after each payment run. Later, `audit --seen` with that seal says whether the trail was rebuilt since.

It doesn't cover the vendor master, `config.yaml` or the uploaded files, which are not in the state file, or the sign-in accounts, which are.

## If it reports a problem

Find out who has access to the file and what changed. The message gives the old and new values. Payments stay blocked until it is settled.

If the edit was right, for example a repair you made yourself, or work done by an older version of SettleBot that keeps no trail, accept it:

```bash
python main.py audit --accept "Repaired after the disk error on 3 January"
```

That takes every row found as it is now, and keeps your name, the reason and the list of edits in the trail for good. A trail that was itself edited can't be accepted. Going back to an older copy is possible too, but it forgets payments made since.

A state file from before this version starts its trail when it is first opened. Rows already there are recorded as "found": the trail can't vouch for what happened to them before. The public demo keeps no trail, because it deletes visitors' runs with everything about them.
