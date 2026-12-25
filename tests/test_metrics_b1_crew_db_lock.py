"""Crew tasks.db reads never hold a long SHARED lock (quota-core#126).

Live crew DBs use journal_mode=delete, so one long read statement blocks every
writer. The readers page through the tables; a writer with a 1 s busy timeout
must commit while a slow read is in progress.
"""

from __future__ import annotations

import contextlib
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
# ~5-9 SQLite VM ops per row here: a single statement over one table runs
# ~2.2 s under this slowdown, a 16-row page ~0.1 s.
SLOW_OPS, SLOW_S = 10, 0.008
_real_sleep = time.sleep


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

    def _slow_connect(self, started: threading.Event, statements: list[str]):
        real = metrics_b1._connect_ro

        def connect(path):
            conn = real(path)

            def slow():
                started.set()
                _real_sleep(SLOW_S)
                return 0
            # Every statement gets slow in proportion to the rows it reads, so a
            # whole-table statement holds its lock for seconds.
            conn.set_progress_handler(slow, SLOW_OPS)
            conn.set_trace_callback(statements.append)
            return conn
        return connect

    def _read_with_writer(self, chunked_select=None):
        """All three readers under one slowdown while a 1 s-timeout writer commits.

        Both arms use this, so they differ only in ``chunked_select``.
        """
        started = threading.Event()
        reading = threading.Event()
        reading.set()
        statements: list[str] = []
        waits: list[float] = []
        errors: list[BaseException] = []

        def writer():
            started.wait(10)
            n = 0
            while reading.is_set() and n < 40:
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

        # The between-page yield is not under test here; a small factor keeps
        # the run short. Page size and statement budget are production values.
        patches = [patch.object(metrics_b1, "_connect_ro", self._slow_connect(started, statements)),
                   patch.object(metrics_b1, "_YIELD_FACTOR", 0.25)]
        if chunked_select is not None:
            patches.append(patch.object(metrics_b1, "_chunked_select", chunked_select))
        thread = threading.Thread(target=writer)
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            thread.start()
            t0 = time.monotonic()
            result = {
                "ids": metrics_b1._task_ids(self.db, 1000.0, 1000.0 + ROWS),
                "receipts": metrics_b1._receipts(self.db, 1000.0, 1000.0 + ROWS),
                "m8": metrics_b1._review_followup_metric("alpha", self.db, 0.0, 10.0 ** 10),
            }
            elapsed = time.monotonic() - t0
            reading.clear()
            thread.join(10)
        return result, elapsed, errors, waits, statements

    def test_writer_commits_within_1s_while_slow_read_runs(self):
        result, elapsed, errors, waits, statements = self._read_with_writer()
        self.assertEqual(errors, [])
        self.assertGreater(elapsed, 2.0, "the read must be slow enough to overlap the writer")
        # Each commit got its lock within the writer's 1 s busy timeout (else
        # errors would hold OperationalError 'database is locked').
        self.assertGreaterEqual(len(waits), 5)
        self.assertEqual(result["ids"], {f"t{i}" for i in range(ROWS)})
        self.assertEqual(len(result["receipts"]), ROWS)
        self.assertFalse(str(result["m8"].get("reason", "")).startswith("review_followup_db_error"))
        # No statement pulls whole rows or the large description column.
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        self.assertTrue(selects)
        for sql in selects:
            self.assertNotIn("*", sql)
            self.assertNotIn("description", sql)

    def test_control_single_statement_readers_block_the_writer(self):
        """Same readers, same slowdown, paging removed: the 1 s writer fails."""
        def one_statement(conn, table, columns, chunk=None):
            sql = f"SELECT {', '.join(columns)} FROM {table}"
            return conn.execute(sql).fetchall()
        _result, _elapsed, errors, _waits, _ = self._read_with_writer(one_statement)
        self.assertTrue(errors, "a single whole-table statement must starve the writer")
        self.assertIn("database is locked", str(errors[0]))

    def test_slow_first_page_is_cut_by_the_budget(self):
        """A page slow from its first row closes at the budget, not at its LIMIT."""
        statements: list[str] = []
        with closing(metrics_b1._connect_ro(self.db)) as conn:
            conn.set_trace_callback(statements.append)
            slowing = [True]  # only the first statement is slow
            conn.set_progress_handler(lambda: (_real_sleep(0.02) if slowing[0] else None) or 0, 5)
            t0 = time.monotonic()
            cursor_times: list[float] = []
            def sleep(seconds):
                cursor_times.append(time.monotonic() - t0)
                slowing[0] = False
            with patch.object(metrics_b1.time, "sleep", sleep):
                rows = metrics_b1._chunked_select(conn, "tasks", ["task_id", "created_at"])
        self.assertEqual(len(rows), ROWS)
        # The first statement ended within the budget plus a couple of rows, far
        # before 16 slow rows would have finished.
        self.assertLess(cursor_times[0], metrics_b1._STATEMENT_BUDGET_S + 0.6)
        limits = [int(sql.rsplit("LIMIT", 1)[1]) for sql in statements if "LIMIT" in sql]
        self.assertEqual(limits[0], metrics_b1._CHUNK_ROWS)
        self.assertLess(limits[1], metrics_b1._CHUNK_ROWS)

    def test_chunked_select_reads_every_row_with_sparse_rowids(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM tasks WHERE rowid % 7 = 0")
            for rowid, task_id in ((10 ** 12, "far"), (2 ** 63 - 1, "max"), (-(2 ** 63), "min")):
                conn.execute("INSERT INTO tasks (rowid, task_id, created_at) VALUES (?,?,?)",
                             (rowid, task_id, 1.0))
            conn.commit()
            expected = [r[0] for r in conn.execute("SELECT task_id FROM tasks ORDER BY rowid")]
        with closing(metrics_b1._connect_ro(self.db)) as conn:
            got = [r[0] for r in metrics_b1._chunked_select(conn, "tasks", ["task_id"], chunk=5)]
            receipts = metrics_b1._chunked_select(conn, "tokenomics_shadow_receipts", ["task_id"], chunk=5)
        self.assertEqual(got, expected)
        self.assertEqual((got[0], got[-1]), ("min", "max"))
        self.assertEqual(len(receipts), ROWS)

    def test_slow_page_halves_the_next_statement(self):
        statements: list[tuple[str, int]] = []
        clock = iter(x * 0.5 for x in range(10 ** 6))  # every statement "takes" 0.5 s
        sleeps: list[float] = []

        with closing(metrics_b1._connect_ro(self.db)) as conn:
            real = conn.execute

            class Spy:
                def execute(self, sql, params=()):
                    statements.append((sql, params[-1]))
                    return real(sql, params)
            with patch.object(metrics_b1.time, "monotonic", lambda: next(clock)), \
                    patch.object(metrics_b1.time, "sleep", sleeps.append):
                rows = metrics_b1._chunked_select(Spy(), "tasks", ["task_id"], chunk=16)
        self.assertEqual(len(rows), ROWS)
        limits = [limit for _, limit in statements]
        # The budget cuts the first page after one row; later pages stay at one row.
        self.assertEqual(limits[:4], [16, 1, 1, 1])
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
