# Feedback API

Small, independent Flask service for anonymous Eridu Ops product feedback. It
runs on `127.0.0.1:5003` behind the shared nginx and owns its own durable SQLite
database.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/feedback/health` | Liveness check |
| POST | `/feedback/submissions` | Store anonymous `{category, message, page, locale}` feedback |
| GET | `/feedback/admin` | Read-only review page, protected by nginx Basic Auth in production |

There is no public read endpoint. Review submissions through the authenticated
admin page or with `cli.py` on the VPS. Status changes remain CLI-only.

## Local development

```bash
cd services/feedback
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python db.py
python app.py
```

The database defaults to `data/feedback.sqlite`. Production sets
`FEEDBACK_DB_PATH=/opt/eridu-ops-api/var/feedback.sqlite`.

## Review CLI

```bash
python cli.py list
python cli.py show 12
python cli.py status 12 reviewed
```

Categories are `suggestion`, `bug_report`, `incorrect_data`, and `other`.
Statuses are `new`, `reviewed`, and `archived`. The database stores no contact
field or raw IP address and must be included in backups and VPS migrations.

## Admin page

The Flask route itself trusts the local reverse proxy because Gunicorn listens
only on `127.0.0.1`. Nginx protects the public URL with a password file that is
created directly on the VPS and never committed:

```bash
apt install -y apache2-utils
htpasswd -c /etc/nginx/eridu-feedback.htpasswd frsardhf
chown root:www-data /etc/nginx/eridu-feedback.htpasswd
chmod 640 /etc/nginx/eridu-feedback.htpasswd
```

After installing the repository nginx configuration, visit
`https://api.eriduops.com/feedback/admin` and enter that username and password.
