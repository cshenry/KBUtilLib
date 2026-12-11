"""Local check results, count baselines, and the explorer's check-job API."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock
from uuid import uuid4

from . import checks

DEFAULT_STATE_PATH = Path("~/.kbutillib/clearinghouse-explorer/state.sqlite")


@dataclass(frozen=True)
class Baseline:
    baseline_id: int
    name: str
    captured_at: str
    counts: dict[str, int]


def _json(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=lambda item: item.isoformat(),
    )


def _from_json(payload):
    result = json.loads(payload)
    result["tables_read"] = tuple(result["tables_read"])
    return checks.CheckResult(**result)


def _can_reuse(result):
    return (
        result.current
        and result.status not in {"error", "skipped"}
        and result.namespace == checks.NAMESPACE
        and result.rules_version == checks.CHECK_RULES_VERSION
        and set(result.tables_read) == result.snapshots_read.keys()
        and result.check_id != "inventory"
    )


def is_current(result, reader):
    """Check the main references without consulting cached layouts."""
    if not _can_reuse(result):
        return False
    try:
        missing = result.metrics.get("missing_tables", ())
        if missing and set(missing).intersection(reader.table_names(fresh=True)):
            return False
        return reader.snapshot_vector(result.tables_read) == result.snapshots_read
    except RuntimeError:
        return False


class State:
    """SQLite state used by both synchronous callers and background jobs."""

    def __init__(self, path=None, *, spark_jobs=False):
        self.spark_jobs = spark_jobs
        self.path = Path(path if path is not None else DEFAULT_STATE_PATH).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS check_results (
                    namespace TEXT NOT NULL,
                    check_id TEXT NOT NULL,
                    rules_version INTEGER NOT NULL,
                    snapshot_vector TEXT NOT NULL,
                    baseline_id INTEGER NOT NULL,
                    ran_at TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    PRIMARY KEY (namespace, check_id, rules_version, snapshot_vector, baseline_id)
                );
                CREATE INDEX IF NOT EXISTS check_results_latest
                    ON check_results (namespace, check_id, rules_version, baseline_id, ran_at DESC);
                CREATE TABLE IF NOT EXISTS baselines (
                    baseline_id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    counts_json TEXT NOT NULL
                );
            """)

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.path)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def record(self, result):
        """Store the outcome of a check attempt, including errors and refusals."""
        vector = _json(sorted(result.snapshots_read.items()))
        with self._db() as connection:
            connection.execute(
                """
                INSERT INTO check_results VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (namespace, check_id, rules_version, snapshot_vector, baseline_id)
                DO UPDATE SET ran_at = excluded.ran_at, result_json = excluded.result_json
                WHERE excluded.ran_at >= check_results.ran_at
            """,
                (
                    result.namespace,
                    result.check_id,
                    result.rules_version,
                    vector,
                    result.baseline_id or 0,
                    result.ran_at,
                    _json(asdict(result)),
                ),
            )
        return result

    def latest_result(self, check_id):
        """Return the latest attempt for the active rules and baseline."""
        with self._db() as connection:
            baseline = (
                self._latest_baseline(connection)
                if check_id == "baseline-drift"
                else None
            )
            row = connection.execute(
                """
                SELECT result_json FROM check_results
                WHERE namespace = ? AND check_id = ? AND rules_version = ? AND baseline_id = ?
                ORDER BY ran_at DESC LIMIT 1
            """,
                (
                    checks.NAMESPACE,
                    check_id,
                    checks.CHECK_RULES_VERSION,
                    baseline.baseline_id if baseline else 0,
                ),
            ).fetchone()
        return _from_json(row[0]) if row else None

    def current_result(self, check_id, reader):
        """Return a reusable result, recomputing inventory on every request."""
        if check_id == "inventory":
            return self.run(check_id, reader)
        result = self.latest_result(check_id)
        if result is None:
            return None
        if is_current(result, reader):
            return result
        # Main may have rolled back to another vector that was already checked.
        # Compare the resulting key, with the active baseline and rules.
        try:
            snapshots = reader.snapshot_vector(checks.CHECKS[check_id].tables)
        except RuntimeError:
            return None
        return self._cached_result(check_id, snapshots, result.baseline_id)

    def _cached_result(self, check_id, snapshots, baseline_id):
        with self._db() as connection:
            row = connection.execute(
                """
                SELECT result_json FROM check_results
                WHERE namespace = ? AND check_id = ? AND rules_version = ?
                AND snapshot_vector = ? AND baseline_id = ?
            """,
                (
                    checks.NAMESPACE,
                    check_id,
                    checks.CHECK_RULES_VERSION,
                    _json(sorted(snapshots.items())),
                    baseline_id or 0,
                ),
            ).fetchone()
        candidate = _from_json(row[0]) if row else None
        if candidate is not None and _can_reuse(candidate):
            return candidate
        return None

    def run(self, check_id, reader, *, timeout_s=None):
        baseline = self.latest_baseline() if check_id == "baseline-drift" else None
        return self.record(
            checks.run_check(
                check_id, reader, baseline=baseline, timeout_s=timeout_s,
                spark_job=self.spark_jobs and checks.CHECKS[check_id].cost_class == "scan",
            )
        )

    @staticmethod
    def _latest_baseline(connection):
        row = connection.execute("""
            SELECT baseline_id, name, captured_at, counts_json FROM baselines
            ORDER BY captured_at DESC, baseline_id DESC LIMIT 1
        """).fetchone()
        return Baseline(*row[:3], json.loads(row[3])) if row is not None else None

    def latest_baseline(self):
        with self._db() as connection:
            return self._latest_baseline(connection)

    def _save_baseline(self, name, counts):
        if not isinstance(name, str) or not name.strip():
            raise ValueError("A baseline name is required")
        if (
            not isinstance(counts, dict)
            or not counts
            or any(
                not isinstance(key, str)
                or not key
                or type(value) is not int
                or value < 0
                for key, value in counts.items()
            )
        ):
            raise ValueError(
                "Expected a non-empty mapping of table names to nonnegative integer counts"
            )
        captured = checks._utc_now()
        with self._db() as connection:
            cursor = connection.execute(
                "INSERT INTO baselines (name, captured_at, counts_json) VALUES (?, ?, ?)",
                (name, captured, _json(counts)),
            )
            return Baseline(cursor.lastrowid, name, captured, counts)

    def baseline_import(self, name, path):
        with Path(path).open(encoding="utf-8") as stream:
            counts = json.load(stream)
        if isinstance(counts, dict) and "verify_result" in counts:
            try:
                counts = counts["verify_result"]["counts"]
            except (KeyError, TypeError) as exc:
                raise ValueError(
                    "Expected verify_result.counts in baseline import"
                ) from exc
        return self._save_baseline(name, counts)

    def baseline_capture(self, name, reader):
        result = self.run("counts", reader)
        if not result.current or not result.metrics.get("counts"):
            raise ValueError(f"Cannot capture a current baseline: {result.summary}")
        return self._save_baseline(name, result.metrics["counts"])

    def table_badge(self, table, reader):
        """Return a color, tooltip text, and the contributing table-page results."""
        if table not in checks.TABLE_COLUMNS:
            raise ValueError(f"Unknown clearinghouse table {table!r}")
        contributions = []
        live = self.current_result("inventory", reader)
        inventory_status = live.status
        if live.status == "fail" and table not in live.metrics["missing_tables"]:
            inventory_status = "advisory" if live.metrics["extras"] else "pass"
        contributions.append(
            {
                "check_id": "inventory",
                "status": inventory_status,
                "summary": live.summary,
                "current": live.current,
            }
        )
        applicable = {
            check_id: self.latest_result(check_id)
            for check_id, check in checks.CHECKS.items()
            if table in check.tables
        }
        needed = dict.fromkeys(
            table_read
            for result in applicable.values()
            if result is not None
            for table_read in result.tables_read
        )
        try:
            snapshots = reader.snapshot_vector(needed)
        except RuntimeError:
            # An inaccessible table should not invalidate unrelated results.
            snapshots = None
        for check_id, result in applicable.items():
            status = "never-run"
            current = False
            summary = "Check has not run"
            if result is not None:
                if snapshots is None:
                    current = is_current(result, reader)
                else:
                    missing = set(result.metrics.get("missing_tables", ()))
                    current = (
                        _can_reuse(result)
                        and missing.issubset(live.metrics.get("missing_tables", ()))
                        and all(
                            snapshots[t] == s for t, s in result.snapshots_read.items()
                        )
                    )
                    expected = checks.CHECKS[check_id].tables
                    if not current and all(t in snapshots for t in expected):
                        cached = self._cached_result(
                            check_id,
                            {t: snapshots[t] for t in expected},
                            result.baseline_id,
                        )
                        if cached is not None:
                            result, current = cached, True
                status = (
                    result.status
                    if current or result.status in {"error", "skipped"}
                    else "stale"
                )
                summary = result.summary
            contributions.append(
                {
                    "check_id": check_id,
                    "status": status,
                    "summary": summary,
                    "current": current,
                }
            )

        if any(row["status"] == "fail" and row["current"] for row in contributions):
            color = "red"
        elif all(row["status"] == "pass" and row["current"] for row in contributions):
            color = "green"
        else:
            color = "amber"
        return {
            "color": color,
            "results": contributions,
            "tooltip": "\n".join(
                f"{row['check_id']}: {row['status']}" for row in contributions
            ),
        }


