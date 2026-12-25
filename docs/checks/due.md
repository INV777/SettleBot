# What to pay this week

[All checks](README.md)

A payment list sorted by bill date hides the dates that cost money. A micro or small enterprise has to be paid by a day the law sets. After that you owe it interest at three times the RBI's bank rate, and a late bill still unpaid on 31 March is not an expense for that year. This check puts those bills first, then your own terms, and shows how far your cash goes.

![What to pay this week on the invented samples](due.png)

```bash
python main.py check due --sample --details
python main.py check due --bills open_bills.csv --vendors vendor_terms.csv --cash cash.csv
```

## How the last day is set

| Vendor | Last day to pay |
| --- | --- |
| Micro or small, no written agreement | 15 days after you accepted the goods or service |
| Micro or small, agreed in writing | The agreed day, and never more than 45 days after acceptance |
| Micro or small **trader** | Your own terms. The Ministry of MSME says the 45-day rule doesn't cover traders |
| Medium, or not registered | Your own terms, or 30 days if none are recorded |
| Size not recorded, or "not registered" with a Udyam number | The legal date, marked **Ask first** |

A vendor that makes things or gives a service as well as trading counts as covered. A medium vendor that was small keeps its earlier benefits for three years after it grew, so the check says to ask when that was. A vendor listed twice gets the row that asks for the money soonest.

The last row is on purpose. If a missing answer counted as "not small", the check would hide the deadline it is there to show.

Example from the samples: Kalpit Transport Co, a micro enterprise, agreed to 60 days. The law stops at 45, so its ₹2,12,400 bill was due on 30 November. By 21 December it has earned about ₹2,265 of interest.

## Interest

Each late day is charged at three times that day's bank rate, over 365, and the interest is added to the amount once a month. The bank rate has risen twice lately (to 5.75% on 7 October and 6.25% on 4 December 2026), so [`rules/due.yaml`](../../rules/due.yaml) keeps the dates. Add a line each time the RBI changes it. A day before the oldest line is not priced, and the check says so.

## Cash

With a cash file (today's balance first, then what you expect), it spends this week's money in order: past the legal date, legal date this week, vendors to ask, then your own terms. Nothing goes to your own terms while a legal date can't be met. It says which bills the money doesn't reach, and when it arrives after a legal date. A week runs to Sunday.

## What is not counted

A bill whose status says held, disputed, rejected or "do not pay" is kept apart as **On hold**. One that says paid or cancelled, or that repeats another row, is **Not counted**. A date that hasn't come yet is an error to correct. Each stays on the page with its reason.

## The rules behind it

MSMED Act, 2006, sections 2(b), 15, 16 and 23; Income-tax Act, 2025, section 37(2)(g), which was section 43B(h); and the Ministry of MSME's memorandum of 28 June 2024 on traders; and its notification S.O. 4926(E) on enterprises that grow. Each has its link in the rules file, read on 25 December 2026. The 2026 amendments to the MSMED Act left these days and the interest as they were.

## Limits

- Amounts are what your file says is still unpaid. Interest on a part you already paid late isn't counted, and credit notes have to be taken off by hand. TDS isn't taken off here.
- A dispute stops the clock only if you object in writing within 15 days of delivery. The check can't see that. Mark such a bill "On hold", and it is kept apart.
- It doesn't check that a Udyam number is real.
