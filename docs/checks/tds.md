# TDS on contractors

[All checks](README.md)

Freight and labour bills need income tax deducted before you pay, unless an exception applies. Miss it, and you owe the tax yourself, with interest. This check says for each bill whether to deduct, how much and why. The same answer now shows on every payment waiting for approval in a run.

![TDS check on the invented samples](tds.png)

```bash
python main.py check tds --sample --details
python main.py check tds --bills bills.csv --vendors contractors.csv
```

Give it **every** bill of the tax year. The limit is per contractor per year, so a bill left out changes the answer. For bills already paid, fill in the TDS you deducted and it compares.

## How it decides

1. **Is it covered?** Transport and other contract work, booked on or after 1 April 2026. Rent, professional fees and goods have other rules, and the check says so.
2. **Is it a small transporter?** One who owns 10 or fewer goods carriages and has given you a declaration for **this** tax year, with a PAN, has nothing deducted. You still report the payment.
3. **Is it above the limits?** Nothing is deducted while each bill is ₹30,000 or less and the year's bills are ₹1,00,000 or less. The bill that takes the year above ₹1,00,000 carries the tax on the earlier ones as well.
4. **What rate?** 1% when the PAN belongs to a person or a Hindu undivided family, 2% for everyone else, 20% with no valid PAN. A lower-deduction certificate counts inside its dates and its limit.
5. **On what amount?** The value before GST when the bill shows it. Otherwise the whole bill.

Example from the samples: Chhota Tempo Service bills ₹24,500, ₹26,000, ₹27,500 and ₹28,000. The fourth takes the year to ₹1,06,000, so 1% of all of it, ₹1,060, comes off that bill.

It also lists when each month's tax has to reach the government: the 7th of the next month, and 30 April for March.

## Before you approve a payment

A payment waiting for approval, in the console and on the terminal's card, now starts its tax line with what to deduct and what the vendor should get. It uses the vendor's details in [`data/vendor_tax_details.json`](../../data/vendor_tax_details.json) (`vendor_tax_details` in `config.yaml`) and counts the vendor's earlier bills in the same run and tax year.

**Keep `billed_this_year_inr` and `without_tds_inr` in that file up to date.** SettleBot doesn't add a run's bills to them, so a second run starts from the old total and can miss the yearly limit. The line says which total it used.

**SettleBot still pays the full invoice.** The line says so. It is advice: it changes no approval, hold or amount, and if details are missing or broken it says it couldn't work out the TDS.

A JSON batch can give `taxable_inr`, the invoice's value before GST. Without it, the tax is worked out on the whole amount.

## The rules behind it

The Income-tax Act, 2025 replaced the 1961 Act on 1 April 2026. Section 194C is now section 393(1), Table Sl. No. 6(i); 194C(6) is section 393(4), Table Sl. No. 8; 206AA is section 397(2). Each rate and limit is in [`rules/tds.yaml`](../../rules/tds.yaml) with its page on incometaxindia.gov.in, read on 25 December 2026.

## Limits

- It assumes you have to deduct at all. Companies and firms do. Some small businesses run by one person or family don't.
- "Booked on" stands for the day the bill was credited or paid, whichever came first.
- Interest is shown as "about": 1% for each calendar month from the one the bill was booked in.
