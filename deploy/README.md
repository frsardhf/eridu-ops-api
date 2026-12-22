# Deployment

One-shot installer for the Eridu Ops API services on a fresh Ubuntu 24.04 VPS.

## Quick start

DNS first: add an A record `api.eriduops.com` → VPS IP in Cloudflare (DNS only, grey cloud).

Then on the VPS as root:

```bash
curl -fsSL https://raw.githubusercontent.com/frsardhf/eridu-ops-api/master/deploy/setup.sh | bash
```

Takes ~5 minutes (apt install ~2 min, pip install ~2 min, icon fetch ~1 min).

## Environment overrides

```bash
DOMAIN=api.example.com EMAIL=you@example.com bash setup.sh
```

## What gets installed

| Component | Location |
|---|---|
| Code | `/opt/eridu-ops-api` (owned by `eridu` user) |
| Python venv | `/opt/eridu-ops-api/services/inventory_parser/.venv` |
| Systemd unit | `/etc/systemd/system/eridu-parser.service` |
| Bond100 venv | `/opt/eridu-ops-api/services/bond100/.venv` |
| Bond100 cache | `/opt/eridu-ops-api/var/bond100.sqlite` (regenerable cache — survives `git pull`) |
| Feedback venv | `/opt/eridu-ops-api/services/feedback/.venv` |
| Feedback database | `/opt/eridu-ops-api/var/feedback.sqlite` (durable primary data; survives `git pull`) |
| Systemd units | `eridu-parser.service`, `eridu-bond100.service`, `eridu-feedback.service`, `eridu-bond100-sync.{service,timer}`, `eridu-bond100-sweep.{service,timer}` |
| Nginx site | `/etc/nginx/sites-available/eridu-api` |
| SSL cert | `/etc/letsencrypt/live/<DOMAIN>/` (auto-renews via certbot timer) |

Three independent services behind one nginx:
- **Parser** — gunicorn `127.0.0.1:5001`, 3 workers, rate-limited 5 req/min/IP on `/inventory/parse`.
- **Bond100** — gunicorn `127.0.0.1:5002`, 2 workers. Hall reads are limited to 2 req/s/IP. Hall submissions trigger a rate-limited arona `/refresh`.
- **Feedback** — gunicorn `127.0.0.1:5003`, 1 worker. Anonymous submissions accept a burst of 3 per IP, then replenish at 1/minute, and write to a dedicated durable database. Feedback has no public read route.

## Bond 100 Hall (bridge model)

arona.icu is the single source of truth. The service makes one daily call to
arona's `rank_by_max_favor_user_info` endpoint, aggregates the five global
servers into a wall summary + per-student entries, and caches both as JSON blobs
in `bond100_meta`. The SQLite file is therefore a **regenerable cache**, not
primary data — a re-sync rebuilds it from scratch.

### Set the API token (required for sync + submissions)

The token is `'<email>:<token>'` from arona. It binds to the **first IP that
calls arona**, so it must live on the VPS only and the first call must originate
here — never from a laptop:

```bash
echo 'ARONA_TOKEN=<email>:<token>' >> /opt/eridu-ops-api/.env
```

### Seed + schedule the wall

```bash
# First run seeds the wall AND binds the token to this VPS's static IP.
systemctl start eridu-bond100-sync.service
journalctl -u eridu-bond100-sync.service -n 20      # expect: published: total=... students=...
# The timer (installed by setup.sh) then refreshes daily.
systemctl list-timers eridu-bond100-sync.timer
```

Local testing never needs the token: `python sync_arona.py --from-file <dump>`
replays a saved response with no network call.

### Bulk cutover and recovery

The only scheduled Hall job is `eridu-bond100-sync.timer` at **15:30 Asia/Jakarta**.
It sends one POST with `{}` and filters servers 5 through 9. Private student rows
use (region, account ID); public responses contain no IDs for player accounts.
A rename updates the display name but not a student's membership date. On the
first migration from rank rows only, dates are compared by region and name.
The wall-wide snapshot date advances on every successful bulk publication.

