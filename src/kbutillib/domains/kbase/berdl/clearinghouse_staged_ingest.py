"""The SPARK-NATIVE bulk ingest of a staged delivery (lw-18, waves W3 and W4).

A delivery (:mod:`clearinghouse_delivery`; for W3 the output of ``kbu
clearinghouse vault-shard``, lw-17) is staged to MinIO and read HERE by the
pod's Spark executors with ``spark.read.parquet``. No row is ever materialised
in Python: the integrity check, the type alignment, the fill-only anti-join,
the link-endpoint semi-joins and the append are all Spark plans, and the only
things the driver collects are COUNTS, one aggregate row per table, and
Iceberg snapshot metadata.

Entry point: :meth:`ClearinghouseCapability.ingest_shards` with
``staged_prefix=`` (CLI: ``kbu clearinghouse load DELIVERY_DIR
--staged-prefix s3a://...``), which calls :func:`ingest_staged_delivery`. The
driver-side ``ingest_shards`` path for a pod-local bronze-sharder run is
untouched; it reads files Spark executors cannot see, so it cannot be this.

INPUTS. ``delivery_dir`` is a LOCAL directory holding the delivery's
``delivery.json`` and, for a vault shard, ``vault-shard.json`` (the Parquet
batches need not be there). ``staged_prefix`` is the ``s3a://`` prefix under
which the same ``<table>/<batch_id>.parquet`` layout was uploaded. Anything but
``s3a://`` is refused: pod-local ``file://`` paths are unreadable by the
remote executors (measured, lw18 addendum section 8).

THE UNIT IS ONE TABLE OF ONE SHARD. A vault shard carries ~112 files per large
table; one Spark job per file would spend the wave on job overhead. Each table
of the delivery is read as ONE DataFrame over all its files, filtered, checked
and appended as ONE ``load()``, under ONE fresh execution batch id that every
appended row carries in ``ingest_batch_id`` (the delivery's own ids are kept
in the ledger as provenance). Eight appends per shard, which is what was
measured in-pod.

PER UNIT, IN ORDER, every step before anything is committed:

1. INTEGRITY, from one aggregate row: the files' columns are the table's
   declared columns; the row count equals the manifest's (which, for a vault
   shard, was checked against ``vault-shard.json`` ``rows_per_table`` before
   anything ran); the range column's min/max equal
   the manifest's; no key column is NULL; and no non-string column would be
   NULLed by the cast to its target type (Spark's non-ANSI cast turns a bad
   timestamp into NULL silently, so that is counted, not trusted).
2. ALIGNMENT to the LIVE target schema: lw-17 writes every column as STRING,
   and an append of a STRING ``observed_at`` into a TIMESTAMP column is
   refused by Spark's analyzer (``CANNOT_SAFELY_CAST``). Every column is cast
   to the live table's type, in the live table's order, and ``ingest_batch_id``
   is set to the unit's id. The table dict handed to ``load()`` also carries
   the declared ``schema_sql``, so ``data_lakehouse_ingest`` aligns as well.
3. ONE ROW PER KEY within the unit (a distinct count): fill-only cannot catch
   a duplicate that arrives in the same append.
4. LINK TABLES: both endpoints and the method are PROVEN with semi-joins at
   coverage floor 1.0 (subjects against ``<subject>_entity`` within the
   unit's range, objects against ``<object>_entity``, methods against
   ``method``), and a row whose key is committed with DIFFERENT metadata
   refuses the unit. A refused unit is ledgered ``failed`` and appends nothing.
5. FILL-ONLY: a left-anti-join against ``spark.table(target)`` filtered to
   the unit's ``[hash_min, hash_max]`` on the range column, on the table's
   fill-only key. Nothing is collected.
6. READ LAYOUT: the survivors are ``repartitionByRange`` on the range column
   and ``sortWithinPartitions`` on the key, so each written file covers one
   narrow hash range (the anti-join's shuffle destroys lw-17's sort).
7. The survivors are persisted and COUNTED once, a durable ``started`` line
   carrying that count is fsynced, and the frame is appended through
   ``BerdlCapability.load``. A failed ingest RAISES (``load()`` itself now
   raises, and the result is checked again here).
8. ROWS WRITTEN COME FROM THE SNAPSHOT SUMMARY: the ``added-records`` of the
   snapshots the append created must equal the counted survivors, and their
   ``deleted-records`` must be zero. ``COUNT(*)`` cannot tell "replay wrote 0"
   from "the write failed"; ``added-records`` can (lw18 addendum section 4).

LOCKING. The :class:`~clearinghouse_ingest.NamespaceLock` is held PER UNIT,
not per run, so two shards' loaders interleave table by table. A unit that
finds the lock held backs off and retries, bounded
(:data:`LOCK_ATTEMPTS`, :data:`LOCK_BACKOFF_S`).

RESUME. The ledger and binding live under the execution's state dir exactly as
for ``ingest_shards`` (``run_id`` + fsynced ledger). A committed unit is
skipped; a ``started`` unit is decided by the exact count of rows carrying its
id (``reconcile=True``), and a ``failed`` unit is retried -- fill-only makes
that harmless. A NEW execution over a landed delivery writes 0 rows and calls
``load()`` zero times.

EVERY READ TARGETS THE WRITE NAMESPACE. ``ClearinghouseCapability``'s older
reads are hard-wired to the production namespace (``_FQN_PREFIX``); this path
reads ``f"{write_ns}.{table}"`` throughout, so a rehearsal load fill-onlys
against the rehearsal tables.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from . import clearinghouse_delivery as cd
from . import clearinghouse_ingest as ci
from .clearinghouse_schema import (
    JOIN_KEY_COLUMNS,
    JOIN_TABLE_ENDPOINTS,
    JOIN_TABLES,
    METHOD_TABLE,
    PARAMETER_SET_TABLE,
    table_configs,
)

if TYPE_CHECKING:  # pragma: no cover
    from .clearinghouse_capability import ClearinghouseCapability

__all__ = [
    "STAGED_PREFIX_SCHEME",
    "SHARD_REPORT_FILE",
    "LOCK_ATTEMPTS",
    "LOCK_BACKOFF_S",
    "TARGET_FILE_BYTES",
    "ClearinghouseStagedIngestError",
    "ClearinghouseStagedSnapshotError",
    "validate_staged_prefix",
    "read_staged_delivery",
    "staged_load_rank",
    "staged_units",
    "bind_staged_execution",
    "ingest_staged_delivery",
    "file_range_layout",
]

STAGED_PREFIX_SCHEME = "s3a://"

#: The lw-17 shard report, written next to ``delivery.json``.
SHARD_REPORT_FILE = "vault-shard.json"

#: Bounded lock contention: 6 attempts with 5+10+20+40+60 s between them
#: (~2.25 min). A neighbour shard holds the lock for one table, and the
#: slowest measured table (protein_content) takes ~2 min warm.
LOCK_ATTEMPTS = 6
LOCK_BACKOFF_S = (5.0, 10.0, 20.0, 40.0, 60.0)

#: Target bytes per written data file, from the staged bytes of the unit. It
#: sets ``repartitionByRange``'s partition count: protein_content (~2.1 GB per
#: shard) becomes ~17 range-disjoint files, not 200 tiny ones.
TARGET_FILE_BYTES = 128 * 1024 * 1024

_STRING_TYPES = ("string", "varchar", "char")


class ClearinghouseStagedIngestError(RuntimeError):
    """The staged delivery cannot be ingested as asked. Nothing was written."""


class ClearinghouseStagedSnapshotError(RuntimeError):
    """The append committed, but its snapshot summary does not say what was counted.

    Raised AFTER the rows may have landed. The ledger line is ``failed`` with
    both numbers; a re-run's fill-only drops whatever did land.
    """


# ---------------------------------------------------------------------------
# Pure: the inventory
# ---------------------------------------------------------------------------


def validate_staged_prefix(prefix: str) -> str:
    """Return ``prefix`` without a trailing slash; refuse anything but ``s3a://``."""
    if not isinstance(prefix, str) or not prefix.startswith(STAGED_PREFIX_SCHEME):
        raise ClearinghouseStagedIngestError(
            f"staged ingest: staged_prefix {prefix!r} is not an {STAGED_PREFIX_SCHEME} "
            "URI. The staged Parquet is read by the pod's REMOTE Spark executors, "
            "which cannot see the pod's local disk (file:// fails on the executor), "
            "so MinIO is the only bronze source. Stage the delivery under "
            "s3a://cdm-lake/users-general-warehouse/<user>/... and pass that prefix. "
            "Nothing has been written."
        )
    stripped = prefix.rstrip("/")
    if stripped == STAGED_PREFIX_SCHEME.rstrip("/") or len(stripped) <= len(STAGED_PREFIX_SCHEME):
        raise ClearinghouseStagedIngestError(
            f"staged ingest: staged_prefix {prefix!r} names no bucket or path. "
            "Nothing has been written."
        )
    return stripped


