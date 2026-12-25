<div align="center">

<a href="https://settlebot-demo.onrender.com"><img src="docs/readme/hero.svg" width="100%" alt="SettleBot. Verify the payee. Pay once. Bank reconciliation and invoice review. Open the public demo."></a>

**[Try the live demo](https://settlebot-demo.onrender.com)** &nbsp;·&nbsp; [Run locally](#run-locally) &nbsp;·&nbsp; [How it works](docs/how-it-works.md) &nbsp;·&nbsp; [Evaluation](evals/RESULTS.md) &nbsp;·&nbsp; [Original 90-second tour](https://github.com/user-attachments/assets/a1d209f6-e6ce-4db6-ba85-edde84dfbb30)

[![CI](https://github.com/INV777/Settlebot/actions/workflows/ci.yml/badge.svg)](https://github.com/INV777/Settlebot/actions/workflows/ci.yml)
[![Evaluation](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FINV777%2FSettlebot%2Fmain%2Fevals%2Fbadge.json)](evals/RESULTS.md)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-525ba3)](.python-version)

</div>

**SettleBot checks bank transactions and vendor invoices for Indian logistics teams.** It matches payees to company records, posts verified entries to the ledger and requires approval before creating a payment order.

A ₹1,240 charge labelled `RAZ*SWIGGY BLR` becomes **Swiggy Limited** in account **6110 · Staff meals**. Open the entry to see the exact words behind that decision. An invoice from `VRL Logistlcs Limited` gets blocked. A lowercase `l` has replaced the `i` in `Logistics`.

## Try a run

The [public demo](https://settlebot-demo.onrender.com) uses recordings, fictional records and a simulated payment provider. No money moves and no API keys are needed. The first visit may take a minute while Render wakes up.

1. Choose **Bank statement**, leave **Slow motion** on and select **Start run**.
2. During a lookup, select **Crash the worker**, then **Resume run**. Finished steps stay saved. An interrupted check gets an outline when it runs again.
3. Open `RAZ*SWIGGY BLR` and choose **Show the stored response**. Find Swiggy in the highlighted passage. The repeated ₹18,500 AWS charge is held. The unknown Paytm payee gets **Cannot verify**.

<picture>
  <source media="(max-width: 600px)" srcset="docs/screenshots/mobile.png">
  <source media="(prefers-reduced-motion: reduce)" srcset="docs/screenshots/console.png">
  <img src="docs/screenshots/console-demo.gif" width="100%" alt="SettleBot’s bank statement demo with recorded responses and slow motion enabled.">
</picture>

[Watch the 17-second crash and recovery walkthrough](docs/screenshots/console-demo.gif?raw=true)

### Find the altered invoice

Choose **All runs** → **Freight invoices** → **Start run**. Once the checks finish, select **4 held** to isolate the exceptions. Compare line 5’s sender domain with the one on file, then open line 6 to see the changed letter in the vendor name.

<picture>
  <source media="(max-width: 600px)" srcset="docs/screenshots/mobile-hold.png">
  <img src="docs/screenshots/invoices-holds.png" width="100%" alt="Invoice 77 for ₹15,500 is blocked. The console highlights the lowercase l in VRL Logistlcs Limited beside the i in the vendor name on file.">
</picture>

<details>
<summary><strong>What each verdict allows</strong></summary>

| Verdict | Next step |
| --- | --- |
| <img src="docs/readme/stamp-verified.svg" width="150" alt="Verified"> | A cited source supports the payee. A verified invoice still needs payment approval. |
| <img src="docs/readme/stamp-held-duplicate.svg" width="150" alt="Duplicate"> | `INV-0101` repeats `INV-101` for the same vendor and amount. A matching GSTIN and invoice number can also catch a copy under a different or missing vendor ID. Release can post a duplicate under the verified original. The duplicate is never paid. |
| <img src="docs/readme/stamp-held-do-not-pay.svg" width="150" alt="Do not pay"> | A changed account, lookalike sender or conflicting tax identity can block payment. Confirm the details independently. |
| <img src="docs/readme/stamp-cannot-verify.svg" width="150" alt="Cannot verify"> | Evidence is missing or conflicting, or a run limit was reached. The line stays unposted. |

</details>

<details>
<summary><strong>Inspect the source or preview a file</strong></summary>

Recorded responses cover the sample bank payees. With optional Claude assistance, the model points to retrieved text and code checks the quote against the stored response. Rules also work without a model key.

<img src="docs/screenshots/evidence.png" width="100%" alt="The stored Crustdata response with the field naming Swiggy Limited highlighted.">

**Upload file** accepts Excel (including GSTR-2B workbooks), CSV, text and [JSON batches](docs/running.md#what-you-can-give-it). For spreadsheets and text, check the column mapping and skipped rows before starting. Try the downloadable bills workbook with **Test fixtures**.

<img src="docs/screenshots/upload-preview.png" width="100%" alt="SettleBot identifies five outgoing payments in a sample Excel statement and offers editable column mappings.">

</details>

> [!NOTE]
> Sample runs and decisions are shared. Use a fictional approver name and made-up bank details. Each demo run starts clean, so you can try the payment step whatever other visitors have paid. (In real use, an invoice is paid once however many runs it turns up in.) Runs from uploads are visible only in your browser and expire after one hour.

## Run locally

With Python 3.12 active in a virtual environment, run these commands from the repository root.

```bash
python -m pip install -r requirements.txt
python main.py console --demo
```

Open [localhost:8000](http://127.0.0.1:8000). For live lookups, configure `CRUSTDATA_API_KEY` in a local `.env` and start the console **without** `--demo`. Claude is optional. Payments use a simulator or Razorpay **test mode**.

[Setup and CLI guide](docs/running.md) · [Deploy a demo to Render](https://render.com/deploy?repo=https://github.com/INV777/Settlebot)

## What the tests show

<a href="evals/RESULTS.md"><img src="docs/readme/stats.svg" width="100%" alt="67 cases and 120 lines. 119 correct, one unresolved, zero wrong and zero unsafe."></a>

The [one miss](evals/RESULTS.md) was Parvati Fuels Limited. The correct answer was Verified. SettleBot returned Cannot verify and left the line unposted.

**Crash recovery.** SQLite stores each step. If a worker dies after sending an order, its replacement checks the provider for the same receipt before creating anything. The same line in a rerun of the same file keeps its receipt, and is not posted to the books again. [See the recovery logic](docs/how-it-works.md#crash-recovery).

[CI](.github/workflows/ci.yml) runs offline tests, the evaluation and ten forced-stop rounds each for verification and payment on Linux and Windows. The account-holder check and scheduled vendor rechecks still use fake providers and are off by default.

## What gets billed

SettleBot models a **₹12 charge per eligible line**. A bank line qualifies when verified and posted, an invoice when paid. Holds, released duplicates and rejected payments are excluded. Each charge has a stable ID in `charges.jsonl` for that run. Starting a new run can bill the same bank line again. Demo charges are marked as tests.

<img src="docs/readme/price-chart.svg" width="100%" alt="₹12 per eligible SettleBot line compared with published per-invoice benchmarks of ₹50–80 for basic outsourcing, about ₹120 in-house and ₹150–200 with matching and GST checks.">

The invoice benchmarks come from [Pazy](https://www.pazy.io/blogs/outsource-ap-guide-india) and [Tally Solutions](https://tallysolutions.com/accounting/the-roi-of-accounts-payable-automation-calculating-the-cost-of-a-manual-invoice/). They cover different services and units. Open **What this run cost** for the run’s measured spend and estimated margin.

---

Built by **DestructiblesYC** at ContextCon 05, BITS Pilani, on 22 Nov 2026. The [film](docs/media/settlebot-film.mp4?raw=true) shows what it does in just over a minute. The [first launch video](docs/media/settlebot-launch.mp4?raw=true) shows the original interface.

[Hackathon release](https://github.com/INV777/Settlebot/releases/tag/Hackathon) · [Project notes](docs/project-notes.md) · [Architecture](docs/how-it-works.md) · [Generate the graphics](docs/readme/make_assets.py)
