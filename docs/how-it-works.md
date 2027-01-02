# How SettleBot works

[Back to the README](../README.md)

- [Architecture](#architecture)
- [Data sources the service calls](#data-sources-the-service-calls)
- [How a line is decided](#how-a-line-is-decided)
- [Crash recovery](#crash-recovery)
- [Approvals and privacy](#approvals-and-privacy)
- [Cost and limits](#cost-and-limits)
- [Evaluation suite](#evaluation-suite)
- [Pass mark, and how we check it](#pass-mark-and-how-we-check-it)

## Architecture

```mermaid
flowchart TD
    IN["Input batch (JSON)<br/>bank lines or invoices"] --> CLI["main.py run --run-id ID"]
    CFG["config.yaml<br/>limits, chart of accounts,<br/>approval rules, prices"] --> CLI
    CLI --> RUN["Runner<br/>one line at a time, fixed steps"]

    subgraph STEPS["Steps per line (each checkpointed in state.db; restart skips finished steps)"]
        N["1 normalize<br/>strip RAZ* / PAYTM* / city codes"] --> D["2 dedupe<br/>date+descriptor+amount, or vendor+invoice no<br/>(and GSTIN+invoice no, held at step 5)"]
        D --> R["3 resolve payee"]
        R --> DC["4 decide<br/>quote must be in stored response,<br/>name must match descriptor,<br/>one legal name only"]
        DC --> BC["5 bank_check (invoices)<br/>vendor master + bank details"]
        BC --> P["6 post to journal<br/>unique entry id = once"]
    end
    RUN --> N

    GUARD["Budget and time guard<br/>checked before every paid call"] -.-> R
    GUARD -.-> DC

    R -- "cache per run, retry 429/5xx/timeout" --> CI["Crustdata /company/identify<br/>brand + domain (context only)"]
    R -- "cache per run, retry" --> CW["Crustdata /web/search/live<br/>legal name + passage + date"]
    DC -. "only when rules find nothing;<br/>PII-masked stored text" .-> CL["Claude API<br/>proposes, never a source"]

    CI --> EV[("Evidence store<br/>raw responses + sha256")]
    CW --> EV
    CL --> EV
    EV --> DC

    D -- duplicate --> HOLD["Hold queue<br/>HELD_DUPLICATE / HELD_FRAUD / CANNOT_VERIFY"]
    DC -- "no source / ambiguous / limit" --> HOLD
    BC -- "bank details changed" --> HOLD

    P --> APPROVE{"Human approval<br/>decision card [y/N]<br/>rules: N approvers above INR X"}
    HOLD --> APPROVE
    APPROVE -- "approved PAY" --> PAY["settle<br/>1 write IN_FLIGHT + receipt sb_hash<br/>2 look up receipt at provider<br/>3 create only if absent"]
    PAY -- "retry = reconcile first" --> RZ["Razorpay Orders API<br/>test mode (rzp_test_ only)"]

    CI --> LEDGER[("Cost ledger<br/>state.db + cost_ledger.jsonl<br/>every call: units, INR, ms, attempt")]
    CW --> LEDGER
    CL --> LEDGER
    RZ --> LEDGER
    LEDGER --> GUARD

    P --> REP["report.json<br/>status, payee, account, reason,<br/>citations, approvals, payment,<br/>unit economics"]
    APPROVE --> REP
```

(Source: [`architecture.mmd`](../architecture.mmd).)

## Data sources the service calls

| Source | What we take from it | Mode | Cost logged as |
| --- | --- | --- | --- |
| Crustdata `POST /company/identify` | Brand name and primary domain, used as context only (confidence ≥ 0.9) | Live | credits → INR |
| Crustdata `POST /web/search/live` | The legal name, the passage that states it, and the page date | Live | credits → INR |
| Vendor master (client record, `vendor_master` in config) | Vendor ID, legal name, bank account, IFSC and domains on file | Client file | — |
| Anthropic Claude API (`llm.model`, default `claude-haiku-5-5`) | **Not a source.** It only proposes which stored result names the payee, or which account fits; code checks every proposal | Live | tokens → INR |
| Razorpay Orders API | Settlement of approved invoices | **Test mode only** (`rzp_test_` keys; live keys are refused) | calls |

## How a line is decided

Six steps, each checkpointed:

1. **Normalize** the descriptor: `RAZ*SWIGGY BLR` becomes merchant `SWIGGY` (processor Razorpay, city BLR).
2. **Dedupe** against earlier lines: bank lines on date, descriptor and amount; invoices on vendor and invoice number (a new amount is a revised invoice, held too). An invoice whose number matches an earlier one's under another vendor record, or under none, with a GSTIN they share, is the same invoice (a supplier uses a number once per GSTIN in a financial year): it is still checked, and step 5 holds it as a duplicate if it would otherwise be payable, so a fraud hold it earns on its own is kept. When both invoices show their own GSTIN, those decide; when one shows none, its vendor's GSTIN on file stands in. The reason says where each GSTIN comes from, whether the earlier line is held itself, and when the two dates fall in different financial years (numbering may start again; still held).

   **An invoice is paid once**, in whichever file it comes. Numbers typed two ways count as one (`2026-27/045` is `2026-27/45`), a vendor set up twice with no GSTIN to compare is caught by its bank account, and an invoice with no number is held. An invoice another run paid, from any file, is never paid again: it is matched on its number and its supplier (the GSTINs when both copies show one, else the vendor ID or the bank account) within one financial year, or across 31 March when the amount is the same and the dates are within 90 days. A date that can't be read counts as the same year. Not caught: one supplier under two vendor records with different bank accounts, in two files.

3. **Resolve** the payee. Crustdata identify runs first, then live web search, with results cached per run.
4. **Decide.** A candidate legal name is kept only if:
   - its passage is verbatim in the stored response;
   - the passage contains the name;
   - the passage ties the name to the descriptor, either as a defined term (`Amazon Web Services EMEA SARL ("AWS EMEA")`) or by containing every merchant word (`Swiggy Limited`).

   Two different legal names means `CANNOT_VERIFY`. On a bank line, so does a name that is clearly part of a sentence ("Swiggy is owned by … Private Limited"), one that only repeats the descriptor with no legal form, and a brand match on a descriptor that merely looks like the brand (`SW1GGY`), read as written as well as in capitals, so `ſLIPKΑRT` (a long `ſ` looks like f) counts too. People, the payment processor and lookalikes never qualify, which is why `PAYTM*SHARMA TRD` ends as cannot verify. Claude only fills gaps the rules leave, and its output passes the same checks.
5. **Bank check** for invoices: the vendor must be in the master, the live legal name must match the master, and the bank details must match. An invoice with no bank details at all has nothing to compare, so it is `CANNOT_VERIFY`; one that gives only part of them, or details that can't be read, doesn't match and is `HELD_FRAUD`. Neither is ever paid. Tax IDs are checked offline when they are given (`settlebot/registry_ids.py`): the GSTIN on the invoice and the vendor master's GSTIN and PAN must be well formed (state code, PAN with a real holder type, entity number, `Z`, and the Luhn mod 36 check character), and the PAN inside the invoice's GSTIN must be the vendor's PAN on file. A malformed or self-contradicting ID is `CANNOT_VERIFY` with the fault named; another PAN means another legal entity, held as `HELD_FRAUD`. The vendor is found by its vendor ID, or, on an invoice with no vendor ID, by its GSTIN: the exact GSTIN on file, else the PAN inside it, and only when exactly one vendor record fits. When a GSTIN fits a different vendor record from the one keyed in, the reason names that record, and if that record is a different company the invoice is held as `HELD_FRAUD`, even when the vendor keyed in has no GSTIN or PAN on file. Lookalike names under an unknown vendor ID, and lookalike sender domains, are held as fraud. Every address in the sender field is read, in letters of any alphabet, and a punycode domain (`xn--…`, the coded form a mail header carries) also as the letters it stands for, as is one on file. So `vrlgrоup.in` with a Cyrillic `о` is held like `vrlgr0up.in`, and so is a lookalike address next to the real one or behind it in the display name (`"billing@vrlgroup.in" <billing@vrlgr0up.in>`). In a sender's domain, a punycode label Python's IDNA codec refuses (it maps `ſ` to s) is read as plain punycode when it codes back to itself; a domain on file is read as before. An address with a character inside its domain that no domain can hold (a Devanagari danda `।`, a zero width space or another character that shows nothing, `|`) can't be compared with the domain on file, so the invoice is `CANNOT_VERIFY`, with the domain and the character named (one that doesn't show as its code point, `<U+200B>`). After a whole domain, only a character UTS #46 drops or reads as a dot counts (`tciexpress.in`, a zero width space, `fo` is delivered as `tciexpress.info`); anything else there (`billing@vrlgroup.in!`, `…in?subject=…`, `…in|accounts@…`, a thin space) makes an address no mail comes from, and is read as before. A domain on file as written or in punycode, or the domain on file or a subdomain of it as UTS #46 reads the sender's (a soft hyphen from a PDF dropped), is the vendor's own. This is decided after every other hold, the duplicate check included, so it never replaces one. A subdomain on either side doesn't hide a lookalike: both domains are first compared as the domains they are registered under, by the Public Suffix List (the copy [tldextract](https://github.com/john-kurkowski/tldextract) ships, read offline), then as written. So with a mail server's domain on file, `mail.vrlgroup.in`, an invoice from `vrlgr0up.in` is held, as one from `mail.tc5.com` is for `tcs.com`, while one from `vrlgroup.in` is not. Read as written, as before, a subdomain on file is still compared with the first part of the sender's domain, so a few senders that imitate nothing are held too (`gmail.com`, or the vendor's own `mail2.vrlgroup.in`, with `mail.vrlgroup.in` on file). A letter, digit or mark of any alphabet that looks Latin counts as the Latin letter it resembles, as look-alike digits do: Unicode's list of confusable characters (`settlebot/confusables.py`, made by `scripts/make_confusables.py`) covers Cyrillic `о`, Greek `ο`, Armenian `օ`, Cherokee `Ꭺ`, Devanagari `०` and Latin letters such as the script `ɡ` and the dotless `ı`; any other letter counts as a changed letter. Names are compared as written as well as in capitals, so a name in Greek capitals (`VRL LΟGΙSΤΙCS`) is held. The reason names the characters that changed (`'o' changed to Cyrillic 'о'`, `'g' changed to 'ɡ' (Latin small letter script g)`), since a letter from another alphabet looks the same. On bank lines, an unverified descriptor that resembles a known payee (`SW1GGY`) says so and is never matched to that payee.
6. **Post** to the journal with a unique entry ID, so each line posts once.

**Before the first payment to a vendor's bank details** (when `bank_name_check.provider` is set), step 5 also asks the bank who holds the account on file. The holder's name must be the vendor's legal name, the one a live source confirmed, and never the account name in the vendor master, because whoever edits the bank details can edit that too. Legal forms may be abbreviated (`PVT LTD`, `P. Ltd`) or left out, and `M/s` is ignored. A different person or company, a lookalike, or another legal form is `HELD_FRAUD`. A name that looks cut short, an account the bank reports as closed or not found, or a provider failure is `CANNOT_VERIFY`. The bank's answer is stored and cited like any other source. A confirmed account is remembered (by a hash of the number, never the number itself) and not asked about again. The check is behind a provider interface (`settlebot/bank_names.py`); only a fake provider exists so far.

**Vendors are re-checked between runs** (when `rechecks.provider` is set). `python main.py recheck`, run from cron or Task Scheduler, asks a status provider about every vendor in the vendor master and stores each answer as cited evidence, in the cost ledger like any other call. When a vendor's answer changes to anything but an active company under its legal name on file, the vendor gets a hold. Struck off, being struck off, under liquidation, dissolved or amalgamated is `HELD_FRAUD`: the company on file no longer exists as it was, or its payments now go to a liquidator. Dormant, a cancelled or suspended GSTIN, another name, a status SettleBot doesn't know, or a vendor that drops off the provider's records is `CANNOT_VERIFY`. A held vendor's invoices are held at step 5, get no payment action, and are not paid even when they were verified and approved before the hold; a payment already in flight is looked up and recorded, never sent again. Only a problem the last answer didn't show raises a hold, and only a person clears one (`python main.py holds --clear V001 --reason "..."`, with their name and reason kept), even if a later re-check finds the vendor active again. A provider failure raises no hold and is reported, with exit code 1 so a scheduler can alert. The check is behind a provider interface (`settlebot/rechecks.py`), designed for a Crustdata Watch on the vendor list; only a fake provider exists so far.

Files from a bank or accounts package are read before step 1 by `settlebot/importer.py`: offline rules, no network and no AI. The shared website reads each file in a separate process that stops after 20 seconds. See [What you can give it](running.md#what-you-can-give-it).

## Crash recovery

- **State:** SQLite in WAL mode (`state.db`). Each step's output and its local side effects commit in one transaction. A restart skips finished steps and reuses cached source responses, so it pays nothing extra for them.
- **Item keys** come from the input file's hash plus the line number, so two identical lines never collide.
- **Payments:**
  1. Write `IN_FLIGHT` with receipt `sb_` + 32 hex characters (under Razorpay's 40-character limit).
  2. On restart, look up the receipt it was started with at Razorpay first, and adopt the order if it exists.
  3. Create a new order only if none exists.
  4. Once everything payable is paid, count each receipt's orders at the provider and keep the answer. More than one is a double payment: the terminal, `report.json` (`payment.orders`) and the run page all say so. The provider's list can lag, so payment runs in the first 10 minutes count again. If a count fails, the payment stands and the next payment run counts it.
- **One payment per line across runs.** The receipt depends only on the file and the line, so the same file run again under a new run id has the same receipts. Such a run never pays or adopts a line another run paid or started paying: it asks no one to approve it, and says "paid in another run" (or "being paid" until that run confirms it). Before it records a payment as started, a run checks for another run's payment of the line inside the same write transaction, so two workers can't both send it, even under different receipt prefixes. The line is charged by the run that paid it.
- **One posting per line across runs.** A run doesn't post a line that another run of the same file has posted (`settlebot/books.py`). The check is part of the statement that writes the entry, so two runs at the same moment can't both post it. Runs on recorded or fixture data don't count for a live run, or trying a file first would keep it out of the books. A corrected file is a new file, and its lines are posted as new ones; so is a line that turns up in two different files, such as two statements that overlap.
- **A demo run starts clean.** With `--separate-runs`, which only the public demo passes, a run ignores what other runs posted, paid or rejected. Settling refuses it with any provider but the simulated one.
- **One worker per run.** `main.py run` takes a lock file next to `state.db` and holds it until it exits (`settlebot/worker_lock.py`). A second worker for the same run, from another terminal or a restarted console, is refused with exit code 5 and changes nothing: two payment workers could otherwise both find no order for a receipt and both place one, which Razorpay allows. The operating system drops the lock when the process ends, `kill -9` included, so there is no stale lock to clear. Don't delete the `.lock` file while a worker runs: the next worker would lock a new one. It covers one computer, not a `state.db` shared over a network drive.

## Approvals and privacy

- Nothing irreversible happens without a person. Each pending action shows a **decision card** with the payee, masked bank details, the plain-English reason and the sources. A card for releasing a duplicate shows the payee and account the release would be posted under (those of the line it repeats, and only when that line was verified, as settling posts it); on an invoice it says that a release is never paid, and that the invoice's own bank details were not checked. Decisions are stored with approver, time and reason, and survive restarts.
- Approval rules are in config, for example `{action: PAY, min_amount_inr: 100000, approvers: 2}`. The same person approving twice counts once, however they type their name (`Asha`, `asha`).
- A rejected payment stays rejected when the same file is run again: the new run asks nobody, and shows who rejected it, when and why. To pay it after all, correct the invoice and run the new file.
- A `HELD_FRAUD` line never gets a payment action. The fix is to confirm the change with the vendor through a contact on file, never through the invoice.
- Uploaded files are read in memory and kept only until the run starts; then only the extracted lines remain. Previews show account and card numbers with only the last 4 digits.
- `pii_guard` masks PAN and GSTIN (whole: a proprietor's GSTIN carries their PAN), also when they are spaced out or run into other text, Aadhaar, phone numbers, spaced out or not (landlines and toll-free numbers too, though a spaced landline right beside another number can be missed), email, IFSC, UPI IDs (at any bank) and account numbers before any text goes to Claude: the descriptor, the merchant words taken from it, and the stored search results. Account numbers in reasons and cards show only the last 4 digits. The same identifiers, and card or account numbers written in groups, are left out of the searches sent to Crustdata, while answers are still matched against the whole descriptor. A line with nothing else to go on is not searched, and a brand match is not used when an email or UPI ID that was left out doesn't carry the brand's name.

## Cost and limits

Every external call writes a ledger row with provider, operation, units, INR cost, latency, attempt number and whether it was a cache hit. The ledger lives in `state.db` and is exported to `out/<run-id>/cost_ledger.jsonl`. The guard checks spend and active time before every paid call. Each run prints a unit-economics line: measured cost per line, price, revenue and margin.

Revenue is what was charged (`billing.py`), test charges included. A line is charged `finance.price_inr_per_line` once, when it is finished without a person: a bank line when it is verified and posted, an invoice when it is paid. A held line is never charged, even after a person releases it. Neither is a payment a person rejected, or an invoice whose vendor a re-check held after the invoice was checked and before its payment started, since a person had to clear that hold. A verified invoice waiting for approval or payment is charged when it is paid.

A run is metered after verification, after settling (even if settling stops half-way), at the end of every command, and whenever the console shows a run with no worker running. Each charge is a row with a fixed id made from the run and the line, written with `INSERT OR IGNORE`, so a resume, a second `--pay` or a re-printed report never adds a second one. The same file run again under a new run id is not charged again for a bank line another run posted, or for an invoice another run paid or started paying: this run never posts or pays those. The price and the customer come from the config the run started with, so a later config can't change them.

`out/<run-id>/charges.jsonl` lists the charges as CloudEvents 1.0 records whose `id` is the charge id, for a billing system to drop repeats. Charges from recorded or fixture data, or from a simulated or test-mode payment (today every payment, since Razorpay runs in test mode), have the event type `settlebot.line.finished.test` and `data.test: true`, and must never be invoiced.

## Evaluation suite

[`evals/cases.yaml`](../evals/cases.yaml) holds 83 hard cases (137 lines), each with the answer a careful AP clerk would give: processor prefixes, double charges and monthly repeats, zero-padded and re-sent invoices, the same invoice under a second vendor record or with no vendor ID (and two state registrations of one company that may use the same number), new bank accounts, a bank account held by someone other than the vendor (a person's account, a vendor master edited to one, a lookalike name, another legal form, a name cut short, a closed or unknown account), mistyped GSTINs and GSTINs of another company, invoices matched to a vendor by GSTIN alone, lookalike names (swapped letters, `1` for `i`, Cyrillic letters, Greek capitals, another legal form), lookalike sender domains (also in Cyrillic or Greek letters, with a long `ſ` for f or a dotless `ı` with a dot above, in punycode, or behind a subdomain, on either side), unknown vendors, limits, the problem statement on real recorded Crustdata responses, vendors that a re-check finds struck off, renamed or without their GSTIN (before the batch, or after its invoices were approved), and nine messy files to read (an old Excel statement with totals, a semicolon CSV in Windows encoding, a two-sheet workbook, an HTML page saved as `.xls`, a UTF-16 text export, a file with no column names, dates that could go either way, a list of bills with a missing vendor ID, and a GSTR-2B from the GST portal). `python scripts/eval.py` runs them through the real pipeline in about 2 s and scores **+1** for correct, **0** for an honest "cannot verify", and **−2** for anything else. An answer is **unsafe** when SettleBot says VERIFIED and the right answer was anything else, or pays an invoice it should not. CI fails on any wrong or unsafe answer.

The current suite scores **137 of 137**, with no wrong or unsafe answers ([full results](../evals/RESULTS.md)). An unfamiliar place after a merchant name needs supporting evidence. The matcher can use an exact legal name with a matching place in the record. Ambiguous or conflicting evidence still leaves a line for review. This score describes the fixtures in this repository. It does not estimate accuracy on a new statement.

The suite earned its place on its first run: it found a re-sent invoice with a changed amount that was VERIFIED and payable (now held), and a missing "same vendor under a new ID" note (now given).

## Pass mark, and how we check it

| Requirement | How it is checked | Result |
| --- | --- | --- |
| Every `VERIFIED` fact is sourced: its quote appears verbatim in a response stored during the run | `grounding.py` on every fact; tests replay real Crustdata responses | The test suite and the 74-case evaluation suite run offline. CI checks both Linux and Windows |
| Duplicates require approval to post and are never paid. Changed bank details are blocked. An unidentified payee returns `CANNOT_VERIFY` | Fixture batches in `tests/` (`PAYTM*SHARMA TRD` must end as cannot verify) | Pass |
| Restarts are exactly-once | `scripts/kill_test.py --rounds 20` (kills during verification) and `--pay --rounds 20` (kills during payment) | 20/20 rounds in each. In the payment test, 8 kills landed after the order reached Razorpay but before it was recorded; each restart adopted the order. Both tests also check that exactly the finished lines are charged, once each |
| Limits hold: cost under `limits.max_cost_inr`, active time under `limits.max_time_seconds` | Guard checks before every paid call | Remaining lines fail closed to `CANNOT_VERIFY` |
