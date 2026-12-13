"""A Spark + Iceberg stand-in for the STAGED (Spark-native) ingest (lw-18).

pyspark is not installed here and must not be. This fake answers exactly the
DataFrame calls :mod:`clearinghouse_staged_ingest` makes, with the semantics
that matter to its guards:

* ``read.parquet(*paths)`` reads ONLY ``s3a://`` objects held in
  ``FakeSpark.staged`` (one partition per file, every column STRING, as lw-17
  writes them). Any other path raises, as a pod-local ``file://`` does on a
  remote executor.
* ``table(fqn)`` reads the lake's rows with the table's DECLARED types.
* A JOIN or DISTINCT SHUFFLES: its output is scattered over
  :data:`SHUFFLE_PARTITIONS` partitions by a hash of the key, so any order the
  input had is gone (the reason the ingest must ``repartitionByRange``).
* ``repartitionByRange(n, col)`` assigns each DISTINCT key value to one of ``n``
  contiguous key ranges, as Spark's range partitioner does.
* Every driver pull (``first``/``collect``/``take``/``toPandas``/
  ``toLocalIterator``) is recorded in ``FakeSpark.driver_pulls`` with whether
  the frame was an aggregate, and every ``createDataFrame`` in
  ``FakeSpark.created`` -- the SPY.

:class:`FakeLakeCapability` stands in for ``BerdlCapability`` and models
``data_lakehouse_ingest`` in DataFrame mode with the PRE-FIX ``load()``
contract: an append whose frame types differ from the target's (e.g. STRING
into TIMESTAMP) is REFUSED -- nothing is written -- and ``load()`` RETURNS
``{"ingest_result": {"success": False, ...}}`` rather than raising, exactly as
measured in-pod 2026-12-12. It IGNORES ``schema_sql``: whether the real ingest
aligns in DataFrame mode is not proven, so the caller's own alignment is what
must make the append land. A successful append writes one data file per
non-empty partition (min/max of the range column recorded in the
``.files`` metadata) and one snapshot whose summary carries ``added-records``.
"""

from __future__ import annotations

import hashlib
import re
import sys
import types
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Iterable

from kbutillib.domains.kbase.berdl import clearinghouse_ingest as ci
from kbutillib.domains.kbase.berdl.clearinghouse_schema import table_configs

SHUFFLE_PARTITIONS = 4


# ---------------------------------------------------------------------------
# Types and schema
# ---------------------------------------------------------------------------


class FakeType:
    def __init__(self, name: str):
        self._name = name.lower()

    def typeName(self) -> str:  # noqa: N802 -- mirrors pyspark
        return self._name

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FakeType) and other._name == self._name

    def __hash__(self) -> int:
        return hash(self._name)

    def __repr__(self) -> str:
        return f"FakeType({self._name})"


STRING = FakeType("string")


def declared_fields(table: str) -> list[SimpleNamespace]:
    for config in table_configs():
        if config["name"] == table:
            out = []
            for part in config["schema_sql"].split(","):
                name, sql_type = part.strip().split(None, 1)
                out.append(SimpleNamespace(name=name, dataType=FakeType(sql_type.strip().split()[0])))
            return out
    raise KeyError(table)


def _convert(value: Any, type_name: str) -> Any:
    """Spark's NON-ANSI cast: a value that does not parse becomes NULL."""
    if value is None:
        return None
    try:
        if type_name in ("timestamp", "timestamp_ntz"):
            if isinstance(value, datetime):
                return value
            return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if type_name in ("int", "integer", "bigint", "long", "smallint"):
            return int(str(value))
        if type_name in ("double", "float"):
            return float(value)
        if type_name == "boolean":
            text = str(value).lower()
            return {"true": True, "false": False}[text]
        if type_name.startswith(("string", "varchar", "char")):
            return value.isoformat() if isinstance(value, datetime) else str(value)
    except (ValueError, KeyError, TypeError):
        return None
    return value


# ---------------------------------------------------------------------------
# Column expressions
# ---------------------------------------------------------------------------


