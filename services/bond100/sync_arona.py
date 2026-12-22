"""Validate and publish one complete Arona bulk response, or preview it offline."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
import json
import os
import urllib.request
from zoneinfo import ZoneInfo

import budget
import wall_store
from db import DB_PATH, GLOBAL_SERVER_IDS, get_connection, init_db, primary_student_id

API_URL = "https://api.arona.icu/api/friends/rank_by_max_favor_user_info"
GLOBAL_SERVERS = {v: k for k, v in GLOBAL_SERVER_IDS.items()}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_live(conn) -> dict:
    token = os.environ.get("ARONA_TOKEN")
    if not token:
        raise ValueError("ARONA_TOKEN required")
    req = urllib.request.Request(
        API_URL, data=b"{}",
        headers={"Content-Type": "application/json", "Authorization": f"ba-token {token}"},
        method="POST",
    )
    # Charge even rejected responses/timeouts, independently of the publication.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if not budget.refresh_allowed(conn):
            raise ValueError("Arona call budget exhausted")
        budget.record_call(conn, "info")
    with urllib.request.build_opener(NoRedirect).open(req, timeout=90) as response:
        return json.load(response)


def aggregate(data: list) -> dict[int, list[dict]]:
    entries = defaultdict(list)
    seen = set()
    regions = set()
    for player in data:
        if not isinstance(player, dict) or type(player.get("server")) is not int:
            raise ValueError("invalid server record")
        region = GLOBAL_SERVERS.get(player["server"])
        if region is None:
            continue
        raw_id = player.get("accountId")
        name = player.get("nickname")
        students = player.get("studentIds")
        if type(raw_id) not in (int, str) or not str(raw_id).strip() or str(raw_id).strip() == "0":
            raise ValueError("invalid Global account ID")
        account = str(raw_id).strip()
        if (region, account) in seen:
            raise ValueError("duplicate Global account ID")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("blank Global nickname")
        if not isinstance(students, list) or not students:
            raise ValueError("missing Global student list")
        seen.add((region, account))
        regions.add(region)
        unique = set()
        for sid in students:
            if type(sid) not in (str, int) or not str(sid).isdecimal() or int(sid) <= 0:
                raise ValueError("invalid Global student ID")
            unique.add(primary_student_id(int(sid)))
        for sid in sorted(unique):
            entries[sid].append({"serverRegion": region, "playerName": name.strip(),
                                 "accountId": account})
    if regions != set(GLOBAL_SERVERS.values()):
        raise ValueError("incomplete Global region coverage")
    return dict(entries)


def validate_coverage(previous, incoming):
    # A syntactically valid response can still be a stale or truncated cache.
    # Check each region separately so growth elsewhere cannot mask a large loss.
    before = Counter(e["serverRegion"] for row in previous for e in row["entries"])
    after = Counter(e["serverRegion"] for group in incoming.values() for e in group)
    for region, count in before.items():
        if count - after[region] > max(2, count // 10):
            raise ValueError(f"unexpected drop in {region}: {count} to {after[region]}")
    if len(previous) - len(incoming) > max(1, len(previous) // 10):
        raise ValueError("unexpected drop in student coverage")


def publish(conn, data, snapshot_date, dry_run=False):
    incoming = aggregate(data)
    with conn:
        conn.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
        previous = wall_store.read_all_students(conn)
        validate_coverage(previous, incoming)
        summary, players, kept = wall_store.replace_bulk(
            conn, previous, incoming, snapshot_date, dry_run=dry_run)
    print(f"{'preview' if dry_run else 'published'}: total={summary['total']} "
          f"students={len(incoming)} accounts={len(players)} unchanged={kept} "
          f"snapshot={snapshot_date}")


def inspect_server(data: list, server: int, student: int | None = None) -> None:
    """Diagnostic: per-student bond-100 counts for ONE server, straight from
    arona's payload. Unlike aggregate(), this does NOT collapse linked students
    or drop blank-nickname players, so the numbers line up with what arona.icu
    shows for that single server. Writes nothing; for cross-checking the _info
    endpoint against the website when a server's counts look stuck."""
    region = GLOBAL_SERVERS.get(server, f"server_{server}")
    counts: dict[int, int] = {}
    names: dict[int, list[str]] = {}
    players = blank = 0
    for p in data:
        if p.get("server") != server:
            continue
        players += 1
        nick = (p.get("nickname") or "").strip()
        if not nick:
            blank += 1
        for sid in (p.get("studentIds") or []):
            counts[sid] = counts.get(sid, 0) + 1
            names.setdefault(sid, []).append(nick or "(no nickname)")

    total = sum(counts.values())
    print(f"server {server} ({region}): players={players} blank_nickname={blank} "
          f"bond100_slots={total} students={len(counts)}")
    if student is not None:
        print(f"  student {student}: count={counts.get(student, 0)}")
        for n in sorted(names.get(student, [])):
            print(f"    {n}")
        return
    for sid in sorted(counts, key=lambda s: (-counts[s], s)):
        print(f"  {sid}: {counts[sid]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--from-file", help="Replay a saved full response without a network call")
    ap.add_argument("--snapshot-date", type=date.fromisoformat, help="Date of an offline snapshot")
    ap.add_argument("--dry-run", action="store_true", help="Validate without publishing")
    ap.add_argument("--server", type=int, help="Inspect raw counts without publishing")
    ap.add_argument("--student", type=int, help="With --server: show names for a student")
    args = ap.parse_args()
    if args.snapshot_date and not args.from_file:
        ap.error("--snapshot-date requires --from-file")
    init_db()
    print(f"cache db: {DB_PATH}")
    with closing(get_connection()) as conn:
        if args.from_file:
            with open(args.from_file, encoding="utf-8") as f:
                response = json.load(f)
        else:
            response = fetch_live(conn)
        if (not isinstance(response, dict) or response.get("code") != 200
                or not isinstance(response.get("data"), list)):
            raise ValueError("invalid Arona bulk response")
        if args.server is not None:
            inspect_server(response["data"], args.server, args.student)
            return
        day = args.snapshot_date or datetime.now(ZoneInfo("Asia/Jakarta")).date()
        publish(conn, response["data"], day.isoformat(), args.dry_run)


if __name__ == "__main__":
    main()
