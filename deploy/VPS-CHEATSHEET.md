# VPS Cheatsheet

```
ssh root@109.123.250.18
```

Three services behind one nginx (see [README.md](README.md)):

- **eridu-parser** — inventory screenshot parser (gunicorn `127.0.0.1:5001`)
- **eridu-bond100** — Bond 100 Hall API + daily bulk sync (gunicorn `127.0.0.1:5002`)
- **eridu-feedback** — anonymous submission API + private review page (gunicorn `127.0.0.1:5003`)

## Full reinstall / first-time setup

```bash
bash /opt/eridu-ops-api/deploy/setup.sh
```

## Service management

```bash
systemctl status  eridu-parser
systemctl restart eridu-parser                     # after parser code changes
systemctl status  eridu-bond100                    # the wall API (serves /bond100/*)
systemctl restart eridu-bond100                    # after bond100 SERVING code changes
systemctl status  eridu-feedback                   # submissions + private review page
systemctl restart eridu-feedback                   # after feedback service changes
TZ=Asia/Jakarta systemctl list-timers --all 'eridu-bond100-*' # sync only, 15:30 WIB
systemctl status eridu-bond100-sync.service
systemctl is-enabled eridu-bond100-sweep.timer # expect disabled
```

## Logs

```bash
journalctl -u eridu-parser -f
journalctl -u eridu-bond100 -f                             # wall API live
journalctl -u eridu-feedback -f                            # feedback API live
journalctl -u eridu-bond100-sync.service -n 20 --no-pager # daily bulk outcome
journalctl -u eridu-parser --since "1 hour ago"
```

## Code update (most common)

```bash
# Parser:
cd /opt/eridu-ops-api && git pull && systemctl restart eridu-parser

# Bond100 SERVING endpoints (app.py etc.):
cd /opt/eridu-ops-api && git pull && systemctl restart eridu-bond100

# Bond100 bulk logic (sync_arona.py / wall_store.py):
cd /opt/eridu-ops-api && git pull            # oneshot; next timer picks it up, no restart

# Feedback service:
cd /opt/eridu-ops-api && git pull && systemctl restart eridu-feedback

# Bond100 sync units changed:
cd /opt/eridu-ops-api
install -m 644 deploy/eridu-bond100-sync.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl disable --now eridu-bond100-sweep.timer
systemctl enable --now eridu-bond100-sync.timer
```

## Bond 100 bulk sync

`systemctl start eridu-bond100-sync.service` runs one validated bulk refresh.
Failed validation keeps the previous wall. Check quota first.

### Manual rank diagnostics and rollback only

Token: `ARONA_TOKEN=<email>:<token>` in `/opt/eridu-ops-api/.env` (VPS-only, binds to this IP).

All sweep commands **must run from the bond100 dir** — `.venv/bin/python` is a relative path, so running from `~` gives "Permission denied". `BOND100_DB_PATH` must be set too (it lives in the systemd unit, not `.env`).

```bash
cd /opt/eridu-ops-api/services/bond100

# Wrapper — swap FLAGS below:
sudo -u eridu bash -c 'set -a; source /opt/eridu-ops-api/.env; BOND100_DB_PATH=/opt/eridu-ops-api/var/bond100.sqlite; set +a; .venv/bin/python sweep_rank.py FLAGS'
```

| FLAGS | What it does |
|---|---|
| `--global --force` | Manual rollback only. Replaces bulk identities with name-based rank rows and can spend 73+ calls. |
| `--report --limit 60` | Read-only store coverage, stalest first. No arona calls. |
| `--diagnose-page N` | Drill poisoned page N (size 5 -> size 1) to pinpoint arona's broken record (~15 calls). Clean = `no chunk 500'd now`. |
| `--tail --dry-run --force` | DEBUG ONLY: preview the retired incremental; writes nothing. |

The retired tail needs a full rank baseline. It cannot operate on bulk rows.

Budget usage (read-only):

```bash
sudo -u eridu bash -c 'BOND100_DB_PATH=/opt/eridu-ops-api/var/bond100.sqlite .venv/bin/python budget.py'
```

## Bond 100 health / print

Served wall total — should equal arona.icu's 百绊 badge (minus 1 if a record is poisoned):

```bash
curl -s https://api.eriduops.com/bond100/summary \
  | python3 -c 'import sys,json;d=json.load(sys.stdin);print("total",d.get("total"),"students",len(d.get("students",[])))'
```

Check that the published projections match the private rows (no Arona calls):

```bash
cd /opt/eridu-ops-api/services/bond100
sudo -u eridu env BOND100_DB_PATH=/opt/eridu-ops-api/var/bond100.sqlite .venv/bin/python wall_store.py --verify
```

Same-name players are expected. Never dump private student rows into logs.

## Update when new game items drop (parser)

```bash
cd /opt/eridu-ops-api && git pull
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/inventory_parser && source .venv/bin/activate && python download_icons.py"
systemctl restart eridu-parser
```

## Parser health check

```bash
curl -X POST https://api.eriduops.com/inventory/parse \
  -F "image=@/path/to/screenshot.png" \
  -F "inventoryType=items"
```

## System

```bash
free -h    # RAM headroom
df -h      # disk space
```

## Nginx

```bash
nginx -t                     # test config before reloading
systemctl reload nginx       # reload without downtime
systemctl status nginx
```

## SSL cert (auto-renews)

```bash
certbot renew --dry-run
```

## pip deps update (if requirements.txt changed)

```bash
# Parser:
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/inventory_parser && source .venv/bin/activate && pip install -r requirements.txt"
systemctl restart eridu-parser

# Bond100:
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/bond100 && source .venv/bin/activate && pip install -r requirements.txt"
systemctl restart eridu-bond100

# Feedback:
sudo -u eridu bash -c "cd /opt/eridu-ops-api/services/feedback && source .venv/bin/activate && pip install -r requirements.txt"
systemctl restart eridu-feedback
```
