# Run SettleBot on your own machine

## What is ready for review

This build serves the homepage, guest checks, documentation, sign-in and team workspace on one origin. It has no dependency on the old demo host. Running it locally leaves the existing public site unchanged.

Keep test information separate from customer information. The portal uses fictional vendors, recorded lookups and simulated settlement. Invitation and password links are shared manually, because the server sends no email. People can enter an email address without proving they control it.

### Before a public switch

1. Confirm the hostname and a server you control. Verify that you can use the media listed in [site/ASSETS.md](../site/ASSETS.md) on the public site.
2. Decide on the sign-up policy, identity verification and retention of team files. Accept or change the [account recovery](#account-recovery) rules. Review permissions, storage limits and resource use under load before accepting customer data.
3. Go through the [release checks](#release-checks), including a full encrypted backup and restore rehearsal on a separate instance.
4. Check HTTPS, cookie settings, the tour, guest isolation, an invitation and a report on the target server. Keep the current host available for rollback.
5. At the agreed cutover, switch the domain, test again and update the public links. Retire the old service only after the replacement has been accepted and any required data is safe.

SettleBot runs as three containers on one machine.

| Service | Purpose | Reachable from |
| --- | --- | --- |
| `proxy` | Caddy web server and HTTPS | The addresses you choose |
| `app` | SettleBot portal and workers | The proxy only |
| `db` | PostgreSQL 17 directory | The app only |

The app has no route to the internet. This portal uses fictional or recorded data and simulated settlement. No accounts are created for you.

Keep exactly one `app` container. Workspace locks live inside that process.

## Local preview on Windows

You need Docker Desktop with Linux containers. Open PowerShell in the repository root and use the same window for every step.

### 1. Create private settings

This writes a random database password to a new file in your temp folder.

```powershell
$previewId = [guid]::NewGuid().ToString('N').Substring(0, 8)
$project = "settlebot-preview-$previewId"
$envFile = Join-Path $env:TEMP "$project.env"

$bytes = New-Object byte[] 32
$rng = [Security.Cryptography.RandomNumberGenerator]::Create()
$rng.GetBytes($bytes)
$rng.Dispose()
$password = -join ($bytes | ForEach-Object { $_.ToString('x2') })

@(
  "POSTGRES_PASSWORD=$password"
  'PUBLIC_ORIGIN=http://127.0.0.1:8788'
  'SITE_ADDRESS=:80'
  'HTTP_BIND=127.0.0.1:8788'
  'HTTPS_BIND=127.0.0.1:8789'
  'ALLOW_SIGNUP=1'
  "SETTLEBOT_TAG=$previewId"
) | Set-Content -Path $envFile -Encoding ascii
Remove-Variable password, bytes

$compose = @('compose', '-p', $project, '--env-file', $envFile)
```

The unique project name gives this preview its own containers, networks and volumes.

### 2. Start it

```powershell
docker @compose config --quiet
docker @compose up --build --detach --wait
docker @compose ps
```

All three services should show as healthy. Keep `--quiet` on the config command because the full output includes the database password.

### 3. Check it

```powershell
Invoke-RestMethod http://127.0.0.1:8788/healthz
curl.exe -s -o NUL -w "%{http_code}`n" -H "Host: wrong.example" http://127.0.0.1:8788/healthz
docker @compose exec app id
```

The first command should report `ok` as true. The second should print `400`. The third should show user 10001.

Open `http://127.0.0.1:8788` in a browser and create a workspace with fictional details. Use that exact address. `localhost` is a different host and will be refused.

To confirm that data survives a restart, run these commands and sign in again.

```powershell
docker @compose down
docker @compose up --detach --wait
```

If something fails, read the logs.

```powershell
docker @compose logs --tail 100 app proxy db
```

If port 8788 is busy, choose another port in both `PUBLIC_ORIGIN` and `HTTP_BIND`. If port 8789 is busy, change `HTTPS_BIND`.

### 4. Remove the preview

This permanently deletes the data in this preview project.

```powershell
docker @compose down --volumes
docker image rm "settlebot-portal:$previewId"
Remove-Item $envFile
```

## Hosted site on Linux

### Before you start

- Install Docker Engine with a current Compose plugin, plus `age`, `openssl` and `curl`.
- Point your domain's DNS record at the server.
- Allow inbound TCP ports 80 and 443. Caddy needs them to obtain and renew certificates.
- Put the repository at `/opt/settlebot`.

Ports published by Docker can bypass host firewall tools such as `ufw`. Use your provider's network firewall as well.

### 1. Create private settings

Open a root shell with `sudo -i`. Replace the domain below and run this block once.

```bash
cd /opt/settlebot
umask 077
install -d -m 0700 /etc/settlebot
domain=settlebot.example.com
set -o noclobber
cat > /etc/settlebot/settlebot.env <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 32)
PUBLIC_ORIGIN=https://$domain
SITE_ADDRESS=$domain
HTTP_BIND=0.0.0.0:80
HTTPS_BIND=0.0.0.0:443
ALLOW_SIGNUP=0
EOF
set +o noclobber
```

Store a copy of this file in your password manager. PostgreSQL uses the password only when its volume is first created. A later edit to the file does not change the database password.

### 2. Start it

```bash
chmod 0644 deploy/Caddyfile
sb() { docker compose -p settlebot --env-file /etc/settlebot/settlebot.env "$@"; }
sb config --quiet
sb up --build --detach --wait
sb ps
curl --fail "https://$domain/healthz"
```

The first certificate may arrive shortly after the containers become healthy. If the last command fails, read `sb logs proxy` and check your DNS record and ports.

The `sb` helper and `domain` value last until you close the shell. Define them again in a new session.

### 3. Create the first workspace

Keep `ALLOW_SIGNUP=0`. From a private terminal on the server, replace the example email and workspace name and run the following command.

```bash
sb exec app python -m settlebot.portal.admin create-workspace owner@example.com "Fictional Traders"
```

This creates the workspace and its owner immediately. The command prints a one-use password link that expires after one hour. No email is sent. Confirm the recipient independently and give the full link only to the owner. Anyone holding it can claim that account. Keep it out of logs and shared screenshots.

The owner opens the link, sets a password and invites teammates from **Team**. If the link expires or is lost, issue a new one using the [account recovery command](#account-recovery). An existing active account keeps its workspace and password if you repeat the creation command.

Open the sign-in page in a private browser window to confirm that public workspace creation is still closed. The guest demo remains available.

## Account recovery

| Who is locked out | Who helps | How |
| --- | --- | --- |
| Analyst or viewer | The workspace owner | **Password link** beside their name on the Team page |
| Owner or reviewer | You, on the server | The command below |

```bash
sb exec app python -m settlebot.portal.admin password-link owner@example.com
```

It prints a link that works once, for one hour. Confirm who is asking through a channel you already trust, then share the link privately. Do not paste it into a ticket or a shared log. Using it ends every session that person had. Making and using a link both appear in the workspace's activity log.

Whoever opens a password link can act as that person. That is why an owner cannot make one for a reviewer: they could then give both approvals of a two-person decision. Confirm a reviewer's request with the reviewer, not with the workspace owner.

One gap remains. The server does not verify email addresses, so an owner could invite a second address of their own as a reviewer. The activity log shows each invitation and sign-in, but nothing blocks it. Keep settlement simulated until you have decided how to verify people.

After 20 attempts on one email in 15 minutes, further sign-ins for it are refused for up to 15 minutes. Someone can cause this on purpose. People who are already signed in are unaffected, and a password link still works.

## Encrypted backups

A complete backup needs both the database and the workspace volume. The volume holds each organization's ledger, its run files and the cookie key. `backup.sh` pauses the app, copies both, encrypts them with `age` and resumes the app. Visitors may see an error during the pause.

### Create the key

Run this on a separate trusted machine.

```bash
umask 077
age-keygen -o settlebot-backup.key
age-keygen -y settlebot-backup.key > backup-recipients.txt
```

Copy only `backup-recipients.txt` to `/etc/settlebot/` on the server. Keep `settlebot-backup.key` offline with a second safe copy. A lost key makes every backup unreadable.

### Run a backup

```bash
cd /opt/settlebot
install -d -m 0700 /var/backups/settlebot
bash deploy/backup.sh /etc/settlebot/backup-recipients.txt /var/backups/settlebot
```

For a nightly backup, save this as `/etc/cron.d/settlebot-backup`.

```text
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
15 2 * * * root cd /opt/settlebot && bash deploy/backup.sh /etc/settlebot/backup-recipients.txt /var/backups/settlebot
```

Copy each backup to another machine. The script never deletes old backups, so watch disk space and set your own retention. Backups leave out the env file and the HTTPS certificates. Caddy requests new certificates when needed.

The checksums find accidental damage. They do not prove who made a backup, so restore only files from storage you trust.

## Restore

`restore.sh` always creates a new project. It stops if the chosen name already has containers or volumes. Your original data stays in place.

### Rehearse offline first

This needs no Docker, network, keys or real data. It works on Windows and Linux.

```bash
python -m pytest -q tests/test_restore.py
```

It starts a site with an invented team, approves and settles a simulated payment, and stops during a second check. It archives the data folder, moves the original away and starts a new site on the extracted copy. Then it signs in, compares the report and the receipt, settles again to show that nothing is paid twice, and resumes the interrupted check.

The directory is a SQLite file in this rehearsal. `pg_dump`, `age`, the two shell scripts and the container volumes are not exercised, so it does not replace the next one.

### Rehearse on localhost

Use a root shell on a trusted Linux machine that has the repository and the private key. Use the same SettleBot version that made the backup.

```bash
cd /opt/settlebot
umask 077
install -d -m 0700 /etc/settlebot
set -o noclobber
cat > /etc/settlebot/restore.env <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 32)
PUBLIC_ORIGIN=http://127.0.0.1:8790
SITE_ADDRESS=:80
HTTP_BIND=127.0.0.1:8790
HTTPS_BIND=127.0.0.1:8791
ALLOW_SIGNUP=0
SETTLEBOT_TAG=restore
EOF
set +o noclobber

SETTLEBOT_PROJECT=settlebot-restored \
SETTLEBOT_ENV_FILE=/etc/settlebot/restore.env \
  bash deploy/restore.sh /path/to/settlebot-backup.key /path/to/backup.tar
```

The script checks and decrypts the whole backup before it creates anything. It then restores both parts and waits for a healthy app. Start the proxy when it finishes.

```bash
docker compose -p settlebot-restored --env-file /etc/settlebot/restore.env up --detach --wait
curl --fail http://127.0.0.1:8790/healthz
docker compose -p settlebot-restored --env-file /etc/settlebot/restore.env exec app python -m settlebot.portal.admin check
```

The last command reads every database and team folder and changes nothing. It should end with `No problems found.` It reports damaged files, runs whose lines are missing, payments without a receipt, and a database and workspace files that come from different backups. It prints counts and workspace IDs only, so you can keep its output with your release record. Run it on the live project before the backup as well, and compare the counts.

Sign in at `http://127.0.0.1:8790` and check the team, vendors and past runs. On a remote server, first open a tunnel from your computer with `ssh -L 8790:127.0.0.1:8790 your-server`.

The temporary folder needs room for the encrypted backup. Set `TMPDIR` to use a larger disk.

### The last full rehearsal

On 24 December 2026 this was done from start to finish with these scripts, `age` 1.4.0, PostgreSQL 17.12 and two separate projects on one laptop. All data was fictional and small, so expect longer times with real data.

| Step | Result |
| --- | --- |
| Backup while a check was running | 10 seconds. The check was cut off after 3 of 40 lines and the live site came back by itself |
| Wrong key, damaged file, name already in use | Each was refused before anything was created |
| Restore into a new project | 17 seconds, and a healthy site after 25 |
| Accounts, team, vendors, reports, CSV, evidence, activity log and a half-finished approval | Identical to the original |
| Resume the check that was cut off | Finished with the same results as a check that was never interrupted |
| Settle an invoice that was already paid | The saved receipt was found and nothing more was paid |
| `sign-out-everyone` on the copy | Restored sessions and an unused invitation stopped working. The original site was unaffected |
| Someone removed after the backup | Was back on the copy, as expected. Removing them again worked |

It has not been done on a rented server, or by copying the backup to a second machine.

### Move the live site to the restored copy

1. Stop the original with `docker compose -p settlebot --env-file /etc/settlebot/settlebot.env stop`. Its volumes remain.
2. In `restore.env`, set the hosted values for `PUBLIC_ORIGIN`, `SITE_ADDRESS`, `HTTP_BIND` and `HTTPS_BIND`. Keep its password.
3. Run `docker compose -p settlebot-restored --env-file /etc/settlebot/restore.env up --detach --wait`.
4. End the sessions and links that came back with the backup: `docker compose -p settlebot-restored --env-file /etc/settlebot/restore.env exec app python -m settlebot.portal.admin sign-out-everyone`. Everyone signs in again. People removed and passwords changed after the backup are also back as they were, so repeat those changes.
5. Check the site over HTTPS.
6. Set `SETTLEBOT_PROJECT=settlebot-restored` and `SETTLEBOT_ENV_FILE=/etc/settlebot/restore.env` for future backups, including the nightly job.

Keep the original volumes until you have checked the restored site and made a new backup.

## Updates

Make a backup first and record the current commit with `git rev-parse HEAD`. Then update the repository and run these commands with the project and env file you use now.

```bash
sb build --pull app
sb pull db proxy
sb up --detach --wait
```

If an update changes stored data, return to the recorded commit and restore the backup into a new project. Stay on PostgreSQL 17 unless you plan a database migration.

Missing tables are created at startup. Password links added one, `password_links`. Earlier versions ignore it, so going back to one needs no database change.

## Release checks

Run the first group on any machine. It needs no network, keys or Docker.

| Check | Command | Expected |
| --- | --- | --- |
| Tests | `python -m pytest -q` | Every test passes |
| Evaluation | `python scripts/eval.py` | No wrong or unsafe answer, and the badge agrees |
| Crash recovery | `python scripts/kill_test.py --rounds 10`, then again with `--pay` | Every round passes |
| Pages in a browser | `python scripts/check_website.py --channel chrome` | `All website checks passed.` |
| Lint and types | `python -m ruff check .` and `python -m ty check` | No findings |

The portal tests use SQLite by default. With Docker, run them on PostgreSQL as well, because the two databases lock differently. This starts an empty server that disappears when it stops.

```bash
docker run --detach --rm --name settlebot-pgtest -e POSTGRES_PASSWORD=test-only -p 127.0.0.1:55432:5432 postgres:17-alpine
SETTLEBOT_TEST_POSTGRES=postgresql+psycopg://postgres:test-only@127.0.0.1:55432/postgres python -m pytest -q tests/test_portal.py
docker stop settlebot-pgtest
```

Run the second group on a test server with the exact image you will release.

1. Run `sb config --quiet`, start the project and confirm that all three services are healthy.
2. Confirm the certificate. The session cookie should be `Secure`, `HttpOnly` and `SameSite=Lax`.
3. Send requests from two networks and confirm that a limit reached by one does not affect the other. This shows that the app sees visitor addresses and not the proxy's.
4. Open the homepage, a guest check, an invitation, a password link and a team approval in the browsers your team uses.
5. Run several checks, uploads and sign-ins at once, and watch memory and disk use. Compare with [what one machine carried](#what-one-machine-carried) and change the `mem_limit` lines in `compose.yaml` if your numbers differ. Password hashing alone can use about 256 MB.
6. Make an encrypted backup, restore it under a new project name and run `admin check` on both.
7. Record the commit, the image ID, the installed package versions (`sb exec app pip freeze`) and the output of each step.

## What one machine carried

Measured on 24 December 2026 with Docker Desktop on a Windows laptop, 8 processor threads and 3.8 GB of memory for Docker. Every visitor had a separate address and all data was fictional. A rented server will give different numbers, so repeat this on yours.

| Situation | What happened |
| --- | --- |
| One visitor | Pages and API calls answered in 3 to 8 ms |
| 120 people sign in at the same moment | All were answered, half within 5 seconds and the last after 8.4. Other pages usually took about 20 ms, with one pause of 5.6 seconds |
| 24 large files at the same moment | 8 were read. The other 16 were asked to try again after 10 seconds. A team page took 9 ms at the median and 4 seconds at worst |
| 6 awkward files from guests, which need over a minute each | Stopped after 20 seconds. A team's ordinary file took 0.6 seconds meanwhile |
| 100 guests in 15 seconds while two teams work | 90 guest checks and all 10 team checks finished. 10 guests found no free worker within 40 seconds |
| 12 teams start slow checks together | 6 started and 6 were asked to try again |
| One address keeps asking for new guest folders | Other visitors still get in. Team pages slowed to about 0.8 seconds while it lasted |

The app used 0.55 GB at most, including file cache, and 0.45 GB of its own. The database used about 0.1 GB. `compose.yaml` therefore allows the app 1.5 GB, the database 0.5 GB and the proxy 128 MB. The app's limit leaves room for three uploads that each reach their own 300 MB ceiling. Plan for a server with at least 4 GB of memory.

Before this test, one 200 KB workbook could hold up every page for over a minute, and one address could close the guest demo to everybody else in 25 seconds. Both are fixed and covered by tests.

## Good to know

- `sb down` keeps your data. Adding `--volumes` permanently deletes it.
- After a Caddyfile edit, run `sb up --detach --force-recreate proxy`.
- The application caps an import request at 2,000,000 bytes including the form fields. Caddy's separate 32 MB limit is an outer ceiling.
- Six checks can run at once. Guests can use four of those places, so two are always left for teams.
- New files and checks stop when the data volume has little free space, below 1 GB for guests and 256 MB for teams. Results and approvals still work. Watch disk space, because team runs are never deleted automatically.
- At most 400 guest folders exist at a time. Each is deleted about an hour after it was made. When all are taken, the oldest one that was never used makes room. A visitor who runs a check in each of 400 folders can still fill the demo for up to an hour. Teams are not affected.
- Uploaded files are read in a separate process that stops after 20 seconds or 300 MB. Guests share one place and teams share two.
- `constraints.txt` holds the exact Python packages in the image. The base images follow their version tags, so a rebuild picks up their security fixes. Rebuild and run the release checks when you take updates.
- Rate limits are kept in memory and start again when the app restarts.
- Anyone with Docker access on the server can read its data and settings. Limit that access to administrators.
- Shell scripts and the Caddyfile need LF line endings, including when edited on Windows.