For an existing VPS, back up SQLite first and check neither job is running.
Install both sync units and restrict the Hall cache to the service user:

```bash
cd /opt/eridu-ops-api
install -m 644 deploy/eridu-bond100-sync.{service,timer} /etc/systemd/system/
chmod 600 var/bond100.sqlite
systemctl daemon-reload
systemctl disable --now eridu-bond100-sweep.timer
systemctl enable --now eridu-bond100-sync.timer
TZ=Asia/Jakarta systemctl list-timers --all 'eridu-bond100-*'
```

The timer is persistent, so check the journal for a catch-up run before
starting another one manually. Every live attempt (even a dry run) counts.
The previous snapshot remains available on transport failure, invalid accounts,
missing regions, or a suspicious membership/coverage drop. The guard rejects
losses over 10% within any region (minimum allowance two memberships), or
over 10% of students (minimum allowance one). Investigate before retrying;
there is no automatic fallback to the expensive sweep.

```bash
cd /opt/eridu-ops-api/services/bond100
sudo -u eridu env BOND100_DB_PATH=/opt/eridu-ops-api/var/bond100.sqlite .venv/bin/python wall_store.py --verify
sudo -u eridu bash -c 'set -a; source /opt/eridu-ops-api/.env; BOND100_DB_PATH=/opt/eridu-ops-api/var/bond100.sqlite; set +a; .venv/bin/python sync_arona.py --dry-run'
```

### Manual /rank rollback only

If bulk data is suspect, stop the sync timer and check the budget first.
`systemctl start eridu-bond100-sweep.service` explicitly replaces the cache
using the full ranking (roughly one call per 50 memberships, plus recovery).
It forces past the local sweep gate. This loses private account identity until
the next bulk sync, so same-name players may merge. Do not schedule both jobs.
The retired tail algorithm cannot reliably track removals or renames. Its
cursor is cleared on bulk publication.

The recovery (both paths): arona's `/rank` 500s ("服务器内部错误") on pages holding
certain broken student records (same ids that 500 per-student, e.g. Rio Armed
10133); one bad record poisons its whole 50-record page. The fetch re-fetches a
poisoned page at size 5, then drills the bad chunk at size 1, losing only the
genuinely-broken record. It publishes only when everything is accounted for
(`fetched + lost == extension`), so a cut/partial fetch never regresses the wall.

Each published global sweep also replays a hypothetical scan of the last three
50-entry pages using that run's responses. The first complete, loss-free sweep
saves a private fingerprint baseline. Later runs report equipment ID coverage,
candidate additions and renames a tail scan would miss, and duplicate or
unresolved identities against the previous complete, loss-free sweep.

The replay also keeps a separate rolling roster in SQLite. It starts from the
last saved complete sweep, or seeds from the current sweep on a new database.
Each replay applies identifiable additions and renames from the sampled pages to
that roster. The full sweep is the reference for that replay only:

- `rolling_missed_additions` counts identifiable entries absent from the rolling
  roster. `rolling_stale_names` counts shared identities with different names.
- `rolling_removal_candidates` counts rolling identities absent from the full
  reference. A changed or missing equipment ID can also account for an absence.
  Unresolved rows with the same visible roster fingerprint are excluded from
  these absence counts.
- `rolling_runs`, `rolling_entries`, and `rolling_unresolved` describe the
  candidate roster and how many successful tail steps it has accumulated.

Each count describes the latest comparison. Incomplete or loss-bearing sweeps
skip the replay and preserve both baselines for the next complete run.

The journal's `tail shadow:` JSON line reports `actual_calls` (the full sweep's
request attempts), `quota_calls` (the ledger charge), `replay_calls` (the estimated
tail cost, including a page-one count probe and recovery in the sampled pages),
and `extra_calls` (zero). Replay runs only with a manually published global sweep.

### arona call budget (shared)

The bulk sync and submissions share the local 80-call ceiling over 20 hours.
The 10-call reserve applies to non-forced manual rank sweeps only.
Check current usage:

```bash
sudo -u eridu bash -c 'BOND100_DB_PATH=/opt/eridu-ops-api/var/bond100.sqlite python3 budget.py'
```

### Submissions ("add me")

`POST /bond100/submissions {serverRegion, friendCode}` triggers an arona
`/refresh` for that account, so it appears in the next sync. It's rate-limited in
three layers — nginx edge, a per-code 6h cooldown, and the shared daily budget
above (`/refresh` may use the full 80 ceiling; the ledger counts every call kind)
— and the friend code is never stored (only a salted hash for the cooldown).
Removal is handled on arona's side; the frontend links out to arona's guidelines.

## Anonymous feedback

`POST /feedback/submissions` accepts a category, message, page, locale, and a
hidden honeypot field. Nginx caps request bodies at 16 KB and rate-limits the
route. The independent Flask service validates a 2,000-character message limit
and stores no contact information or raw IP address.

Review and change statuses directly from the VPS CLI:

```bash
cd /opt/eridu-ops-api/services/feedback
sudo -u eridu bash -c 'FEEDBACK_DB_PATH=/opt/eridu-ops-api/var/feedback.sqlite .venv/bin/python cli.py list'
sudo -u eridu bash -c 'FEEDBACK_DB_PATH=/opt/eridu-ops-api/var/feedback.sqlite .venv/bin/python cli.py status 12 reviewed'
```

### Private browser review

`GET /feedback/admin` renders a read-only review page. Gunicorn binds only to
localhost, and nginx protects the public URL with Basic Auth. Create the
password file directly on the VPS:

```bash
apt install -y apache2-utils
htpasswd -c /etc/nginx/eridu-feedback.htpasswd frsardhf
chown root:www-data /etc/nginx/eridu-feedback.htpasswd
chmod 640 /etc/nginx/eridu-feedback.htpasswd
```

The `htpasswd` command prompts for the password, so it does not need to appear
in the shell command or repository. After installing and reloading the nginx
configuration, open `https://api.eriduops.com/feedback/admin`. The page is
read-only; use `cli.py status ID reviewed` or `archived` to change status.

#### Existing VPS one-time activation

This release adds a virtual environment and systemd unit and changes the nginx
site, so a normal `git pull` and service restart is not enough for the first
deployment:

```bash
cd /opt/eridu-ops-api
git pull
chown -R eridu:eridu /opt/eridu-ops-api

sudo -u eridu bash -c 'cd /opt/eridu-ops-api/services/feedback && python3 -m venv .venv && source .venv/bin/activate && pip install --upgrade pip && pip install -r requirements.txt'
sudo -u eridu bash -c 'cd /opt/eridu-ops-api/services/feedback && FEEDBACK_DB_PATH=/opt/eridu-ops-api/var/feedback.sqlite .venv/bin/python db.py'

install -m 644 deploy/eridu-feedback.service /etc/systemd/system/eridu-feedback.service
systemctl daemon-reload
systemctl enable --now eridu-feedback

apt install -y apache2-utils
htpasswd -c /etc/nginx/eridu-feedback.htpasswd frsardhf
chown root:www-data /etc/nginx/eridu-feedback.htpasswd
chmod 640 /etc/nginx/eridu-feedback.htpasswd

install -m 644 deploy/eridu-api.nginx.conf /etc/nginx/sites-available/eridu-api
sed -i 's/__DOMAIN__/api.eriduops.com/g' /etc/nginx/sites-available/eridu-api
certbot --nginx -d api.eriduops.com --non-interactive --agree-tos -m frsardhafa@gmail.com --redirect
nginx -t
systemctl reload nginx
curl https://api.eriduops.com/feedback/health
```

Re-running Certbot matters because installing the repository nginx template
replaces the live file that already contains Certbot's HTTPS block.

### Backup

The Hall cache is regenerable, so its backup is optional. Feedback is not
regenerable and should be backed up. Both commands are WAL-safe:

