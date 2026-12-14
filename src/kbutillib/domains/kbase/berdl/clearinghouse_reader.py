"""Bounded, read-only queries for the clearinghouse explorer.

Paged reads return a Page (rows and next_cursor). A mapping of column names
to scalar values or lists expresses equality or IN. Prefix(value) expresses
a literal prefix. A section plan accepts a sequence of Read objects, one per
query, including repeated reads of the same table.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from threading import Event, Lock, Thread
from time import monotonic

from . import clearinghouse_schema as schema
from .capability import BerdlCapability
from .tokens import NoTokenAvailableError

try:
    from trino.types import NamedRowTuple as _NamedRowTuple
except ImportError:  # off-pod readers need not have the trino client
    _NamedRowTuple = ()

_NAMESPACE = schema.CLEARINGHOUSE_NAMESPACE
# In-pod a Trino connection takes about a second to open while a query on an
# already-open one takes tens of milliseconds, so the explorer's genome grid --
# around ninety sequential queries -- spent nearly all of its section opening
# connections (KBUtilLib#145). Idle connections are kept per reader and handed
# back out. The cap matches the widest concurrent read (_metadata_map), and the
# age bound keeps a connection from carrying a rotated KBase token for long.
_POOL_MAX = 8
_POOL_MAX_AGE_S = 300.0
_HASH = re.compile(r"[0-9a-f]{64}")
_EPOCH = "1970-01-01 00:00:00 UTC"
_OBSERVATION_KEY = ("observed_at", "ingest_batch_id")
_ENTITY_TABLES = {
    schema.table_name(entity_type, kind): (entity_type, kind)
    for kind in schema._KINDS
    for entity_type in schema.ENTITY_TYPES
}
_TABLE_COLUMNS = {
    name: dict(schema.table_columns(*parts)) for name, parts in _ENTITY_TABLES.items()
}
_TABLE_COLUMNS.update({
    schema.METHOD_TABLE: dict(schema.method_columns()),
    schema.PARAMETER_SET_TABLE: dict(schema.parameter_set_columns()),
})
_TABLE_COLUMNS.update({name: dict(schema.join_table_columns(name)) for name in schema.JOIN_TABLES})
_KIND_KEYS = {
    "entity": ("entity_hash",),
    "content": ("entity_hash",),
    "alias": ("alias_source", "alias_id", "entity_hash", *_OBSERVATION_KEY),
    "result": ("entity_hash", "result_type", "source", "parameter_set_hash", *_OBSERVATION_KEY),
}
_KEYS = {name: _KIND_KEYS[kind] for name, (_, kind) in _ENTITY_TABLES.items()}
_KEYS.update({name: (*schema.JOIN_KEY_COLUMNS, *_OBSERVATION_KEY) for name in schema.JOIN_TABLES})
_KEYS[schema.METHOD_TABLE] = ("method_name", *_OBSERVATION_KEY)
_KEYS[schema.PARAMETER_SET_TABLE] = ("parameter_set_hash", *_OBSERVATION_KEY)
_HASH_COLUMNS = {"entity_hash", "subject_hash", "object_hash", "parameter_set_hash",
                 "protein_entity_hash"}
_PAGE_SIZE = 500


class BerdlTransportError(RuntimeError):
    def __init__(self, message, status=None):
        self.status = status
        self.message = message
        super().__init__(message)


class BerdlAuthError(BerdlTransportError):
    pass


class BerdlForbidden(BerdlTransportError):
    pass


class BerdlDeadlineExceeded(BerdlTransportError):
    pass


class CursorStale(ValueError):
    pass


class CursorNotAdvancing(RuntimeError):
    pass


class ScanBudgetExceeded(RuntimeError):
    def __init__(self, table, est_bytes, budget, reason):
        self.table = table
        self.est_bytes = est_bytes
        self.budget = budget
        self.reason = reason
        super().__init__(f"{table}: estimated bytes {est_bytes}, budget {budget} ({reason})")


@dataclass(frozen=True)
class Prefix:
    value: str


@dataclass(frozen=True)
class Read:
    table: str
    where: Mapping | None = None
    # Disjunction of additional filters, e.g. the two endpoint lookups.
    alternatives: tuple[Mapping, ...] = ()


@dataclass(frozen=True)
class Plan:
    cost_class: str
    est_bytes: int | float | None
    allowed: bool
    reason: str
    engine: str


@dataclass(frozen=True)
class TableLayout:
    partition_columns: tuple[str, ...]
    sort_columns: tuple[str, ...]
    bucket_columns: dict[str, int]
    bloom_columns: tuple[str, ...]
    total_bytes: int | None
    file_count: int | None
    snapshot_id: int | str | None
    file_selectivity: dict[str, float | None]
    record_count: int | None = None
    files: tuple[dict, ...] = field(default=(), repr=False)
    partitions: tuple[dict, ...] = field(default=(), repr=False)
    metadata_error: BerdlTransportError | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Page:
    rows: list[dict]
    next_cursor: str | None


@dataclass(frozen=True)
class Sample:
    rows: list[dict]
    shortfall: int


def _columns(table):
    try:
        return _TABLE_COLUMNS[table]
    except KeyError:
        raise ValueError(f"Unknown clearinghouse table {table!r}") from None


def _qualified(table, metadata=None):
    _columns(table)
    if metadata:
        return f'{_NAMESPACE}."{table}${metadata}"'
    return f"{_NAMESPACE}.{table}"


def _hash(value):
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise ValueError("Expected a 64-character lowercase hexadecimal hash")
    return value


def _text(value):
    if not isinstance(value, str) or len(value) > 256 or "\x00" in value:
        raise ValueError("Expected text of at most 256 characters without NUL")
    return value


def _timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.removesuffix(" UTC").replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("Expected a timestamp")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def sql_literal(value):
    """Serialize a validated value for the REST endpoint's Trino dialect."""
    if isinstance(value, datetime):
        return f"TIMESTAMP '{_timestamp(value):%Y-%m-%d %H:%M:%S.%f} UTC'"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int) or isinstance(value, float) and math.isfinite(value):
        return str(value)
    return "'" + _text(value).replace("'", "''") + "'"


