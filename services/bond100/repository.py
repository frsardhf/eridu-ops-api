"""Read queries for the public Bond 100 endpoints.

Only read the public projections in bond100_meta. Private account IDs remain
in bond100_student_rank and never belong in these responses.
"""
import json

from db import get_connection


def _meta(conn, keys: tuple[str, ...]) -> dict[str, str]:
    qs = ",".join("?" * len(keys))
    return {
        r["key"]: r["value"]
        for r in conn.execute(f"SELECT key, value FROM bond100_meta WHERE key IN ({qs})", keys)
    }


def get_summary() -> dict:
    """{ total, snapshotDate?, students: [{ studentId, count, byServer, fetchedAt }] }.

    fetchedAt tracks membership changes; snapshotDate tracks the last bulk publication."""
    conn = get_connection()
    try:
        m = _meta(conn, ("wall_summary", "snapshot_date"))
    finally:
        conn.close()

    result = json.loads(m["wall_summary"]) if m.get("wall_summary") else {"total": 0, "students": []}
    if m.get("snapshot_date"):
        result["snapshotDate"] = m["snapshot_date"]
    return result


def get_players() -> dict:
    """{ snapshotDate?, players: [{ playerName, serverRegion, count, studentIds }] }.

    The player-centric inversion of the wall (see wall_store.build_players),
    sorted count desc. One blob, one read; the frontend filters client-side."""
    conn = get_connection()
    try:
        m = _meta(conn, ("players", "snapshot_date"))
    finally:
        conn.close()

    result = {"players": json.loads(m["players"]) if m.get("players") else []}
    if m.get("snapshot_date"):
        result["snapshotDate"] = m["snapshot_date"]
    return result


def get_student_entries(student_id: int) -> dict:
    """{ studentId, fetchedAt?, entries: [{ serverRegion, playerName }] }.

    fetchedAt is read from the summary blob; the entries blob stays a plain list
    so the sync's canonical_wall read path is unaffected."""
    conn = get_connection()
    try:
        m = _meta(conn, ("entries", "wall_summary"))
    finally:
        conn.close()

    all_entries = json.loads(m["entries"]) if m.get("entries") else {}
    result = {"studentId": student_id, "entries": all_entries.get(str(student_id), [])}

    if m.get("wall_summary"):
        for s in json.loads(m["wall_summary"]).get("students", []):
            if s["studentId"] == student_id:
                if s.get("fetchedAt"):
                    result["fetchedAt"] = s["fetchedAt"]
                break
    return result
