# GST credit

[All checks](README.md)

You can take GST credit on a purchase only once your supplier has reported it. The portal tells you what was reported in GSTR-2B. This check compares that with your purchase register and says, in rupees, what is safe to claim, what is at risk and which vendor to chase.

![GST credit check on the invented samples](gstr2b.png)

```bash
python main.py check gstr2b --sample --details
python main.py check gstr2b --gstr2b GSTR2B_112026.xlsx --register purchase_register.csv
```

The GSTR-2B can be the portal's Excel or JSON download. The register needs vendor, GSTIN, invoice number and date, taxable value, IGST, CGST and SGST. Document type, reverse charge and the unpaid amount are optional and make it stricter.

## What each result means

| Result | Meaning | What to do |
| --- | --- | --- |
| **Safe to claim** | Same GSTIN, number and tax in both, shown as available, in time | Claim it |
| **Not in GSTR-2B** | The supplier hasn't reported it, or it was rejected or kept pending on the portal (IMS) | Look in IMS, then chase them. A message is ready to copy |
| **Tax differs** | The two papers show different tax | Claim what both show under the same head (IGST, CGST or SGST). Get the rest corrected |
| **Not available** | The portal says this credit can't be taken | Don't claim it |
| **Unpaid too long** | The bill is unpaid more than 180 days after its date | Pay it, or give back the credit on the unpaid part |
| **Too late** | Past 30 November after the invoice's financial year | Don't claim it |
| **Credit note missed** | A credit note is in GSTR-2B and not in your books | Reduce your credit |
| **Entered twice** | One invoice is in your register twice | Remove one |
| **Confirm the match** | Probably the same invoice, under another number or GSTIN | Compare the paper invoice |
| **Another year** | The number agrees, but the dates are in different financial years | Compare the paper invoice. Suppliers may reuse a number each year |
| **Amended** | The supplier changed an invoice from an earlier month | If you already took credit on the first version, claim only the change |
| **Not marked** | GSTR-2B doesn't say whether the credit is available | Look on the portal before you claim |
| **Another month** | Dated in a month this GSTR-2B doesn't cover | Look in that month's file |
| **Not in your books** | A supplier reported it, and you haven't booked it | Find the bill, or reject it on the portal |
| **Reverse charge** | You pay the tax yourself first, common for freight | Pay it, then take the credit |

"Safe" is the lower of the two papers' tax under each head, within ₹1 an invoice, less credit notes. If credit notes couldn't be read, the summary says so. Safe, at risk and confirm-first add up to all the GST credit in your register, reverse charge aside.

## The rules behind it

They are in [`rules/gstr2b.yaml`](../../rules/gstr2b.yaml), read on 25 December 2026: section 16(2)(aa) and rule 36(4) (no credit without GSTR-2B), section 16(4) (30 November), and section 16(2) with rule 37 (180 days, not for reverse charge). If you file the annual return before 30 November, the last day is the day you file it. The check can't know that.

## Limits

- It can't see whether a supplier paid the tax. If they haven't filed GSTR-3B by 30 September after the year ends, the credit has to be given back by 30 November (rule 37A).
- It doesn't know which purchases carry no credit at all, such as food or most cars (section 17(5)).
- It can't see whether the goods or services reached you, or whether they were for taxable business (sections 16(2)(b) and 17).
- It reads the B2B, B2BA and B2B-CDNR sheets. If any other sheet has entries, such as imports or rejected invoices, it says so.
- The samples copy the portal's column names and positions. Nobody has tried it on a real download yet, so check the first one by hand.
