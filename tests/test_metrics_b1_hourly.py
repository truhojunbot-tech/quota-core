"""Hourly B1.3 snapshots recompute recent hours so late receipts settle (#99)."""

from __future__ import annotations

import io
import json
import hashlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from contextlib import redirect_stderr
from itertools import count
from pathlib import Path
from unittest.mock import patch

from quota_core.context_economics import metrics_b1, metrics_b1_hourly
from quota_core.context_economics.metrics_b1 import compute_metrics

H = datetime(2026, 10, 28, 22, tzinfo=timezone.utc)
COMPONENTS = {"uncached_input_tokens": 10, "cache_write_tokens": 10, "cache_read_tokens": 80}


def _clock(start: datetime):
    ticks = count()
    return lambda: start + timedelta(seconds=next(ticks))


class _HourlyFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.crew_root, self.out = root / "crews", root / "out"
        self.hook_log = root / "hooks.jsonl"
        # One event before every window: hook coverage spans them, so stored
        # hours may be rewritten (#128). It is outside every window.
        self.early_hook = json.dumps({"bot": "alpha", "ts": (H - timedelta(hours=6)).isoformat()}) + "\n"
        self.hook_log.write_text(self.early_hook, encoding="utf-8")
        self.db = self.crew_root / "alpha" / "tasks.db"
        self.db.parent.mkdir(parents=True)
        with sqlite3.connect(self.db) as conn:
            conn.execute("CREATE TABLE tokenomics_shadow_receipts "
                         "(task_id TEXT, economics_json TEXT, created_at REAL)")
            conn.execute("CREATE TABLE tasks (task_id TEXT, created_at REAL)")
            conn.execute("INSERT INTO tokenomics_shadow_receipts VALUES (?,?,?)",
                         ("early", json.dumps(COMPONENTS), (H + timedelta(minutes=5)).timestamp()))
            # Created at 22:55, economics_json not yet written at the 23:07 run.
            conn.execute("INSERT INTO tokenomics_shadow_receipts VALUES (?,?,?)",
                         ("late", None, (H + timedelta(minutes=55)).timestamp()))
        # M8 would otherwise shell out to gh for each window.
        patcher = patch.object(metrics_b1, "_review_followup_metric",
                               side_effect=lambda bot, *_: metrics_b1._row(bot, "M8", None, 0, None,
                                                                           "stubbed"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, now: datetime, clock_start: datetime) -> int:
        return metrics_b1_hourly.run(now, self.out, self.crew_root, self.hook_log,
                                     clock=_clock(clock_start))

    def _m1(self, stem: str) -> dict:
        rows = json.loads((self.out / f"{stem}.json").read_text(encoding="utf-8"))
        return next(row for row in rows if row["bot"] == "alpha" and row["metric"] == "M1")

    def _snapshot(self) -> dict[str, bytes]:
        return {path.name: path.read_bytes() for path in sorted(self.out.iterdir())}


class HourlyRecomputeTests(_HourlyFixture):
    def test_late_receipt_is_counted_on_next_run_and_hour_file_rewritten(self):
        first = H + timedelta(hours=1, minutes=7)
        self.assertEqual(self._run(first, first), 0)
        before = self._m1("20261028T22Z")
        self.assertEqual((before["n"], before["value"]), (1, 0.8))

        late = dict(COMPONENTS, cache_read_tokens=20, uncached_input_tokens=70)
        with sqlite3.connect(self.db) as conn:  # economics_json completes at 23:25
            conn.execute("UPDATE tokenomics_shadow_receipts SET economics_json=? "
                         "WHERE task_id='late'", (json.dumps(late),))

        second = first + timedelta(hours=1)
        self.assertEqual(self._run(second, second), 0)
        after = self._m1("20261028T22Z")
        self.assertEqual((after["n"], after["value"]), (2, 100 / 200))
        self.assertGreater(after["computed_at"], before["computed_at"])
        table = (self.out / "20261028T22Z.txt").read_text(encoding="utf-8")
        self.assertTrue(table.startswith(f"computed_at: {after['computed_at']}\n"))
        self.assertTrue((self.out / "20261028T23Z.json").is_file())

    def test_each_run_writes_current_hour_and_recomputes_previous_three(self):
        self._run(H + timedelta(hours=1, minutes=7), H + timedelta(hours=1, minutes=7))
        self.assertEqual(sorted(path.name for path in self.out.glob("*.json")),
                         [f"20261028T{hour}Z.json" for hour in (19, 20, 21, 22)])
        self.assertEqual(list(self.out.glob(".*")), [])  # no staged temp files left

    def test_recompute_is_idempotent_except_computed_at(self):
        now = H + timedelta(hours=1, minutes=7)
        snapshots = []
        for clock_start in (now, now + timedelta(minutes=30)):
            self._run(now, clock_start)
            snapshots.append({path.name: path.read_text(encoding="utf-8")
                              for path in sorted(self.out.iterdir())})
        first, second = snapshots
        self.assertEqual(first.keys(), second.keys())
        changed = 0
        for name in first:
            stamp_a = json.loads(first[name])[0]["computed_at"] if name.endswith(".json") else \
                first[name].splitlines()[0].removeprefix("computed_at: ")
            stamp_b = json.loads(second[name])[0]["computed_at"] if name.endswith(".json") else \
                second[name].splitlines()[0].removeprefix("computed_at: ")
            self.assertNotEqual(stamp_a, stamp_b)
            changed += first[name] != second[name]
            self.assertEqual(first[name].replace(stamp_a, "<T>"), second[name].replace(stamp_b, "<T>"))
        self.assertEqual(changed, len(first))

    def test_failed_recompute_keeps_existing_snapshot(self):
        now = H + timedelta(hours=1, minutes=7)
        self._run(now, now)
        good = (self.out / "20261028T21Z.json").read_bytes()
        stamp = self._m1("20261028T22Z")["computed_at"]
        real = metrics_b1_hourly.compute_metrics

        def flaky(since, until, *args, **kwargs):
            if since == (H - timedelta(hours=1)).timestamp():
                raise OSError("disk hiccup")
            return real(since, until, *args, **kwargs)

        with patch.object(metrics_b1_hourly, "compute_metrics", side_effect=flaky):
            self.assertEqual(self._run(now, now + timedelta(hours=1)), 1)
        self.assertEqual((self.out / "20261028T21Z.json").read_bytes(), good)
        self.assertGreater(self._m1("20261028T22Z")["computed_at"], stamp)

    def test_failed_table_publish_keeps_previous_consistent_pair(self):
        now = H + timedelta(hours=1, minutes=7)
        self._run(now, now)
        before = self._snapshot()
        real_replace = metrics_b1_hourly.os.replace

        def table_fails(src, dst):
            if str(dst).endswith("Z.txt"):
                raise OSError("injected table replace failure")
            return real_replace(src, dst)

        with patch.object(metrics_b1_hourly.os, "replace", side_effect=table_fails):
            self.assertEqual(self._run(now, now + timedelta(hours=1)), 1)
        self.assertEqual(self._snapshot(), before)  # no new JSON, no staged leftovers

    def test_failed_table_staging_keeps_previous_consistent_pair(self):
        now = H + timedelta(hours=1, minutes=7)
        self._run(now, now)
        before = self._snapshot()
        real_stage = metrics_b1_hourly._stage

        def table_fails(path, body):
            if path.suffix == ".txt":
                raise OSError("injected table write failure")
            return real_stage(path, body)

        with patch.object(metrics_b1_hourly, "_stage", side_effect=table_fails):
            self.assertEqual(self._run(now, now + timedelta(hours=1)), 1)
        self.assertEqual(self._snapshot(), before)

    def test_first_publish_failure_leaves_no_half_pair(self):
        now = H + timedelta(hours=1, minutes=7)
        real_replace = metrics_b1_hourly.os.replace

        def table_fails(src, dst):
            if str(dst).endswith("Z.txt"):
                raise OSError("injected table replace failure")
            return real_replace(src, dst)

        with patch.object(metrics_b1_hourly.os, "replace", side_effect=table_fails):
            self.assertEqual(self._run(now, now), 1)
        self.assertEqual(self._snapshot(), {})

    def test_m1_reason_is_no_tasks_db_when_bot_has_no_db(self):
        rows = compute_metrics(H.timestamp(), (H + timedelta(hours=1)).timestamp(),
                               self.crew_root, self.hook_log, bots=["ghost", "alpha"])
        m1 = {row["bot"]: row for row in rows if row["metric"] == "M1"}
        self.assertEqual(m1["ghost"]["reason"], "no_tasks_db")
        with sqlite3.connect(self.db) as conn:
            conn.execute("DELETE FROM tokenomics_shadow_receipts")
        rows = compute_metrics(H.timestamp(), (H + timedelta(hours=1)).timestamp(),
                               self.crew_root, self.hook_log, bots=["alpha"])
        self.assertEqual(rows[0]["reason"], "no_complete_positive_economics_receipts_in_window")

    def test_hook_sources_name_real_segments_not_deleted_join(self):
        rotated = Path(str(self.hook_log) + ".1")
        old_event = {"bot": "alpha", "ts": (H + timedelta(minutes=5)).isoformat(),
                     "head_hash": "old", "bytes_emitted": 100}
        new_event = {"bot": "alpha", "ts": (H + timedelta(minutes=10)).isoformat(),
                     "head_hash": "new", "bytes_emitted": 120}
        rotated.write_text(json.dumps(old_event) + "\n", encoding="utf-8")
        self.hook_log.write_text(self.early_hook + json.dumps(new_event) + "\n", encoding="utf-8")
        now = H + timedelta(hours=1, minutes=7)
        self.assertEqual(self._run(now, now), 0)
        rows = json.loads((self.out / "20261028T22Z.json").read_text(encoding="utf-8"))
        hook_rows = [row for row in rows if row["bot"] == "alpha"
                     and row["metric"] in ("M2", "M4", "M5", "M6")]
        expected = ";".join(
            f"{path}#sha256={hashlib.sha256(path.read_bytes()).hexdigest()}"
            for path in (rotated, self.hook_log))
        self.assertEqual(len(hook_rows), 4)
        self.assertEqual({row["source"] for row in hook_rows}, {expected})
        self.assertTrue(all(str(self.out) not in row["source"] for row in hook_rows))
        self.assertEqual(next(row for row in hook_rows if row["metric"] == "M2")["value"], 2)
        self.assertEqual(next(row for row in hook_rows if row["metric"] == "M4")["value"]["max_bytes"], 120)

        reference_log = self.hook_log.with_name("reference.jsonl")
        reference_log.write_bytes(rotated.read_bytes() + self.hook_log.read_bytes())
        reference = compute_metrics(H.timestamp(), (H + timedelta(hours=1)).timestamp(),
                                    self.crew_root, reference_log)
        self.assertEqual([{key: value for key, value in row.items()
                           if key not in ("source", "computed_at")} for row in rows],
                         [{key: value for key, value in row.items() if key != "source"}
                          for row in reference])

        rotated.unlink()
        self.assertEqual(self._run(now, now + timedelta(minutes=1)), 0)
        rows = json.loads((self.out / "20261028T22Z.json").read_text(encoding="utf-8"))
        current_source = f"{self.hook_log}#sha256={hashlib.sha256(self.hook_log.read_bytes()).hexdigest()}"
        self.assertEqual({row["source"] for row in rows if row["metric"] in ("M2", "M4", "M5", "M6")},
                         {current_source})


class HookCoverageGuardTests(_HourlyFixture):
    """A recompute never replaces a stored hour its hook logs no longer cover (#128)."""

    def _run_logged(self, now: datetime, clock_start: datetime) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stderr(err):
            status = self._run(now, clock_start)
        return status, err.getvalue()

    def test_stored_hour_kept_when_hooks_start_after_window_start(self):
        now = H + timedelta(hours=1, minutes=7)  # windows 22Z, 21Z, 20Z, 19Z
        self.assertEqual(self._run(now, now), 0)
        before = self._snapshot()
        # Rotation: the oldest hook event read is now 21:30Z.
        oldest = H - timedelta(minutes=30)
        self.hook_log.write_text(json.dumps({"bot": "alpha", "ts": oldest.isoformat()}) + "\n",
                                 encoding="utf-8")
        status, err = self._run_logged(now, now + timedelta(hours=1))
        self.assertEqual(status, 0)
        after = self._snapshot()
        for hour in (19, 20, 21):
            for suffix in ("json", "txt"):
                name = f"20261028T{hour}Z.{suffix}"
                self.assertEqual(after[name], before[name], name)
        skips = [line for line in err.splitlines() if "kept stored hour" in line]
        self.assertEqual(len(skips), 3)
        for hour in (19, 20, 21):
            self.assertEqual(sum(f"20261028T{hour}Z" in line and "2026-10-28T21:30:00Z" in line
                                 for line in skips), 1)
        # 22Z starts after the oldest hook event, so it is still rewritten.
        self.assertNotEqual(after["20261028T22Z.json"], before["20261028T22Z.json"])
        self.assertNotIn("20261028T22Z", "".join(skips))

    def test_no_hook_events_never_replace_a_stored_hour(self):
        now = H + timedelta(hours=1, minutes=7)
        self._run(now, now)
        before = self._snapshot()
        self.hook_log.write_text("", encoding="utf-8")
        status, err = self._run_logged(now, now + timedelta(hours=1))
        self.assertEqual(status, 0)
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(sum("kept stored hour" in line for line in err.splitlines()), 4)

    def test_invalid_hook_timestamps_are_not_coverage(self):
        """NaN, -inf and unrepresentable stamps never prove coverage or abort the run."""
        now = H + timedelta(hours=1, minutes=7)  # windows 22Z, 21Z, 20Z, 19Z
        valid = json.dumps({"bot": "alpha", "ts": (H + timedelta(hours=1, minutes=1)).isoformat()})
        cases = {"nan": '{"bot": "alpha", "ts": NaN}\n' + valid + "\n",
                 "neg_inf": '{"bot": "alpha", "ts": -1e999}\n' + valid + "\n",
                 "ms_epoch": '{"bot": "alpha", "ts": 1793226600000}\n',
                 # Valid JSON integer that float() cannot convert (OverflowError).
                 "int_overflow": json.dumps({"bot": "bad", "ts": 10 ** 309}) + "\n" + valid + "\n"}
        for name, hooks in cases.items():
            with self.subTest(case=name):
                for path in self.out.glob("*"):
                    path.unlink()
                self.hook_log.write_text(self.early_hook, encoding="utf-8")
                self.assertEqual(self._run(now, now), 0)
                for suffix in ("json", "txt"):  # 19Z has no stored hour this time
                    (self.out / f"20261028T19Z.{suffix}").unlink()
                before = self._snapshot()
                self.hook_log.write_text(hooks, encoding="utf-8")
                status, err = self._run_logged(now, now + timedelta(hours=1))
                self.assertEqual(status, 0, err)
                after = self._snapshot()
                self.assertEqual({k: v for k, v in after.items() if "T19Z" not in k}, before)
                self.assertIn("20261028T19Z.json", after)
                self.assertIn("20261028T19Z.txt", after)
                skips = [line for line in err.splitlines() if "kept stored hour" in line]
                self.assertEqual(sorted(line.split(":")[0] for line in skips),
                                 [f"metrics_b1_hourly 20261028T{hour}Z" for hour in (20, 21, 22)])

    def test_shared_parsers_ignore_unconvertible_numbers(self):
        for value in (10 ** 309, -(10 ** 309), float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=type(value).__name__):
                self.assertIsNone(metrics_b1._time(value))
                self.assertIsNone(metrics_b1._nonnegative(value))
        self.assertEqual(metrics_b1._time(10), 10.0)
        self.assertEqual(metrics_b1._nonnegative(10), 10.0)

    def test_hour_without_a_stored_file_is_still_written(self):
        self.hook_log.write_text("", encoding="utf-8")
        now = H + timedelta(hours=1, minutes=7)
        self.assertEqual(self._run(now, now), 0)
        self.assertEqual(len(list(self.out.glob("*.json"))), 4)


if __name__ == "__main__":
    unittest.main()
