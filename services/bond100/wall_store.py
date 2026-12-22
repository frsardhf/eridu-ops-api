"""Private per-student store and public Hall projections for bulk and rank syncs."""
import argparse
import json
import sys

from db import DB_PATH, get_connection, init_db, primary_student_id


def canonical_wall(summary: dict, entries: dict) -> str:
    """Order-independent fingerprint of the wall (summary + entries), used by
    --verify to compare two walls regardless of list/key order."""
    norm_entries = {
        sid: sorted((e["serverRegion"], e["playerName"]) for e in lst)
        for sid, lst in entries.items()
    }
    return json.dumps({"summary": summary, "entries": norm_entries},
                      ensure_ascii=False, sort_keys=True)


def upsert_student(conn, student_id: int, count: int, entries: list, source: str,
                   fetched_at: str) -> None:
    """Write a private student row. Only build_wall/build_players project public fields."""
    sid = primary_student_id(student_id)
    conn.execute(
        "INSERT INTO bond100_student_rank (student_id, count, entries, source, fetched_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(student_id) DO UPDATE SET "
        "count = excluded.count, entries = excluded.entries, "
        "source = excluded.source, fetched_at = excluded.fetched_at",
        (sid, count, json.dumps(entries, ensure_ascii=False, separators=(",", ":")),
         source, fetched_at),
    )


def read_all_students(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT student_id, count, entries, source, fetched_at FROM bond100_student_rank"
    ).fetchall()
    return [
        {
            "student_id": r["student_id"],
            "count": r["count"],
            "entries": json.loads(r["entries"]),
            "source": r["source"],
            "fetched_at": r["fetched_at"],
        }
        for r in rows
    ]


def build_wall(students: list[dict]) -> tuple[dict, dict]:
    """Public projection: never serialize account IDs or rank metadata."""
    summary_students = []
    entries_blob: dict[str, list] = {}
    for s in students:
        by_server: dict[str, int] = {}
        public_entries = []
        for e in s["entries"]:
            region = e["serverRegion"]
            by_server[region] = by_server.get(region, 0) + 1
            public_entries.append({"serverRegion": region, "playerName": e["playerName"]})
        sid = s["student_id"]
        summary_students.append({
            "studentId": sid,
            "count": sum(by_server.values()),
            "byServer": by_server,
            "fetchedAt": s["fetched_at"],
        })
        entries_blob[str(sid)] = public_entries

    summary_students.sort(key=lambda x: (-x["count"], x["studentId"]))
    summary = {"total": sum(s["count"] for s in summary_students), "students": summary_students}
    return summary, entries_blob


def build_players(students: list[dict]) -> list[dict]:
    """Group private bulk identities, with a nickname fallback for legacy rank rows."""
    by_player = {}
    for s in students:
        for e in s["entries"]:
            region, name = e["serverRegion"], e["playerName"]
            key = (region, "id", e["accountId"]) if "accountId" in e else (region, "name", name)
            _, ids = by_player.setdefault(key, (name, set()))
            ids.add(s["student_id"])
    players = [
        {"playerName": name, "serverRegion": region, "count": len(ids), "studentIds": sorted(ids)}
        for (region, _, _), (name, ids) in by_player.items()
    ]
    players.sort(key=lambda p: (-p["count"], p["serverRegion"], p["playerName"], p["studentIds"]))
    return players


def _same_roster(old, new):
    # The first bulk sync has only names to compare against the existing rank rows.
    field = "accountId" if all("accountId" in e for e in old) else "playerName"

    def roster(entries):
        return sorted((e["serverRegion"], e[field]) for e in entries)

    return roster(old) == roster(new)


def replace_bulk(conn, previous, incoming, snapshot_date, *, dry_run=False):
    """Replace rows, including removals, and all projections in the caller's transaction."""
    old = {s["student_id"]: s for s in previous}
    students = []
    kept = 0
    for sid, entries in incoming.items():
        before = old.get(sid)
        same = before and _same_roster(before["entries"], entries)
        if same:
            kept += 1
        students.append({"student_id": sid, "entries": entries,
                         "fetched_at": before["fetched_at"] if same else snapshot_date})
    summary, public = build_wall(students)
    players = build_players(students)
    if sum(p["count"] for p in players) != summary["total"]:
        raise ValueError("membership totals disagree")
    if not dry_run:
        conn.execute("DELETE FROM bond100_student_rank")
        for s in students:
            upsert_student(conn, s["student_id"], len(s["entries"]), s["entries"],
                           "info", s["fetched_at"])
        _write_blobs(conn, summary, public, players)
        conn.execute("INSERT OR REPLACE INTO bond100_meta (key, value) VALUES ('snapshot_date', ?)",
                     (snapshot_date,))
        # A stale rank cursor cannot safely be merged into a bulk roster.
        conn.execute("DELETE FROM bond100_meta WHERE key='rank_extension'")
    return summary, players, kept


def _read_blobs(conn) -> tuple[dict | None, dict | None, str | None]:
    rows = {
        r["key"]: r["value"]
        for r in conn.execute(
            "SELECT key, value FROM bond100_meta "
            "WHERE key IN ('wall_summary', 'entries', 'snapshot_date')"
        )
    }
    summary = json.loads(rows["wall_summary"]) if rows.get("wall_summary") else None
    entries = json.loads(rows["entries"]) if rows.get("entries") else None
    return summary, entries, rows.get("snapshot_date")


def _write_blobs(conn, summary: dict, entries: dict, players: list) -> None:
    for key, value in (
        ("wall_summary", json.dumps(summary, ensure_ascii=False, separators=(",", ":"))),
        ("entries", json.dumps(entries, ensure_ascii=False, separators=(",", ":"))),
        ("players", json.dumps(players, ensure_ascii=False, separators=(",", ":"))),
    ):
        conn.execute(
            "INSERT INTO bond100_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def assemble_wall() -> tuple[dict, dict]:
    """Rebuild the bond100_meta wall blobs (summary, entries, players) from
    bond100_student_rank. Returns the (summary, entries) written. snapshot_date
    is left untouched here (the sweep owns freshness via per-student fetched_at)."""
    init_db()
    conn = get_connection()
    try:
        students = read_all_students(conn)
        summary, entries = build_wall(students)
        _write_blobs(conn, summary, entries, build_players(students))
        conn.commit()
    finally:
        conn.close()
    return summary, entries


def main() -> None:
    ap = argparse.ArgumentParser(description="Verify or republish the current private Hall rows.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--verify", action="store_true")
    group.add_argument("--commit", action="store_true")
    args = ap.parse_args()
    print(f"cache db: {DB_PATH}")
    conn = get_connection()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE" if args.commit else "BEGIN")
            students = read_all_students(conn)
            if not students:
                sys.exit("No student rows to assemble")
            summary, entries = build_wall(students)
            players = build_players(students)
            if args.verify:
                old_summary, old_entries, _ = _read_blobs(conn)
                old_players = conn.execute("SELECT value FROM bond100_meta WHERE key='players'").fetchone()
                if (not old_entries or not old_players or
                        canonical_wall(summary, entries) != canonical_wall(old_summary, old_entries) or
                        players != json.loads(old_players["value"])):
                    sys.exit("verify: published projections differ from the private rows")
            else:
                _write_blobs(conn, summary, entries, players)
            print(f"{'verified' if args.verify else 'published'}: total={summary['total']} "
                  f"students={len(students)} accounts={len(players)}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