def _value(column, dtype, value, *, cursor=False):
    if value is None:
        return None
    if column in _HASH_COLUMNS and (not cursor or value != ""):
        return _hash(value)
    if dtype == "TIMESTAMP":
        return _timestamp(value)
    if dtype == "STRING":
        return _text(value)
    if dtype == "BOOLEAN" and isinstance(value, bool):
        return value
    if dtype in {"INT", "BIGINT", "LONG"} and type(value) is int:
        return value
    if dtype in {"DOUBLE", "FLOAT"} and type(value) in {int, float} and math.isfinite(value):
        return value
    raise ValueError(f"Invalid {dtype} value for {column}")


def _predicates(table, where):
    columns = _columns(table)
    result = {}
    for column, value in (where or {}).items():
        if column not in columns:
            raise ValueError(f"Unknown filter column {column!r} for {table}")
        dtype = columns[column]
        if isinstance(value, Prefix):
            prefix = _text(value.value)
            if dtype != "STRING" or (
                column in _HASH_COLUMNS and not re.fullmatch(r"[0-9a-f]{0,64}", prefix)
            ):
                raise ValueError(f"Invalid prefix for {column}")
            result[column] = value
        elif isinstance(value, (list, tuple)):
            if any(item is None for item in value):
                raise ValueError("Use an equality filter to match NULL")
            result[column] = tuple(_value(column, dtype, item) for item in value)
        else:
            result[column] = _value(column, dtype, value)
    return result


class _Bindings:
    def __init__(self, off_pod, *, spark=False):
        self.off_pod = off_pod
        self.prefix_function = "startswith" if spark else "starts_with"
        self.params = []

    def add(self, value):
        if self.off_pod:
            return sql_literal(value)
        self.params.append(value)
        return "?"

    def filters(self, where):
        predicates = []
        for column, value in where.items():
            if isinstance(value, Prefix):
                predicates.append(f"{self.prefix_function}({column}, {self.add(value.value)})")
            elif isinstance(value, tuple):
                if value:
                    args = ", ".join(self.add(item) for item in value)
                    predicates.append(f"{column} IN ({args})")
                else:
                    predicates.append("1 = 0")
            elif value is None:
                predicates.append(f"{column} IS NULL")
            else:
                predicates.append(f"{column} = {self.add(value)}")
        return " AND ".join(predicates) or "1 = 1"

    def after(self, expressions, key):
        branches = []
        for i, expression in enumerate(expressions):
            prefix = [f"{expr} = {self.add(value)}" for expr, value in zip(expressions, key[:i])]
            branches.append("(" + " AND ".join([*prefix, f"{expression} > {self.add(key[i])}"]) + ")")
        return "(" + " OR ".join(branches) + ")"


def _ordered(column):
    default = f"TIMESTAMP '{_EPOCH}'" if column == "observed_at" else "''"
    return f"COALESCE({column}, {default})"


def _cursor_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Prefix):
        return {"prefix": value.value}
    raise TypeError(type(value).__name__)


def _json(value):
    return json.dumps(value, default=_cursor_value, sort_keys=True, separators=(",", ":"))


def _plain(value):
    """Return a query value as the dicts and lists the off-pod JSON API yields.

    In-pod, Trino ROW columns arrive as NamedRowTuple and Spark structs as
    nested Rows; neither has a usable .get. NamedRowTuple is tested first
    because its __getattr__ answers every unknown name, so hasattr(value,
    "asDict") is true for it.
    """
    if isinstance(value, _NamedRowTuple):
        names = value.__annotations__["names"]
        if None in names or len(set(names)) != len(names):
            return [_plain(item) for item in value]
        return {name: _plain(item) for name, item in zip(names, value)}
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        if hasattr(type(value), "asDict"):
            return _plain(value.asDict())
        return [_plain(item) for item in value]
    return value


def _encode_cursor(value):
    return base64.urlsafe_b64encode(_json(value).encode()).decode()


def _decode_cursor(cursor):
    try:
        result = json.loads(base64.urlsafe_b64decode(cursor))
        if isinstance(result, dict):
            return result
    except (TypeError, ValueError, binascii.Error):
        pass
    raise ValueError("Invalid cursor")


def _limit(limit):
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected a positive integer limit")
    return limit


def _failure(message, status=None):
    message = str(message)
    if isinstance(status, str) and status.isdecimal():
        status = int(status)
    lowered = message.lower()
    if status is None:
        match = re.search(r"\b[45][0-9]{2}\b", message)
        status = int(match[0]) if match else None
    if "query timed out" in lowered:
        return BerdlDeadlineExceeded(message, status)
    if status == 401 or any(text in lowered for text in (
        "authentication failed", "no kbase token", "missing token", "no token",
    )):
        return BerdlAuthError(message, status or 401)
    if status == 403 or any(text in lowered for text in (
        "access denied", "access_denied", "permission_denied",
    )):
        return BerdlForbidden(message, status or 403)
    return BerdlTransportError(message, status)


@dataclass
class _Section:
    deadline: float
    spent: int = 0
    cost_class: str = "metadata"
    estimate: int | float | None = 0
    # Main snapshot ids read in this section, so consecutive pages of one
    # table share the pre-read reference. Each page still re-reads the
    # reference after its rows, which is what detects a concurrent commit.
    snapshots: dict = field(default_factory=dict)


