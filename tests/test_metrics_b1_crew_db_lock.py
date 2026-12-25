"""Crew tasks.db reads never hold a long SHARED lock (quota-core#126).

Live crew DBs use journal_mode=delete, so one long read statement blocks every
writer. The readers page through the tables; a writer with a 1 s busy timeout
must commit while a slow read is in progress.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from quota_core.context_economics import metrics_b1

ROWS = 300
SLOW_OPS, SLOW_S = 50, 0.004


def _make_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=delete")
        conn.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, task_type TEXT, description TEXT,"
                     " context TEXT, status TEXT, created_at REAL, verdict TEXT,"
                     " result_posted_at REAL, receipt_id TEXT, pr_number INTEGER)")
        conn.execute("CREATE TABLE tokenomics_shadow_receipts (task_id TEXT PRIMARY KEY,"
                     " economics_json TEXT, created_at REAL, shadow_recommendation_json TEXT,"
                     " actual_execution_json TEXT)")
        blob = "x" * 4096
        econ = json.dumps({"uncached_input_tokens": 1, "cache_write_tokens": 1, "cache_read_tokens": 2})
        for i in range(ROWS):
            conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (f"t{i}", "implement", blob, "{}", "done", 1000.0 + i, None, None, f"r{i}", None))
            conn.execute("INSERT INTO tokenomics_shadow_receipts VALUES (?,?,?,?,?)",
                         (f"t{i}", econ, 1000.0 + i, "{}", "{}"))
        conn.commit()


class CrewDbLockTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "tasks.db"
        _make_db(self.db)

    def _slow_connect(self, started: threading.Event, statements: list[str], ops: int = SLOW_OPS):
        real = metrics_b1._connect_ro

        def connect(path):
            conn = real(path)

            def slow():
                started.set()
                time.sleep(SLOW_S)
                return 0
            # Every statement gets slow in proportion to the rows it reads, so a
            # whole-table statement would hold its lock for seconds.
            conn.set_progress_handler(slow, ops)
            conn.set_trace_callback(statements.append)
            return conn
        return connect

    def test_writer_commits_within_1s_while_slow_read_runs(self):
        started = threading.Event()
        reading = threading.Event()
        reading.set()
        statements: list[str] = []
        waits: list[float] = []
        errors: list[BaseException] = []

        def writer():
            started.wait(10)
            n = 0
            while reading.is_set() and n < 400:
                t0 = time.monotonic()
                try:
                    with closing(sqlite3.connect(self.db, timeout=1.0)) as conn:
                        conn.execute("INSERT INTO tasks (task_id, task_type, description, created_at,"
                                     " receipt_id) VALUES (?,?,?,?,?)",
                                     (f"w{n}", "implement", "y", 5000.0 + n, f"rw{n}"))
                        conn.commit()
                except BaseException as exc:  # noqa: BLE001 - surfaced by the assert
                    errors.append(exc)
                    return
                waits.append(time.monotonic() - t0)
                n += 1
                time.sleep(0.05)

        thread = threading.Thread(target=writer)
        with patch.object(metrics_b1, "_CHUNK_ROWS", 8), \
                patch.object(metrics_b1, "_connect_ro", self._slow_connect(started, statements)):
            thread.start()
            t0 = time.monotonic()
            ids = metrics_b1._task_ids(self.db, 1000.0, 1000.0 + ROWS)
            receipts = metrics_b1._receipts(self.db, 1000.0, 1000.0 + ROWS)
            m8 = metrics_b1._review_followup_metric("alpha", self.db, 0.0, 10.0 ** 10)
            elapsed = time.monotonic() - t0
            reading.clear()
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertGreater(elapsed, 1.0, "the read must be slow enough to overlap the writer")
        # Each commit got its lock within the writer's 1 s busy timeout (else
        # errors would hold OperationalError 'database is locked').
        self.assertGreaterEqual(len(waits), 3)
        self.assertEqual(ids, {f"t{i}" for i in range(ROWS)})
        self.assertEqual(len(receipts), ROWS)
        self.assertFalse(str(m8.get("reason", "")).startswith("review_followup_db_error"))
        # No statement pulls whole rows or the large description column.
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        self.assertTrue(selects)
        for sql in selects:
            self.assertNotIn("*", sql)
            self.assertNotIn("description", sql)

    def test_control_whole_table_statement_blocks_the_writer(self):
        """The old single-statement read under the same slowdown starves a 1 s writer."""
        started = threading.Event()
        conn = self._slow_connect(started, [], ops=10)(self.db)
        outcome: list[object] = []

        def writer():
            go.wait(10)
            try:
                with closing(sqlite3.connect(self.db, timeout=1.0)) as wconn:
                    wconn.execute("INSERT INTO tasks (task_id, task_type, description, created_at,"
                                  " receipt_id) VALUES ('w', 'implement', 'y', 1.0, 'rw')")
                    wconn.commit()
                outcome.append("committed")
            except sqlite3.OperationalError as exc:
                outcome.append(str(exc))

        go = threading.Event()
        thread = threading.Thread(target=writer)
        thread.start()
        with closing(conn):
            t0 = time.monotonic()
            cursor = conn.execute("SELECT * FROM tasks")
            cursor.fetchone()  # the statement is live: its SHARED lock is held
            go.set()
            cursor.fetchall()
            held = time.monotonic() - t0
        thread.join(10)
        self.assertGreater(held, 1.0)
        self.assertEqual(outcome, ["database is locked"])

    def test_chunked_select_reads_every_row_with_sparse_rowids(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM tasks WHERE rowid % 7 = 0")
            conn.execute("INSERT INTO tasks (rowid, task_id, created_at) VALUES (?,?,?)",
                         (10 ** 12, "far", 1.0))
            conn.commit()
            expected = [r[0] for r in conn.execute("SELECT task_id FROM tasks ORDER BY rowid")]
        with closing(metrics_b1._connect_ro(self.db)) as conn:
            got = [r[0] for r in metrics_b1._chunked_select(conn, "tasks", ["task_id"], chunk=5)]
            receipts = metrics_b1._chunked_select(conn, "tokenomics_shadow_receipts", ["task_id"], chunk=5)
        self.assertEqual(got, expected)
        self.assertEqual(len(receipts), ROWS)

    def test_slow_page_halves_the_next_statement(self):
        statements: list[tuple[str, int]] = []
        clock = iter(x * 0.5 for x in range(10 ** 6))  # every statement "takes" 0.5 s
        sleeps: list[float] = []

        with closing(metrics_b1._connect_ro(self.db)) as conn:
            real = conn.execute

            class Spy:
                def execute(self, sql, params=()):
                    statements.append((sql, params[1] if len(params) > 1 else None))
                    return real(sql, params)
            with patch.object(metrics_b1.time, "monotonic", lambda: next(clock)), \
                    patch.object(metrics_b1.time, "sleep", sleeps.append):
                rows = metrics_b1._chunked_select(Spy(), "tasks", ["task_id"], chunk=16)
        self.assertEqual(len(rows), ROWS)
        limits = [limit for _, limit in statements]
        self.assertEqual(limits[:6], [16, 8, 4, 2, 1, 1])
        # The job yields between pages (3x the statement time, capped at 1 s).
        self.assertEqual(len(sleeps), len(statements) - 1)
        self.assertTrue(all(s == 1.0 for s in sleeps))

    def test_missing_and_unreadable_db_degrade_as_before(self):
        missing = self.db.with_name("missing.db")
        self.assertEqual(metrics_b1._receipts(missing, 0, 1), [])
        self.assertIsNone(metrics_b1._task_ids(missing, 0, 1))
        bad = self.db.with_name("bad.db")
        bad.write_bytes(b"not a database" * 100)
        self.assertEqual(metrics_b1._receipts(bad, 0, 1), [])
        self.assertIsNone(metrics_b1._task_ids(bad, 0, 1))
        m8 = metrics_b1._review_followup_metric("alpha", bad, 0, 1)
        self.assertTrue(m8["reason"].startswith("review_followup_db_error:"))


if __name__ == "__main__":
    unittest.main()
