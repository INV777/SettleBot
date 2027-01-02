<div align="center">

<a href="#run-locally"><img src="docs/readme/hero.svg" width="100%" alt="SettleBot. Verify the payee. Pay once. Bank reconciliation and invoice review. Start the website."></a>

**[Start the website](#run-locally)** &nbsp;·&nbsp; [Code walkthrough](docs/CODE-WALKTHROUGH.md) &nbsp;·&nbsp; [How it works](docs/how-it-works.md) &nbsp;·&nbsp; [Evaluation](evals/RESULTS.md) &nbsp;·&nbsp; [Watch the film](#watch-the-film)

[![CI](https://github.com/INV777/Settlebot/actions/workflows/ci.yml/badge.svg)](https://github.com/INV777/Settlebot/actions/workflows/ci.yml)
[![Evaluation](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2FINV777%2FSettlebot%2Fmain%2Fevals%2Fbadge.json)](evals/RESULTS.md)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-525ba3)](.python-version)

</div>

**SettleBot checks bank transactions and vendor invoices for Indian logistics teams.** It matches payees to company records, posts verified entries to the ledger and requires approval before creating a payment order.

A ₹1,240 charge labelled `RAZ*SWIGGY BLR` becomes **Swiggy Limited** in account **6110 · Staff meals**. Open the entry to see the exact words behind that decision. An invoice from `VRL Logistlcs Limited` gets blocked. A lowercase `l` has replaced the `i` in `Logistics`.

## Watch the film

<a href="https://cdn.jsdelivr.net/gh/INV777/Settlebot@main/docs/media/settlebot-film.mp4"><img src="docs/readme/film-poster.jpg" width="100%" alt="Play the 76-second SettleBot film. It opens on two copies of an invoice from Nilgiri Cargo Lines Limited under the words: One of these invoices is a fake."></a>

<sub>**76 seconds, with sound** ([captions](docs/media/settlebot-film.srt), [MP4 in this repo](docs/media/settlebot-film.mp4)). 0:00 spot the fake invoice · 0:17 meet SettleBot · 0:23 who a bank line paid, with the sentence that proves it · 0:37 a new bank account, the same invoice twice and a copycat email are held · 0:45 nothing is paid until a person says yes · 0:50 the power is cut mid-payment, and it pays once · 1:02 the evaluation. The film was made on 25 Dec 2026, when the evaluation stood at 119 of 120 lines; the badge above shows today's.</sub>

## Try a run

[Start the website](#run-locally) and choose **Run a sample here** on the homepage. Select **Bank lines** or **Invoices**, run the check, then open the full results. The homepage charts are labelled examples. The amounts and verdicts in the sample panel come from your own run.

<picture>
  <source media="(max-width: 600px)" srcset="docs/screenshots/site-mobile.png">
  <img src="docs/screenshots/site.png" width="100%" alt="SettleBot homepage with the animated crystal koi, Sign in and Try the demo.">
</picture>

### Catch the wrong payment

Open [the challenge](http://127.0.0.1:8080/demo/challenge) once the website is running. The same freight bill arrives twice, and one copy sends the money to someone else. Find the changed letter and the changed bank account, then cut the power during the payment and see why only one order exists. It is a simulation inside your browser with made-up companies.

<picture>
  <source media="(max-width: 600px)" srcset="docs/screenshots/challenge-mobile.png">
  <img src="docs/screenshots/challenge.png" width="100%" alt="Two copies of a freight invoice side by side. Invoice B has a lowercase L in place of an i in Tarangini and a different bank account, and is stamped Do not pay.">
</picture>

### Crash a worker and recover

To see how recovery works, open **Try the demo**.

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
python -m settlebot.portal
```

Open [the website](http://127.0.0.1:8080/) to try the private [guest demo](http://127.0.0.1:8080/demo), [invoice challenge](http://127.0.0.1:8080/demo/challenge) or [team workspace](http://127.0.0.1:8080/app). Use fictional data. The portal runs recorded or fixture checks and simulated payments only. A team shares its review history. The guest session expires after one hour.

For a server, follow the [PostgreSQL and HTTPS guide](deploy/DEPLOY.md). The [standalone console](docs/running.md) has a separate data folder. To try that version, run `python main.py console --demo`.

For the standalone console, open [localhost:8000](http://127.0.0.1:8000). For live lookups, configure `CRUSTDATA_API_KEY` in a local `.env` and start the console **without** `--demo`. Claude is optional. Payments use a simulator or Razorpay **test mode**.

[Setup and CLI guide](docs/running.md) · [Deploy a demo to Render](https://render.com/deploy?repo=https://github.com/INV777/Settlebot)

## What the tests show

<a href="evals/RESULTS.md"><img src="docs/readme/stats.svg" width="100%" alt="83 evaluation cases. 137 of 137 lines correct, 0 unresolved, 0 wrong, 0 unsafe."></a>

The [offline evaluation](evals/RESULTS.md) uses fictional inputs and recorded responses. It includes Parvati Fuels, where the source must name the company and place together. The scores describe these cases only. The launch film shows an earlier run.

**Crash recovery.** SQLite stores each step. If a worker dies after sending an order, its replacement checks the provider for the same receipt before creating anything. The same line in a rerun of the same file keeps its receipt, and is not posted to the books again. [See the recovery logic](docs/how-it-works.md#crash-recovery).

[CI](.github/workflows/ci.yml) runs offline tests, the evaluation and ten forced-stop rounds each for verification and payment on Linux and Windows. The account-holder check and scheduled vendor rechecks still use fake providers and are off by default.

## What gets billed

SettleBot models a **₹12 charge per eligible line**. A bank line qualifies when verified and posted, an invoice when paid. Holds, released duplicates and rejected payments are excluded. Each charge has a stable ID in `charges.jsonl` for that run. Starting a new run can bill the same bank line again. Demo charges are marked as tests.

<img src="docs/readme/price-chart.svg" width="100%" alt="₹12 per eligible SettleBot line compared with published per-invoice benchmarks of ₹50–80 for basic outsourcing, about ₹120 in-house and ₹150–200 with matching and GST checks.">

The invoice benchmarks come from [Pazy](https://www.pazy.io/blogs/outsource-ap-guide-india) and [Tally Solutions](https://tallysolutions.com/accounting/the-roi-of-accounts-payable-automation-calculating-the-cost-of-a-manual-invoice/). They cover different services and units. Open **What this run cost** for the run’s measured spend and estimated margin.

---

Built by **DestructiblesYC** at ContextCon 05, BITS Pilani, on 22 Nov 2026. The [film](#watch-the-film) shows what it does in just over a minute. The [first launch video](https://github.com/user-attachments/assets/a1d209f6-e6ce-4db6-ba85-edde84dfbb30) shows the original interface from November ([MP4 copy](docs/media/settlebot-launch.mp4)).

[Hackathon release](https://github.com/INV777/Settlebot/releases/tag/Hackathon) · [Project notes](docs/project-notes.md) · [Architecture](docs/how-it-works.md) · [Generate the graphics](docs/readme/make_assets.py) and [the film poster](docs/readme/make_film_poster.py)