def _section(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        if self._active.get() is not None:
            return method(self, *args, **kwargs)
        token = self._active.set(_Section(monotonic() + self.timeout_s))
        try:
            return method(self, *args, **kwargs)
        finally:
            self._active.reset(token)
    return run


def _worker(operation, seconds, cancel=None):
    future = Future()

    def execute():
        try:
            future.set_result(operation())
        except BaseException as exc:
            future.set_exception(exc)

    Thread(target=execute, daemon=True).start()
    try:
        return future.result(seconds)
    except TimeoutError as exc:
        if future.done():
            return future.result()
        if cancel:
            cancel()
        raise BerdlDeadlineExceeded("BERDL section deadline exceeded") from exc


def _close_quietly(resource):
    """Close a cursor or connection we are discarding, never raising.

    A connection is discarded exactly when something has already gone wrong
    with it -- a cancelled query, a stale pooled handle -- so a failure to
    close it says nothing the caller needs and must not mask the real error.
    """
    try:
        resource.close()
    except Exception:
        pass


class ClearinghouseReader:
    """Read clearinghouse tables using Trino or the BERDL REST transport."""

    def __init__(self, capability=None, *, scan_budget_bytes=None, timeout_s=30):
        # Also accept a ClearinghouseCapability, which wraps the query seam.
        if capability is not None and hasattr(capability, "_get_capability"):
            capability = capability._get_capability()
        self.capability = capability if capability is not None else BerdlCapability()
        self.off_pod = self.capability.locus() == "off_pod"
        default = 1_000_000_000 if self.off_pod else 5_000_000_000
        self.scan_budget_bytes = int(os.environ.get(
            "CLEARINGHOUSE_EXPLORER_SCAN_BUDGET_BYTES", default
        )) if scan_budget_bytes is None else scan_budget_bytes
        if self.scan_budget_bytes < 0 or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Expected a nonnegative budget and a positive finite timeout")
        self.timeout_s = timeout_s
        self._active = ContextVar("clearinghouse_read_section", default=None)
        self._layouts = {}
        self._inventory = None
        # Idle Trino connections as (connection, opened_at), newest last.
        self._pool = []
        self._pool_lock = Lock()

    @contextmanager
    def section(self):
        """Share one interactive deadline and cumulative scan budget."""
        active = self._active.get()
        if active is not None:
            yield active
            return
        active = _Section(monotonic() + self.timeout_s)
        token = self._active.set(active)
        try:
            yield active
            self._remaining()
        finally:
            self._active.reset(token)

    def _remaining(self):
        remaining = self._active.get().deadline - monotonic()
        if remaining <= 0:
            raise BerdlDeadlineExceeded("BERDL section deadline exceeded")
        return remaining

    def _checkout(self):
        """Take an idle Trino connection, or open one.

        Returns the connection, when it was opened, and whether it came from
        the pool -- which the caller needs, because an idle connection can have
        been closed by the server or be carrying a token that has since
        rotated, and only a pooled one is worth retrying on a fresh handle.
        """
        cutoff = monotonic() - _POOL_MAX_AGE_S
        expired, found = [], None
        with self._pool_lock:
            while self._pool:
                connection, opened_at = self._pool.pop()
                if opened_at >= cutoff:
                    found = (connection, opened_at)
                    break
                expired.append(connection)
        for connection in expired:
            _close_quietly(connection)
        if found is not None:
            return found[0], found[1], True
        transport = self.capability._get_transport()
        return transport.trino_connection(connector="iceberg"), monotonic(), False

    def _checkin(self, connection, opened_at, cancelled):
        """Return a connection to the idle pool, or close it.

        One lock acquisition covers the cancelled check and the append
        together. Without that, a deadline firing between them would leave the
        connection it had just closed sitting in the pool for the next query.
        """
        with self._pool_lock:
            if not cancelled.is_set() and len(self._pool) < _POOL_MAX:
                self._pool.append((connection, opened_at))
                return
        _close_quietly(connection)

    def close(self):
        """Close every idle pooled connection. Reusable afterwards."""
        with self._pool_lock:
            idle, self._pool = self._pool, []
        for connection, _ in idle:
            _close_quietly(connection)

    def _trino(self, sql, params, seconds):
        cancelled = Event()
        resources = {}

        def run(connection):
            cursor = connection.cursor()
            resources["cursor"] = cursor
            try:
                if cancelled.is_set():
                    raise BerdlDeadlineExceeded("BERDL section deadline exceeded")
                if params:
                    cursor.execute(sql, params)
                else:
                    cursor.execute(sql)
                columns = [column[0] for column in cursor.description or ()]
                return [dict(zip(columns, row)) for row in cursor.fetchall()]
            finally:
                resources.pop("cursor", None)
                # Closing the cursor cancels any still-running query, which is
                # what makes the connection safe to hand to the next caller.
                _close_quietly(cursor)

        def query():
            retried = False
            while True:
                connection, opened_at, pooled = self._checkout()
                resources["connection"] = connection
                try:
                    rows = run(connection)
                except Exception:
                    resources.pop("connection", None)
                    _close_quietly(connection)
                    if pooled and not retried and not cancelled.is_set():
                        retried = True
                        continue
                    raise
                resources.pop("connection", None)
                self._checkin(connection, opened_at, cancelled)
                return rows

        def cancel():
            with self._pool_lock:
                cancelled.set()
                connection = resources.get("connection")
                # The worker may have pooled it in the instant before this lock.
                self._pool[:] = [
                    entry for entry in self._pool if entry[0] is not connection
                ]
            cursor = resources.get("cursor")
            if cursor is not None:
                Thread(target=cursor.cancel, daemon=True).start()
                # Closing also interrupts a stalled client request independently of cancel().
            if connection is not None:
                Thread(target=lambda: _close_quietly(connection), daemon=True).start()

        return _worker(query, seconds, cancel)

    def _query(self, sql, limit=None, bindings=None, *, engine="trino", spark_session=None):
        if limit is not None:
            sql += f" LIMIT {_limit(limit)}"
        seconds = self._remaining()
        params = bindings.params if bindings else None
        try:
            if self.off_pod:
                def run():
                    return self.capability.query(sql, limit=limit or _PAGE_SIZE, timeout=seconds)

                result = _worker(run, seconds) if isinstance(self.capability, BerdlCapability) else run()
            elif isinstance(self.capability, BerdlCapability) and engine == "trino":
                result = self._trino(sql, params, seconds)
            elif spark_session is not None:
                def cancel():
                    if hasattr(spark_session, "interruptAll"):
                        Thread(target=spark_session.interruptAll, daemon=True).start()

                result = _worker(lambda: self.capability.query(
                    sql, engine=engine, spark_session=spark_session, spark_args=params,
                ), seconds, cancel)
            else:
                result = _worker(lambda: self.capability.query(sql, engine=engine, params=params), seconds)
            self._remaining()
        except (BerdlTransportError, AssertionError):
            raise
        except NoTokenAvailableError as exc:
            raise BerdlAuthError(str(exc), 401) from exc
        except Exception as exc:
            response = getattr(exc, "response", None)
            raise _failure(exc, getattr(response, "status_code", None)) from exc
        if isinstance(result, dict):
            if not result.get("success"):
                raise _failure(result.get("error", "BERDL query failed"),
                               result.get("status_code") or result.get("status"))
            if limit is None and result.get("has_more"):
                raise BerdlTransportError("Incomplete BERDL catalog response")
            return result["data"]
        return [_plain(row.asDict() if hasattr(type(row), "asDict") else dict(row)) for row in result]

    @_section
    def _catalog_count(self, table, engine, files):
        ref = _qualified(table)
        if engine == "spark" and not self.off_pod:
            from .clearinghouse_capability import _quote_fqn

            ref = _quote_fqn(ref, engine)
            files_ref = ref + ".`files`"
        else:
            files_ref = _qualified(table, "files")
        rows = self._query(f"SELECT COUNT(*) AS row_count FROM {ref}", 1, engine=engine)
        if not rows:
            raise BerdlTransportError(f"COUNT(*) returned no result for {table}")
        counts = {"row_count": int(rows[0]["row_count"])}
        if files:
            counts.update(self._query(
                "SELECT COUNT(*) AS data_file_count, AVG(file_size_in_bytes) AS avg_file_size_bytes "
                f"FROM {files_ref}", 1, engine=engine,
            )[0])
        return counts

    @_section
    def _registry_page(self, read, keys, after, limit):
        if self.off_pod and limit >= 1000:
            raise ValueError("REST pages support up to 999 rows")
        bind = _Bindings(self.off_pod)
        where = self._conditions(read, bind)
        if after is not None:
            if len(after) != len(keys):
                raise ValueError("Invalid keyset")
            columns = _columns(read.table)
            key = tuple(_value(col, columns[col], val, cursor=True) for col, val in zip(keys, after))
            if any(val is None for val in key):
                raise ValueError("Expected nonnull registry key")
            where += " AND " + bind.after(keys, key)
        return self._query(
            f"SELECT * FROM {_qualified(read.table)} WHERE {where} ORDER BY {', '.join(keys)}",
            _limit(limit) + 1, bind,
        )[:limit]

    @_section
    def _method_rows(self, read):
        return list(self._enumerate(read, budget=False))

    @_section
    def table_names(self, *, fresh=False):
        """Return the names in SHOW TABLES, including undeclared entries."""
        if fresh or self._inventory is None or monotonic() >= self._inventory[0]:
            rows = self._query(f"SHOW TABLES FROM {_NAMESPACE}")
            names = set()
            for row in rows:
                for key, name in row.items():
                    if key.casefold() in {"table", "tablename", "table_name"} and isinstance(name, str):
                        names.add(name)
                        break
                else:
                    raise BerdlTransportError("Unrecognized SHOW TABLES row")
            self._inventory = (monotonic() + 300, names)
        return frozenset(self._inventory[1])

    def inventory(self):
        """List the declared tables and identify positive absence."""
        names = self.table_names()
        return {name: "present" if name in names else "missing" for name in _TABLE_COLUMNS}

    def _present(self, table):
        _columns(table)
        if self.inventory()[table] == "missing":
            raise TableMissing(table)

    @_section
    def snapshots(self, table, limit=20):
        self._present(table)
        return self._query(
            f"SELECT * FROM {_qualified(table, 'snapshots')} "
            "ORDER BY committed_at DESC, snapshot_id DESC", limit,
        )

    @_section
    def describe(self, table):
        self._present(table)
        return self._query(f"DESCRIBE {_qualified(table)}")

    @_section
    def file_totals(self, table):
        self._present(table)
        return self._query(
            "SELECT count(*) AS file_count, sum(record_count) AS record_count, "
            f"sum(file_size_in_bytes) AS file_size_in_bytes FROM {_qualified(table, 'files')}",
            1,
        )[0]

    @_section
    def partitions(self, table):
        self._present(table)
        if table in schema.JOIN_TABLES:
            return self._partitions(table, "method_name")
        return self._query(f"SELECT * FROM {_qualified(table, 'partitions')}")

    @_section
    def batch_count(self, table, batch_id):
        read = Read(table, {"ingest_batch_id": batch_id})
        self._reserve([read])
        bind = _Bindings(self.off_pod)
        return int(self._query(self._count_sql(read, bind, _qualified(table)), 1, bind)[0]["row_count"])

    @_section
    def method_batches(self, table, method_name):
        if table not in schema.JOIN_TABLES:
            raise ValueError("Method batches require a join table")
        read = Read(table, {"method_name": method_name})
        bind = _Bindings(self.off_pod)
        where = self._conditions(read, bind)
        ref = _qualified(table)
        rows = []
        while True:
            self._reserve([read])
            page = self._query(
                f"SELECT ingest_batch_id, count(*) AS count FROM {ref} WHERE {where} "
                "GROUP BY ingest_batch_id ORDER BY ingest_batch_id NULLS FIRST", 200, bind,
            )
            rows.extend(page)
            if len(page) < 200:
                return rows
            bind = _Bindings(self.off_pod)
            where = self._conditions(read, bind)
            last = page[-1]["ingest_batch_id"]
            where += f" AND ingest_batch_id > {bind.add(last)}"

    def _snapshot(self, table, *, check_inventory=True):
        if check_inventory:
            self._present(table)
        # A rollback or a commit to another branch can leave the newest
        # retained snapshot different from the one queries actually read.
        rows = self._query(
            f"SELECT snapshot_id FROM {_qualified(table, 'refs')} WHERE name = 'main'", 1
        )
        return rows[0]["snapshot_id"] if rows else None

    def _section_snapshot(self, table):
        snapshots = self._active.get().snapshots
        if table not in snapshots:
            snapshots[table] = self._snapshot(table)
        return snapshots[table]

    @_section
    def snapshot(self, table):
        """Return the table's main snapshot id, read once per section."""
        return self._section_snapshot(table)

    @_section
    def snapshot_vector(self, tables):
        """Read current main references directly, bypassing the layout cache."""
        tables = tuple(dict.fromkeys(tables))
        if tables:
            self.table_names()
        return dict(zip(tables, self._metadata_map(self._snapshot, tables)))

    @_section
    def _metadata_map(self, read, tables):
        # A catalog-sized metadata check may have dozens of independent calls.
        # Keep injected transports synchronous unless they manage their own
        # connection concurrency, and share the section deadline in either case.
        tables = tuple(tables)
        if len(tables) <= 1 or not isinstance(self.capability, BerdlCapability):
            return [read(table) for table in tables]
        section = self._active.get()

        def run(table):
            token = self._active.set(section)
            try:
                return read(table)
            finally:
                self._active.reset(token)

        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(run, tables))

    def _metadata_pages(self, select, key):
        last = None
        while True:
            bind = _Bindings(self.off_pod)
            where = f" WHERE {key} > {bind.add(last)}" if last is not None else ""
            rows = self._query(f"{select}{where} ORDER BY {key}", _PAGE_SIZE, bind)
            if not rows:
                return
            current = rows[-1]["page_key"]
            if not isinstance(current, str) or last is not None and current <= last:
                raise CursorNotAdvancing(f"Metadata key did not advance for {select}")
            yield from rows
            last = current

    def _partitions(self, table, identity):
        reference = _qualified(table, "partitions")
        key = f"COALESCE(partition.{identity}, '')"
        select = f"SELECT *, {key} AS page_key FROM {reference}"
        return tuple(self._metadata_pages(select, key))

    @_section
    def warm_layouts(self, tables):
        """Load several table layouts concurrently, so later scan plans hit the cache."""
        tables = tuple(dict.fromkeys(tables))
        if tables:
            self.table_names()
        self._metadata_map(self.layout, tables)

    @_section
    def layout(self, table):
        self._present(table)
        cached = self._layouts.get(table)
        if cached and monotonic() < cached[0]:
            return cached[1]
        result = self._load_layout(table, self._snapshot(table))
        self._layouts[table] = (monotonic() + 300, result)
        return result

    def _load_layout(self, table, snapshot_id):
        columns = _columns(table)
        ref = _qualified(table)
        ddl = next(iter(self._query(f"SHOW CREATE TABLE {ref}")[0].values()))
        partitioning = _array_property(ddl, "partitioning")
        identity = tuple(column for column in partitioning if column in columns)
        buckets = {}
        for item in partitioning:
            match = re.fullmatch(r"bucket\(\s*(\w+)\s*,\s*([1-9][0-9]*)\s*\)", item)
            if match and match[1] in columns:
                buckets[match[1]] = int(match[2])
        sort = tuple(item.split()[0] for item in _array_property(ddl, "sorted_by") if item)
        bloom = tuple(column for column in columns if re.search(
            rf"write\.parquet\.bloom-filter-enabled\.column\.{column}['\"]?\s*=\s*'?true\b",
            ddl, re.I,
        ))
        bloom += tuple(column for column in _array_property(ddl, "parquet_bloom_filter_columns")
                       if column in columns and column not in bloom)
        files_ref = _qualified(table, "files")
        try:
            totals = self.file_totals(table)
        except BerdlTransportError as exc:
            if isinstance(exc, (BerdlAuthError, BerdlDeadlineExceeded)):
                raise
            if isinstance(exc, BerdlForbidden):
                raise
            return TableLayout(identity, sort, buckets, bloom, None, None, snapshot_id,
                               dict.fromkeys(columns.keys() & _HASH_COLUMNS), metadata_error=exc)
        count = int(totals["file_count"])
        if count and totals["file_size_in_bytes"] is None:
            exc = BerdlTransportError(f"Missing file sizes for {table}")
            return TableLayout(identity, sort, buckets, bloom, None, count, snapshot_id,
                               dict.fromkeys(columns.keys() & _HASH_COLUMNS), metadata_error=exc)
        total = int(totals["file_size_in_bytes"] or 0)
        files = ()
        if count:
            try:
                projection = "file_path, record_count, file_size_in_bytes, lower_bounds, upper_bounds"
                suffix = f", file_path AS page_key FROM {files_ref}"
                if identity:
                    try:
                        files = tuple(self._metadata_pages(
                            f"SELECT {projection}, partition{suffix}", "file_path"
                        ))
                    except BerdlTransportError as exc:
                        if isinstance(exc, (BerdlAuthError, BerdlDeadlineExceeded)):
                            raise
                        # Older connectors may omit partition from $files.
                if not files:
                    files = tuple(self._metadata_pages(f"SELECT {projection}{suffix}", "file_path"))
            except (BerdlAuthError, BerdlDeadlineExceeded):
                raise
            except BerdlTransportError:
                pass  # The complete aggregate remains a conservative fallback.
            if len(files) != count or sum(int(row["file_size_in_bytes"]) for row in files) != total:
                files = ()
        partitions = ()
        if len(identity) == 1 and not buckets:
            try:
                partitions = self._partitions(table, identity[0])
            except (BerdlAuthError, BerdlDeadlineExceeded):
                raise
            except BerdlTransportError:
                pass
            if sum(int(row["total_size"]) for row in partitions) != total:
                partitions = ()
        selectivity = {}
        for column in columns.keys() & _HASH_COLUMNS:
            bounds = [_bounds(table, row, column) for row in files]
            if bounds and all(bounds):
                probes = (f"{i:02x}" + "0" * 14 for i in range(0, 256, 4))
                selectivity[column] = sum(
                    lo <= probe <= hi for probe in probes for lo, hi in bounds
                ) / (64 * len(bounds))
            else:
                selectivity[column] = None
        records = totals["record_count"]
        return TableLayout(identity, sort, buckets, bloom, total, count, snapshot_id,
                           selectivity, int(records) if records is not None else None if count else 0,
                           files, partitions)

    @_section
    def plan(self, table, filter_columns=None):
        """Estimate a section from Read objects or a single table and mapping.

        A sequence of column names is also accepted for layout diagnostics
        when actual filter values are unavailable.
        """
        if isinstance(table, str):
            if filter_columns is not None and not isinstance(filter_columns, Mapping):
                return self._plan_for_columns(table, filter_columns)
            reads = [Read(table, filter_columns)]
        else:
            reads = [table] if isinstance(table, Read) else list(table)
        estimates = [self._estimate(read) for read in reads]
        if any(size is None for _, size in estimates):
            return Plan("scan", None, False, "metadata-unavailable", "skipped")
        size = sum(size for _, size in estimates)
        classes = {kind for kind, _ in estimates}
        kind = "scan" if "scan" in classes else "pruned" if "pruned" in classes else "metadata"
        return self._plan_result(kind, size)

    def _plan_result(self, kind, size):
        allowed = size <= self.scan_budget_bytes
        engine = "trino" if allowed else "skipped" if self.off_pod else "spark"
        return Plan(kind, size, allowed, "within-budget" if allowed else "scan-budget", engine)

    def _plan_for_columns(self, table, columns):
        if _metadata_table(table):
            return self._plan_result("metadata", 0)
        layout = self.layout(table)
        if layout.total_bytes is None:
            return self.plan(table)
        fractions = []
        for column in columns:
            if column not in _columns(table):
                raise ValueError(f"Unknown filter column {column!r}")
            if column in layout.bucket_columns:
                fractions.append(1 / layout.bucket_columns[column])
            selectivity = layout.file_selectivity.get(column)
            if selectivity is not None and selectivity <= 0.1:
                fractions.append(selectivity)
        kind = "pruned" if fractions or set(columns).intersection(layout.partition_columns) else "scan"
        return self._plan_result(kind, layout.total_bytes * min(fractions, default=1))

    def _estimate(self, read):
        table = read.table
        if _metadata_table(table):
            if read.where or read.alternatives:
                raise ValueError("Metadata reads do not accept data predicates")
            return "metadata", 0
        where = _predicates(table, read.where)
        alternatives = tuple(_predicates(table, term) for term in read.alternatives)
        layout = self.layout(table)
        total = layout.total_bytes
        if total is None:
            return "scan", None
        if not where and not alternatives:
            return "scan", total
        conditions = [(where, term) for term in alternatives] or [(where, {})]
        if all(any(value == () for value in (*a.values(), *b.values())) for a, b in conditions):
            return "pruned", 0
        partition_bytes = total
        if layout.partitions:
            column = layout.partition_columns[0]
            partition_bytes = sum(
                int(row["total_size"]) for row in layout.partitions
                if (value := (row.get("partition") or {}).get(column)) is None
                or any(_matches(value, a, column) and _matches(value, b, column)
                       for a, b in conditions)
            )
        if layout.files:
            candidate_bytes = sum(
                int(row["file_size_in_bytes"]) for row in layout.files
                if any(_candidate(table, row, a, layout.partition_columns)
                       and _candidate(table, row, b, layout.partition_columns)
                       for a, b in conditions)
            )
            size = min(candidate_bytes, partition_bytes)
        else:
            size = partition_bytes
        partition_filter = any(
            all(column in a or column in b for a, b in conditions)
            for column in layout.partition_columns
        )
        kind = "pruned" if partition_filter or total and size <= total * 0.1 else "scan"
        return kind, size

    def integrity_counts(self, reads, *, timeout_s=1800):
        """Run a read-only count job per Read, or return its skipped plan.

        Returns (plan, counts) in request order. Spark fallback is confined to
        one new session and uses the job deadline, including the planning time.
        """
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Expected a positive finite job timeout")
        reads = tuple(reads)
        for read in reads:
            _columns(read.table)
        token = self._active.set(_Section(monotonic() + timeout_s))
        try:
            plan = self.plan(reads)
            if plan.engine == "skipped":
                return plan, None
            if plan.engine == "trino":
                return plan, [self._integrity_count(read) for read in reads]
            return plan, self._spark_counts(reads)
        finally:
            self._active.reset(token)

    def _count_sql(self, read, bind, table_ref):
        where = self._conditions(read, bind)
        return f"SELECT count(*) AS row_count FROM {table_ref} WHERE {where}"

    def _integrity_count(self, read):
        bind = _Bindings(self.off_pod)
        sql = self._count_sql(read, bind, _qualified(read.table))
        return int(self._query(sql, 1, bind)[0]["row_count"])

    def _spark_counts(self, reads):
        from .clearinghouse_capability import _quote_fqn

        cancelled = Event()
        resources = {}

        def execute():
            session = self.capability._get_transport().spark_session().newSession()
            resources["session"] = session
            counts = []
            for read in reads:
                if cancelled.is_set():
                    raise BerdlDeadlineExceeded("BERDL integrity job deadline exceeded")
                bind = _Bindings(False, spark=True)
                ref = _quote_fqn(_qualified(read.table), "spark")
                sql = self._count_sql(read, bind, ref) + " LIMIT 1"
                rows = self.capability.query(
                    sql, engine="spark", spark_session=session, spark_args=bind.params,
                )
                counts.append(int(rows[0]["row_count"]))
            return counts

        def cancel():
            cancelled.set()
            session = resources.get("session")
            if session is not None and hasattr(session, "interruptAll"):
                Thread(target=session.interruptAll, daemon=True).start()

        try:
            return _worker(execute, self._remaining(), cancel)
        except BerdlTransportError:
            raise
        except Exception as exc:
            raise _failure(exc) from exc

    def _reserve(self, reads):
        plan = self.plan(reads)
        section = self._active.get()
        estimated = None if plan.est_bytes is None else section.spent + plan.est_bytes
        if plan.cost_class == "scan" or section.cost_class == "metadata":
            section.cost_class = plan.cost_class
        section.estimate = estimated
        if estimated is None or estimated > self.scan_budget_bytes:
            tables = ", ".join(dict.fromkeys(read.table for read in reads))
            raise ScanBudgetExceeded(
                tables, estimated, self.scan_budget_bytes,
                "metadata-unavailable" if estimated is None else "scan-budget",
            )
        section.spent = estimated

    def _conditions(self, read, bind):
        where = bind.filters(_predicates(read.table, read.where))
        if read.alternatives:
            disjunction = " OR ".join(
                f"({bind.filters(_predicates(read.table, term))})" for term in read.alternatives
            )
            return f"{where} AND ({disjunction})"
        return where

    def _key(self, table, row, *, cursor=False):
        columns = _columns(table)
        values = []
        for column in _KEYS[table]:
            value = _value(column, columns[column], row[column], cursor=cursor)
            if value is None:
                value = _timestamp(_EPOCH) if column == "observed_at" else ""
            values.append(value)
        return tuple(values)

    def _page(self, read, after, limit, *, raw=False, budget=True, complete=False):
        table = read.table
        columns = _columns(table)
        keys = _KEYS[table]
        order = tuple(map(_ordered, keys))
        _limit(limit)
        if limit >= 1000 and self.off_pod:
            raise ValueError("REST pages support up to 999 rows")
        # Validate filters and cursor before any call can inline their values.
        bind = _Bindings(self.off_pod)
        where = self._conditions(read, bind)
        scope = _json([table, read.where, read.alternatives, order, raw])
        previous = None
        saved = _decode_cursor(after) if after is not None else None
        if saved is not None:
            if saved.get("scope") != scope or "snapshot" not in saved:
                raise ValueError("Cursor belongs to a different query")
            key = saved.get("key")
            if not isinstance(key, list) or len(key) != len(keys):
                raise ValueError("Invalid cursor key")
            previous = self._key(table, dict(zip(keys, key)), cursor=True)
            where += " AND " + bind.after(order, previous)

        snapshot = self._section_snapshot(table)
        if saved is not None and snapshot != saved["snapshot"]:
            self._layouts.pop(table, None)
            self._active.get().snapshots.pop(table, None)
            raise CursorStale(f"{table} changed since the first page")
        cached = self._layouts.get(table)
        if cached and cached[1].snapshot_id != snapshot:
            self._layouts.pop(table, None)
        if budget:
            self._reserve([read])
        fields = ", ".join(columns)
        group = ""
        if raw:
            fields += ", COUNT(*) AS multiplicity"
            group = f" GROUP BY {', '.join(columns)}"
        rows = self._query(
            f"SELECT {fields} FROM {_qualified(table)} WHERE {where}{group}"
            f" ORDER BY {', '.join(order)}", limit + 1, bind,
        )
        if (rows or saved is not None) and self._snapshot(table) != snapshot:
            self._layouts.pop(table, None)
            self._active.get().snapshots.pop(table, None)
            raise CursorStale(f"{table} changed during the page read")
        if rows and previous is not None and self._key(table, rows[-1]) <= previous:
            raise CursorNotAdvancing(f"{table} did not advance beyond the cursor")
        next_cursor = None
        if len(rows) > limit:
            boundary = self._key(table, rows[limit - 1])
            if boundary == self._key(table, rows[limit]):
                raise CursorNotAdvancing(f"{table} has conflicting rows with the same paging key")
            next_cursor = _encode_cursor({"scope": scope, "snapshot": snapshot, "key": boundary})
        elif rows and complete:
            next_cursor = _encode_cursor({
                "scope": scope, "snapshot": snapshot, "key": self._key(table, rows[-1]),
            })
        if raw:
            for row in rows:
                row["findings"] = [
                    name for name, found in (
                        ("duplicate", row["multiplicity"] > 1),
                        ("null-key", any(row[column] is None for column in keys)),
                    ) if found
                ]
        return Page(rows[:limit], next_cursor)

    def _enumerate(self, read, *, budget=True):
        cursor = None
        while True:
            page = self._page(read, cursor, _PAGE_SIZE, raw=True, budget=budget, complete=True)
            if not page.rows:
                return
            yield from page.rows
            cursor = page.next_cursor

    @_section
    def table_rows(self, table, *, after=None, limit=100, where=None, complete=False):
        """Return a page, optionally keeping a cursor until an empty page."""
        return self._page(Read(table, where), after, limit, raw=True, complete=complete)

    @_section
    def entity(self, entity_type, entity_hash):
        table = schema.table_name(entity_type, "content")
        read = Read(table, {"entity_hash": _hash(entity_hash)})
        rows = self._page(read, None, 1).rows
        return rows[0] if rows else None

    @_section
    def aliases(self, entity_type, entity_hash, history=False):
        from .clearinghouse_capability import latest_alias_observations

        table = schema.table_name(entity_type, "alias")
        rows = list(self._enumerate(Read(table, {"entity_hash": _hash(entity_hash)})))
        if history:
            return rows
        return [row for row in latest_alias_observations(rows).values()
                if row["observation"] == "present"]

    @_section
    def edges(self, table, entity_hash, direction, *, methods=None, after=None, limit=100):
        read = _edge_read(table, entity_hash, direction, methods)
        page = self._page(read, after, limit, raw=True)
        for row in page.rows:
            row["orientation"] = (
                direction if direction != "both"
                else "out" if row["subject_hash"] == entity_hash else "in"
            )
            row["symmetric"] = row["relation"] in schema.SYMMETRIC_RELATIONS
        return page

    @_section
    def edge_counts(self, table, entity_hash, direction, cap=1000):
        _limit(cap)
        read = _edge_read(table, entity_hash, direction, None)
        layout = self.layout(table)
        if layout.total_bytes is None:
            self._reserve([read])
        partitions = layout.partitions
        if layout.total_bytes and not partitions:
            partitions = self._partitions(table, "method_name")
            if sum(int(row["total_size"]) for row in partitions) != layout.total_bytes:
                raise BerdlTransportError(f"Incomplete method partitions for {table}")
        names = sorted({row["partition"]["method_name"] for row in partitions})
        reads = [_edge_read(table, entity_hash, direction, [name]) for name in names]
        self._reserve(reads)
        counts = {}
        for name, method_read in zip(names, reads):
            bind = _Bindings(self.off_pod)
            where = self._conditions(method_read, bind)
            inner = f"SELECT 1 FROM {_qualified(table)} WHERE {where} LIMIT {cap + 1}"
            count = self._query(f"SELECT COUNT(*) AS count FROM ({inner}) AS capped", 1, bind)[0]["count"]
            counts[name] = int(count) if int(count) <= cap else f"{cap}+"
        return counts

    @_section
    def methods(self, names=None):
        where = {"method_name": list(names)} if names is not None else None
        return list(self._enumerate(Read(schema.METHOD_TABLE, where)))

    @_section
    def method(self, name):
        rows = self.methods([name])
        return rows[-1] if rows else None

    @_section
    def neighbours(self, entity_type, hashes):
        from .clearinghouse_links import GENE_ID_PATTERN

        table = schema.table_name(entity_type, "content")
        hashes = list(dict.fromkeys(map(_hash, hashes)))
        chunks = [hashes[i:i + _PAGE_SIZE] for i in range(0, len(hashes), _PAGE_SIZE)]
        if entity_type == "gene":
            reads = [Read(schema.GENE_X_GENOME, {"subject_hash": chunk}) for chunk in chunks]
            return {
                row["subject_hash"]: row["link_key"]
                for read in reads for row in self._enumerate(read)
                if row["link_key"] and GENE_ID_PATTERN.fullmatch(row["link_key"])
            }
        if entity_type == "genome":
            return self._genome_ids(chunks)
        reads = [Read(table, {"entity_hash": chunk}) for chunk in chunks]
        self._reserve(reads)
        labels = {}
        fields = {"function": "definition", "ontology_term": "term_id, name", "protein": "seq_length"}
        for read, chunk in zip(reads, chunks):
            bind = _Bindings(self.off_pod)
            where = self._conditions(read, bind)
            rows = self._query(
                f"SELECT entity_hash, {fields[entity_type]} FROM {_qualified(table)} WHERE {where}",
                len(chunk), bind,
            )
            for row in rows:
                label = row.get("definition")
                if entity_type == "ontology_term":
                    label = f"{row['term_id']} {row['name']}".strip()
                elif entity_type == "protein":
                    label = f"len {row['seq_length']} aa"
                labels[row["entity_hash"]] = label or row["entity_hash"]
        return labels

    def _genome_ids(self, chunks):
        # Follow entity_ids' reassignment semantics over the bounded query seam.
        table = schema.table_name("genome", "alias")
        prefixes = schema.ALIAS_DISPLAY_PREFIXES
        candidates = {
            (row["alias_source"], row["alias_id"])
            for chunk in chunks
            for row in self._enumerate(Read(table, {"entity_hash": chunk, "alias_source": tuple(prefixes)}))
        }
        wanted = {entity_hash for chunk in chunks for entity_hash in chunk}
        labels = {}
        ids = sorted({alias_id for _, alias_id in candidates})
        for start in range(0, len(ids), _PAGE_SIZE):
            read = Read(table, {"alias_id": ids[start:start + _PAGE_SIZE], "alias_source": tuple(prefixes)})
            winners = {}
            for row in self._enumerate(read):
                key = row["alias_source"], row["alias_id"]
                if key in candidates:
                    rank = _alias_rank(row)
                    if key not in winners or rank > _alias_rank(winners[key]):
                        winners[key] = row
            for (source, alias_id), row in winners.items():
                entity_hash = row["entity_hash"]
                if row["observation"] == "present" and entity_hash in wanted:
                    label = f"{prefixes[source]}:{alias_id}"
                    labels[entity_hash] = min(labels.get(entity_hash, label), label)
        return labels

    @_section
    def sample(self, table, n=20, where=None):
        _limit(n)
        if self.off_pod and n > 1000:
            raise ValueError("REST samples support up to 1000 rows")
        read = Read(table, where)
        bind = _Bindings(self.off_pod)
        predicate = self._conditions(read, bind)
        self._reserve([read])
        layout = self.layout(table)
        population = layout.record_count
        where = _predicates(table, where)
        if layout.partitions:
            column = layout.partition_columns[0]
            population = sum(
                int(row["record_count"]) for row in layout.partitions
                if (value := (row.get("partition") or {}).get(column)) is None
                or _matches(value, where, column)
            )
        percent = min(100.0, 300 * n / max(1, population))
        if percent < 100:
            self._reserve([read])  # Account for the possible retry before reading data.
        rows = self._sample_query(table, percent, predicate, n, bind)
        if len(rows) < n and percent < 100:
            rows = self._sample_query(table, min(100.0, percent * 10), predicate, n, bind)
        return Sample(rows, n - len(rows))

    def _sample_query(self, table, percent, predicate, n, bind):
        return self._query(
            f"SELECT * FROM {_qualified(table)} TABLESAMPLE BERNOULLI ({percent:.12f}) "
            f"WHERE {predicate} ORDER BY random()", n, bind,
        )


