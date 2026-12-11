"""Replay a quota-free tail scan from the daily global sweep's own responses."""

import hashlib
import json
from collections import Counter
from contextlib import closing

from db import get_connection
from rank_client import GLOBAL_PAGE_SIZE

TAIL_PAGES = 3
BASELINE_KEY = "tail_shadow_baseline"
ROLLING_KEY = "tail_shadow_rolling"


def _fingerprint(*parts) -> str:
    value = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _entry(record: dict) -> tuple[str, str | None]:
    scope = (record["serverRegion"], record["studentId"])
    equipment = record["equipmentIds"]
    return (_fingerprint(*scope, record["playerName"]),
            _fingerprint(*scope, equipment) if equipment else None)


def _compare(previous: list, current: list) -> tuple[list, dict, dict]:
    """Resolve candidate identities in one view of the current sweep."""
    previous_ids = Counter(identity for _, identity in previous if identity)
    previous_rosters = Counter(roster for roster, _ in previous)
    known = {identity: roster for roster, identity in previous if previous_ids[identity] == 1}
    carry = {roster: identity for identity, roster in known.items() if previous_rosters[roster] == 1}
    unidentified = {roster for roster, identity in previous if identity is None}
    current_ids = Counter(identity for _, identity in current if identity)
    current_rosters = Counter(roster for roster, _ in current)

    resolved = []
    changes: dict[str, set] = {"additions": set(), "renames": set()}
    stats = {"carried_ids": 0, "unresolved": 0,
             "duplicate_ids": sum(count - 1 for count in current_ids.values())}
    for roster, identity in current:
        if identity is None and current_rosters[roster] == 1:
            candidate = carry.get(roster)
            if candidate and not current_ids[candidate]:
                identity = candidate
                stats["carried_ids"] += 1
        resolved.append((roster, identity))

        if (identity is None or current_ids[identity] > 1 or previous_ids[identity] > 1
                or (identity not in known and roster in unidentified)):
            stats["unresolved"] += 1
        elif identity not in known:
            changes["additions"].add((identity, roster))
        elif known[identity] != roster:
            changes["renames"].add((identity, roster))
    return resolved, changes, stats


def _apply_tail(previous: list, tail: list) -> list:
    """Apply identifiable additions and renames. An unsampled row stays in the roster."""
    _, changes, _ = _compare(previous, tail)
    updates = {identity: roster for events in changes.values() for identity, roster in events}
    entries = [(updates.pop(identity, roster), identity) for roster, identity in previous]
    entries.extend(sorted((roster, identity) for identity, roster in updates.items()))
    return entries


def _roster_index(entries: list) -> tuple[dict[str, str], Counter, set[str]]:
    counts = Counter(identity for _, identity in entries if identity)
    known = {identity: roster for roster, identity in entries if counts[identity] == 1}
    unresolved = {roster for roster, identity in entries if identity not in known}
    return known, counts, unresolved


def _rolling_drift(rolling: list, full: list) -> dict[str, int]:
    shadow_names, shadow_ids, shadow_unresolved = _roster_index(rolling)
    full_names, full_ids, full_unresolved = _roster_index(full)
    return {
        "rolling_entries": len(rolling),
        "rolling_unresolved": len(rolling) - len(shadow_names),
        "rolling_missed_additions": sum(
            identity not in shadow_ids and roster not in shadow_unresolved
            for identity, roster in full_names.items()
        ),
        "rolling_stale_names": sum(
            shadow_names[identity] != full_names[identity]
            for identity in shadow_names.keys() & full_names.keys()
        ),
        "rolling_removal_candidates": sum(
            identity not in full_ids and roster not in full_unresolved
            for identity, roster in shadow_names.items()
        ),
    }


def _replay(result: dict, report: dict) -> None:
    if not result["complete"] or result["lost"]:
        report.update(status="skipped", reason="incomplete" if not result["complete"] else "lost_records")
        return

    extension = result["extension"]
    records = result["records"]
    if {record["position"] for record in records} != set(range(1, extension + 1)):
        report.update(status="skipped", reason="incomplete_positions")
        return

    last_page = max(1, (extension + GLOBAL_PAGE_SIZE - 1) // GLOBAL_PAGE_SIZE)
    first_page = max(1, last_page - TAIL_PAGES + 1)
    sample_pages = {1, *range(first_page, last_page + 1)}
    page_calls = result["page_calls"]
    if not sample_pages.issubset(page_calls):
        report.update(status="skipped", reason="missing_replay_pages")
        return

    current = [_entry(record) for record in records]
    tail = [entry for record, entry in zip(records, current)
            if record["position"] > (first_page - 1) * GLOBAL_PAGE_SIZE]
    report.update(first_page=first_page, last_page=last_page, tail_entries=len(tail),
                  replay_calls=sum(page_calls[page] for page in sample_pages),
                  full_equipment_ids=sum(identity is not None for _, identity in current),
                  tail_equipment_ids=sum(identity is not None for _, identity in tail))

    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        saved = {
            row["key"]: json.loads(row["value"])
            for row in conn.execute("SELECT key, value FROM bond100_meta WHERE key IN (?, ?)",
                                    (BASELINE_KEY, ROLLING_KEY))
        }
        previous = saved.get(BASELINE_KEY)
        if previous is None:
            report.update(status="baseline")
        else:
            current, full_changes, full_stats = _compare(previous, current)
            _, tail_changes, tail_stats = _compare(previous, tail)
            report.update(status="compared", previous_entries=len(previous),
                          previous_resolved_ids=sum(identity is not None for _, identity in previous))
            report.update({f"full_{key}": value for key, value in full_stats.items()})
            report.update({f"tail_{key}": value for key, value in tail_stats.items()})
            for kind, full in full_changes.items():
                seen = tail_changes[kind]
                report[f"full_{kind}"] = len(full)
                report[f"missed_{kind}"] = len(full - seen)
                report[f"unexpected_tail_{kind}"] = len(seen - full)

        rolling = saved.get(ROLLING_KEY)
        if rolling is None and previous is None:
            rolling = {"entries": current, "runs": 0}
            report.update(rolling_status="baseline")
        else:
            if rolling is None:
                rolling = {"entries": previous, "runs": 0}
            rolling["entries"] = _apply_tail(rolling["entries"], tail)
            rolling["runs"] += 1
            report.update(rolling_status="compared")

        report.update(rolling_runs=rolling["runs"])
        report.update(_rolling_drift(rolling["entries"], current))
        conn.executemany(
            "INSERT INTO bond100_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ((key, json.dumps(value, separators=(",", ":")))
             for key, value in ((BASELINE_KEY, current), (ROLLING_KEY, rolling))),
        )


def log_replay(result: dict) -> None:
    """Log aggregate diagnostics. The authoritative Hall has already published."""
    report = {"extension": result["extension"], "quota_calls": result["calls"],
              "extra_calls": 0, "lost": result["lost"]}
    try:
        report["actual_calls"] = sum(result["page_calls"].values())
        _replay(result, report)
    except Exception as exc:
        # Diagnostics must never turn a successful publish into a failed service run.
        report.update(status="error", error=type(exc).__name__)
    print("tail shadow: " + json.dumps(report, sort_keys=True))
