"""Read-only integrity checks over the clearinghouse's physical tables."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from time import monotonic

from ..domains.ai.embeddings.translate import translate_dna
from ..domains.identity import standardizers
from ..domains.kbase.berdl import clearinghouse_links as links
from ..domains.kbase.berdl import clearinghouse_schema as schema
from ..domains.kbase.berdl.clearinghouse_capability import (
    ClearinghouseCapability,
    _quote_fqn,
)
from ..domains.kbase.berdl.clearinghouse_ingest import key_columns_for_table
from ..domains.kbase.berdl.clearinghouse_reader import (
    BerdlDeadlineExceeded,
    BerdlTransportError,
    ClearinghouseReader,
    Read,
    _Bindings,
    _qualified,
    _Section,
    _worker,
    sql_literal,
)

CHECK_RULES_VERSION = 1
NAMESPACE = schema.CLEARINGHOUSE_NAMESPACE
MAX_DETAILS = 20
TABLE_COLUMNS = {
    config["name"]: dict(column.split() for column in config["schema_sql"].split(", "))
    for config in schema.table_configs()
}
TABLES = tuple(TABLE_COLUMNS)
JOIN_TABLES = schema.JOIN_TABLES
METHOD = schema.METHOD_TABLE
PARAMETER_SET = schema.PARAMETER_SET_TABLE
ENTITIES = tuple(schema.table_name(kind, "entity") for kind in schema.ENTITY_TYPES)
CONTENTS = tuple(schema.table_name(kind, "content") for kind in schema.ENTITY_TYPES)
ALIASES = tuple(schema.table_name(kind, "alias") for kind in schema.ENTITY_TYPES)
RESULTS = tuple(schema.table_name(kind, "result") for kind in schema.ENTITY_TYPES)
ENTITY_CONTENT = tuple(zip(ENTITIES, CONTENTS))
HASH_COLUMNS = {
    table: tuple(column for column in columns if column.endswith("_hash"))
    for table, columns in TABLE_COLUMNS.items()
}
SEMANTIC_REQUIRED_COLUMNS = {
    table: tuple(
        dict.fromkeys(
            (
                *links.SERVER_COLUMNS,
                *HASH_COLUMNS[table],
                *key_columns_for_table(table),
                *(schema.METHOD_IDENTITY_COLUMNS if table == METHOD else ()),
            )
        )
    )
    for table in TABLES
}
WAVES_METHOD_EXPECTATIONS = {
    "source_dataset": r"^[a-z0-9][a-z0-9._-]*:.+@.+",
    "algorithm": r"^[a-z0-9][a-z0-9._-]*$",
}
_HASH_PATTERN = rf"^[0-9a-f]{{{schema._HASH_HEX_CHARS}}}$"
PREIMAGE = {
    "gene": "sequence",
    "protein": "sequence",
    "function": "definition",
    "ontology_term": "term_id",
}


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    status: str
    summary: str
    details_rows: list[dict]
    tables_read: tuple[str, ...]
    snapshots_read: dict[str, int | str | None]
    cost_class: str
    ran_at: str
    engine: str
    current: bool = True
    namespace: str = NAMESPACE
    rules_version: int = CHECK_RULES_VERSION
    baseline_id: int | None = None
    metrics: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Check:
    tables: tuple[str, ...]
    cost_class: str
    run: Callable[..., CheckResult]


CHECKS: dict[str, Check] = {}


class CheckSkipped(RuntimeError):
    pass


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class _Run:
    def __init__(self, reader, baseline, spark_job=False):
        self.reader = reader
        self.baseline = baseline
        self.engine = "trino"
        self.session = None
        self.spark_job = spark_job
        self.snapshots = {}

    def layout(self, table):
        # Layouts are cached for planning, but a layout from a previous
        # snapshot cannot bound a query against newly committed data files.
        cached = self.reader._layouts.get(table)
        if cached and (
            cached[1].snapshot_id != self.snapshots[table]
            or cached[1].metadata_error is not None
        ):
            self.reader._layouts.pop(table, None)
        return self.reader.layout(table)

    def budget(self, reads):
        self.reader._metadata_map(
            self.layout, dict.fromkeys(read.table for read in reads)
        )
        plan = self.reader.plan(reads)
        if plan.engine == "skipped":
            self.engine = plan.engine
            if plan.reason == "scan-budget":
                raise CheckSkipped(f"run in-pod (estimated {plan.est_bytes} bytes)")
            unavailable = [
                table
                for table in dict.fromkeys(read.table for read in reads)
                if self.reader.layout(table).total_bytes is None
            ]
            raise CheckSkipped(f"{plan.reason}: {', '.join(unavailable)}")
        if (self.spark_job or plan.engine == "spark") and self.session is None:
            self.engine = "spark"
            self.session = _worker(
                lambda: self.reader.capability.spark_session().newSession(),
                self.reader._remaining(),
            )

    def table(self, table):
        ref = _qualified(table)
        return _quote_fqn(ref, "spark") if self.engine == "spark" else ref

    def query(self, sql, limit=MAX_DETAILS, bindings=None):
        return self.reader._query(
            sql,
            limit,
            bindings,
            engine="spark" if self.session is not None else "trino",
            spark_session=self.session,
        )

    def complete(self, sql):
        if not self.reader.off_pod:
            return self.query(sql, None)
        rows = self.query(sql, 1000)
        if len(rows) >= 1000:
            raise CheckSkipped(
                "run in-pod (complete result exceeds REST response budget)"
            )
        return rows

    def sample(self, table, n, where=None):
        bind = _Bindings(self.reader.off_pod, spark=self.engine == "spark")
        conditions = self.reader._conditions(Read(table, where), bind)
        return self.query(
            f"SELECT * FROM {self.table(table)} WHERE {conditions} ORDER BY RANDOM()",
            n,
            bind,
        )


def _register(check_id, cost, tables):
    def register(rule):
        @wraps(rule)
        def check(
            reader: ClearinghouseReader, *, baseline=None, timeout_s=None, spark_job=False
        ) -> CheckResult:
            ran_at = _utc_now()
            run = _Run(reader, baseline, spark_job)
            timeout = (
                timeout_s
                if timeout_s is not None
                else (1800 if cost == "scan" else reader.timeout_s)
            )
            if not 0 < timeout < float("inf"):
                raise ValueError("A check deadline must be positive and finite")
            deadline = monotonic() + timeout
            parent = reader._active.get()
            if parent is not None:
                deadline = min(deadline, parent.deadline)
            context = reader._active.set(_Section(deadline))
            status, summary, details, metrics = "error", "", [], {}
            stable = False
            absent = []
            try:
                try:
                    if spark_job and reader.off_pod:
                        run.engine = "skipped"
                        raise CheckSkipped("Run this Spark check in-pod")
                    # Inventory itself is a live catalog read without a table snapshot.
                    if tables:
                        present = reader.table_names()
                        absent = [table for table in tables if table not in present]
                        run.snapshots = reader.snapshot_vector(
                            t for t in tables if t in present
                        )
                    if absent:
                        status = "fail" if check_id == "schema-drift" else "error"
                        summary, details = (
                            "Declared tables are missing",
                            [
                                {"table": table, "issue": "missing table"}
                                for table in absent
                            ],
                        )
                        metrics["missing_tables"] = absent
                    else:
                        status, summary, details, metrics = rule(run)
                except CheckSkipped as exc:
                    status, summary = "skipped", str(exc)
                except (
                    RuntimeError,
                    ValueError,
                    TypeError,
                    KeyError,
                    IndexError,
                ) as exc:
                    status, summary = "error", str(exc)
                if len(run.snapshots) + len(absent) == len(tables):
                    after = reader.snapshot_vector(run.snapshots)
                    stable = (
                        status not in {"error", "skipped"} and after == run.snapshots
                    )
                    if absent:
                        stable &= not set(absent).intersection(
                            reader.table_names(fresh=True)
                        )
                    if not stable and status not in {"error", "skipped"}:
                        summary += (
                            " (stale at birth: snapshots changed during the check)"
                        )
            except RuntimeError as exc:
                if status not in {"error", "skipped"} or not summary:
                    status, summary = "error", str(exc)
            finally:
                reader._active.reset(context)
            return CheckResult(
                check_id,
                status,
                summary,
                details[:MAX_DETAILS],
                tuple(run.snapshots),
                run.snapshots,
                cost,
                ran_at,
                run.engine,
                current=stable,
                baseline_id=baseline.baseline_id
                if baseline is not None and check_id == "baseline-drift"
                else None,
                metrics=metrics,
            )

        CHECKS[check_id] = Check(tuple(dict.fromkeys(tables)), cost, check)
        return check

    return register


def run_check(check_id: str, reader: ClearinghouseReader, **kwargs) -> CheckResult:
    """Run a named check through the same snapshot and budget guards."""
    return CHECKS[check_id].run(reader, **kwargs)


def _findings(rows, failure, passed, *, advisory=False):
    return (
        ("advisory" if advisory else "fail", failure, rows, {})
        if rows
        else ("pass", passed, [], {})
    )


@_register("inventory", "metadata", ())
def inventory(run):
    names = run.reader.table_names(fresh=True)
    missing = sorted(set(TABLES) - names)
    extras = sorted(names - set(TABLES))
    details = [{"table": table, "issue": "missing"} for table in missing]
    details.extend({"table": table, "issue": "undeclared"} for table in extras)
    status = "fail" if missing else "advisory" if extras else "pass"
    return (
        status,
        f"{len(TABLES) - len(missing)}/{len(TABLES)} declared tables, {len(extras)} extras",
        details,
        {"missing_tables": missing, "extras": extras},
    )


def _column_type(dtype):
    dtype = dtype.lower().strip()
    return {
        "string": "varchar",
        "int": "integer",
        "long": "bigint",
        "timestamp": "timestamp(6) with time zone",
    }.get(dtype, dtype)


@_register("schema-drift", "metadata", TABLES)
def schema_drift(run):
    details = []

    def describe(table):
        rows = run.query(f"DESCRIBE {_qualified(table)}", None)
        rows = [{key.lower(): value for key, value in row.items()} for row in rows]
        return {row["column"]: _column_type(row["type"]) for row in rows}

    for (table, columns), actual in zip(
        TABLE_COLUMNS.items(), run.reader._metadata_map(describe, TABLES)
    ):
        expected = {column: _column_type(dtype) for column, dtype in columns.items()}
        for column in sorted(expected.keys() | actual.keys()):
            if expected.get(column) != actual.get(column):
                details.append(
                    {
                        "table": table,
                        "column": column,
                        "expected": expected.get(column),
                        "actual": actual.get(column),
                    }
                )
        if actual == expected and tuple(actual) != tuple(expected):
            details.append(
                {
                    "table": table,
                    "issue": "column order",
                    "actual": list(actual),
                    "expected": list(expected),
                }
            )
    return _findings(
        details, "Declared and stored schemas differ", "Declared schemas match"
    )


def _file_counts(run, tables):
    def read(table):
        try:
            rows = run.query(
                "SELECT count(*) AS file_count, sum(record_count) AS record_count, "
                f"sum(file_size_in_bytes) AS file_size_in_bytes FROM {_qualified(table, 'files')}",
                1,
            )
        except BerdlTransportError as exc:
            if exc.status not in {503, 404} or isinstance(exc, BerdlDeadlineExceeded):
                raise
            return None, str(exc)
        row = rows[0]
        if row["record_count"] is None and row["file_count"] != 0:
            return None, "Files returned without record counts"
        return int(row["record_count"] or 0), None

    counts, unavailable = {}, {}
    for table, (count, error) in zip(tables, run.reader._metadata_map(read, tables)):
        if error is not None:
            unavailable[table] = error
        else:
            counts[table] = count
    return counts, unavailable


@_register("counts", "metadata", TABLES)
def counts(run):
    values, unavailable = _file_counts(run, TABLES)
    details = [
        {"table": table, "issue": "metadata-unavailable", "error": error}
        for table, error in unavailable.items()
    ]
    details.extend({"table": table, "count": count} for table, count in values.items())
    return (
        "advisory" if unavailable else "pass",
        f"{sum(values.values()):,} rows across {len(values)} tables; {len(unavailable)} counts unavailable",
        details,
        {"counts": values, "unavailable": unavailable},
    )


@_register("baseline-drift", "metadata", TABLES)
def baseline_drift(run):
    if run.baseline is None:
        raise CheckSkipped("No recorded baseline")
    values, unavailable = _file_counts(run, TABLES)
    baseline = run.baseline.counts
    changes, unbaselined = [], []
    for table in values:
        if table not in baseline:
            unbaselined.append(
                {"table": table, "count": values[table], "issue": "unbaselined"}
            )
        elif values[table] != baseline[table]:
            changes.append(
                {
                    "table": table,
                    "count": values[table],
                    "baseline": baseline[table],
                    "delta": values[table] - baseline[table],
                }
            )
    changes.sort(key=lambda row: row["delta"])
    status = (
        "fail"
        if any(row["delta"] < 0 for row in changes)
        else ("advisory" if changes or unbaselined or unavailable else "pass")
    )
    return (
        status,
        f"{len(changes)} changed counts against baseline {run.baseline.name}",
        [
            *changes,
            *(
                {"table": table, "issue": "unbaselined"}
                for table in unavailable
                if table not in baseline
            ),
            *unbaselined,
            *(
                {"table": table, "issue": "metadata-unavailable"}
                for table in unavailable
            ),
        ],
        {
            "counts": values,
            "unavailable": unavailable,
            "unbaselined": sorted(set(TABLES) - baseline.keys()),
        },
    )


@_register("entity-content-count", "metadata", (*ENTITIES, *CONTENTS))
def entity_content_count(run):
    values, unavailable = _file_counts(run, (*ENTITIES, *CONTENTS))
    mismatches = [
        {
            "table": content,
            "entity_table": entity,
            "entity_count": values[entity],
            "content_count": values[content],
        }
        for entity, content in ENTITY_CONTENT
        if entity in values and content in values and values[entity] != values[content]
    ]
    if unavailable and not mismatches:
        raise CheckSkipped(f"metadata-unavailable: {', '.join(unavailable)}")
    return _findings(
        mismatches,
        "Entity and content counts differ",
        "Entity and content counts agree",
    )


def _partitions(run, table, *, tolerate_missing=False):
    try:
        return run.reader._partitions(table, "method_name")
    except BerdlTransportError as exc:
        if (
            tolerate_missing
            and exc.status in {404, 503}
            and not isinstance(exc, BerdlDeadlineExceeded)
        ):
            return None
        raise


@_register("method-partitions", "metadata", (METHOD, *JOIN_TABLES))
def method_partitions(run):
    run.budget([Read(METHOD)])
    names = {
        row["method_name"]
        for row in run.complete(f"SELECT method_name FROM {run.table(METHOD)}")
    }
    missing, unavailable = [], []
    partitions_by_table = run.reader._metadata_map(
        lambda table: _partitions(run, table, tolerate_missing=True),
        JOIN_TABLES,
    )
    for table, partitions in zip(JOIN_TABLES, partitions_by_table):
        if partitions is None:
            unavailable.append(
                {"table": table, "issue": "partition metadata unavailable"}
            )
            continue
        for row in partitions:
            method = (row.get("partition") or {}).get("method_name")
            if method is None or method not in names:
                missing.append({"table": table, "method_name": method})
    if missing:
        return _findings(missing, "Partitions reference undeclared methods", "")
    return _findings(
        unavailable,
        "Partition metadata unavailable",
        "Partition methods are declared",
        advisory=True,
    )


def _methods(run):
    run.budget([Read(METHOD)])
    return run.complete(f"SELECT * FROM {run.table(METHOD)}")


@_register("method-grammar", "metadata", (METHOD,))
def method_grammar(run):
    details = []
    for row in _methods(run):
        name = row["method_name"]
        missing = [
            column for column in schema.METHOD_IDENTITY_COLUMNS if row[column] is None
        ]
        if (
            missing
            or not isinstance(name, str)
            or len(name) > schema.METHOD_NAME_MAX_LENGTH
            or not schema.METHOD_NAME_PATTERN.fullmatch(name)
        ):
            details.append(
                {"table": METHOD, "method_name": name, "null_columns": missing}
            )
    return _findings(details, "Invalid method identity", "Method identities are valid")


@_register("method-spec-drift", "metadata", (METHOD,))
def method_spec_drift(run):
    details = [
        {
            "table": METHOD,
            "method_name": row["method_name"],
            "column": column,
            "value": row[column],
        }
        for row in _methods(run)
        for column, pattern in WAVES_METHOD_EXPECTATIONS.items()
        if not isinstance(row[column], str) or not re.fullmatch(pattern, row[column])
    ]
    return _findings(
        details,
        "Method provenance differs from the wave naming conventions",
        "Methods follow the wave naming conventions",
        advisory=True,
    )


@_register("layout", "metadata", TABLES)
def layout(run):
    details, concerns = [], []
    plans = run.reader._metadata_map(
        lambda table: run.reader.plan(table, (HASH_COLUMNS[table][0],)),
        TABLES,
    )
    for table, plan in zip(TABLES, plans):
        row = {
            "table": table,
            "lookup": plan.cost_class,
            "est_bytes": plan.est_bytes,
            "reason": plan.reason,
        }
        if plan.est_bytes is None or plan.cost_class == "scan" and not plan.allowed:
            concerns.append(row)
        else:
            details.append(row)
    return (
        "advisory" if concerns else "pass",
        f"{len(concerns)} layouts need attention",
        concerns + details,
        {"layouts": {row["table"]: row for row in concerns + details}},
    )


def _duplicates(run, table):
    key = ", ".join(key_columns_for_table(table))
    extra = ""
    order = ""
    if table == PARAMETER_SET:
        extra = (
            ", COUNT(DISTINCT canonical_json) + "
            "CASE WHEN COUNT(canonical_json) < COUNT(*) THEN 1 ELSE 0 END AS variants"
        )
        order = " ORDER BY variants DESC"
    return run.query(
        f"SELECT {key}, COUNT(*) AS duplicate_count{extra} FROM {run.table(table)} "
        f"GROUP BY {key} HAVING COUNT(*) > 1{order}"
    )


@_register("dup-keys", "scan", TABLES)
def dup_keys(run):
    run.budget([Read(table) for table in TABLES])
    failures, advisories = [], []
    for table in TABLES:
        for row in _duplicates(run, table):
            target = (
                advisories
                if table == PARAMETER_SET and row["variants"] == 1
                else failures
            )
            target.append({"table": table, **row})
    if failures:
        return _findings(
            failures + advisories, "Duplicate keys or conflicting parameter sets", ""
        )
    return _findings(
        advisories, "Redundant parameter-set rows", "Keys are unique", advisory=True
    )


def _anti_join(run, table, column, target, target_column):
    keys = schema.JOIN_KEY_COLUMNS if table in JOIN_TABLES else ("entity_hash",)
    projection = ", ".join(f"a.{key}" for key in keys)
    rows = run.query(
        f"SELECT {projection} FROM {run.table(table)} a LEFT JOIN {run.table(target)} b "
        f"ON a.{column} = b.{target_column} WHERE b.{target_column} IS NULL"
    )
    return [
        {"table": table, "column": column, "missing_from": target, **row}
        for row in rows
    ]


@_register("entity-content-1to1", "scan", (*ENTITIES, *CONTENTS))
def entity_content_1to1(run):
    edges = [
        (left, right) for pair in ENTITY_CONTENT for left, right in (pair, pair[::-1])
    ]
    run.budget([Read(table) for edge in edges for table in edge])
    details = [
        row
        for table, target in edges
        for row in _anti_join(
            run,
            table,
            "entity_hash",
            target,
            "entity_hash",
        )
    ]
    return _findings(
        details,
        "Entity or content row missing its counterpart",
        "Entity and content keys agree",
    )


def _join_edges():
    for table, (subject, obj) in schema.JOIN_TABLE_ENDPOINTS.items():
        yield table, "subject_hash", schema.table_name(subject, "entity"), "entity_hash"
        yield table, "object_hash", schema.table_name(obj, "entity"), "entity_hash"
        yield table, "method_name", METHOD, "method_name"


@_register("join-orphans", "scan", (*JOIN_TABLES, *ENTITIES, METHOD))
def join_orphans(run):
    edges = list(_join_edges())
    run.budget([Read(table) for left, _, right, _ in edges for table in (left, right)])
    details = [row for edge in edges for row in _anti_join(run, *edge)]
    return _findings(
        details,
        "Links reference missing endpoints or methods",
        "All link references resolve",
    )


class _Health(ClearinghouseCapability):
    """Run existing health rules through the check deadline and chosen session."""

    def __init__(self, run):
        super().__init__(run.reader.capability)
        self.check_run = run
        self.used = set()
        self.registered = set()
        self.incomplete = None

    def _run(self, sql, *, params=None, engine, **kwargs):
        try:
            rows = self.check_run.complete(sql)
        except (BerdlTransportError, CheckSkipped) as exc:
            # The legacy rule catches method query errors to support old catalogs.
            self.incomplete = exc
            raise
        if sql.startswith("SELECT DISTINCT parameter_set_hash"):
            target = self.registered if "canonical_json" in sql else self.used
            target.update(row.get("parameter_set_hash") for row in rows)
        return rows

    def _page_offpod(self, sql, *, params, engine):
        return self._run(sql, params=params, engine=engine)


@_register("alias-orphans", "scan", (*ALIASES, *ENTITIES))
def alias_orphans(run):
    run.budget([Read(table) for table in (*ALIASES, *ENTITIES)])
    report = _Health(run).alias_orphans(
        engine="spark" if run.session is not None else "trino"
    )
    return _findings(
        report["orphans_by_source"],
        f"{report['orphan_total']} pending alias references",
        "All current aliases resolve",
        advisory=True,
    )


@_register("parameter-set-orphans", "scan", (*RESULTS, METHOD, PARAMETER_SET))
def parameter_set_orphans(run):
    run.budget([Read(table) for table in (*RESULTS, METHOD, PARAMETER_SET)])
    health = _Health(run)
    report = health.parameter_set_orphans(
        engine="spark" if run.session is not None else "trino"
    )
    if health.incomplete is not None:
        raise health.incomplete
    unused = sorted(health.registered - health.used - {None})
    return (
        "fail" if report["failures"] else "pass",
        f"{len(report['failures'])} registry findings, {len(unused)} unreferenced sets",
        [{"issue": issue} for issue in report["failures"]]
        + [
            {"parameter_set_hash": digest, "issue": "unreferenced"} for digest in unused
        ],
        {"unreferenced": unused},
    )


def _sql_list(values):
    return ", ".join(sql_literal(value) for value in values)


def _link_findings(run, predicates):
    run.budget([Read(table) for table in predicates])
    return [
        row
        for table, predicate in predicates.items()
        for row in _link_rows(run, table, predicate)
    ]


def _link_rows(run, table, predicate):
    return [
        {"table": table, **row}
        for row in run.query(
            f"SELECT {', '.join(schema.JOIN_KEY_COLUMNS)} FROM {run.table(table)} WHERE {predicate}"
        )
    ]


@_register("relation-vocab", "scan", JOIN_TABLES)
def relation_vocab(run):
    details = _link_findings(
        run,
        {
            table: f"relation IS NULL OR relation NOT IN ({_sql_list(relations)})"
            for table, relations in schema.JOIN_RELATIONS.items()
        },
    )
    return _findings(
        details,
        "Links use undeclared relations",
        "Relations match the schema vocabulary",
    )


@_register("link-key-null", "scan", JOIN_TABLES)
def link_key_null(run):
    details = _link_findings(run, dict.fromkeys(JOIN_TABLES, "link_key IS NULL"))
    return _findings(details, "Links have NULL link keys", "Link keys are non-null")


_SYMMETRIC = {
    table: tuple(r for r in relations if r in schema.SYMMETRIC_RELATIONS)
    for table, relations in schema.JOIN_RELATIONS.items()
    if set(relations).intersection(schema.SYMMETRIC_RELATIONS)
}


@_register("symmetric-order", "scan", tuple(_SYMMETRIC))
def symmetric_order(run):
    details = _link_findings(
        run,
        {
            table: f"relation IN ({_sql_list(relations)}) AND subject_hash >= object_hash"
            for table, relations in _SYMMETRIC.items()
        },
    )
    return _findings(
        details,
        "Symmetric links are reversed or self-paired",
        "Symmetric endpoints are ordered",
    )


@_register("hash-format", "scan", TABLES)
def hash_format(run):
    run.budget([Read(table) for table in TABLES])
    details = []
    for table, columns in HASH_COLUMNS.items():
        patterns = []
        for column in columns:
            regex = (
                f"{column} RLIKE '{_HASH_PATTERN}'"
                if run.session is not None
                else f"regexp_like({column}, '{_HASH_PATTERN}')"
            )
            patterns.append(
                f"({column} IS NOT NULL AND (length({column}) <> "
                f"{schema._HASH_HEX_CHARS} OR NOT ({regex})))"
            )
        projection = dict.fromkeys((*key_columns_for_table(table), *columns))
        rows = run.query(
            f"SELECT {', '.join(projection)} FROM {run.table(table)} "
            f"WHERE {' OR '.join(patterns)}"
        )
        details.extend({"table": table, **row} for row in rows)
    return _findings(
        details, "Malformed hashes", "All stored hashes are lowercase hexadecimal"
    )


@_register("null-rates", "scan", TABLES)
def null_rates(run):
    run.budget([Read(table) for table in (*TABLES, *ALIASES)])
    findings, coverage = [], []
    genome = schema.table_name("genome", "content")
    for table, required in SEMANTIC_REQUIRED_COLUMNS.items():
        # The historical protein pointer in gene_content is deprecated.
        required = tuple(
            column for column in required if column != "protein_entity_hash"
        )
        optional = tuple(
            column
            for column in TABLE_COLUMNS[table]
            if table == genome and column not in required
        )
        projection = [
            f"COUNT(*) - COUNT({column}) AS {column}"
            for column in (*required, *optional)
        ]
        counts = run.query(
            f"SELECT COUNT(*) AS total, {', '.join(projection)} FROM {run.table(table)}",
            1,
        )[0]
        total = counts["total"]
        findings.extend(
            {
                "table": table,
                "column": col,
                "null_count": counts[col],
                "row_count": total,
                "null_rate": counts[col] / total,
            }
            for col in required
            if counts[col]
        )
        coverage.extend(
            {
                "table": table,
                "column": col,
                "populated": total - counts[col],
                "row_count": total,
            }
            for col in optional
        )
    for table in ALIASES:
        rows = run.complete(
            f"SELECT alias_source, COUNT(*) AS total FROM {run.table(table)} GROUP BY alias_source"
        )
        totals = {row["alias_source"]: row["total"] for row in rows}
        coverage.append(
            {
                "table": table,
                "empty_alias_sources": sorted(
                    set(schema.ALIAS_SOURCES) - totals.keys()
                ),
            }
        )
    return (
        "advisory" if findings else "pass",
        f"{len(findings)} required columns contain NULLs",
        findings + coverage,
        {"coverage": coverage},
    )


class _SampleReport:
    def __init__(self):
        self.matched = 0
        self.mismatched = 0
        self.unevaluable = Counter()
        self.failures = []
        self.examples = []

    def add(self, row, *, failure=None, reason=None):
        if reason is not None:
            self.unevaluable[reason] += 1
            if len(self.examples) < MAX_DETAILS:
                self.examples.append({**row, "unevaluable": reason})
        elif failure is not None:
            self.mismatched += 1
            if len(self.failures) < MAX_DETAILS:
                self.failures.append({**row, "issue": failure})
        else:
            self.matched += 1

    def result(self, extra=()):
        evaluated = self.matched + self.mismatched
        unknown = sum(self.unevaluable.values())
        status = (
            "fail" if self.mismatched or extra else "pass" if evaluated else "skipped"
        )
        summary = (
            f"{evaluated} evaluated ({self.matched} matched, {self.mismatched} mismatched); "
            f"{unknown} unevaluable"
        )
        if extra:
            summary += f"; {len(extra)} SQL findings (bounded examples)"
        return (
            status,
            summary,
            [*extra, *self.failures, *self.examples],
            {
                "evaluated": evaluated,
                "matched": self.matched,
                "mismatched": self.mismatched,
                "unevaluable": unknown,
                "unevaluable_reasons": dict(self.unevaluable),
            },
        )


def _link_id(table, row):
    return {"table": table, **{key: row[key] for key in schema.JOIN_KEY_COLUMNS}}


@_register("metadata-keys", "scan", JOIN_TABLES)
def metadata_keys(run):
    run.budget(
        [Read(table) for table in (*JOIN_TABLES, *links.REQUIRED_SCALAR_METADATA_KEYS)]
    )
    sql_findings = []
    sampled = _SampleReport()
    for table in JOIN_TABLES:
        for row in run.sample(table, 1000):
            identity = _link_id(table, row)
            if (
                row["relation"] not in schema.JOIN_RELATIONS[table]
                or row["link_key"] is None
            ):
                sampled.add(identity, reason="invalid relation or link key")
                continue
            try:
                links.validate_link_metadata(table, row)
            except ValueError as exc:
                sampled.add(identity, failure=str(exc))
            else:
                sampled.add(identity)
        keys = links.REQUIRED_SCALAR_METADATA_KEYS.get(table, ())
        if keys:

            def scalar(key):
                if run.session is not None:
                    return f"get_json_object(metadata, '$.{key}')"
                return f"TRY(json_extract_scalar(metadata, '$.{key}'))"

            predicate = " OR ".join(f"COALESCE({scalar(key)}, '') = ''" for key in keys)
            sql_findings.extend(_link_rows(run, table, predicate))
    return sampled.result(sql_findings)


@_register("metadata-canonical", "scan", JOIN_TABLES)
def metadata_canonical(run):
    # Plan every per-method query as a separate read. Discover the method
    # partitions from metadata, including any method absent from the registry.
    reads = []
    for table, layout in zip(
        JOIN_TABLES, run.reader._metadata_map(run.layout, JOIN_TABLES)
    ):
        if layout.total_bytes is None:
            raise CheckSkipped(f"metadata-unavailable: {table}")
        if layout.record_count == 0:
            continue
        if not layout.partitions:
            raise CheckSkipped(f"metadata-unavailable: method partitions for {table}")
        for row in layout.partitions:
            method = (row.get("partition") or {}).get("method_name")
            reads.append(Read(table, {"method_name": method}))
    run.budget(reads)
    sampled = _SampleReport()
    for read in reads:
        for row in run.sample(read.table, 1000, read.where):
            identity = _link_id(read.table, row)
            try:
                canonical = links.canonical_metadata(json.loads(row["metadata"]))
                if canonical != row["metadata"]:
                    raise ValueError("metadata differs from canonical JSON")
            except (ValueError, TypeError) as exc:
                sampled.add(identity, failure=str(exc))
            else:
                sampled.add(identity)
    return sampled.result()


def evaluate_hash(kind, row):
    """Evaluate one identity against its versioned content preimage."""
    version = row.get("standardizer_version")
    if version != standardizers.STANDARDIZER_VERSION:
        reason = "unsupported standardizer version"
    elif row["entity_type"] == "genome":
        reason = "genome contigs are not stored"
    elif row["entity_type"] != kind:
        reason = "stored entity type has no matching preimage"
    elif not row.get("preimage"):
        reason = "missing preimage"
    elif row.get("content_version") != version:
        reason = "content uses a different standardizer version"
    else:
        try:
            digest = standardizers.entity_hash(row["entity_type"], row["preimage"])
        except (ValueError, TypeError) as exc:
            return {"status": "unevaluable", "reason": str(exc)}
        return {"status": "pass" if digest == row["entity_hash"] else "fail",
                "computed_hash": digest}
    return {"status": "unevaluable", "reason": reason}


@_register("hash-rederive", "scan", (*ENTITIES, *CONTENTS))
def hash_rederive(run):
    reads = [
        Read(table)
        for kind, (entity, content) in zip(schema.ENTITY_TYPES, ENTITY_CONTENT)
        for table in ((entity,) if kind == "genome" else (entity, content))
    ]
    run.budget(reads)
    sampled = _SampleReport()
    for kind, (entity, content) in zip(schema.ENTITY_TYPES, ENTITY_CONTENT):
        preimage = PREIMAGE.get(kind)
        if preimage:
            sql = (
                f"SELECT e.entity_hash, e.entity_type, e.standardizer_version, "
                f"c.standardizer_version AS content_version, c.{preimage} AS preimage "
                f"FROM {run.table(entity)} e LEFT JOIN {run.table(content)} c "
                "ON e.entity_hash = c.entity_hash ORDER BY RANDOM()"
            )
        else:
            sql = f"SELECT entity_hash, entity_type, standardizer_version FROM {run.table(entity)} ORDER BY RANDOM()"
        for row in run.query(sql, 200):
            identity = {
                "table": content if preimage else entity,
                "entity_hash": row["entity_hash"],
                "entity_type": row["entity_type"],
                "standardizer_version": row["standardizer_version"],
            }
            result = evaluate_hash(kind, row)
            sampled.add(
                {**identity, **result},
                reason=result.get("reason"),
                failure="entity hash mismatch" if result["status"] == "fail" else None,
            )
    return sampled.result()


_GENE_CONTENT = schema.table_name("gene", "content")
_PROTEIN_CONTENT = schema.table_name("protein", "content")


def evaluate_translation(row):
    """Evaluate one encoding using its declared genetic code."""
    if not row["dna"]:
        reason = "missing gene sequence"
    elif row["protein_found"] is None:
        reason = "missing protein"
    elif row["protein_version"] != standardizers.STANDARDIZER_VERSION:
        reason = "unsupported protein standardizer version"
    else:
        try:
            genetic_code = json.loads(row["metadata"])["translation_table"]
            if isinstance(genetic_code, str) and genetic_code.isdecimal():
                genetic_code = int(genetic_code)
            if type(genetic_code) is not int:
                raise ValueError("invalid translation_table")
            peptide = translate_dna(row["dna"], translation_table=genetic_code, cds=False)
            digest = standardizers.entity_hash("protein", peptide)
        except (ValueError, TypeError, KeyError) as exc:
            return {"status": "unevaluable", "reason": str(exc)}
        return {"status": "pass" if digest == row["object_hash"] else "fail",
                "computed_hash": digest}
    return {"status": "unevaluable", "reason": reason}


@_register(
    "translation", "scan", (schema.GENE_X_PROTEIN, _GENE_CONTENT, _PROTEIN_CONTENT)
)
def translation(run):
    table = schema.GENE_X_PROTEIN
    run.budget([Read(table), Read(_GENE_CONTENT), Read(_PROTEIN_CONTENT)])
    rows = run.query(
        f"SELECT l.*, g.sequence AS dna, p.entity_hash AS protein_found, "
        f"p.standardizer_version AS protein_version FROM {run.table(table)} l "
        f"LEFT JOIN {run.table(_GENE_CONTENT)} g ON l.subject_hash = g.entity_hash "
        f"LEFT JOIN {run.table(_PROTEIN_CONTENT)} p ON l.object_hash = p.entity_hash ORDER BY RANDOM()",
        200,
    )
    sampled = _SampleReport()
    for row in rows:
        identity = _link_id(table, row)
        result = evaluate_translation(row)
        sampled.add(
            {**identity, **result},
            reason=result.get("reason"),
            failure="translated protein hash mismatch" if result["status"] == "fail" else None,
        )
    return sampled.result()


@_register("coordinates", "scan", (schema.GENE_X_GENOME, _GENE_CONTENT))
def coordinates(run):
    table = schema.GENE_X_GENOME
    run.budget([Read(table), Read(_GENE_CONTENT)])
    rows = run.query(
        f"SELECT l.*, g.seq_length FROM {run.table(table)} l "
        f"LEFT JOIN {run.table(_GENE_CONTENT)} g ON l.subject_hash = g.entity_hash ORDER BY RANDOM()",
        200,
    )
    sampled = _SampleReport()
    for row in rows:
        identity = _link_id(table, row)
        try:
            meta = json.loads(row["metadata"])
            begin, end, strand = (meta[key] for key in ("begin", "end", "strand"))
            if (
                any(type(value) is not int for value in (begin, end, strand))
                or not 1 <= begin < end
                or strand not in {1, -1}
            ):
                raise ValueError("invalid begin, end or strand")
        except (ValueError, TypeError, KeyError) as exc:
            sampled.add(identity, failure=str(exc))
            continue
        length = row["seq_length"]
        identity.update(begin=begin, end=end, strand=strand, seq_length=length)
        if length is None:
            sampled.add(identity, reason="missing gene length")
        else:
            sampled.add(
                identity,
                failure="coordinate span differs from gene length"
                if end - begin + 1 != length
                else None,
            )
    return sampled.result()