class Expr:
    name = None

    def eval(self, row):  # pragma: no cover - abstract
        raise NotImplementedError

    def type(self, schema):  # pragma: no cover - abstract
        raise NotImplementedError

    def alias(self, name):
        return _Alias(self, name)

    def cast(self, data_type):
        return _Cast(self, data_type)

    def isNull(self):  # noqa: N802
        return _Fn(lambda r: self.eval(r) is None, "boolean")

    def isNotNull(self):  # noqa: N802
        return _Fn(lambda r: self.eval(r) is not None, "boolean")

    def between(self, lo, hi):
        return _Fn(lambda r: self.eval(r) is not None and lo <= self.eval(r) <= hi, "boolean")

    def __or__(self, other):
        return _Fn(lambda r: bool(self.eval(r)) or bool(other.eval(r)), "boolean")

    def __and__(self, other):
        return _Fn(lambda r: bool(self.eval(r)) and bool(other.eval(r)), "boolean")

    def __eq__(self, other):  # type: ignore[override]
        other = other if isinstance(other, Expr) else _Lit(other)
        return _Fn(lambda r: self.eval(r) == other.eval(r), "boolean")

    def __ne__(self, other):  # type: ignore[override]
        other = other if isinstance(other, Expr) else _Lit(other)

        def ne(r):
            a, b = self.eval(r), other.eval(r)
            return a is not None and b is not None and a != b  # SQL: NULL <> x is not true

        return _Fn(ne, "boolean")

    def eqNullSafe(self, other):  # noqa: N802
        other = other if isinstance(other, Expr) else _Lit(other)
        return _Fn(lambda r: self.eval(r) == other.eval(r), "boolean")  # None == None is True

    def __invert__(self):
        return _Fn(lambda r: not bool(self.eval(r)), "boolean")

    __hash__ = object.__hash__


class _Col(Expr):
    def __init__(self, name):
        self.name = name

    def eval(self, row):
        return row[self.name]

    def type(self, schema):
        return schema[self.name]


class _Lit(Expr):
    def __init__(self, value):
        self.value = value

    def eval(self, row):
        return self.value

    def type(self, schema):
        return STRING if isinstance(self.value, str) else FakeType("int")


class _Cast(Expr):
    def __init__(self, inner, data_type):
        self.inner, self.data_type = inner, data_type
        self.name = inner.name

    def eval(self, row):
        return _convert(self.inner.eval(row), self.data_type.typeName())

    def type(self, schema):
        return self.data_type


class _Alias(Expr):
    def __init__(self, inner, name):
        self.inner, self.name = inner, name

    def eval(self, row):
        return self.inner.eval(row)

    def type(self, schema):
        return self.inner.type(schema)

    def cast(self, data_type):
        return _Alias(_Cast(self.inner, data_type), self.name)


class _Fn(Expr):
    def __init__(self, fn, type_name):
        self.fn, self.type_name = fn, type_name

    def eval(self, row):
        return self.fn(row)

    def type(self, schema):
        return FakeType(self.type_name)


class _When(Expr):
    def __init__(self, cond, value, otherwise=None):
        self.cond, self.value, self._otherwise = cond, value, otherwise

    def otherwise(self, value):
        return _When(self.cond, self.value, value)

    def eval(self, row):
        return self.value if self.cond.eval(row) else self._otherwise

    def type(self, schema):
        return FakeType("int")


class _Agg:
    def __init__(self, kind, expr, name=None):
        self.kind, self.expr, self.name = kind, expr, name

    def alias(self, name):
        return _Agg(self.kind, self.expr, name)

    def evaluate(self, rows):
        values = [self.expr.eval(r) for r in rows]
        if self.kind == "count":
            return sum(1 for v in values if v is not None)
        present = [v for v in values if v is not None]
        if self.kind == "min":
            return min(present) if present else None
        if self.kind == "max":
            return max(present) if present else None
        if self.kind == "sum":
            return sum(present) if present else None
        raise AssertionError(self.kind)


def functions_module() -> types.ModuleType:
    module = types.ModuleType("pyspark.sql.functions")
    module.col = _Col
    module.lit = _Lit
    module.when = lambda cond, value: _When(cond, value)
    module.count = lambda expr: _Agg("count", expr)
    module.min = lambda expr: _Agg("min", expr)
    module.max = lambda expr: _Agg("max", expr)
    module.sum = lambda expr: _Agg("sum", expr)
    return module