class TableMissing(LookupError):
    pass


def _array_property(ddl, name):
    match = re.search(rf"\b{name}\s*=\s*ARRAY\s*\[(.*?)\]", ddl, re.I | re.S)
    return tuple(re.findall(r"'([^']*)'", match[1])) if match else ()


def _metadata_table(table):
    name, sep, suffix = table.partition("$")
    if sep and suffix in {"files", "partitions", "snapshots", "properties", "refs"}:
        _columns(name)
        return True
    return False


def _bounds(table, row, column):
    lower, upper = row.get("lower_bounds"), row.get("upper_bounds")
    if not isinstance(lower, Mapping) or not isinstance(upper, Mapping):
        return None
    columns = list(_columns(table))

    def get(mapping, col):
        field_id = columns.index(col) + 1
        return mapping.get(str(field_id), mapping.get(field_id))

    if table in schema.JOIN_TABLES and any(
        get(bound, "relation") not in schema.JOIN_RELATIONS[table] for bound in (lower, upper)
    ):
        return None
    lo, hi = get(lower, column), get(upper, column)
    # Iceberg's incremented upper bound may end in e.g. ':' or 'g'.
    if not (isinstance(lo, str) and isinstance(hi, str)
            and re.fullmatch(r"[0-9a-f]{16,64}", lo)
            and re.fullmatch(r"[0-9a-f]{15,63}[0-9a-g:]", hi)
            and lo[:16] <= hi[:16]):
        return None
    return lo[:16], hi[:16]


