"""Hourly B1.3 snapshot writer with a settle-window recompute (issue #99).

Each run writes ``<YYYYMMDDTHH>Z.json`` and ``.txt`` for the last complete UTC
hour H, and recomputes H-1..H-``recompute_hours`` in place. Receipts created
inside an hour can complete their ``economics_json`` after that hour's first
snapshot; the recompute lets those late receipts land without a new store or
schedule. Every file records ``computed_at``; writes are temp file + rename.

A stored hour is only replaced when the hook logs read this run reach back to
its start (#128): after a rotation the recompute would see no hook events for
it and drop every hook-only bot. Crew tasks.db tables are read once per run for
all windows (#129).

All source paths are caller-supplied. Sources are only read.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator

from .agent_crew_adapter import _iter_jsonl
from .metrics_b1 import CrewReads, _time, compute_metrics, format_table

RECOMPUTE_HOURS = 3
RETENTION = timedelta(days=14)
HOUR_FILE = re.compile(r"^(\d{8}T\d{2})Z\.(json|txt)$")


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def hour_windows(now: datetime, recompute_hours: int = RECOMPUTE_HOURS
                 ) -> list[tuple[datetime, datetime]]:
    """Last complete UTC hour first, then the ``recompute_hours`` before it."""
    until = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return [(until - timedelta(hours=back + 1), until - timedelta(hours=back))
            for back in range(recompute_hours + 1)]


@contextmanager
def hook_input(current: Path, scratch_dir: Path) -> Iterator[tuple[Path, str]]:
    """Join hook segments and identify the real bytes used by the reader."""
    rotated = Path(str(current) + ".1")
    segments = [path for path in (rotated, current) if path.is_file()]
    if not segments:
        yield current, str(current)  # Preserve metrics_b1's missing-source reason.
        return
    with tempfile.NamedTemporaryFile(dir=scratch_dir, prefix=".hook-", suffix=".tmp",
                                     delete=False) as temp:
        joined = Path(temp.name)
        try:
            sources = []
            for index, path in enumerate(segments):
                last_byte = b""
                digest = hashlib.sha256()
                with path.open("rb") as source:
                    while block := source.read(1024 * 1024):
                        temp.write(block)
                        digest.update(block)
                        last_byte = block[-1:]
                sources.append(f"{path}#sha256={digest.hexdigest()}")
                if index < len(segments) - 1 and last_byte not in (b"", b"\n"):
                    temp.write(b"\n")
            temp.flush()
            yield joined, ";".join(sources)
        finally:
            joined.unlink(missing_ok=True)


def _coverage_stamp(value: object) -> float | None:
    """A hook ``ts`` usable as coverage: finite and a representable UTC time."""
    at = _time(value)
    if at is None or not math.isfinite(at):
        return None
    try:
        datetime.fromtimestamp(at, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return at


def earliest_hook_at(path: Path) -> float | None:
    """Timestamp of the oldest valid hook event in ``path``, or None if it has none.

    NaN, infinities and out-of-range stamps (e.g. epoch milliseconds) are not
    coverage: NaN compares false against every window start, and -inf would
    claim coverage of every hour.
    """
    stamps = (_coverage_stamp(event.get("ts")) for event in _iter_jsonl(path))
    return min((at for at in stamps if at is not None), default=None)


def _stage(path: Path, body: str) -> Path:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".metrics-", suffix=".tmp", delete=False) as temp:
        staged = Path(temp.name)
        try:
            temp.write(body)
            temp.flush()
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
    return staged


def _publish(json_path: Path, body: str, table_path: Path, table: str) -> None:
    """Replace an hour's JSON/table pair, or leave the previous pair untouched.

    Both bodies are staged before either file moves. If the table cannot be
    published, the JSON is rolled back, so readers never see a new JSON next to
    an old table.
    """
    staged: list[Path] = []
    try:
        staged.append(_stage(json_path, body))
        staged.append(_stage(table_path, table))
        previous = None
        if json_path.exists():
            previous = json_path.with_name(f".metrics-{json_path.name}.prev")
            previous.unlink(missing_ok=True)
            os.link(json_path, previous)
            staged.append(previous)
        os.replace(staged[0], json_path)
        try:
            os.replace(staged[1], table_path)
        except BaseException:
            if previous is not None:
                os.replace(previous, json_path)
            else:
                json_path.unlink(missing_ok=True)
            raise
    finally:
        for path in staged:
            path.unlink(missing_ok=True)


def render(rows: list[dict[str, object]], computed_at: str) -> tuple[str, str]:
    """JSON and table bodies; ``computed_at`` is the only run-dependent field."""
    stamped = [{**row, "computed_at": computed_at} for row in rows]
    return (json.dumps(stamped, sort_keys=True) + "\n",
            f"computed_at: {computed_at}\n{format_table(rows)}\n")


def _prune(output_dir: Path, cutoff: datetime) -> None:
    for path in output_dir.iterdir():
        match = HOUR_FILE.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        try:
            hour = datetime.strptime(match.group(1), "%Y%m%dT%H").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if hour < cutoff:
            path.unlink()


def run(now: datetime, output_dir: str | Path, crew_root: str | Path, hook_log: str | Path,
        *, memory_db: str | Path | None = None, transcript_root: str | Path | None = None,
        lifecycle_log: str | Path | None = None,
        recompute_hours: int = RECOMPUTE_HOURS,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> int:
    """Write H and rewrite H-1..H-n. Returns 0, or 1 if any window failed.

    A failed recompute keeps the earlier snapshot; only a window with no file
    yet gets an error file, so a transient failure never erases a good table.
    A stored hour that starts before the oldest hook event read is kept as is.
    """
    output = Path(output_dir).expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    windows = hour_windows(now, recompute_hours)
    status = 0
    crew_reads = CrewReads([(since.timestamp(), until.timestamp()) for since, until in windows])
    with hook_input(Path(hook_log).expanduser().resolve(), output) as (hooks, hook_source):
        oldest_hook = earliest_hook_at(hooks)
        for since, until in windows:
            stem = since.strftime("%Y%m%dT%H") + "Z"
            json_path, table_path = output / f"{stem}.json", output / f"{stem}.txt"
            if json_path.exists() and (oldest_hook is None or oldest_hook > since.timestamp()):
                oldest = "none" if oldest_hook is None else _stamp(
                    datetime.fromtimestamp(oldest_hook, timezone.utc))
                print(f"metrics_b1_hourly {stem}: kept stored hour; hook coverage starts "
                      f"{oldest}, after the window start", file=sys.stderr)
                continue
            try:
                rows = compute_metrics(since.timestamp(), until.timestamp(), crew_root, hooks,
                                       memory_db=memory_db, transcript_root=transcript_root,
                                       lifecycle_log=lifecycle_log, crew_reads=crew_reads)
                for row in rows:
                    if row.get("source") == str(hooks):
                        row["source"] = hook_source
                computed_at = _stamp(clock())
                body, table = render(rows, computed_at)
                _publish(json_path, body, table_path, table)
            except Exception as error:  # one bad window must not cost the others
                status = 1
                reason = str(error) or type(error).__name__
                print(f"metrics_b1_hourly {stem}: {reason}", file=sys.stderr)
                if json_path.exists():
                    continue
                computed_at = _stamp(clock())
                try:
                    _publish(json_path, json.dumps([{
                        "bot": None, "metric": "error", "value": None, "reason": reason,
                        "since": _stamp(since), "until": _stamp(until),
                        "computed_at": computed_at}], sort_keys=True) + "\n",
                        table_path, f"computed_at: {computed_at}\nmetrics_b1 error: {reason}\n")
                except OSError as write_error:
                    print(f"metrics_b1_hourly {stem}: {write_error}", file=sys.stderr)
    _prune(output, windows[0][0] - RETENTION)
    return status


def main(argv: list[str] | None = None, *, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write the last complete UTC hour and recompute the hours before it")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--crew-root", type=Path, required=True)
    parser.add_argument("--hook-log", type=Path, required=True,
                        help="current hook JSONL; a rotated '<path>.1' is joined before it")
    parser.add_argument("--memory-db", type=Path)
    parser.add_argument("--transcript-root", type=Path)
    parser.add_argument("--lifecycle-log", type=Path)
    parser.add_argument("--recompute-hours", type=int, default=RECOMPUTE_HOURS)
    args = parser.parse_args(argv)
    if args.recompute_hours < 0:
        parser.error("--recompute-hours must be >= 0")
    started = time.monotonic()
    status = run(now or datetime.now(timezone.utc), args.output_dir, args.crew_root,
                 args.hook_log, memory_db=args.memory_db, transcript_root=args.transcript_root,
                 lifecycle_log=args.lifecycle_log, recompute_hours=args.recompute_hours)
    print(f"metrics_b1_hourly: {args.recompute_hours + 1} windows in "
          f"{time.monotonic() - started:.1f}s", file=sys.stderr)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
