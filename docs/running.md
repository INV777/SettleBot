# Running SettleBot

[Back to the README](../README.md)

- [The web console](#the-web-console)
- [What you can give it](#what-you-can-give-it)
- [What comes out](#what-comes-out)
- [Command line](#command-line)
- [Screening demo](#screening-demo)
- [Self-hosted website](#self-hosted-website)
- [Tests](#tests)
- [Live-fix cheat sheet](#live-fix-cheat-sheet)
- [Repository layout](#repository-layout)

## The web console

```bash
python -m pip install -r requirements.txt
python main.py console                     # http://127.0.0.1:8000
python main.py console --demo              # public demo: replay and fixtures only, simulated payments
```

| Data mode | What it uses | Keys |
| --- | --- | --- |
| Recorded responses | Real Crustdata answers recorded on 22 Nov 2026 (`tests/fixtures/crustdata_recorded.json`) for the sample bank lines' payees: Swiggy, AWS EMEA and a Paytm payee. Any other payee is not looked up, so its line can't be verified | None |
| Test fixtures | Invented records that trigger every kind of hold; never a real check | None |
| Live | Crustdata, plus Claude if `ANTHROPIC_API_KEY` is set; payments in Razorpay test mode if test keys are set | `.env` |

When you upload a file with Recorded responses chosen, the preview says which lines the recordings can't check, before anything runs. For the console's sample list of bills that is every line: its vendors are in the test fixtures, and the preview offers to switch to them. A line whose payee was not looked up says so: its explanation starts "Not looked up".

Runs and their database live in `console_data/` (git-ignored). Payments go to a simulated provider unless the run is live and Razorpay test keys are set.

**Download all lines for Excel**, under a run's lines, saves its results as a workbook: one row per line with the result, payee, account, reason, decisions, payment and sources, and a second sheet that says where the run's data came from. In the terminal: `python main.py report --run-id <id> --excel results.xlsx`.

Choose **Bank statement** to replay four recorded transactions or **Freight invoices** to test invoice checks with fictional vendors. **Upload file** includes sample exports you can download and inspect. The public demo uses simulated payments. Sample decisions are shared, so choose a fictional approver name.

In **Recent runs**, search by batch, run ID or outcome. The status filter can isolate runs that need review, are in progress or have stopped. Open a run and select an outcome count to filter the ledger. Select it again or use **Show all lines** to clear the filter. The counts reflect the current state, including payments made in another run.

For a suspected lookalike, open the description to compare the name or sender domain on the invoice with the one on file. The changed characters are highlighted, and the reason names them (`'o' changed to '0'`, or `'o' changed to Cyrillic 'о'` for a letter from another alphabet, which looks the same, and `'g' changed to 'ɡ' (Latin small letter script g)` for a Latin letter that looks like another). SettleBot uses the stored decision so an edit to the vendor master cannot change an earlier comparison.

**Waiting for you** links to the pending decisions. Enter a name in **Approving as** and review the line before approving or rejecting it. The final action reflects the approved items. **Post released lines** only records ledger entries. **Pay approved invoices** places orders, and **Pay invoices and post releases** handles a mix.

**Vendors on hold** appears on the first page when a re-check has found a vendor changed. It lists the same holds as `python main.py holds`, with the reasons. To clear one, enter your name and how you checked with the vendor; both are recorded, as `holds --clear` records them. If the vendor's holds changed after you opened the page, nothing is cleared and you are asked to read them again. The console keeps its own database, so point the scheduled re-check at it: `python main.py recheck --db console_data/console.db`. The public demo shows holds but can't clear them.

The same file run again, as a new run, has the same lines, and each line of a file is posted to the books and paid at most once. A line another run already posted is stamped "posted in another run", and this run doesn't post it again. A payment someone rejected stays rejected in the new run, which shows who rejected it and why; to pay it, correct the invoice and upload the new file. An invoice another run already paid is stamped "Paid, in another run": nobody is asked to approve it, "Pay approved invoices" never pays it, and its details say which run paid it, with which provider, the order and the receipt. One whose payment another run started and hasn't confirmed reads "Paying, in another run"; that run finishes it. In the public demo each run starts clean instead, as if nobody had run its file before, so every visitor can try the whole flow; that works only with simulated payments. The terminal says the same (`[paid in another run (order_…); never paid again]`, "After settling: 1 invoice already paid in another run."), and `report.json` gives the run in each line's `paid_in`.

A duplicate that a person releases is never looked up itself: it is posted under the payee and account of the line it repeats, and only when that line was verified. The request to release it, in the console and on the terminal's decision card, names that payee and account, or says the release won't be posted; a release is never paid. Once it is posted, its row shows them, marked "same as line 2" (or whichever line it repeats). `report.json` has the same in each line's `posted_to`, and the terminal says "released, posted to line 2's payee and account".

Open a line to read why it ended up there. The explanation names each source in plain words ("A Crustdata web search result states …"), and so does "What's missing"; the exact field the quote came from, such as `results[2].snippet`, is under Evidence, with the stored response one click away. For a line that needs a person, "What to do next" says what to check and with whom.

Under "What this run cost", the list of every call the run made names each step and call in plain words ("Look up payee", "Web search", "Place the order"), the same step names as the checks column. `cost_ledger.jsonl` and the console's API keep the internal names (`resolve`, `web_search_live`, `create_order`).

## What you can give it

**Any bank or accounts export, as it comes.** The console (and `settlebot/importer.py`) reads a bank statement or a list of bills straight from the bank or the accounts software: `.xlsx`, old `.xls`, the HTML pages some banks save as `.xls`, and CSV or text with any delimiter or encoding. Everything is offline rules, with no network and no AI, so reading a file costs nothing.

- **Finds the table:** skips the account details above it and the totals below it, picks the right sheet, reads column names that take two rows (group names such as "Invoice Details" above the columns' own names), and works without column names.
- **Reads a GSTR-2B as it comes from the GST portal:** the B2B sheet becomes a list of bills with each supplier's GSTIN and the whole invoice value. Amended and rejected invoices are on other sheets, which are not read unless you pick one. A GSTR-2B has no bank details, so a known vendor's bills come back as `CANNOT_VERIFY` for a person (there are no bank details to compare with the vendor master's) and are never paid. An invoice listed once per tax rate is read as one bill when the rows agree on GSTIN, invoice number, date and invoice value, and the preview lists the rows it left out. Rows that differ in any of those, or repeat a rate, stay separate and are held as possible duplicates.
- **Finds the columns:** from common headings ("Withdrawal Amt.", "Narration", "Dr/Cr", "Bill No", "Supplier", "Supplier GSTIN"), and when there are none, from the numbers themselves: the column the balance moves by is the amount.
- **Pays the right amount:** when a list of bills has several amounts, the total is used only if it is another amount plus the tax columns on every row. Any other difference (TDS, part payments, two currencies) stops and asks you to choose the column. If some rows are marked Dr and others Cr or not at all, it asks which are the bills and leaves the other kind out.
- **Cleans the values:** Indian amounts (`1,18,500.00`, `500.00 Dr`, `(860.50)`), dates in any common format, with day-first or month-first worked out from the file.
- **Keeps only what it should check:** money going out. A minus means money out on a bank statement and money in on a credit card statement; when the file doesn't show which it is, SettleBot asks before anything runs. Money coming in, reversed payments and opening, closing and total rows are left out. A sheet with more than 20,000 rows has to be split first, so nothing is dropped unseen.
- **Shows its reading first:** a preview of each line with its row number in the file, and a dropdown for every column, the sheet, the header row, the date order and how money out is shown. A run can't start while a needed column is missing.

![What SettleBot read from a bank statement exported as old Excel: 5 payments going out under column names on row 7, with a dropdown for each column](screenshots/import-preview.png)

**Or a JSON batch**, an array of bank lines and invoices. A line without `invoice_no` or `vendor_id` is treated as a bank line. `kind` can be `invoice` or `bank_line`. `amount_inr` is a plain number above zero: leave refunds, credit notes and money coming in out. A line that breaks these rules is named, and nothing runs until it is fixed. `gstin` (the vendor's GSTIN as printed on the invoice) is optional; when it is there it is checked, and so are `gstin` and `pan` on the vendor's record in the vendor master.

```json
[
  {"date": "2026-10-03", "description": "RAZ*SWIGGY BLR", "amount_inr": 1240},
  {"kind": "invoice", "invoice_no": "INV-101", "vendor_id": "V001", "date": "2026-10-05",
   "description": "VRL Logistics", "amount_inr": 48000, "gstin": "29AABCV5911R1ZN",
   "bank_account": {"account_number": "50100123450001", "ifsc": "HDFC0000123", "name": "VRL LOGISTICS LIMITED"}}
]
```

## What comes out

`out/<run-id>/report.json` gives one row per line, and the same table prints to the terminal. `out/<run-id>/charges.jsonl` has one record for each line charged: finished without a person, once ([how billing works](how-it-works.md#cost-and-limits)).

| Status | Meaning | Posted? | Paid? |
| --- | --- | --- | --- |
| `VERIFIED` | Legal payee and account backed by a cited source | Yes, once | Invoices, after approval |
| `HELD_DUPLICATE` | Same date, descriptor and amount as an earlier line (invoices: same vendor and invoice number, or the same GSTIN and invoice number as an earlier invoice under another vendor record or none, if checking it found nothing else wrong) | Only if a person releases it | No |
| `HELD_FRAUD` | Invoice bank details differ from the vendor master, the invoice imitates a known vendor, its GSTIN carries another company's PAN, or a re-check found the vendor struck off or being wound up | No | Never from this batch |
| `CANNOT_VERIFY` | No source settles the payee, sources disagree, an invoice has no bank details, a GSTIN or PAN is malformed, a re-check found the vendor changed in another way, or a limit was reached; names what is missing | No | No |

The Status column is the verdict from checking, in the terminal as in `report.json`. Once people have decided, the terminal ends a verified invoice's line with what happened to it since, as the console's stamp says: `[paid order_…]`, `[payment rejected by asha]`, `[payment held: vendor re-check]` (a re-check held its vendor, so no new payment is sent until a person clears the hold) or `[payment started, not confirmed yet]` (a crash cut the payment off; the next `--pay` looks the order up at the provider before sending anything). A line another run of the same file paid reads `[paid in another run (order_…); never paid again]`, one another run of the same file posted reads `[already in the books from another run]`, and one rejected there reads `[payment rejected by asha in another run]`. `run --pay` first says what settling did, for example `After settling: 1 invoice paid so far, 1 waiting for approval.`, then the command for what is left to do.

Above the table, the terminal says whether checking finished and how long it took, then where the lines ended up in the console's words, what was posted to the books and what was spent:

```
Run inv-1: finished checking 6 lines in under 0.1 s.
1 paid, 4 held, 1 cannot verify; 1 posted to the books; INR 0.00 spent on 7 calls (2 reused at no cost)
```

A reused call was answered from a response the run already had, so it cost nothing. A run that stopped at a cost or time limit says so instead, however often the command is repeated (the lines it cut off are not checked again), and so does one that is still running or was cut off by a crash (the same `run` command resumes it).

The table's last column is cut at 60 characters, so below the table each line marked `blocked` or `cannot verify` gets its whole reason, as the console shows it when you open the line: the explanation, then each point of what's missing. Lines with word-for-word the same reason, such as every line left by a run stopped at a limit, share one entry that ends `Same for lines 2 and 4.`

```
Why each line above was blocked or could not be verified:
  4  Unknown vendor. Held for a person.
     - Vendor 'V009' is not in the vendor master.
     - The name matches vendor V001 'VRL Logistics Limited'; check whether this is the same vendor under a new
       ID before paying.
```

Before its report, `approve` says what it recorded and what it left pending (`2 decisions recorded by asha.`, `No decision recorded; 2 left pending.`), or that nothing was waiting. It shows no card you have already answered: an action above the two-approver threshold that you approved says `1 waiting for another approver`, and `approve --line` refuses a second decision on it, since only one per person counts. When something approved is ready, it says what (`Ready to settle: 1 invoice to pay, 1 release to post.`, or `1 payment to finish (started, not confirmed yet)` after a crash) and that repeating the run command with `--pay` settles it.

`run` and `report` say the same before their report: what waits for a decision, as the console's "Waiting for you" counts it, with the command that makes it (`Waiting for you: 2 decisions. To decide: python main.py approve --run-id inv-1`), then `Ready to settle` when something approved is ready. The command adds `--db`, `--config` and `--out` when the run used other ones, and `run --pay`'s `To decide` line gives the same command. With sign-in on, `approve` refuses at the terminal, so the line says that instead: a run started in the web console is decided there. `report` leaves out `Ready to settle` while a worker has the run.

Each fact cites the source, the URL, the exact field or passage, the record date where the source gives one, and when it was retrieved. Example from a real run: payee **Swiggy Limited**, from `results[2].snippet`, which reads "Name of the Listed Entity Swiggy Limited…" in a Crustdata web search response, retrieved 22 Nov 2026.

## Command line

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # add CRUSTDATA_API_KEY, ANTHROPIC_API_KEY (optional), RAZORPAY_KEY_ID/SECRET (test)

python main.py run tests/fixtures/pdf_example_bank_lines.json --run-id oct-2026-run1    # verify and post
python main.py approve --run-id oct-2026-run1                                             # decision cards
python main.py run tests/fixtures/pdf_example_bank_lines.json --run-id oct-2026-run1 --pay  # settle (test mode)
python main.py report --run-id oct-2026-run1                                              # re-print report
python main.py run tests/fixtures/pdf_example_bank_lines.json --run-id replay-1 --replay    # recorded responses, no keys
python main.py recheck                                                                    # re-check every vendor
python main.py holds                                                                      # vendors on hold
python main.py holds --clear V001 --reason "Confirmed with the vendor by phone"             # a person clears one
```

`recheck` is meant to run on a schedule, before payment runs, for example daily from cron (`0 6 * * * cd /path/to/settlebot && python main.py recheck`) or Windows Task Scheduler. It needs `rechecks.provider` in config; `--fake` tries it on the fixture provider. It exits with 1 when some vendors could not be re-checked; `--check-id` resumes that pass.

One worker at a time has a run. If `run` says `run '…' already has a worker running` (exit code 5), another terminal or the console is still working on it: let it finish, then repeat the command. A crashed worker never blocks the next one. If the console itself was killed while a worker ran, the restarted console shows that worker as running and offers nothing that would start a second.

## Screening demo

One command, which also works in Windows PowerShell:

```bash
python scripts/demo.py             # live: Crustdata + Razorpay test mode (needs .env)
python scripts/demo.py --pause     # waits for Enter before each step, with interactive decision cards
python scripts/demo.py --offline   # same flow on fixtures and a fake provider, no network
```

The demo runs five steps: verify and post the bank lines; `kill -9` mid-run and restart with the same run ID (shows postings = 2, the steps redone, the cached responses reused); invoice holds (fraud, duplicate, unknown vendor, lookalike domain, lookalike name); approve line 1 and pay, then pay again to show nothing changes; print the last cost-ledger rows. `scripts/demo.sh` is the same demo for bash. On Windows, if `pip.exe` is blocked, use `python -m pip install -r requirements.txt`.

## Self-hosted website

From the repository root run `python -m settlebot.portal`. Visit [the homepage](http://127.0.0.1:8080/) for the animated site, [the demo](http://127.0.0.1:8080/demo) for a private guest check, or [the workspace](http://127.0.0.1:8080/app) to create a team. Enter fictional information only.

The website runs the existing engine in simulation. The standalone console commands above start a different interface with separate storage. Use the [deployment guide](../deploy/DEPLOY.md) for Docker and PostgreSQL and the [code walkthrough](CODE-WALKTHROUGH.md) to trace each request.

## Tests

Offline, on fixtures and recorded real responses:

```bash
python -m pytest -q
python scripts/kill_test.py --rounds 20
python scripts/kill_test.py --pay --rounds 20
python scripts/smoke_live.py      # live check of Crustdata, Claude and Razorpay test mode (no side effects)
```

Lint and type checks, as CI runs them (settings in `ruff.toml` and `ty.toml`):

```bash
python -m pip install -r requirements-dev.txt
python -m ruff check .
python -m ty check
```

`ruff check --fix` applies the safe fixes. ty checks every line: there are no `# ty: ignore[...]` markers. Where ty can't follow a guard the code already has, write it so ty can (a local it can narrow, or `Store.row` for a query that always returns a row) rather than add a marker.

`--fake` runs use fixture sources and are for tests only. They never make a real decision.

## Live-fix cheat sheet

| Change request | Where |
| --- | --- |
| New cost or time limit | `limits.max_cost_inr`, `limits.max_time_seconds` |
| Second approver above ₹X | Add `{action: PAY, min_amount_inr: X, approvers: 2}` to `approvals.rules` |
| New account or mapping | `chart_of_accounts` |
| New processor prefix (e.g. `PHONEPE*`) | `descriptor.processor_prefixes` |
| Another city that banks add after the merchant | `descriptor.place_names`, which needs the source to state the city too. `descriptor.city_tokens` drops the word without that check |
| New output field | `output.extra_fields`, plus the report builder |
| Switch Claude model | `llm.model`, plus `llm.price_inr_per_mtok` |
| New vendor domain on file | `domains` in the vendor master |
| Check the account holder before the first payment | `bank_name_check.provider` (`fake` for tests; no live provider yet) |
| Re-check vendors on a schedule | `rechecks.provider` (`fake` for tests; no live provider yet), then schedule `python main.py recheck` |

## Repository layout

```
main.py                 CLI: run, approve, report, console, recheck, holds
config.yaml             everything a live fix may change
settlebot/
  runner.py             steps, checkpoints, settlement
  store.py              SQLite WAL schema and transactions
  sources/              crustdata.py (identify, web search), fake.py (tests)
  entities.py           legal-name extraction and descriptor corroboration
  grounding.py          quote-in-source check
  llm.py                Claude proposer behind deterministic gates
  vendors.py            vendor master and bank-change hold
  lookalike.py          names the edit between a known name/domain and a candidate
  confusables.py        letters of other alphabets that look Latin (Unicode's list; made by make_confusables.py)
  bank_names.py         account-holder name check before the first payment (provider interface, fake provider)
  rechecks.py           scheduled vendor re-checks and the holds they raise (provider interface, fake provider)
  approvals.py          rules, decision cards
  payments.py           Razorpay Orders (test) and reconcile-before-retry
  worker_lock.py        one worker per run: a lock the operating system drops when the worker dies
  billing.py            outcome billing: one charge per line finished without a person, charges.jsonl
  ledger.py, report.py, pii_guard.py, normalize.py, accounts.py
  importer.py           reads raw bank and accounts exports (Excel, CSV, text) offline, no AI
  web/                  console: app.py (FastAPI API), workers.py (one process per run), static/ (page)
tests/                  unit and console tests, recorded Crustdata responses, fixtures,
                        and fixtures/imports/ (invented messy exports the importer is scored on)
evals/                  evaluation cases, fictional sources and vendor master, RESULTS.md
scripts/                demo.py / demo.sh, kill_test.py, smoke_live.py, export_cassette.py, eval.py,
                        make_import_samples.py (rebuilds the messy test files),
                        make_confusables.py (rebuilds settlebot/confusables.py from Unicode's confusables.txt)
docs/screenshots/       console screenshots and the demo GIF
architecture.mmd        system diagram
data/vendor_master.json fictional placeholder until the client's records are in
ruff.toml, ty.toml      lint and type-check settings (tools in requirements-dev.txt)
```