def _matches(value, where, column):
    if column not in where:
        return True
    item = where[column]
    if isinstance(item, Prefix):
        return value.startswith(item.value)
    if isinstance(item, tuple):
        return value in item
    return value == item


def _candidate(table, row, where, identity):
    partition = row.get("partition")
    if isinstance(partition, Mapping):
        for column in identity:
            value = partition.get(column)
            if value is not None and not _matches(value, where, column):
                return False
    for column, value in where.items():
        if value == ():
            return False
        if column not in _HASH_COLUMNS or value is None:
            continue
        bounds = _bounds(table, row, column)
        if bounds is None:
            continue
        lo, hi = bounds
        if isinstance(value, Prefix):
            prefix = value.value[:16]
            if prefix < lo[:len(prefix)] or prefix > hi[:len(prefix)]:
                return False
        elif not any(lo <= item[:16] <= hi for item in (value if isinstance(value, tuple) else (value,))):
            return False
    return True


def _edge_read(table, entity_hash, direction, methods):
    if table not in schema.JOIN_TABLES:
        raise ValueError(f"Unknown clearinghouse join table {table!r}")
    if direction not in {"out", "in", "both"}:
        raise ValueError("Expected direction out, in or both")
    entity_hash = _hash(entity_hash)
    endpoints = {"out": {"subject_hash": entity_hash}, "in": {"object_hash": entity_hash}}
    where = {"method_name": list(methods)} if methods is not None else {}
    if direction == "both":
        return Read(table, where, tuple(endpoints.values()))
    return Read(table, {**where, **endpoints[direction]})


def _alias_rank(row):
    return row["observed_at"], row["ingest_batch_id"], row["observation"]
