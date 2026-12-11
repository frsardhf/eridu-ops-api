import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import db
import rank_client
import sweep_rank
import tail_shadow


def snapshot(*, version=1, **overrides):
    records = [
        {
            "position": position,
            "key": f"key-{version}-{position}",
            "rut": version * 1000 + position,
            "serverRegion": "global_asia",
            "studentId": 10020,
            "playerName": f"Player {position}",
            "equipmentIds": (str(position),),
        }
        for position in range(1, 251)
    ]
    page_calls = {1: 1, 2: 11, 3: 1, 4: 11, 5: 1, 6: 1}
    return {
        "records": records,
        "extension": len(records),
        "calls": sum(page_calls.values()),
        "page_calls": page_calls,
        "lost": 0,
        "poisoned": [2, 4],
        "complete": True,
        **overrides,
    }


class TailShadowTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        db_path = mock.patch.object(db, "DB_PATH", str(Path(temp_dir.name) / "test.sqlite"))
        db_path.start()
        self.addCleanup(db_path.stop)
        urlopen = mock.patch("urllib.request.urlopen")
        self.urlopen = urlopen.start()
        self.addCleanup(urlopen.stop)
        db.init_db()

    def run_and_read_log(self, operation, *args, **kwargs):
        prefix = "tail shadow: "
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            operation(*args, **kwargs)
        lines = [line[len(prefix):] for line in output.getvalue().splitlines() if line.startswith(prefix)]
        self.assertEqual(len(lines), 1, output.getvalue())
        self.urlopen.assert_not_called()
        return json.loads(lines[0])

    def test_replay_measures_changes_inside_and_outside_tail_at_same_count(self):
        old = snapshot()
        new = snapshot(version=2)
        for position in (55, 204):
            new["records"][position - 1]["playerName"] = f"Renamed {position}"
        for position in (56, 205):
            new["records"][position - 1].update(
                serverRegion="global_na",
                playerName=f"New player {position}",
                equipmentIds=(str(position + 1000),),
            )

        with contextlib.closing(db.get_connection()) as conn:
            conn.execute("INSERT INTO bond100_meta VALUES ('wall_summary', 'published summary')")
            conn.execute("INSERT INTO bond100_api_log (kind, called_at) VALUES ('refresh', '2026-12-01')")
            conn.commit()

        baseline = self.run_and_read_log(tail_shadow.log_replay, old)
        compared = self.run_and_read_log(tail_shadow.log_replay, new)

        self.assertEqual(baseline["status"], "baseline")
        self.assertEqual(compared["status"], "compared")
        self.assertEqual(compared["full_additions"], 2)
        self.assertEqual(compared["missed_additions"], 1)
        self.assertEqual(compared["full_renames"], 2)
        self.assertEqual(compared["missed_renames"], 1)
        self.assertEqual(compared["full_unresolved"], 0)
        self.assertEqual(compared["tail_unresolved"], 0)
        self.assertEqual((compared["first_page"], compared["last_page"]), (3, 5))
        self.assertEqual(compared["tail_entries"], 150)
        self.assertEqual(compared["actual_calls"], 26)
        self.assertEqual(compared["replay_calls"], 14)
        self.assertEqual(compared["extra_calls"], 0)

        with contextlib.closing(db.get_connection()) as conn:
            ledger = conn.execute("SELECT kind FROM bond100_api_log").fetchall()
            wall = conn.execute("SELECT value FROM bond100_meta WHERE key = 'wall_summary'").fetchone()
        self.assertEqual([entry["kind"] for entry in ledger], ["refresh"])
        self.assertEqual(wall["value"], "published summary")

    def test_missing_and_duplicate_identifiers_are_reported(self):
        old = snapshot()
        new = snapshot(version=2)
        new["records"][200]["equipmentIds"] = ()
        new["records"][201].update(equipmentIds=(), playerName="Renamed without equipment")
        new["records"][203]["equipmentIds"] = new["records"][202]["equipmentIds"]
        self.run_and_read_log(tail_shadow.log_replay, old)

        compared = self.run_and_read_log(tail_shadow.log_replay, new)

        self.assertEqual(compared["full_carried_ids"], 1)
        self.assertEqual(compared["full_duplicate_ids"], 1)
        self.assertEqual(compared["full_unresolved"], 3)
        self.assertEqual(compared["tail_unresolved"], 3)
        self.assertEqual(compared["full_additions"], 0)
        self.assertEqual(compared["full_renames"], 0)

    def test_rolling_replay_preserves_misses_until_records_reach_tail(self):
        baseline = self.run_and_read_log(tail_shadow.log_replay, snapshot())
        self.assertEqual(baseline["rolling_status"], "baseline")
        self.assertEqual(baseline["rolling_runs"], 0)
        self.assertEqual(baseline["rolling_entries"], 250)

        changed = snapshot(version=2)
        records = changed["records"]
        records[54]["playerName"] = "Renamed outside tail"
        records[55].update(
            serverRegion="global_na", playerName="Added outside tail", equipmentIds=("1056",)
        )

        first = self.run_and_read_log(tail_shadow.log_replay, changed)
        repeated = self.run_and_read_log(tail_shadow.log_replay, changed)
        self.assertEqual(repeated["full_additions"], 0)
        self.assertEqual(repeated["full_renames"], 0)
        for run, report in enumerate((first, repeated), start=1):
            self.assertEqual(report["rolling_status"], "compared")
            self.assertEqual(report["rolling_runs"], run)
            self.assertEqual(report["rolling_missed_additions"], 1)
            self.assertEqual(report["rolling_stale_names"], 1)
            self.assertEqual(report["rolling_removal_candidates"], 1)
            self.assertEqual(report["rolling_entries"], 250)

        for old_index, new_index in ((54, 203), (55, 204)):
            records[old_index], records[new_index] = records[new_index], records[old_index]
            records[old_index]["position"] = old_index + 1
            records[new_index]["position"] = new_index + 1

        caught_up = self.run_and_read_log(tail_shadow.log_replay, changed)
        self.assertEqual(caught_up["rolling_runs"], 3)
        self.assertEqual(caught_up["rolling_missed_additions"], 0)
        self.assertEqual(caught_up["rolling_stale_names"], 0)
        self.assertEqual(caught_up["rolling_removal_candidates"], 1)
        self.assertEqual(caught_up["rolling_entries"], 251)

    def test_rolling_replay_seeds_from_existing_pairwise_baseline(self):
        self.run_and_read_log(tail_shadow.log_replay, snapshot())
        with contextlib.closing(db.get_connection()) as conn:
            conn.execute("DELETE FROM bond100_meta WHERE key = ?", (tail_shadow.ROLLING_KEY,))
            conn.commit()

        new = snapshot(version=2)
        new["records"][54]["playerName"] = "Renamed before rollout"

        compared = self.run_and_read_log(tail_shadow.log_replay, new)
        self.assertEqual(compared["status"], "compared")
        self.assertEqual(compared["rolling_status"], "compared")
        self.assertEqual(compared["rolling_runs"], 1)
        self.assertEqual(compared["rolling_stale_names"], 1)

    def test_rolling_removal_candidates_respect_matching_unresolved_rosters(self):
        self.run_and_read_log(tail_shadow.log_replay, snapshot())
        new = snapshot(version=2)
        new["records"][54]["equipmentIds"] = ()
        new["records"][55]["equipmentIds"] = new["records"][56]["equipmentIds"]

        compared = self.run_and_read_log(tail_shadow.log_replay, new)

        self.assertEqual(compared["full_carried_ids"], 1)
        self.assertEqual(compared["full_duplicate_ids"], 1)
        self.assertEqual(compared["rolling_removal_candidates"], 0)
        self.assertEqual(compared["rolling_entries"], 250)

    def test_incomplete_and_lossy_runs_do_not_replace_baseline(self):
        old = snapshot()
        new = snapshot(version=2)
        new["records"][204]["playerName"] = "Renamed"
        self.run_and_read_log(tail_shadow.log_replay, old)

        with contextlib.closing(db.get_connection()) as conn:
            query = "SELECT value FROM bond100_meta WHERE key = ?"
            key = (tail_shadow.ROLLING_KEY,)
            old_rolling = conn.execute(query, key).fetchone()["value"]
            for unusable in ({**new, "complete": False}, {**new, "lost": 1}):
                skipped = self.run_and_read_log(tail_shadow.log_replay, unusable)
                self.assertEqual(skipped["status"], "skipped")
                self.assertTrue(skipped["reason"])
                self.assertEqual(conn.execute(query, key).fetchone()["value"], old_rolling)

        compared = self.run_and_read_log(tail_shadow.log_replay, new)
        self.assertEqual(compared["status"], "compared")
        self.assertEqual(compared["full_renames"], 1)
        self.assertEqual(compared["missed_renames"], 0)
        self.assertEqual(compared["rolling_runs"], 1)

    def test_global_run_replays_without_repeating_rank_requests(self):
        records = [
            {
                "key": f"key-{position}",
                "server": 8,
                "nickname": f"Player {position}",
                "assistInfoList": [{"uniqueId": 10020, "favorRank": 100, "rankUpdateTime": position}],
            }
            for position in range(1, 251)
        ]
        records[0]["assistInfoList"][0]["equipmentInfoList"] = [{"ServerId": "42"}]
        records[1]["assistInfoList"][0]["otherInfo"] = {"ServerId": "43"}
        records.append({"assistInfoList": [{"favorRank": 99}]})

        def rank_page(page, token, size=50):
            if (page, size) == (4, 50):
                raise RuntimeError("poisoned page")
            start = (page - 1) * size
            return {"extension": 250, "records": records[start:start + size]}

        with mock.patch.dict("os.environ", {"ARONA_TOKEN": "test-token"}):
            with mock.patch.object(rank_client, "_fetch_global_page", side_effect=rank_page) as fetch:
                baseline = self.run_and_read_log(sweep_rank.run_global)

        self.assertEqual(baseline["status"], "baseline")
        self.assertEqual(baseline["extra_calls"], 0)
        self.assertEqual(baseline["actual_calls"], 16)
        self.assertEqual(baseline["quota_calls"], 16)
        self.assertEqual(baseline["replay_calls"], 14)
        self.assertEqual(baseline["full_equipment_ids"], 1)
        primary_requests = [mock.call(page, "test-token") for page in range(1, 7)]
        recovered_requests = [mock.call(page, "test-token", size=5) for page in range(31, 41)]
        self.assertEqual(fetch.call_args_list, primary_requests + recovered_requests)
        with contextlib.closing(db.get_connection()) as conn:
            ledger = conn.execute(
                "SELECT kind, COUNT(*) AS calls FROM bond100_api_log GROUP BY kind"
            ).fetchall()
        self.assertEqual([(entry["kind"], entry["calls"]) for entry in ledger], [("rank", 16)])

    def test_shadow_failure_leaves_the_global_publish_available(self):
        with mock.patch.dict("os.environ", {"ARONA_TOKEN": "test-token"}), \
             mock.patch.object(rank_client, "fetch_all_bond100", return_value=snapshot()), \
             mock.patch.object(tail_shadow, "get_connection", side_effect=RuntimeError):
            report = self.run_and_read_log(sweep_rank.run_global)

        self.assertEqual(report["status"], "error")
        with contextlib.closing(db.get_connection()) as conn:
            row = conn.execute("SELECT value FROM bond100_meta WHERE key = 'wall_summary'").fetchone()
        self.assertEqual(json.loads(row["value"])["total"], 250)


if __name__ == "__main__":
    unittest.main()
