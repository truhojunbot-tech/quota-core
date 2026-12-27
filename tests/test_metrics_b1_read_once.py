"""The hourly job reads each crew tasks.db table once per run (quota-core#129).

Before: every window ran its own paged scans (_task_ids, _receipts, M8 tasks and
receipts), so a 4-window run read each table 8 times (12.6 GB/run live).
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from quota_core.context_economics import metrics_b1, metrics_b1_hourly

H = datetime(2026, 10, 28, 22, tzinfo=timezone.utc)
NOW = H + timedelta(hours=1, minutes=7)  # windows 22Z, 21Z, 20Z, 19Z


def _make_db(path: Path, hours: int = 5) -> None:
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, task_type TEXT, description TEXT,"
                     " context TEXT, status TEXT, created_at REAL, verdict TEXT,"
                     " result_posted_at REAL, receipt_id TEXT, pr_number INTEGER)")
        conn.execute("CREATE TABLE tokenomics_shadow_receipts (task_id TEXT PRIMARY KEY,"
                     " economics_json TEXT, created_at REAL, shadow_recommendation_json TEXT,"
                     " actual_execution_json TEXT)")
        for i in range(hours * 4):
            at = (H - timedelta(hours=hours - 1) + timedelta(minutes=15 * i)).timestamp()
            econ = json.dumps({"uncached_input_tokens": 10 + i, "cache_write_tokens": 5,
                               "cache_read_tokens": 3 * i})
            conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (f"t{i}", "implement", "d" * 64, "{}", "done", at, None, None, f"r{i}", None))
            conn.execute("INSERT INTO tokenomics_shadow_receipts VALUES (?,?,?,?,?)",
                         (f"t{i}", econ, at, "{}", "{}"))
        conn.commit()


class ReadOnceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.crew_root, self.out = root / "crews", root / "out"
        self.dbs = [self.crew_root / bot / "tasks.db" for bot in ("alpha", "beta")]
        for db in self.dbs:
            _make_db(db)
        self.hook_log = root / "hooks.jsonl"
        # Covers every window, so #128 never keeps a stored hour here.
        self.hook_log.write_text(json.dumps({"bot": "alpha", "ts": (H - timedelta(hours=6)).isoformat()})
                                 + "\n", encoding="utf-8")

    def _counting(self):
        """Count _chunked_select scans per (tasks.db, table)."""
        scans: Counter = Counter()
        paths: dict[int, str] = {}
        real_connect, real_select = metrics_b1._connect_ro, metrics_b1._chunked_select

        def connect(path):
            conn = real_connect(path)
            paths[id(conn)] = str(Path(path).resolve())
            return conn

        def select(conn, table, columns, chunk=None, params=()):
            scans[(paths.get(id(conn)), table)] += 1
            return real_select(conn, table, columns, chunk, params)
        return scans, [patch.object(metrics_b1, "_connect_ro", connect),
                       patch.object(metrics_b1, "_chunked_select", select)]

    def test_one_scan_per_db_table_per_run(self):
        scans, patches = self._counting()
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        self.assertEqual(metrics_b1_hourly.run(NOW, self.out, self.crew_root, self.hook_log), 0)
        expected = {(str(db.resolve()), table): 1 for db in self.dbs
                    for table in ("tasks", "tokenomics_shadow_receipts")}
        self.assertEqual(dict(scans), expected)

    def test_shared_read_rows_equal_per_window_reads(self):
        self.assertEqual(metrics_b1_hourly.run(NOW, self.out, self.crew_root, self.hook_log), 0)
        for since, until in metrics_b1_hourly.hour_windows(NOW):
            stem = since.strftime("%Y%m%dT%H") + "Z"
            stored = json.loads((self.out / f"{stem}.json").read_text(encoding="utf-8"))
            reference = metrics_b1.compute_metrics(since.timestamp(), until.timestamp(),
                                                   self.crew_root, self.hook_log)
            got = [{k: v for k, v in row.items() if k not in ("source", "computed_at")}
                   for row in stored]
            want = [{k: v for k, v in row.items() if k != "source"} for row in reference]
            self.assertEqual(got, want)
            m1 = next(row for row in stored if row["bot"] == "alpha" and row["metric"] == "M1")
            self.assertEqual(m1["n"], 4)  # 4 receipts per hour


class CrewReadsParityTests(unittest.TestCase):
    """Shared reads return what the per-window readers return, error cases included."""

    def _db(self, kind: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "tasks.db"
        econ = json.dumps({"uncached_input_tokens": 1})
        with closing(sqlite3.connect(db)) as conn:
            conn.execute(f"CREATE TABLE tasks (task_id TEXT, created_at {kind})")
            conn.execute(f"CREATE TABLE tokenomics_shadow_receipts (economics_json TEXT, created_at {kind})")
            # Undecodable rows inside the 0-100 window only.
            for at in ((99, None) if kind == "REAL" else ("0", None)):
                conn.execute("INSERT INTO tasks VALUES (CAST(x'80' AS TEXT), ?)", (at,))
                conn.execute("INSERT INTO tokenomics_shadow_receipts VALUES (CAST(x'80' AS TEXT), ?)", (at,))
            for i, at in enumerate((100, 150, 150.5, 199.9, "150", 200, 250)):
                conn.execute("INSERT INTO tasks VALUES (?, ?)", (f"t{i}", at))
                conn.execute("INSERT INTO tokenomics_shadow_receipts VALUES (?, ?)", (econ, at))
            conn.commit()
        return db

    def test_readers_match_per_window_readers(self):
        windows = [(100.0, 200.0), (200.0, 300.0)]
        for kind in ("REAL", "TEXT"):
            with self.subTest(kind=kind):
                db = self._db(kind)
                reads = metrics_b1.CrewReads(windows)
                for since, until in windows:
                    self.assertEqual(metrics_b1._task_ids(db, since, until, reads),
                                     metrics_b1._task_ids(db, since, until))
                    self.assertEqual(metrics_b1._receipts(db, since, until, reads),
                                     metrics_b1._receipts(db, since, until))
                    self.assertEqual(metrics_b1._review_followup_metric("a", db, since, until, reads),
                                     metrics_b1._review_followup_metric("a", db, since, until))
                self.assertTrue(metrics_b1._task_ids(db, 100.0, 200.0, reads))

    def test_failed_shared_read_falls_back_to_per_window_read(self):
        """An undecodable row in one window must not cost the other windows."""
        windows = [(0.0, 100.0), (100.0, 200.0)]
        for kind in ("REAL", "TEXT"):
            with self.subTest(kind=kind):
                db = self._db(kind)
                reads = metrics_b1.CrewReads(windows)
                for since, until in windows:
                    self.assertEqual(metrics_b1._task_ids(db, since, until, reads),
                                     metrics_b1._task_ids(db, since, until))
                    self.assertEqual(metrics_b1._receipts(db, since, until, reads),
                                     metrics_b1._receipts(db, since, until))
                if kind == "REAL":  # the 99 row is inside 0-100 and fails only that window
                    self.assertEqual(metrics_b1._task_ids(db, 100.0, 200.0, reads),
                                     {"t0", "t1", "t2", "t3", "t4"})
                    self.assertIsNone(metrics_b1._task_ids(db, 0.0, 100.0, reads))

    def test_unregistered_window_and_missing_db(self):
        db = self._db("REAL")
        reads = metrics_b1.CrewReads([(100.0, 200.0)])
        self.assertEqual(metrics_b1._task_ids(db, 200.0, 300.0, reads), {"t5", "t6"})
        missing = db.parent / "absent.db"
        self.assertIsNone(metrics_b1._task_ids(missing, 100.0, 200.0, reads))
        self.assertEqual(metrics_b1._receipts(missing, 100.0, 200.0, reads), [])
        self.assertEqual(metrics_b1._review_followup_metric("a", missing, 100.0, 200.0, reads)["reason"],
                         "no_tasks_db")


if __name__ == "__main__":
    unittest.main()