```bash
sqlite3 /opt/eridu-ops-api/var/bond100.sqlite ".backup '/root/bond100-$(date +%F).sqlite'"
sqlite3 /opt/eridu-ops-api/var/feedback.sqlite ".backup '/root/feedback-$(date +%F).sqlite'"
```

## Update flow (after pushing new code)

```bash
ssh root@<vps-ip>
cd /opt/eridu-ops-api && git pull
chown -R eridu:eridu /opt/eridu-ops-api          # git pull as root leaves new files root-owned
systemctl restart eridu-parser eridu-bond100 eridu-feedback
```

The `chown` matters: a root-run `git pull` makes new files root-owned, which
breaks the `eridu`-user services and venv creation (`Permission denied` on
`.venv`). Always re-chown after pulling.

**If you re-install the nginx conf**, note `deploy/eridu-api.nginx.conf` is a bare
`listen 80;` template — overwriting the live file wipes certbot's SSL (443) block,
so HTTPS goes down until you re-run certbot to re-inject it:

```bash
install -m 644 deploy/eridu-api.nginx.conf /etc/nginx/sites-available/eridu-api
sed -i 's/__DOMAIN__/api.eriduops.com/g' /etc/nginx/sites-available/eridu-api
certbot --nginx -d api.eriduops.com --non-interactive --agree-tos -m frsardhafa@gmail.com --redirect
```

(Re-running `setup.sh` avoids this — it runs certbot right after installing the conf.)

If the parser's `requirements.txt` changed:

```bash
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/inventory_parser && source .venv/bin/activate && pip install -r requirements.txt"
systemctl restart eridu-parser
```

If the bond100 service's `requirements.txt` changed (separate venv):

```bash
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/bond100 && source .venv/bin/activate && pip install -r requirements.txt"
systemctl restart eridu-bond100
```

If the feedback service's `requirements.txt` changed (separate venv):

```bash
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/feedback && source .venv/bin/activate && pip install -r requirements.txt"
systemctl restart eridu-feedback
```

If new game items were added (re-fetch icon sprites — the matcher reads them directly, no rebuild step):

```bash
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/inventory_parser && source .venv/bin/activate && python download_icons.py"
systemctl restart eridu-parser
```

One-time after the CLIP→template-matching migration, reclaim ~2 GB on the VPS (torch/transformers are no longer in `requirements.txt` but stay installed until removed):

```bash
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/inventory_parser && source .venv/bin/activate && pip uninstall -y torch transformers tokenizers safetensors huggingface-hub && rm -f cache/icon_embeddings_*"
sudo -u eridu rm -rf ~eridu/.cache/huggingface
```

## Logs

```bash
journalctl -u eridu-parser -f          # live (parser)
journalctl -u eridu-bond100 -f         # live (bond100)
journalctl -u eridu-feedback -f        # live (feedback)
journalctl -u eridu-parser -n 100      # last 100 lines
```

## Health check

```bash
systemctl status eridu-parser
systemctl status eridu-bond100 eridu-feedback
curl https://api.eriduops.com/feedback/health
curl -X POST https://api.eriduops.com/inventory/parse \
  -F image=@screenshot.png -F inventoryType=items
free -h    # confirm RAM headroom
```

## Migration to a different VPS provider

The parser is stateless and the Bond100 database is regenerable. The feedback
database is durable and must be copied to the new VPS.

1. Back up `/opt/eridu-ops-api/var/feedback.sqlite` with the command above and copy the backup off the old VPS.
2. Provision the new VPS and run `setup.sh`.
3. Stop `eridu-feedback`, replace the newly-created empty `var/feedback.sqlite` with the backup, set ownership to `eridu:eridu`, then restart the service.
4. Add `ARONA_TOKEN` to `/opt/eridu-ops-api/.env`, then seed:
   `systemctl start eridu-bond100-sync.service` (the first call binds the token
   to the new IP). If the token is locked to the old IP, ask arona to rebind it.
5. Update the Cloudflare A record to the new IP.
6. Confirm the API and feedback review CLI work on the new VPS.
7. Cancel the old VPS subscription only after the feedback backup is verified.
