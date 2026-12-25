# Security

SettleBot decides which invoices may be paid, so a hole in it costs money. This page says what it defends against, what it doesn't, and how to report a problem.

## Report a problem

Use **Report a vulnerability** on the repository's [Security tab](https://github.com/INV777/SettleBot/security). If the button isn't there, open an issue that asks for a private contact and leave the details out. Then say what you did, what happened, and which version you used. Use invented vendors and bank details in examples.

## What is worth protecting

| | Where it is |
| --- | --- |
| The decision to pay, and paying once | `approvals` and `payments` in the state file |
| Bank details and the vendor master | `vendor_master` in the config, the state file, `console_data/uploads/` |
| API keys | `.env`, never in Git |
| The record of who approved what | the state file |

## Who might attack it, and what stops them

| Attacker | Tries to | What stops them |
| --- | --- | --- |
| Someone sending invoices | Get a changed bank account, a copied invoice or a lookalike name paid | Checks against the vendor master, duplicate holds and lookalike holds. A held invoice never gets a payment action ([how a line is decided](docs/how-it-works.md#how-a-line-is-decided)) |
| Someone sending invoices | Put instructions or code in a description | Text is escaped on the page and stored as text in Excel files. A model only proposes; code checks every proposal against the stored source |
| A web page open in the same browser | Send requests to the console, or read it by pointing its own domain at your computer | The console refuses changes that come from another page, and names it doesn't know (`settlebot/web/guard.py`) |
| A web page that frames the console | Trick you into clicking **Approve** | The console can't be framed |
| A crash, a double click, two workers | Pay twice | One receipt per invoice, a lookup before every retry, one worker per run ([crash recovery](docs/how-it-works.md#crash-recovery)) |
| A visitor to the public demo | Spend money or see another visitor's file | The demo has no keys and simulated payments. A run from a file opens only in the browser that sent it |

## What it does not protect against

- **People who can reach the console, unless sign-in is set up.** They can approve under any name. Keep it on your own computer (the default address, 127.0.0.1).
- **People who can write to the state file, the config or the vendor master.** Limit who can log in to that computer.
- **A real vendor whose records were changed for you.** If someone edits a bank account in the vendor master, invoices to that account match it.
- **Traffic on the network.** The console speaks plain HTTP. Put it behind a proxy with HTTPS if anyone opens it from another computer, and list its name in `console.allowed_hosts`.

Payments run against a simulator or Razorpay test mode only. Live keys are refused.

## The console's web defences

- **Names.** Only addresses (127.0.0.1, 192.168.1.5), names without a dot (localhost, accounts-pc) and names in `console.allowed_hosts` are answered. Anything else gets 421.
- **Other pages.** A request that changes something is refused with 403 when the browser says it comes from another page (`Sec-Fetch-Site`, or `Origin` in older browsers). Scripts and `curl` send neither and work as before.
- **Headers.** The page may load scripts, styles and data only from the console itself. Answers with run data are never cached.
- **/api/docs** loads its viewer from a public CDN, one fixed version, checked by its hash.
