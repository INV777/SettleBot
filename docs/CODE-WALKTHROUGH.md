# Follow a payment check through SettleBot

Run `python -m settlebot.portal` from the repository root. Open [the local site](http://127.0.0.1:8080/) and run the invoice sample. Use only fictional data in this simulation. The portal uses recorded responses and simulated settlement.

## From a click to a workspace

1. [The homepage](../site/index.html) sends the sample through [try.js](../site/assets/try.js). The [challenge](../site/challenge.html) is a separate browser exercise. Its power switch illustrates a failure without interrupting the server.
2. [server.py](../settlebot/portal/server.py) creates the site, serves the pages and routes guest and team requests. [accounts.py](../settlebot/portal/accounts.py) handles passwords, organisation membership, invitations and sessions. Use [admin.py](../settlebot/portal/admin.py) for operator tasks.
3. [gateway.py](../settlebot/portal/gateway.py) limits request size and rate, checks browser origin, admits specific console routes and derives access from the session. A guest gets a signed browser identifier. Team members share an organisation. The gateway applies role checks to writes.
4. [spaces.py](../settlebot/portal/spaces.py) selects the engine and storage directory for that identity, controls concurrent work and retires inactive guest data. The accounts database and workspace files have different lifetimes. Back up both as one recovery point.

## From a file to a decision

- [The console](../settlebot/web/app.py) accepts a sample or a reviewed upload. [importer.py](../settlebot/importer.py) checks the input and proposes column mappings. Review those mappings before submitting.
- [workers.py](../settlebot/web/workers.py) runs the checks in the selected space. Follow [runner.py](../settlebot/runner.py) for orchestration, [normalize.py](../settlebot/normalize.py) for descriptor cleanup and [entities.py](../settlebot/entities.py) for evidence matching.
- [same_invoice.py](../settlebot/same_invoice.py) groups possible repeats. [approvals.py](../settlebot/approvals.py) handles decisions and [rechecks.py](../settlebot/rechecks.py) handles changed evidence. A second team member can review an eligible invoice. A new batch in that team still has to respect existing payments.
- [report.py](../settlebot/report.py) prepares results. Test exports with sample data first. Exported files leave the workspace access controls.

## Reproduce the checks

| Command from the repository root | What to inspect |
| --- | --- |
| `python -m pytest -q tests/test_portal.py` | Session boundaries, roles, team state and exports. See [deployment](../deploy/DEPLOY.md) for the isolated PostgreSQL variant. |
| `python scripts/check_website.py --channel chrome` | Local browser journey using Playwright with Chrome installed. |
| `python scripts/eval.py` | Every labelled decision, including unsafe answers. |
| `python scripts/kill_test.py --rounds 10` | Process interruption during checks. |
| `python scripts/kill_test.py --rounds 10 --pay` | Process interruption during simulated settlement. |

## Before hosting

Start with [the deployment guide](../deploy/DEPLOY.md). The hosted configuration uses PostgreSQL and persistent local workspace files on one host. Keep the existing console separate. Its storage and credentials are independent. Test restore, origin and proxy settings in a private environment. A second account alone cannot prove a different human approved a payment. Real payments and identity verification require separate controls.
