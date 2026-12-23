<div align="center">

<img src="docs/readme/hero.svg" width="100%" alt="SettleBot. Checks every line. Holds what it can't prove. Pays exactly once. A run in progress: a Swiggy bank line is verified, a lookalike VRL Logistlcs invoice is held, an unknown Paytm payee cannot be verified, and an approved invoice is paid exactly once.">

**Checks every bank line and invoice against live company data, holds what it can't prove,<br>and pays each approved invoice exactly once.**

[![CI](https://github.com/INV777/Settlebot/actions/workflows/ci.yml/badge.svg)](https://github.com/INV777/Settlebot/actions/workflows/ci.yml)
[![Evaluation](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FINV777%2FSettlebot%2Fmain%2Fevals%2Fbadge.json)](evals/RESULTS.md)
[![Live demo](https://img.shields.io/badge/live_demo-try_it-4b3ca7)](https://settlebot-demo.onrender.com)
[![Python 3.12](https://img.shields.io/badge/python-3.12-1d2b23)](.python-version)

[**▶ Watch the 90-second video**](#-the-90-second-tour) &nbsp;·&nbsp; [**Try the live demo**](https://settlebot-demo.onrender.com) &nbsp;·&nbsp; [Run it locally](#-try-it-in-two-minutes) &nbsp;·&nbsp; [How it works](docs/how-it-works.md) &nbsp;·&nbsp; [Evaluation results](evals/RESULTS.md)

</div>

## ▶ The 90-second tour

https://github.com/user-attachments/assets/a1d209f6-e6ce-4db6-ba85-edde84dfbb30

<sub>**In the video:** 0:00 an invoice from a lookalike vendor · 0:17 any bank export goes in · 0:25 finding the real payee, with the source · 0:40 fraud and duplicates held · 0:52 a person approves · 1:00 the worker is killed mid-payment and nothing is paid twice · 1:17 the results.</sub>

<img src="docs/readme/stats.svg" width="100%" alt="₹12 a line, charged only when no person was needed. 109 of 110 hard evaluation lines right, none unsafe. 20 of 20 crash rounds with nothing posted, paid or charged twice. 281 tests and the evaluation suite on Linux and Windows CI.">

> [!NOTE]
> The [live demo](https://settlebot-demo.onrender.com) runs on recorded and invented data with a simulated payment provider, so nothing real is checked, spent or paid. Trying the demo or reading a file costs ₹0: no live calls, no AI. Free hosting sleeps when idle; the first visit can take a minute.

## What it does

Mid-size Indian logistics firms pay outside accounting firms ₹50–200 an invoice to check and pay their bills. For each bank-statement line or vendor invoice, SettleBot:

1. **finds the real payee** from live sources, and keeps a fact only if its exact passage is in a stored response;
2. **posts it** to the right ledger account;
3. **holds** duplicates, changed bank details and lookalike vendors for a person;
4. **pays** only what a person approves, exactly once, even if the process is killed halfway.

### Every line ends with one of four verdicts

| | Verdict | What it means |
| :---: | --- | --- |
| <img src="docs/readme/stamp-verified.svg" height="56" alt="Verified"> | **Verified** | The payee and account are backed by a cited source. Posted once; invoices are paid after approval. |
| <img src="docs/readme/stamp-held-duplicate.svg" height="56" alt="Held: duplicate"> | **Held: duplicate** | Matches an earlier line or invoice. Posted only if a person releases it. |
| <img src="docs/readme/stamp-held-do-not-pay.svg" height="56" alt="Held: do not pay"> | **Held: do not pay** | The bank details differ from the vendor master, the invoice imitates a known vendor, its GSTIN belongs to another company, or a re-check found the vendor struck off or being wound up. |
| <img src="docs/readme/stamp-cannot-verify.svg" height="56" alt="Cannot verify"> | **Cannot verify** | No source settles it. SettleBot says what is missing instead of guessing. |

## See it

<img src="docs/screenshots/console-demo.gif" width="100%" alt="The SettleBot console: a run is crashed halfway through a lookup, resumed, and a line's evidence opened in the stored API response">

<table>
<tr>
<td width="50%" valign="top"><img src="docs/screenshots/evidence.png" alt="The stored Crustdata response for a verified line, with the quoted passage naming Swiggy Limited highlighted"><br><b>Every fact has a source.</b> Open a line to see the exact passage in the stored API response.</td>
<td width="50%" valign="top"><img src="docs/screenshots/invoices-holds.png" alt="Freight invoices: one paid, one held because its bank details changed, one held as a duplicate, one that cannot be verified"><br><b>Fraud and duplicates are held.</b> Changed bank details, lookalike vendors and re-sent invoices never reach payment.</td>
</tr>
<tr>
<td width="50%" valign="top"><img src="docs/screenshots/crash-and-resume.png" alt="A run that was crashed once and resumed: one step redone from saved state, nothing posted or paid twice"><br><b>A crash costs nothing.</b> Kill the worker mid-run; it resumes from saved state and never posts or pays twice.</td>
<td width="50%" valign="top"><img src="docs/screenshots/upload-preview.png" alt="What SettleBot read from an old Excel bank statement: five payments going out, with a dropdown for each column"><br><b>Any export goes in.</b> Upload a statement as the bank gives it, check what was read, fix a column, run.</td>
</tr>
</table>

## Features

<sub>Click a group to open it.</sub>

<details>
<summary><b>🔎 Cited answers and account coding</b>: every fact names its source</summary>
<br>

- **Cited answers.** Each verified fact names its source, the exact field or passage, the record date and when it was fetched.
- **Account coding** from the chart of accounts in config (Swiggy goes to 6110 Staff meals).
- **Replay mode.** Real recorded Crustdata responses rerun with no key and no network.

</details>

<details>
<summary><b>🛑 Fraud and duplicate holds</b>: lookalikes, changed bank details, another company's GSTIN</summary>
<br>

- **Fraud and duplicate holds.** Changed bank details, lookalike names (`VRL Logistlcs`) and sender domains (`vrlgr0up.in`), re-sent invoices (`INV-0101` is `INV-101`), and the same invoice entered again under another vendor record or with no vendor ID (the same GSTIN and invoice number). The reason names the exact edit.
- **GSTIN and PAN checks**, offline. A mistyped GSTIN fails its check character and is held; a valid GSTIN that carries a different PAN from the vendor on file is another company's invoice and is never paid. The same PAN registered in another state is the same vendor.
- **Vendors matched on tax IDs, not just names.** An invoice with no vendor ID is matched to the vendor record its GSTIN fits (never when it fits two). A GSTIN that belongs to a different vendor record is pointed out, whether the invoice has a new vendor ID or another vendor's ID keyed in by mistake; an invoice whose GSTIN is on file for a different company is never paid, even when the vendor keyed in has no GSTIN of its own.
- **Account-holder check before the first payment** to a vendor's bank details (`bank_name_check` in config). The bank's name for the account must be the vendor's legal name, so a vendor master edited to someone else's account is held. Behind a provider interface; only a fake provider exists until a live one is chosen, so it is off by default. Seven evaluation cases cover it, from a lookalike holder to a vendor master edited to someone else's account.
- **Vendors re-checked on a schedule** (`python main.py recheck`, `rechecks` in config). A vendor found struck off, being wound up, without its GSTIN or under another name is put on hold: its invoices are held, and none is paid, not even one approved before the change, until a person clears the hold. Designed for a Crustdata Watch on the vendor list; only a fake provider exists, so it is off by default.

</details>

<details>
<summary><b>💸 Exactly-once posting and payment</b>: survives <code>kill -9</code></summary>
<br>

- **Exactly-once posting and payment** across `kill -9` restarts. A retry asks the payment provider before creating anything.
- **Approval rules in config**, such as two approvers from ₹1,00,000. Decisions are stored and survive restarts.

</details>

<details>
<summary><b>📄 Any bank or accounts export</b>: Excel, old .xls, CSV, text, GSTR-2B</summary>
<br>

- **Any bank or accounts export.** Excel, old `.xls`, CSV or text, read offline without AI, and a GSTR-2B straight from the GST portal. Preview it and fix any column before a run.

</details>

<details>
<summary><b>🧾 Cost limits, outcome billing and privacy</b>: ₹12 a line, nothing charged twice</summary>
<br>

- **Cost ledger and limits.** Every external call is logged in rupees. Past a cost or time limit, the remaining lines stop as "cannot verify".
- **Outcome billing.** Each line finished without a person is charged once in its run: a bank line when it is verified and posted, an invoice when it is paid. Held lines are never charged, even after a person releases them. Neither is a payment a person rejected, or an invoice whose vendor a re-check held before it was paid. Every charge has a fixed id and the price the run started with, so a restart after a crash never charges twice. `out/<run-id>/charges.jsonl` lists them as CloudEvents for a billing system; charges from recorded or fixture data or a simulated payment are marked as tests.
- **Privacy.** Account numbers show only their last 4 digits, and personal details are masked before any text reaches Claude.

</details>

## ⚡ Try it in two minutes

No keys needed:

```bash
python -m pip install -r requirements.txt
python main.py console            # then open http://127.0.0.1:8000
```

1. Start a run on **Bank lines from the problem statement** with recorded responses.
2. Press **Crash the worker** halfway, then **Resume**: nothing is posted or paid twice.
3. Open a line to see the passage behind each fact.
4. Or choose **Your own file** and upload a statement as your bank exports it. The recorded responses hold only the sample's payees, so the preview says which lines they can't check; for the sample list of bills, choose **Test fixtures**.

To check live data, put `CRUSTDATA_API_KEY` (and optionally `ANTHROPIC_API_KEY` and Razorpay **test** keys) in a `.env` file. [Running SettleBot](docs/running.md) covers the command line, the screening demo, the tests and hosting your own demo:

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/INV777/Settlebot)

## How it works

```mermaid
flowchart TD
    IN["Bank lines or invoices<br/>(any export)"] --> DUP{{"Seen<br/>before?"}}
    DUP -- yes --> PERSON["A person<br/>decides"]
    DUP -- no --> FIND["Find the legal payee<br/>(Crustdata live search)"]
    FIND --> PROVE{{"Exact quote in a<br/>stored response?"}}
    PROVE -- no --> PERSON
    PROVE -- yes --> BANK{{"Bank details match<br/>the vendor master?"}}
    BANK -- no --> PERSON
    BANK -- "yes, or a bank line" --> POST["Posted<br/>once"]
    POST --> OK{{"Approved?"}}
    OK -- yes --> PAY["Paid once<br/>(provider checked first)"]
    classDef stop fill:#f6e3e1,stroke:#b3261e,color:#1d2b23
    classDef done fill:#ebe8f7,stroke:#4b3ca7,color:#1d2b23
    class PERSON stop
    class POST,PAY done
```

Three rules shape it:

- **Claude proposes; code decides.** No fact comes from model memory. Claude may only point at text already fetched from a live source, and code checks that the quote is verbatim, names the company and matches the bank descriptor. Without a Claude key, SettleBot runs on rules alone.
- **"Cannot verify" beats a guess.** A careful clerk who isn't sure asks. Unknown payees, sources that disagree and limit breaches all go to a person, with the missing piece named, and are not billed.
- **Exactly once, not usually once.** Every step is checkpointed in SQLite. Each payment has a fixed receipt, and a retry looks it up at the provider before creating an order. The same file run again never pays a line the first run paid: it says "paid in another run".

<details>
<summary><b>What happens when the worker dies mid-payment</b></summary>
<br>

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant DB as Saved state (SQLite)
    participant P as Payment provider
    W->>DB: Mark the payment IN_FLIGHT with a fixed receipt (sb_…)
    W->>P: Create the order with that receipt
    Note over W: kill -9: the worker dies before the answer is recorded
    W->>DB: Restart: this payment is IN_FLIGHT
    W->>P: Is there an order with this receipt?
    P-->>W: Yes, already placed
    W->>DB: Adopt that order. Nothing is paid twice.
    Note over W,P: A new order is created only if the provider has none
```

</details>

Architecture, data sources, crash recovery and privacy in full: [How SettleBot works](docs/how-it-works.md).

## How we know it works

- **Evaluation suite.** 62 hard cases (110 lines) an accounts clerk would recognise, scored +1 right, 0 for an honest "cannot verify" and −2 wrong. CI fails on any wrong or unsafe answer. [Results by category](evals/RESULTS.md).
- **Kill tests.** The worker is killed at random while checking and while paying; 20 of 20 rounds end with nothing posted, paid or charged twice.
- **CI on Linux and Windows** runs 281 tests, the evaluation suite and both kill tests on every push and pull request.

## Why a 3PL would pay for it

<img src="docs/readme/price-chart.svg" width="100%" alt="Price per invoice: outsourced simple processing ₹50–80, outsourced with three-way matching and GST checks ₹150–200, in-house about ₹120, SettleBot ₹12 and only for lines finished without a person.">

That is less than a quarter of the cheapest outsourced price, and every run prints its measured cost per line, revenue and margin against that benchmark.

<details>
<summary>Sources</summary>
<br>

| | Price per invoice |
| --- | --- |
| Outsourced, simple processing | ₹50–80 ([Pazy](https://www.pazy.io/blogs/outsource-ap-guide-india)) |
| Outsourced, with three-way matching and GST checks | ₹150–200 (same source) |
| In-house, fully loaded | about ₹120 ([Tally Solutions](https://tallysolutions.com/accounting/the-roi-of-accounts-payable-automation-calculating-the-cost-of-a-manual-invoice/)) |
| **SettleBot** | **₹12 per line, charged only for lines finished without a person** |

</details>

## More

| Read | For |
| --- | --- |
| [Running SettleBot](docs/running.md) | Console, file formats, command line, screening demo, hosting, tests, live-fix cheat sheet, repository layout |
| [How SettleBot works](docs/how-it-works.md) | Architecture, data sources, how a line is decided, crash recovery, approvals and privacy, cost limits, evaluation |
| [Project notes](docs/project-notes.md) | History, changes since the hackathon, what we tried, design choices, prior art |
| [Evaluation results](evals/RESULTS.md) | Score by category, and every line not answered correctly |
| [Launch video](https://github.com/user-attachments/assets/a1d209f6-e6ce-4db6-ba85-edde84dfbb30) | The 90-second tour, playable in the browser ([MP4 copy, 5 MB](docs/media/settlebot-launch.mp4?raw=true)) |

Built by team DestructiblesYC at ContextCon 05, BITS Pilani, on 22 Nov 2026 ([submitted version](https://github.com/INV777/Settlebot/releases/tag/Hackathon)). Next: matching live company records on CIN and GSTIN instead of names, and live providers for the account-holder name check and for vendor re-checks (Crustdata Watch).

<sub>README graphics are generated by [`docs/readme/make_assets.py`](docs/readme/make_assets.py).</sub>