def install_fake_pyspark(monkeypatch) -> None:
    """Make ``from pyspark.sql import functions`` resolve to this fake."""
    functions = functions_module()
    sql = types.ModuleType("pyspark.sql")
    sql.functions = functions
    root = types.ModuleType("pyspark")
    root.sql = sql
    monkeypatch.setitem(sys.modules, "pyspark", root)
    monkeypatch.setitem(sys.modules, "pyspark.sql", sql)
    monkeypatch.setitem(sys.modules, "pyspark.sql.functions", functions)


# ---------------------------------------------------------------------------
# DataFrames
# ---------------------------------------------------------------------------


def _stable_bucket(values: tuple, n: int) -> int:
    return int(hashlib.md5(repr(values).encode()).hexdigest(), 16) % n


def _shuffle(rows: Iterable[dict], keys: list[str], n: int = SHUFFLE_PARTITIONS) -> list[list[dict]]:
    parts: list[list[dict]] = [[] for _ in range(n)]
    for row in rows:
        parts[_stable_bucket(tuple(row.get(k) for k in keys), n)].append(row)
    return parts


class FakeFrame:
    def __init__(self, spark, partitions, schema: dict[str, FakeType], *, aggregate=False, origin=""):
        self.spark = spark
        self.partitions = [list(p) for p in partitions]
        self._schema = dict(schema)
        self.aggregate = aggregate
        self.origin = origin
        self.persisted = False

    # -- shape --
    @property
    def columns(self):
        return list(self._schema)

    @property
    def schema(self):
        return SimpleNamespace(
            fields=[SimpleNamespace(name=n, dataType=t) for n, t in self._schema.items()]
        )

    @property
    def rows(self):
        return [r for p in self.partitions for r in p]

    def __getitem__(self, name):
        return _Col(name)

    def _derive(self, partitions, schema=None, origin=None):
        return FakeFrame(self.spark, partitions, self._schema if schema is None else schema,
                         origin=origin or self.origin)

    # -- narrow --
    def select(self, *exprs):
        exprs = [(_Col(e) if isinstance(e, str) else e) for e in exprs]
        schema = {}
        for e in exprs:
            assert e.name is not None, "every selected column must be named"
            schema[e.name] = e.type(self._schema)
        parts = [[{e.name: e.eval(r) for e in exprs} for r in p] for p in self.partitions]
        return self._derive(parts, schema)

    def filter(self, expr):
        return self._derive([[r for r in p if expr.eval(r)] for p in self.partitions])

    where = filter

    def withColumn(self, name, expr):  # noqa: N802
        schema = {**self._schema, name: expr.type(self._schema)}
        return self._derive([[{**r, name: expr.eval(r)} for r in p] for p in self.partitions], schema)

    def sortWithinPartitions(self, *cols):  # noqa: N802
        names = [c if isinstance(c, str) else c.name for c in cols]
        return self._derive(
            [sorted(p, key=lambda r: tuple("" if r[n] is None else str(r[n]) for n in names))
             for p in self.partitions]
        )

    # -- wide (shuffles) --
    def distinct(self):
        seen, out = set(), []
        for r in self.rows:
            key = tuple(sorted(r.items()))
            if key not in seen:
                seen.add(key)
                out.append(r)
        return self._derive(_shuffle(out, self.columns))

    def join(self, other, on, how):
        on = [on] if isinstance(on, str) else list(on)
        self.spark.joins.append(how)

        def key(r):
            return tuple(r.get(c) for c in on)

        right: dict[tuple, list[dict]] = {}
        for r in other.rows:
            k = key(r)
            if any(v is None for v in k):
                continue
            right.setdefault(k, []).append(r)
        out, schema = [], dict(self._schema)
        if how == "inner":
            for name, t in other._schema.items():
                if name not in on:
                    schema[name] = t
        for r in self.rows:
            k = key(r)
            hit = None if any(v is None for v in k) else right.get(k)
            if how == "left_anti" and not hit:
                out.append(r)
            elif how == "left_semi" and hit:
                out.append(r)
            elif how == "inner" and hit:
                out.extend({**r, **{n: v for n, v in m.items() if n not in on}} for m in hit)
            elif how not in ("left_anti", "left_semi", "inner"):
                raise AssertionError(f"unexpected join {how!r}")
        return self._derive(_shuffle(out, on), schema)

    def repartitionByRange(self, n, *cols):  # noqa: N802
        self.spark.range_repartitions.append(n)
        names = [c if isinstance(c, str) else c.name for c in cols]
        keys = sorted({tuple(r[c] for c in names) for r in self.rows})
        n = max(1, int(n))
        size = max(1, -(-len(keys) // n))
        group = {k: i // size for i, k in enumerate(keys)}
        parts: list[list[dict]] = [[] for _ in range(n)]
        for r in self.rows:
            parts[group[tuple(r[c] for c in names)]].append(r)
        return self._derive(parts)

    # -- actions --
    def count(self):
        self.spark.counts += 1
        return len(self.rows)

    def agg(self, *aggs):
        rows = self.rows
        row = {a.name: a.evaluate(rows) for a in aggs}
        return FakeFrame(self.spark, [[row]], {a.name: FakeType("bigint") for a in aggs},
                         aggregate=True, origin="agg")

    def _pull(self, what):
        self.spark.driver_pulls.append({"call": what, "aggregate": self.aggregate, "origin": self.origin})

    def first(self):
        self._pull("first")
        rows = self.rows
        return SimpleNamespace(asDict=lambda: dict(rows[0])) if rows else None

    def collect(self):
        self._pull("collect")
        return [dict(r) for r in self.rows]

    def take(self, n):
        self._pull("take")
        return [dict(r) for r in self.rows[:n]]

    def toPandas(self):  # noqa: N802
        self._pull("toPandas")
        raise AssertionError("toPandas is not supported by the fake")

    def toLocalIterator(self):  # noqa: N802
        self._pull("toLocalIterator")
        return iter(self.collect())

    def persist(self, *_args):
        self.persisted = True
        self.spark.persisted.append(self)
        return self

    cache = persist

    def unpersist(self, *_args):
        self.persisted = False
        self.spark.unpersisted.append(self)
        return self


class _Reader:
    def __init__(self, spark):
        self.spark = spark

    def parquet(self, *paths):
        parts, schema = [], None
        for path in paths:
            if not str(path).startswith("s3a://") or path not in self.spark.staged:
                raise FileNotFoundError(
                    f"java.io.FileNotFoundException: {path} (executors read only s3a://)"
                )
            rows = self.spark.staged[path]
            parts.append([dict(r) for r in rows])
            names = list(rows[0]) if rows else []
            schema = schema or {n: STRING for n in names}
        self.spark.parquet_reads.append(list(paths))
        return FakeFrame(self.spark, parts, schema or {}, origin="staged")


# ---------------------------------------------------------------------------
# The lake and the session
# ---------------------------------------------------------------------------


def _parse_fqn(fqn: str) -> tuple[str, str]:
    parts = [p.strip("`\"") for p in fqn.split(".")]
    return ".".join(parts[:-1]), parts[-1]


class FakeLake:
    """``{namespace: {table: {"rows", "files", "snapshots"}}}``."""

    def __init__(self, namespaces: Iterable[str], tables: Iterable[str]):
        self.tables: dict[tuple[str, str], dict[str, Any]] = {
            (ns, t): {"rows": [], "files": [], "snapshots": []}
            for ns in namespaces
            for t in tables
        }
        self._snapshot = 1000

    def next_snapshot_id(self) -> int:
        self._snapshot += 1
        return self._snapshot


class FakeSpark:
    def __init__(self, lake: FakeLake):
        self.lake = lake
        self.staged: dict[str, list[dict]] = {}
        self.read = _Reader(self)
        self.created: list[Any] = []
        self.driver_pulls: list[dict] = []
        self.parquet_reads: list[list[str]] = []
        self.joins: list[str] = []
        self.range_repartitions: list[int] = []
        self.persisted: list[FakeFrame] = []
        self.unpersisted: list[FakeFrame] = []
        self.tables_read: list[str] = []
        self.counts = 0

    def table(self, fqn: str) -> FakeFrame:
        ns, name = _parse_fqn(fqn)
        self.tables_read.append(f"{ns}.{name}")
        entry = self.lake.tables.get((ns, name))
        if entry is None:
            raise RuntimeError(f"[TABLE_OR_VIEW_NOT_FOUND] {fqn}")
        schema = {f.name: f.dataType for f in declared_fields(name)}
        return FakeFrame(self, [list(entry["rows"])], schema, origin=f"table:{ns}.{name}")

    def createDataFrame(self, rows, schema=None):  # noqa: N802 -- the SPY
        self.created.append(rows)
        raise AssertionError("createDataFrame must never be called by the staged ingest")


class FakeLakeCapability:
    """A ``BerdlCapability`` stand-in over :class:`FakeLake` (pre-fix ``load`` contract)."""

    def __init__(self, lake: FakeLake):
        self.lake = lake
        self.spark = FakeSpark(lake)
        self.load_calls: list[dict] = []
        self.queries: list[str] = []
        self.fail_next_load: str | None = None
        self.crash_after_commit: BaseException | None = None
        self.misreport_added: int | None = None

    def locus(self):
        return "in_pod"

    def resolve_write_namespace(self, *, dataset, tenant):
        return f"{tenant}.{dataset}"

    def resolve_probe_namespace(self, *, dataset, tenant):
        return f"{tenant}.{dataset}"

    def spark_session(self):
        return self.spark

    def load(self, *, dataset, tables, tenant=None, namespace="default", dataframes=None, **_kw):
        assert len(tables) == 1
        spec = tables[0]
        name = spec["name"]
        frame = dataframes[name]
        ns = f"{tenant}.{dataset}"
        self.load_calls.append({"namespace": ns, "table": dict(spec), "frame": frame})
        entry = self.lake.tables[(ns, name)]
        target = {f.name: f.dataType for f in declared_fields(name)}
        errors = []
        frame_types = dict((f.name, f.dataType) for f in frame.schema.fields)
        if sorted(frame_types) != sorted(target):
            errors.append(f"columns {sorted(frame_types)} != {sorted(target)}")
        for column, t in target.items():
            got = frame_types.get(column)
            if got is not None and got != t:
                errors.append(
                    "[INCOMPATIBLE_DATA_FOR_TABLE.CANNOT_SAFELY_CAST] Cannot safely cast "
                    f"`{column}` \"{got.typeName().upper()}\" to \"{t.typeName().upper()}\""
                )
        if self.fail_next_load:
            errors.append(self.fail_next_load)
            self.fail_next_load = None
        if errors:
            # The PRE-FIX contract: load() returns normally, nothing written.
            return {
                "ingest_result": {"success": False, "errors": errors, "tables": []},
                "tables": [{"name": name, "operation": "append", "row_count": len(entry["rows"]),
                            "new_snapshot_id": entry["snapshots"][-1]["snapshot_id"] if entry["snapshots"] else None}],
            }
        range_column = ci.range_column_for_table(name)
        added = 0
        snapshot_id = self.lake.next_snapshot_id()
        for index, part in enumerate(frame.partitions):
            if not part:
                continue
            entry["rows"].extend(dict(r) for r in part)
            values = [str(r[range_column]) for r in part]
            entry["files"].append({
                "file_path": f"s3a://warehouse/{ns}/{name}/data/{snapshot_id}-{index}.parquet",
                "record_count": len(part), "lo": min(values), "hi": max(values),
            })
            added += len(part)
        reported = added if self.misreport_added is None else self.misreport_added
        entry["snapshots"].append({"snapshot_id": snapshot_id,
                                   "summary": {"operation": "append", "added-records": str(reported)}})
        if self.crash_after_commit is not None:
            crash, self.crash_after_commit = self.crash_after_commit, None
            raise crash
        return {
            "ingest_result": {"success": True, "tables": [{"name": name, "status": "success"}]},
            "tables": [{"name": name, "operation": "append", "row_count": len(entry["rows"]),
                        "new_snapshot_id": snapshot_id}],
        }

    _SNAPSHOTS = re.compile(r"SELECT snapshot_id, summary FROM (\S+)\.`snapshots`$")
    _FILES = re.compile(r"FROM (\S+)\.`files`$")

    def query(self, sql, *, params=None, engine="trino", **_kw):
        assert engine == "spark" and params is None
        self.queries.append(sql)
        match = self._SNAPSHOTS.search(sql)
        if match:
            ns, name = _parse_fqn(match.group(1))
            return [dict(s) for s in self.lake.tables[(ns, name)]["snapshots"]]
        match = self._FILES.search(sql)
        if match:
            ns, name = _parse_fqn(match.group(1))
            return [dict(f) for f in self.lake.tables[(ns, name)]["files"]]
        raise AssertionError(f"the fake does not answer: {sql}")