def baseline_import(name, path, *, state_path=None):
    return State(state_path).baseline_import(name, path)


def baseline_capture(name, reader, *, state_path=None):
    return State(state_path).baseline_capture(name, reader)


class CheckJobs:
    """Coalesce concurrent requests in one explorer app and persist outcomes."""

    def __init__(self, state, *, max_workers=2):
        self.state = state
        self._pool = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="clearinghouse-check"
        )
        self._lock = Lock()
        self._active = {}
        self._jobs = {}

    def start(self, check_id, reader):
        if check_id not in checks.CHECKS:
            raise KeyError(check_id)
        key = (checks.NAMESPACE, check_id)
        with self._lock:
            previous = self._active.get(key)
            if previous is not None and not self._jobs[previous][1].done():
                return previous
            job_id = uuid4().hex
            future = self._pool.submit(self.state.run, check_id, reader)
            self._active[key] = job_id
            self._jobs[job_id] = (check_id, future)
            return job_id

    def poll(self, job_id):
        with self._lock:
            check_id, future = self._jobs[job_id]
        job = {"job_id": job_id, "check_id": check_id, "status": "queued"}
        if future.done():
            try:
                job.update(status="complete", result=asdict(future.result()))
            except Exception:
                job.update(status="error", error="Check job could not complete")
        elif future.running():
            job["status"] = "running"
        return job

    def close(self):
        self._pool.shutdown()


def check_router(state, reader, *, jobs=None):
    """Build the check routes for mounting in the explorer web app."""
    from fastapi import APIRouter, HTTPException

    router = APIRouter()
    runner = jobs if jobs is not None else CheckJobs(state)

    @router.post("/api/checks/{check_id}/run", status_code=202)
    def start(check_id: str):
        try:
            return {"job_id": runner.start(check_id, reader)}
        except KeyError:
            raise HTTPException(404, "Unknown check") from None

    @router.get("/api/jobs/{job_id}")
    def poll(job_id: str):
        try:
            return runner.poll(job_id)
        except KeyError:
            raise HTTPException(404, "Unknown job") from None

    @router.get("/api/tables/{table}/badge")
    def table_badge(table: str):
        if table not in checks.TABLE_COLUMNS:
            raise HTTPException(404, "Unknown table")
        return state.table_badge(table, reader)

    if jobs is None:
        router.add_event_handler("shutdown", runner.close)
    return router
