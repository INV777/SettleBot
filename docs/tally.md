# Send a run to Tally

[Back to the README](../README.md)

A run's posted entries can go into TallyPrime as a file, so nobody types them again. Open a finished run in the console and choose **Send to Tally**, or use the terminal:

```bash
python main.py report --run-id oct-2026-run1 --tally october.xml
```

![The Send to Tally window](screenshots/tally.png)

The window shows every entry before you download: the date, the voucher, which ledger is debited, which is credited, and the amount. Below it are the ledgers Tally must already have, and the lines that were left out, with the reason.

## What goes in

| In SettleBot | In Tally |
| --- | --- |
| A verified invoice, posted | A **Journal**: the expense ledger against the vendor, with the bill number as a new reference |
| A verified bank line, posted | A **Payment**: the expense ledger against the bank |
| A released duplicate, posted | The same, under the payee and account it was posted to |
| A held, rejected or unverified line | Nothing. It is listed as left out |
| A bill someone refused to pay, or whose vendor a re-check put on hold | Nothing, so nobody pays it from Tally. A bill comes back when the hold is cleared |
| A line another run posted, or the same invoice in a later file | Nothing. It is in the first run's file |
| A payment SettleBot made | Nothing. Every payment today is simulated or in Razorpay test mode |

**Every voucher goes in as optional.** Tally keeps an optional voucher out of the books until someone opens it and makes it regular (Ctrl+L). So an accountant sees each entry, adds the GST and TDS split, which SettleBot doesn't have, and then accepts it.

A run on sample data can be downloaded too, to try it out. Each of its entries starts with "SAMPLE DATA, NOT A REAL ENTRY", and so does the file name.

## Import it

1. In `config.yaml`, under `tally`, name your bank ledger as it is in Tally. If an expense account or vendor has another name there, add it under `ledgers`.
2. In TallyPrime, press Alt+O, choose **Transactions**, and pick the file. Take the backup it offers.
3. Look at the vouchers in the Day Book, and make each one regular when it is right.

Tally refuses a voucher whose ledger it can't find. The window lists the names to check first.

Each voucher keeps the same ID however often you download the file. Tally uses it to recognise one it already has: see "Overwrite voucher when a voucher with same GUID exists" in [Tally's import help](https://help.tallysolutions.com/import-data-faq). Import a file once all the same.

## Limits

- **Not yet imported into a real TallyPrime.** The layout follows Tally's published samples ([sample XML](https://help.tallysolutions.com/sample-xml), [case study](https://help.tallysolutions.com/developer-reference/case-studies/case-study-1)), and the tests check that each voucher balances. Try the first file on a copy of your company.
- GST and TDS are not split out.
- A bill and the bank line that paid it are two entries, and both go to the expense. If a run holds both, set the bank line's debit to the vendor in Tally, or the expense counts twice.
- A file you already imported doesn't change when a bill is refused later. Delete that voucher in Tally.
- An entry whose date can't be read is left out and listed.
