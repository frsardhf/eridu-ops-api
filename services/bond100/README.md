# Bond 100 Hall

Lightweight SQLite-backed Flask service powering the `/hall` page. Hall data is a regenerable arona.icu cache.

Runs as its own gunicorn process at `127.0.0.1:5002` (two preloaded workers), behind the same nginx as the inventory parser.

## Bridge model

[arona.icu](https://arona.icu) is the source of truth. The daily sync posts `{}` to `rank_by_max_favor_user_info` and filters to servers 5 through 9. One membership is one account and one canonical student. The sync validates the response, replaces the private per-student rows and publishes the summary, entries, players and snapshot date in one transaction. Missing or duplicate identities, malformed records, missing regions and large coverage losses abort publication.

Server plus account ID distinguishes same-name accounts and preserves roster dates through renames. The first comparison with old rank rows uses server and nickname. Only display fields reach public endpoints. The full rank sweep and its shadow replay are manual recovery tools, never automatic fallbacks.

Submissions ("add me") trigger arona's `/refresh` for the supplied friend code so it shows up in the next sync. The friend code is never stored — only a salted hash for abuse limiting.

Removal is handled on arona's side; the frontend links out to arona's guidelines.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/bond100/summary` | Wall counts per student, plus per-server breakdown and the snapshot date |
| GET | `/bond100/students/<id>/entries` | Player names at bond 100 for one student |
| GET | `/bond100/health` | Liveness check |
| GET | `/bond100/players` | One row per account; names can repeat |
| POST | `/bond100/submissions` | "Add me" — triggers an arona `/refresh` for the given `{serverRegion, friendCode}` |

## Files

| File | Purpose |
|---|---|
| `app.py` | Flask entrypoint: Hall routes, CORS, no warmup |
| `sweep_rank.py` | Manual recovery (`--global --force`) or diagnostics. The full sweep replaces bulk rows and loses account identity. |
| `wall_store.py` | Private rows and public projections. `--verify` compares them without republishing; `--commit` rebuilds the public blobs. |
| `rank_client.py` | arona `friends/rank` client: fetches one student's live bond-100 entries (the per-student sweep path) |
| `sync_arona.py` | Daily one-call bulk sync. `--dry-run` validates without publishing, but live attempts count toward quota. |
| `budget.py` | Shared arona call budget: one ledger (`bond100_api_log`) over a 20h window caps total calls across `/refresh`, the sweep, and the `_info` sync, holding `REFRESH_RESERVE` back for user submissions |
| `arona_client.py` | `/refresh` client + abuse limiting (per-code 6h cooldown, longer than arona's 4h refresh cache, plus friend-code format validation). The global daily cap now lives in the shared budget ledger (`budget.py`) |
| `repository.py` | Read helpers: `get_summary()` and `get_student_entries(id)` over the published wall |
| `db.py` | SQLite connection (WAL mode), schema init, server regions, linked-student pair map |
| `schema.sql` | Four tables: `bond100_meta` (published wall blob), `bond100_student_rank` (per-student rows the wall is assembled from), `bond100_refresh_log` (per-code cooldown ledger keyed by `sha256(server|friend_code)`), `bond100_api_log` (shared call-budget ledger) |
| `gunicorn.conf.py` | `127.0.0.1:5002`, 2 workers, `preload_app=True`, 30s timeout |
| `requirements.txt` | Flask, flask-cors, gunicorn, python-dotenv (no ML deps, kept separate from the parser venv) |
| `data/bond100.sqlite` | Local dev cache (gitignored). Production lives at `/opt/eridu-ops-api/var/bond100.sqlite` via `BOND100_DB_PATH`. |

## Environment

| Variable | Required? | Notes |
|---|---|---|
| `ARONA_TOKEN` | yes for sync + submissions | `'<email>:<token>'` from arona. **Binds to the first IP that calls arona** — set on the VPS only, and never let a laptop make the first call. |
| `BOND100_DB_PATH` | optional | Defaults to `./data/bond100.sqlite`. Production overrides to the regenerable cache under `var/`. |

## Local development

```bash
cd services/bond100
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# Initialise the SQLite cache under ./data/
python db.py

# Replay a full response offline, including account IDs. Never commit this file.
python sync_arona.py --from-file userinfo_full_s9.json

# Read-only report of the current wall (no arona calls)
python sweep_rank.py --report --limit 60

# Run dev server
python app.py
# API at http://localhost:5002
```

Quick smoke check:

```bash
curl http://localhost:5002/bond100/health
curl http://localhost:5002/bond100/summary | jq '. | {students: (.students|length), snapshotDate}'
```

## Deployment

Production setup, systemd units, the daily bulk timer, token binding, and the regenerable-cache backup story all live in [`../../deploy/README.md`](../../deploy/README.md). Key bits:

- `eridu-bond100.service`: the gunicorn process
- `eridu-bond100-sync.{service,timer}`: daily at 15:30 Asia/Jakarta
- `eridu-bond100-sweep.{service,timer}`: manual rollback, timer disabled
- `var/bond100.sqlite`: the cache (outside the code tree so `git pull` doesn't touch it)
