import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import budget
import db
import repository
import sync_arona as sync
import wall_store


def player(server, account, name="Sensei", students=(10001,)):
    return {"server": server, "accountId": account, "nickname": name, "studentIds": list(students)}


class BulkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = patch.object(db, "DB_PATH", str(Path(tmp.name) / "cache.sqlite"))
        path.start()
        self.addCleanup(path.stop)
        db.init_db()
        self.conn = db.get_connection()
        self.addCleanup(self.conn.close)
        self.data = [player(s, "acct1") for s in range(5, 10)]
        self.data.append(player(5, "acct2", students=[10001, 10098, 10099, 10098]))

    def state(self):
        return (wall_store.read_all_students(self.conn),
                dict(self.conn.execute("SELECT key, value FROM bond100_meta")))

    def test_private_identity_public_projections_and_links(self):
        sync.publish(self.conn, self.data + [{"server": 3}], "2026-12-22")
        summary = repository.get_summary()
        players = repository.get_players()
        entries = repository.get_student_entries(10001)
        self.assertEqual(summary["total"], 7)
        self.assertEqual(len(players["players"]), 6)
        self.assertEqual(players["players"][0]["studentIds"], [10001, 10098])
        self.assertEqual(len(entries["entries"]), 6)
        self.assertEqual(players["snapshotDate"], "2026-12-22")
        public = json.dumps([summary, players, entries])
        self.assertNotIn("accountId", public)
        self.assertNotIn("acct", public)

    def test_rank_cutover_then_rename_then_removal(self):
        for sid, rows in sync.aggregate(self.data).items():
            for row in rows:
                del row["accountId"]
                row["rut"] = 1
            wall_store.upsert_student(self.conn, sid, len(rows), rows, "rank", "2026-11-01")
        self.conn.execute("INSERT INTO bond100_meta VALUES ('rank_extension','7')")
        self.conn.commit()
        sync.publish(self.conn, self.data[::-1], "2026-12-22")
        self.assertNotIn("rank_extension", self.state()[1])
        self.assertEqual({s["source"] for s in self.state()[0]}, {"info"})
        self.data[-1]["nickname"] = "New"
        sync.publish(self.conn, self.data, "2026-12-23")
        self.assertEqual(repository.get_student_entries(10098)["fetchedAt"], "2026-11-01")
        self.assertEqual(repository.get_players()["players"][0]["playerName"], "New")
        self.assertEqual(repository.get_summary()["snapshotDate"], "2026-12-23")
        sync.publish(self.conn, self.data[:-1], "2026-12-24")
        self.assertEqual(repository.get_student_entries(10098)["entries"], [])
        self.assertEqual(repository.get_student_entries(10001)["fetchedAt"], "2026-12-24")
        self.assertEqual(len(self.state()[0]), 1)

    def test_same_name_replacement_is_a_real_change(self):
        sync.publish(self.conn, self.data, "2026-12-22")
        self.data[0]["accountId"] = "different"
        sync.publish(self.conn, self.data, "2026-12-23")
        self.assertEqual(repository.get_student_entries(10001)["fetchedAt"], "2026-12-23")
        self.assertEqual(repository.get_student_entries(10098)["fetchedAt"], "2026-12-22")

    def test_invalid_or_partial_data_does_not_publish(self):
        sync.publish(self.conn, self.data + [player(6, i) for i in range(1, 25)], "2026-12-22")
        saved = self.state()
        for bad in [[], self.data, self.data[2:], self.data + [self.data[0]],
                    self.data + [player(6, 0)], self.data + [player(6, None)],
                    self.data + [player(6, 25, " ")], self.data + [player(6, 25, students=[])],
                    self.data + [player(6, 25, students=[True])], self.data + [None]]:
            with self.assertRaises(ValueError):
                sync.publish(self.conn, bad, "2026-12-23")
            self.assertEqual(self.state(), saved)

    def test_dry_run_and_late_sql_failure_leave_previous_snapshot(self):
        sync.publish(self.conn, self.data, "2026-12-22")
        saved = self.state()
        sync.publish(self.conn, self.data[:-1], "2026-12-23", dry_run=True)
        self.assertEqual(self.state(), saved)
        self.conn.execute("""CREATE TRIGGER fail BEFORE UPDATE ON bond100_meta
                          WHEN NEW.key='players' BEGIN SELECT RAISE(ABORT, 'boom'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "boom"):
            sync.publish(self.conn, self.data[:-1], "2026-12-23")
        self.assertEqual(self.state(), saved)

    @patch.dict(os.environ, ARONA_TOKEN="test")
    @patch("urllib.request.build_opener")
    def test_single_request_and_budget_even_on_timeout(self, opener):
        request = opener.return_value.open
        request.return_value = io.BytesIO(b'{"code":200,"data":[]}')
        sync.fetch_live(self.conn)
        request.assert_called_once()
        req = request.call_args.args[0]
        self.assertEqual((req.get_method(), req.data, req.full_url), ("POST", b"{}", sync.API_URL))
        request.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            sync.fetch_live(self.conn)
        self.assertEqual(budget.calls_in_window(self.conn), 2)
        budget.record_call(self.conn, "rank", budget.CEILING - 2)
        with self.assertRaisesRegex(ValueError, "budget"):
            sync.fetch_live(self.conn)
        self.assertEqual(request.call_count, 2)
