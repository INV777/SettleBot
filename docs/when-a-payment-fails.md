# When a payment fails

[Back to the README](../README.md) · [How exactly-once payment works](how-it-works.md#crash-recovery)

A payment run (`run --pay`, or **Pay approved invoices** in the console) goes through the approved invoices one by one. If one fails, the others are still paid. The failed one stays open, and the page and the terminal say why.

| What happened | What SettleBot says | What to do |
| --- | --- | --- |
| The provider refused this order (HTTP 400, such as "Amount exceeds maximum amount allowed") | **Not paid**, refused by the provider, with its reason | Fix the cause with the provider, then **Try again** |
| No answer, an error on the provider's side, or an answer that can't be read | **Paying**, not confirmed. An order may or may not exist | **Try again**. SettleBot looks for the order by its receipt first and places a new one only if there is none |
| The provider has an order with this receipt for another amount or currency | **Paying**, not confirmed, with both amounts | Look at that order in the provider's dashboard. SettleBot does not record it as the payment and does not place another |
| Three invoices in a row without a usable answer | The rest are "not tried" | The provider is probably down or the key is wrong. Run the payment again later |

A refusal is about one invoice, so refusals never stop the batch, however many there are.

`run --pay` ends with exit code 6 when anything was refused, not confirmed or not tried, so a scheduler can alert. Repeating the same command tries those again. Every call to the provider, failed ones included, is in the cost ledger (`cost_ledger.jsonl` and **What this run cost**), and `report.json` has the reason in the line's `payment.problem`.
