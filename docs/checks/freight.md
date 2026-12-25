# Freight bills

[All checks](README.md)

Transporters bill by the trip, and the mistakes are small and many: a rate that ended last month, a weight nobody loaded, two days of detention that became four, a trip billed again in the next bill. This check puts each billed trip next to your rate card, the lorry receipt and the proof of delivery.

![Freight bills check on the invented samples](freight.png)

```bash
python main.py check freight --sample --details
python main.py check freight --bills bills.csv --rates rate_card.csv --trips lorry_receipts.csv --pods deliveries.csv --earlier earlier_bills.csv
```

## What it looks at

| Paper | Question | When it doesn't fit |
| --- | --- | --- |
| Earlier lines and bills | Was this trip already billed? | **Billed twice**, the whole line |
| Lorry receipt | Is it our trip, this transporter, this vehicle? | Waits for papers |
| Proof of delivery | Did it arrive, all of it, with no remark? | Waits for papers |
| Rate card | What rate was agreed on the day it was loaded? | **Wrong rate**: the difference |
| Lorry receipt and rate card | What weight should be charged: the loaded weight, or the agreed minimum? | **Wrong weight**: the difference |
| Delivery dates and rate card | How many days did the truck wait, less the free ones? | **Detention not earned**: the difference |
| The bill itself | Do weight, rate and the parts add up? Is every charge on the rate card? | **Wrong arithmetic**, **Charge not agreed** |

Example from the samples: Namuna Roadlines bills 21,400 kg at ₹4,150 a tonne, ₹88,810. The lorry receipt says 19,850 kg, so the papers support ₹82,377.50, and ₹6,432.50 is billed too much.

If GST was billed on the extra amount, its share is counted too. A bill that is lower than agreed is noted, never queried. For each transporter with something to fix, there is a message to copy.

## What it assumes

- Freight is charged on the **loaded** weight. If your contract pays on the delivered weight, this check is not right for you yet.
- A day of waiting is a change of date between "reached" and "unloaded". Reached on the 2nd and unloaded on the 5th is three days.
- LR numbers run per transporter. `LR-050236`, `L.R. No. 50236` and `50236` from one transporter are the same trip. The same number under an almost identical name (Namuna Roadline, Namuna Roadlines) waits for you to say.
- Weights within 0.5% are not queried, except above an agreed minimum, which no weighbridge measures. What the allowances let through is added up under "What this did not check". The 0.5%, a ₹1 allowance for rounding on each amount, and the list of cities with two names are in [`rules/freight.yaml`](../../rules/freight.yaml). They are our starting values, not a rule of law. Set your own.
- GST that is shown but not in the total is GST you pay yourself (reverse charge). It is noted and left out of the sums.
- If the total is less than its parts, something was taken off. A discount can settle a rate that is too high, and an advance or TDS can't, so the line waits when that decides it.
- "Matches" means the four papers agree. The bill still needs your usual approval.

## What waits instead of being called wrong

A weight of 0, weights or amounts hundreds of times apart (tonnes typed under a heading in kilograms), more delivered than loaded, a delivery dated before the lorry receipt or in the future, and a total that no column explains. These are usually slips in a file, so no amount is claimed from the transporter.

A minimum weight with no unit in its heading stops the check, and so does a workbook with bills on two sheets.

## Limits

The rate card can hold one agreed amount for other charges (`Other charges`, `Loading charges` or `Unloading charges`) and a `Minimum charge`. A fuel surcharge isn't worked out: it shows as too much until you agree it. Columns with other headings are not read. If the rate card has no `Valid to`, or the delivery file no `Remarks`, the result says so.

It doesn't check the goods, e-way bills or the GST rate, and it can't tell whether the rate card is the one both sides signed. A billed trip that never went into your lorry receipts waits: it is never priced from the bill alone.