def read_staged_delivery(delivery_dir: str | Path) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Read ``delivery.json`` (required) and ``vault-shard.json`` (when present).

    Reads only the two small JSON files. It does NOT run
    :func:`clearinghouse_delivery.validate_delivery`, which loads every row of
    every batch into the driver and is exactly what this path exists to avoid.
    """
    root = Path(delivery_dir)
    manifest = cd.read_delivery(root)
    report_path = root / SHARD_REPORT_FILE
    report = (
        json.loads(report_path.read_text(encoding="utf-8"))
        if report_path.is_file()
        else None
    )
    if report is not None and report.get("delivery_id") != manifest.get("delivery_id"):
        raise ClearinghouseStagedIngestError(
            f"staged ingest: {report_path} names delivery "
            f"{report.get('delivery_id')!r} but {root / cd.DELIVERY_FILE} is "
            f"{manifest.get('delivery_id')!r}. The two files are from different "
            "runs. Nothing has been written."
        )
    return manifest, report


def staged_load_rank(table: str) -> int:
    """The dependency order: methods -> functions -> entities -> content -> aliases -> links.

    The parameter-set registry precedes ``method`` (a method's
    ``parameter_set_hash`` resolves against it), and ``function_*`` precede
    every other entity type (W3's link objects are functions).
    """
    if table == PARAMETER_SET_TABLE:
        return 0
    if table == METHOD_TABLE:
        return 1
    if table == "function_entity":
        return 2
    if table == "function_content":
        return 3
    if table.endswith("_entity"):
        return 4
    if table.endswith("_content"):
        return 5
    if table.endswith("_alias"):
        return 6
    if table in JOIN_TABLES:
        return 7
    raise ClearinghouseStagedIngestError(
        f"staged ingest: {table!r} is not a table a delivery loads "
        "(parameter_set, method, <type>_entity, <type>_content, <type>_alias or a "
        "joining table). Nothing has been written."
    )


def staged_units(
    manifest: Mapping[str, Any], shard_report: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """One unit per table of the delivery, in dependency order.

    Each unit names its files (relative to the staged prefix), its row count,
    its staged bytes and its range on the table's range column. Rows per table
    are cross-checked against ``vault-shard.json`` ``rows_per_table`` when it
    is given: the report is the producer's own count, so a manifest that
    disagrees with it refuses the delivery.
    """
    by_table: dict[str, list[Mapping[str, Any]]] = {}
    for entry in manifest.get("batches", []):
        by_table.setdefault(str(entry["table"]), []).append(entry)
    expected = dict((shard_report or {}).get("rows_per_table") or {})
    for table in expected:
        if table not in by_table and int(expected[table] or 0) > 0:
            raise ClearinghouseStagedIngestError(
                f"staged ingest: vault-shard.json reports {expected[table]} rows of "
                f"{table!r} but delivery.json lists no batch of it. Nothing has "
                "been written."
            )
    units: list[dict[str, Any]] = []
    for table in sorted(by_table, key=lambda t: (staged_load_rank(t), t)):
        entries = by_table[table]
        rows = sum(int(e.get("rows") or 0) for e in entries)
        if table in expected and int(expected[table]) != rows:
            raise ClearinghouseStagedIngestError(
                f"staged ingest: {table!r}: delivery.json batches sum to {rows} rows "
                f"but vault-shard.json rows_per_table says {expected[table]}. "
                "Nothing has been written."
            )
        nonempty = [e for e in entries if int(e.get("rows") or 0) > 0]
        range_column = ci.range_column_for_table(table)
        units.append(
            {
                "table": table,
                "range_column": range_column,
                "key_columns": list(ci.key_columns_for_table(table)),
                "files": [str(e["file"]) for e in nonempty],
                "source_batch_ids": [str(e["batch_id"]) for e in entries],
                "rows": rows,
                "bytes": sum(int(e.get("bytes") or 0) for e in nonempty),
                "hash_min": min((str(e["hash_min"]) for e in nonempty), default=None),
                "hash_max": max((str(e["hash_max"]) for e in nonempty), default=None),
                "rows_per_table": (int(expected[table]) if table in expected else None),
            }
        )
    return units


def bind_staged_execution(
    *,
    execution_id: str,
    delivery_dir: Path,
    staged_prefix: str,
    namespace: str,
    tenant: str,
    dataset: str,
    manifest: Mapping[str, Any],
    units: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Load an execution's binding, creating it (in memory) on first use.

    A new execution mints one fresh ULID per unit; a resumed one reads back
    exactly what it minted, because those ids are already in the lake and the
    ledger. A resume against another namespace, delivery or staged prefix is
    refused.
    """
    state_dir = ci.execution_state_dir(execution_id)
    existing = ci.read_execution(state_dir)
    if existing:
        for field, wanted in (
            ("namespace", namespace),
            ("source_run_id", manifest.get("delivery_id")),
            ("staged_prefix", staged_prefix),
        ):
            if existing.get(field) != wanted:
                raise ci.ClearinghouseExecutionBindingError(
                    f"staged ingest: execution {execution_id!r} is bound to "
                    f"{field}={existing.get(field)!r} but this call has {wanted!r}. "
                    "An execution's ledger is a statement about one delivery loaded "
                    "into one namespace; use a new run_id for a different one."
                )
        if existing.get("mode") != "staged":
            raise ci.ClearinghouseExecutionBindingError(
                f"staged ingest: execution {execution_id!r} is a driver-side "
                "ingest_shards execution, not a staged one. Use a new run_id."
            )
        return existing
    inventory = [
        {**dict(unit), "batch_id": ci.new_execution_id(), "order": position}
        for position, unit in enumerate(units)
    ]
    return {
        "execution_id": execution_id,
        "mode": "staged",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "shard_dir": str(Path(delivery_dir).resolve()),
        "staged_prefix": staged_prefix,
        "namespace": namespace,
        "tenant": tenant,
        "dataset": dataset,
        "source_run_id": manifest.get("delivery_id"),
        "delivery_schema_version": manifest.get("delivery_schema_version"),
        "inventory": inventory,
    }


def _declared_schema_sql(table: str) -> str:
    for config in table_configs():
        if config["name"] == table:
            return str(config["schema_sql"])
    raise ClearinghouseStagedIngestError(f"staged ingest: no declared schema for {table!r}")


def _type_name(data_type: Any) -> str:
    getter = getattr(data_type, "typeName", None)
    name = getter() if callable(getter) else type(data_type).__name__
    return str(name).lower()


def _is_string(data_type: Any) -> bool:
    return _type_name(data_type).startswith(_STRING_TYPES)


def _validated_bound(table: str, value: Any, where: str) -> str:
    if table == METHOD_TABLE:
        from .clearinghouse_capability import schema_method_ok  # noqa: PLC0415

        if not isinstance(value, str) or not schema_method_ok(value):
            raise ci.ClearinghouseBatchIntegrityError(
                f"staged ingest: {where} {value!r} is not a valid method_name."
            )
        return value
    return ci.validate_hex64(str(value), where=where)


def _functions() -> Any:
    """``pyspark.sql.functions``, imported only when a session exists (in-pod)."""
    from pyspark.sql import functions  # noqa: PLC0415

    return functions


# ---------------------------------------------------------------------------
# The verb
# ---------------------------------------------------------------------------


def ingest_staged_delivery(
    cap: "ClearinghouseCapability",
    delivery_dir: str | Path,
    *,
    staged_prefix: str,
    run_id: str | None = None,
    dry_run: bool = False,
    reconcile: bool = False,
    tenant: str,
    dataset: str,
) -> dict[str, Any]:
    """Ingest a staged delivery, Spark-native, fill-only and resumably.

    See the module docstring for the contract. ``cap`` has already refused
    off-pod.

    Returns:
        ``{"run_id", "execution_id", "source_run_id", "namespace",
        "state_dir", "staged_prefix", "dry_run", "mode": "staged",
        "rows_written": <sum of snapshot added-records this call>,
        "tables": [per-unit report]}``. Each unit report carries ``name``,
        ``batch_id``, ``action`` (``ingest``, ``skip``, ``reconcile``,
        ``refused``, ``failed``, ``empty`` or -- dry run -- ``would_ingest``),
        ``rows_expected`` (the manifest's), ``rows_in``,
        ``rows_dropped_present``, ``rows_ingested`` (= the snapshot's
        ``added-records``), ``added_records``, ``snapshot_ids`` and, when the
        unit did not land, ``failures``.

    Raises:
        ClearinghouseStagedIngestError: Bad prefix, unreadable inventory, no
            Spark session, or a target table missing a column. Nothing written.
        ClearinghouseNamespaceLockedError: The lock stayed held through every
            bounded retry.
        ClearinghouseLedgerAmbiguousError / ClearinghouseReconcileMismatchError:
            A ``started`` unit, as for ``ingest_shards``.
        ClearinghouseIngestFailedError / BerdlIngestFailedError: The append
            failed. Its ledger line is ``failed``.
        ClearinghouseStagedSnapshotError: The snapshot summary disagrees with
            the counted survivors.
    """
    from .clearinghouse_capability import (  # noqa: PLC0415 - circular at import
        ClearinghouseLedgerAmbiguousError,
        ClearinghouseReconcileMismatchError,
        ClearinghouseSchemaPreflightError,
    )

    prefix = validate_staged_prefix(staged_prefix)
    root = Path(delivery_dir)
    manifest, shard_report = read_staged_delivery(root)
    units = staged_units(manifest, shard_report)

    write_ns = cap._assert_write_target(dataset=dataset, tenant=tenant)
    spark = cap._spark_session()
    if spark is None:
        raise ClearinghouseStagedIngestError(
            "staged ingest: the capability has no Spark session, and this path is "
            "Spark-native by construction. Nothing has been written."
        )
    F = _functions()

    # SCHEMA PREFLIGHT, against the live tables of the WRITE namespace: every
    # unit's table must exist and carry exactly the declared columns. Nothing
    # is written and load() is never reached if not.
    live_schemas: dict[str, Any] = {}
    findings: list[str] = []
    for unit in units:
        table = unit["table"]
        declared = [c for c, _t in cd.expected_columns(table)]
        try:
            fields = list(spark.table(_fqn(write_ns, table)).schema.fields)
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            findings.append(f"{table}: cannot be read in {write_ns} ({type(exc).__name__}: {exc})")
            continue
        live = [f.name for f in fields]
        if sorted(live) != sorted(declared):
            findings.append(
                f"{table}: live columns {sorted(live)} are not the declared {sorted(declared)}"
            )
            continue
        live_schemas[table] = fields
    if findings:
        raise ClearinghouseSchemaPreflightError(
            f"staged ingest: refusing to load into {write_ns!r}:\n  "
            + "\n  ".join(findings)
            + "\nNothing has been written and load() has been called zero times."
        )

    execution_id = run_id or ci.new_execution_id()
    binding = bind_staged_execution(
        execution_id=execution_id,
        delivery_dir=root,
        staged_prefix=prefix,
        namespace=write_ns,
        tenant=tenant,
        dataset=dataset,
        manifest=manifest,
        units=units,
    )
    state_dir = ci.execution_state_dir(execution_id)
    ledger = ci.ExecutionLedger(state_dir)
    context = _Context(
        cap=cap,
        spark=spark,
        F=F,
        prefix=prefix,
        write_ns=write_ns,
        tenant=tenant,
        dataset=dataset,
        execution_id=execution_id,
        ledger=ledger,
        live_schemas=live_schemas,
        reconcile=reconcile,
        dry_run=dry_run,
        ambiguous_error=ClearinghouseLedgerAmbiguousError,
        mismatch_error=ClearinghouseReconcileMismatchError,
    )
    if not dry_run:
        ci.write_execution(state_dir, binding)

    # Units run in dependency order, so a unit that fails or is refused STOPS
    # the run: a later content, alias or link table of the same shard would
    # otherwise land rows describing entities that were never written. A dry
    # run writes nothing and keeps going, so it reports every unit's verdict.
    reports: list[dict[str, Any]] = []
    stopped_by: str | None = None
    for unit in binding["inventory"]:
        if stopped_by is not None:
            reports.append({
                "name": unit["table"],
                "batch_id": unit["batch_id"],
                "action": "not_attempted",
                "failures": [
                    f"{unit['table']}: not attempted because {stopped_by} failed "
                    "earlier in this run; fix it and re-run (the ledger resumes)"
                ],
                "rows_ingested": 0,
                "added_records": 0,
                "snapshot_ids": [],
            })
            continue
        report = context.run_unit(unit)
        reports.append(report)
        if report.get("action") in _FAILED_ACTIONS and not dry_run:
            stopped_by = str(unit["table"])
    failed_units = [str(r["name"]) for r in reports if r.get("action") in _FAILED_ACTIONS]
    return {
        "ok": not failed_units,
        "failed_units": failed_units,
        "mode": "staged",
        "run_id": execution_id,
        "execution_id": execution_id,
        "source_run_id": manifest.get("delivery_id"),
        "namespace": write_ns,
        "state_dir": str(state_dir),
        "staged_prefix": prefix,
        "dry_run": dry_run,
        "lock": None,
        "coverage_floor": 1.0,
        "rows_written": sum(int(r.get("added_records") or 0) for r in reports),
        "tables": reports,
    }


#: Unit actions that mean the unit's rows did NOT land and the run is not done.
_FAILED_ACTIONS = frozenset({"failed", "refused", "not_attempted"})


def _fqn(write_ns: str, table: str, *suffix: str) -> str:
    from .clearinghouse_capability import _quote_fqn  # noqa: PLC0415

    return _quote_fqn(".".join((write_ns, table, *suffix)), "spark")


class _Context:
    """One execution's state while its units run (keeps the per-unit code flat)."""

    def __init__(self, **values: Any) -> None:
        self.__dict__.update(values)

    # -- lock ----------------------------------------------------------------

    def _acquire(self) -> Any:
        lock = ci.NamespaceLock(self.write_ns)
        attempts = int(self.cap._staged_lock_attempts)
        backoff = tuple(self.cap._staged_lock_backoff_s)
        for attempt in range(1, attempts + 1):
            try:
                lock.acquire(execution_id=self.execution_id)
                return lock
            except ci.ClearinghouseNamespaceLockedError:
                if attempt == attempts:
                    raise
                delay = backoff[min(attempt - 1, len(backoff) - 1)] if backoff else 0.0
                self.cap._staged_lock_sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    # -- one unit --------------------------------------------------------------

    def run_unit(self, unit: Mapping[str, Any]) -> dict[str, Any]:
        table = str(unit["table"])
        batch_id = ci.validate_batch_id(str(unit["batch_id"]))
        base_report = {
            "name": table,
            "batch_id": batch_id,
            "source_batch_ids": list(unit.get("source_batch_ids") or []),
            "files": len(unit.get("files") or []),
            "rows_expected": int(unit.get("rows") or 0),
        }
        record = self.ledger.records().get(batch_id)
        if record is not None and record.get("state") == ci.LEDGER_COMMITTED:
            return {
                **base_report,
                "action": "reconcile" if record.get("reconciled") else "skip",
                "rows_in": record.get("rows_in"),
                "rows_dropped_present": record.get("rows_dropped_present"),
                "rows_ingested": record.get("rows_ingested"),
                "added_records": 0,
                "snapshot_ids": record.get("snapshot_ids"),
                "ledger_added_records": record.get("added_records"),
            }
        if int(unit.get("rows") or 0) == 0:
            if not self.dry_run:
                self.ledger.append(
                    {**self._base(unit), "state": ci.LEDGER_COMMITTED, "rows_in": 0,
                     "rows_dropped_present": 0, "rows_ingested": 0, "expected_rows": 0,
                     "added_records": 0, "snapshot_ids": [], "load_called": False}
                )
            return {**base_report, "action": "empty", "rows_in": 0,
                    "rows_dropped_present": 0, "rows_ingested": 0, "added_records": 0,
                    "snapshot_ids": []}
        if self.dry_run:
            return self._process(unit, base_report, record=None)
        lock = self._acquire()
        try:
            if record is not None and record.get("state") == ci.LEDGER_STARTED:
                decided = self._reconcile(unit, record)
                if decided is not None:
                    return {**base_report, **decided}
            return self._process(unit, base_report, record=record)
        finally:
            lock.release()

    def _base(self, unit: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "execution_id": self.execution_id,
            "batch_id": str(unit["batch_id"]),
            "table": str(unit["table"]),
            "namespace": self.write_ns,
            "mode": "staged",
            "source_batch_ids": list(unit.get("source_batch_ids") or []),
            "rows_manifest": int(unit.get("rows") or 0),
        }

    def _count_unit_rows(self, table: str, batch_id: str) -> int:
        F = self.F
        return int(
            self.spark.table(_fqn(self.write_ns, table))
            .filter(F.col("ingest_batch_id") == F.lit(ci.validate_batch_id(batch_id)))
            .count()
        )

    def _reconcile(self, unit: Mapping[str, Any], record: Mapping[str, Any]) -> dict[str, Any] | None:
        table = str(unit["table"])
        batch_id = str(unit["batch_id"])
        if not self.reconcile:
            raise self.ambiguous_error(
                f"staged ingest: execution {self.execution_id!r} has unit {batch_id!r} "
                f"({table}) at state 'started' with no terminal line: the process "
                "died around the append and whether its rows landed is unknown. "
                "Re-run with reconcile=True to decide it by the exact count of rows "
                "carrying this batch id."
            )
        expected = int(record.get("expected_rows") or 0)
        counted = self._count_unit_rows(table, batch_id)
        if counted == expected:
            self.ledger.append(
                {**self._base(unit), "state": ci.LEDGER_COMMITTED,
                 "rows_in": record.get("rows_in"),
                 "rows_dropped_present": record.get("rows_dropped_present"),
                 "rows_ingested": counted, "expected_rows": expected,
                 "added_records": None, "snapshot_ids": None, "reconciled": True}
            )
            return {"action": "reconcile", "rows_in": record.get("rows_in"),
                    "rows_dropped_present": record.get("rows_dropped_present"),
                    "rows_ingested": counted, "added_records": 0, "snapshot_ids": None}
        if counted == 0 and expected > 0:
            return None  # retry the same unit under a new started line
        raise self.mismatch_error(
            f"staged ingest: reconcile of unit {batch_id!r} ({table}, {self.write_ns}) "
            f"counted {counted} rows carrying that ingest_batch_id but the ledger "
            f"expected {expected}. This is a PARTIAL append; the run stops. Remove "
            "the rows carrying this id and resume."
        )

    def _fail(self, unit, base_report, failures, *, action, extra=None) -> dict[str, Any]:
        if not self.dry_run:
            self.ledger.append(
                {**self._base(unit), "state": ci.LEDGER_FAILED, "error": "; ".join(failures),
                 **(extra or {})}
            )
        return {**base_report, "action": action, "failures": list(failures),
                "rows_ingested": 0, "added_records": 0, "snapshot_ids": [], **(extra or {})}

    def _process(self, unit, base_report, *, record) -> dict[str, Any]:
        F = self.F
        table = str(unit["table"])
        batch_id = str(unit["batch_id"])
        keys = list(unit["key_columns"])
        range_column = str(unit["range_column"])
        fields = self.live_schemas[table]
        declared = [c for c, _t in cd.expected_columns(table)]
        paths = [f"{self.prefix}/{relative}" for relative in unit["files"]]
        lo = _validated_bound(table, unit["hash_min"], f"{table} hash_min")
        hi = _validated_bound(table, unit["hash_max"], f"{table} hash_max")

        # 1. INTEGRITY -- one scan, one aggregate row.
        raw = self.spark.read.parquet(*paths)
        if sorted(raw.columns) != sorted(declared):
            return self._fail(unit, base_report, [
                f"{table}: staged files carry columns {sorted(raw.columns)}, not the "
                f"declared {sorted(declared)}"], action="failed")
        null_key = None
        for column in keys:
            term = F.col(column).isNull()
            null_key = term if null_key is None else (null_key | term)
        aggregates = [
            F.count(F.lit(1)).alias("n"),
            F.min(F.col(range_column)).alias("lo"),
            F.max(F.col(range_column)).alias("hi"),
            F.sum(F.when(null_key, 1).otherwise(0)).alias("null_keys"),
        ]
        cast_columns = [f for f in fields if not _is_string(f.dataType)]
        for f in cast_columns:
            aggregates.append(
                F.sum(
                    F.when(F.col(f.name).isNotNull() & F.col(f.name).cast(f.dataType).isNull(), 1)
                    .otherwise(0)
                ).alias(f"lossy__{f.name}")
            )
        stats = _row_dict(raw.agg(*aggregates).first())
        rows_in = int(stats.get("n") or 0)
        failures: list[str] = []
        # (unit["rows"] already equals vault-shard.json rows_per_table: staged_units refused otherwise.)
        if rows_in != int(unit["rows"]):
            failures.append(f"{table}: staged files hold {rows_in} rows; the manifest says {unit['rows']}")
        if (stats.get("lo"), stats.get("hi")) != (lo, hi):
            failures.append(
                f"{table}: {range_column} spans [{stats.get('lo')}, {stats.get('hi')}]; "
                f"the manifest says [{lo}, {hi}]"
            )
        if int(stats.get("null_keys") or 0):
            failures.append(f"{table}: {stats['null_keys']} row(s) have a NULL key column {keys}")
        for f in cast_columns:
            lossy = int(stats.get(f"lossy__{f.name}") or 0)
            if lossy:
                failures.append(
                    f"{table}: {lossy} non-null {f.name} value(s) do not cast to "
                    f"{_type_name(f.dataType)} (the cast would write NULL)"
                )
        if failures:
            return self._fail(unit, base_report, failures, action="failed", extra={"rows_in": rows_in})

        # 2. ALIGNMENT to the live schema, in its order; the unit's batch id.
        aligned = raw.select(*[
            (F.lit(batch_id) if f.name == "ingest_batch_id" else F.col(f.name))
            .cast(f.dataType).alias(f.name)
            for f in fields
        ])

        # 3. ONE ROW PER KEY within the unit.
        distinct_keys = int(aligned.select(*keys).distinct().count())
        if distinct_keys != rows_in:
            return self._fail(unit, base_report, [
                f"{table}: {rows_in - distinct_keys} row(s) repeat a key {keys} within "
                "the unit; fill-only cannot catch a duplicate inside one append"],
                action="refused", extra={"rows_in": rows_in})

        target = self.spark.table(_fqn(self.write_ns, table))
        in_range = target.filter(F.col(range_column).between(lo, hi))

        # 4. LINKS: endpoints and method proven, metadata conflicts refused.
        endpoint_checks: dict[str, Any] | None = None
        if table in JOIN_TABLES:
            if self.dry_run:
                endpoint_checks = {"checked": False, "reason": (
                    "dry run: endpoints this delivery carries are not committed yet")}
            else:
                endpoint_checks, link_failures = self._link_checks(table, aligned, in_range, lo, hi)
                if link_failures:
                    return self._fail(unit, base_report, link_failures, action="refused",
                                      extra={"rows_in": rows_in, "endpoint_checks": endpoint_checks})

        # 5. FILL-ONLY, range-scoped, in Spark.
        survivors = aligned.join(in_range.select(*keys), on=keys, how="left_anti")

        if self.dry_run:
            would = int(survivors.count())
            return {**base_report, "action": "would_ingest", "rows_in": rows_in,
                    "rows_dropped_present": rows_in - would, "rows_ingested": 0,
                    "would_ingest": would, "added_records": 0, "snapshot_ids": [],
                    "endpoint_checks": endpoint_checks}

        # 6. READ LAYOUT: one narrow hash range per written file.
        partitions = max(1, math.ceil(int(unit.get("bytes") or 0) / int(self.cap._staged_target_file_bytes)))
        laid_out = survivors.repartitionByRange(partitions, F.col(range_column)).sortWithinPartitions(*keys)

        # 7. COUNT ONCE (persisted), durable started line, append.
        laid_out = laid_out.persist()
        try:
            expected_rows = int(laid_out.count())
            dropped = rows_in - expected_rows
            if expected_rows == 0:
                self.ledger.append(
                    {**self._base(unit), "state": ci.LEDGER_COMMITTED, "rows_in": rows_in,
                     "rows_dropped_present": dropped, "rows_ingested": 0, "expected_rows": 0,
                     "added_records": 0, "snapshot_ids": [], "load_called": False}
                )
                return {**base_report, "action": "ingest", "rows_in": rows_in,
                        "rows_dropped_present": dropped, "rows_ingested": 0,
                        "added_records": 0, "snapshot_ids": [], "endpoint_checks": endpoint_checks}
            before = self._snapshots(table)
            self.ledger.append(
                {**self._base(unit), "state": ci.LEDGER_STARTED, "rows_in": rows_in,
                 "rows_dropped_present": dropped, "expected_rows": expected_rows,
                 "partitions": partitions}
            )
            try:
                result = self.cap._get_capability().load(
                    dataset=self.dataset,
                    tables=[{"name": table, "mode": "append",
                             "schema_sql": _declared_schema_sql(table)}],
                    tenant=self.tenant,
                    namespace=self.write_ns,
                    dataframes={table: laid_out},
                )
                self.cap._check_postflight(result, [table])
            except Exception as exc:
                self.ledger.append(
                    {**self._base(unit), "state": ci.LEDGER_FAILED, "rows_in": rows_in,
                     "rows_dropped_present": dropped, "expected_rows": expected_rows,
                     "error": f"{type(exc).__name__}: {exc}"}
                )
                raise
            # 8. ROWS WRITTEN, from the snapshot summary.
            after = self._snapshots(table)
            new = {sid: summary for sid, summary in after.items() if sid not in before}
            added = sum(_summary_int(s, "added-records") for s in new.values())
            deleted = sum(_summary_int(s, "deleted-records") for s in new.values())
            if not new or added != expected_rows or deleted:
                message = (
                    f"staged ingest: {table} unit {batch_id}: load() returned, but the "
                    f"{len(new)} new snapshot(s) {sorted(new)} report added-records={added} "
                    f"and deleted-records={deleted}; {expected_rows} survivors were counted "
                    "and an append deletes nothing. Treating the append as FAILED."
                )
                self.ledger.append(
                    {**self._base(unit), "state": ci.LEDGER_FAILED, "rows_in": rows_in,
                     "rows_dropped_present": dropped, "expected_rows": expected_rows,
                     "added_records": added, "deleted_records": deleted,
                     "snapshot_ids": sorted(new), "error": message}
                )
                raise ClearinghouseStagedSnapshotError(message)
            self.ledger.append(
                {**self._base(unit), "state": ci.LEDGER_COMMITTED, "rows_in": rows_in,
                 "rows_dropped_present": dropped, "rows_ingested": added,
                 "expected_rows": expected_rows, "added_records": added,
                 "snapshot_ids": sorted(new), "load_called": True, "partitions": partitions}
            )
            return {**base_report, "action": "ingest", "rows_in": rows_in,
                    "rows_dropped_present": dropped, "rows_ingested": added,
                    "added_records": added, "snapshot_ids": sorted(new),
                    "endpoint_checks": endpoint_checks, "partitions": partitions}
        finally:
            laid_out.unpersist()

    def _link_checks(self, table, aligned, in_range, lo, hi) -> tuple[dict[str, Any], list[str]]:
        F = self.F
        subject_type, object_type = JOIN_TABLE_ENDPOINTS[table]
        spaces = (
            ("subject_hash", self.spark.table(_fqn(self.write_ns, f"{subject_type}_entity"))
             .filter(F.col("entity_hash").between(lo, hi)), "entity_hash", f"{subject_type}_entity"),
            ("object_hash", self.spark.table(_fqn(self.write_ns, f"{object_type}_entity")),
             "entity_hash", f"{object_type}_entity"),
            ("method_name", self.spark.table(_fqn(self.write_ns, METHOD_TABLE)), "method_name",
             METHOD_TABLE),
        )
        checks: dict[str, Any] = {"checked": True, "coverage_floor": 1.0}
        failures: list[str] = []
        for column, space, space_column, space_table in spaces:
            distinct = aligned.select(column).distinct()
            total = int(distinct.count())
            resolved = int(
                distinct.join(space.select(F.col(space_column).alias(column)), on=[column],
                              how="left_semi").count()
            )
            checks[column] = {"distinct": total, "resolved": resolved, "against": space_table}
            if resolved != total:
                failures.append(
                    f"{table}: {total - resolved} of {total} distinct {column} value(s) "
                    f"resolve to no row of {space_table} (coverage floor 1.0); a link to "
                    "something nothing holds is an orphan"
                )
        committed = in_range.select(
            *[F.col(c) for c in JOIN_KEY_COLUMNS], F.col("metadata").alias("committed_metadata")
        )
        conflicts = int(
            aligned.join(committed, on=list(JOIN_KEY_COLUMNS), how="inner")
            # Null-safe: ``!=`` is NULL when either side is NULL, which would
            # pass a committed NULL against an incoming value as "no conflict".
            .filter(~F.col("metadata").eqNullSafe(F.col("committed_metadata")))
            .count()
        )
        checks["metadata_conflicts"] = conflicts
        if conflicts:
            failures.append(
                f"{table}: {conflicts} row(s) have the same key (subject_hash, object_hash, "
                "relation, method_name, link_key) as a committed row but different metadata"
            )
        return checks, failures

    def _snapshots(self, table: str) -> dict[str, Mapping[str, Any]]:
        """``{snapshot_id: summary}`` from the table's Iceberg ``snapshots`` metadata."""
        rows = self.cap._run(
            f"SELECT snapshot_id, summary FROM {_fqn(self.write_ns, table, 'snapshots')}",
            params=None,
            engine="spark",
        )
        out: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            sid = row.get("snapshot_id")
            if sid is None:
                continue
            summary = row.get("summary") or {}
            if not isinstance(summary, Mapping):
                summary = dict(summary)
            out[str(sid)] = summary
        return out


def _row_dict(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, Mapping):
        return dict(row)
    as_dict = getattr(row, "asDict", None)
    return dict(as_dict()) if callable(as_dict) else dict(row)


def _summary_int(summary: Mapping[str, Any], key: str) -> int:
    value = summary.get(key)
    if value in (None, ""):
        return 0
    return int(value)


# ---------------------------------------------------------------------------
# Layout verification (lw-19 runs this against the rehearsal tables)
# ---------------------------------------------------------------------------


def file_range_layout(
    cap: "ClearinghouseCapability", table: str, *, write_ns: str
) -> dict[str, Any]:
    """Per data file, the min/max of the table's range column, and any overlap.

    Reads ``<table>.files`` (Iceberg metadata, one row per live data file)
    through ``readable_metrics.<range column>.lower_bound/upper_bound``. Two
    files OVERLAP when their ranges intersect; a range-clustered table has
    none. Returns ``{"table", "range_column", "files": [{"file_path", "lo",
    "hi", "record_count"}], "overlapping_pairs": n, "examples": [...]}``.
    """
    column = ci.range_column_for_table(table)
    rows = cap._run(
        f"SELECT file_path, record_count, "
        f"readable_metrics.{column}.lower_bound AS lo, "
        f"readable_metrics.{column}.upper_bound AS hi "
        f"FROM {_fqn(write_ns, table, 'files')}",
        params=None,
        engine="spark",
    )
    files = sorted(
        (
            {"file_path": r.get("file_path"), "lo": r.get("lo"), "hi": r.get("hi"),
             "record_count": r.get("record_count")}
            for r in rows
            if r.get("lo") is not None and r.get("hi") is not None
        ),
        key=lambda f: (str(f["lo"]), str(f["hi"])),
    )
    overlaps: list[tuple[str, str]] = []
    for i, left in enumerate(files):
        for right in files[i + 1:]:
            if str(right["lo"]) > str(left["hi"]):
                break
            overlaps.append((str(left["file_path"]), str(right["file_path"])))
    return {
        "table": table,
        "range_column": column,
        "files": files,
        "overlapping_pairs": len(overlaps),
        "examples": overlaps[:5],
    }
