from __future__ import annotations

import json
import re
from datetime import datetime
from threading import Event

import pytest

from fake_capability import FIXTURE, FakeCapability
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl.capability import BerdlCapability
from kbutillib.domains.kbase.berdl.clearinghouse_capability import ClearinghouseCapability
from kbutillib.domains.kbase.berdl.clearinghouse_reader import (
    BerdlAuthError,
    BerdlDeadlineExceeded,
    BerdlForbidden,
    BerdlTransportError,
    ClearinghouseReader,
    CursorNotAdvancing,
    CursorStale,
    Prefix,
    Read,
    ScanBudgetExceeded,
    _plain,
    sql_literal,
)

GENOME = "cd3bc72862c40271cd0797698b5b450e0daf9832208faa31a3e3ab4cde8cd3fb"
JOIN = schema.GENE_X_GENOME
UNSORTED_BYTES = 19_656_207
H = "4" * 64


@pytest.fixture
def fake():
    capability = FakeCapability()
    yield capability
    capability.close()


def _rows(fake, label):
    return fake.recordings[label]["response"]["data"]


def _set_layout(fake, table, clause):
    record = _rows(fake, f"show create {table}")[0]
    record["Create Table"] = re.sub(r"\n\)$", f",\n   {clause}\n)", record["Create Table"])


def _collect(get_page, limit):
    rows = []
    cursor = None
    while True:
        page = get_page(after=cursor, limit=limit)
        rows.extend(page.rows)
        cursor = page.next_cursor
        if cursor is None:
            return rows


def test_full_fixture_paging_and_bounded_statements(fake):
    reader = ClearinghouseReader(fake)
    rows = _collect(lambda **kw: reader.edges(JOIN, GENOME, "in", **kw), 100)
    expected = json.loads((FIXTURE / "raw" / "gene_x_genome_full.json").read_text())
    key = lambda row: tuple(row[column] for column in schema.JOIN_KEY_COLUMNS)
    assert len(rows) == len(expected) == 3668
    assert sorted(map(key, rows)) == sorted(map(key, expected))
    assert fake.calls[0][0].startswith("SHOW TABLES ")
    for sql, kwargs in fake.calls:
        assert "OFFSET" not in sql.upper()
        assert "offset" not in kwargs
        if sql.startswith("SELECT "):
            assert re.search(r" LIMIT [1-9][0-9]*$", sql)
            assert kwargs["limit"] == int(sql.rsplit(" ", 1)[-1])
    data_sql = [sql for sql, _ in fake.calls if f"FROM {schema.CLEARINGHOUSE_NAMESPACE}.{JOIN} " in sql]
    assert all(sql.endswith("LIMIT 101") for sql in data_sql)
    assert all(f"COALESCE({column}, " in data_sql[1] for column in schema.JOIN_KEY_COLUMNS)
    assert " OR " in data_sql[1]
    assert "COALESCE(observed_at, TIMESTAMP '1970-01-01 00:00:00 UTC')" in data_sql[1]
    assert "FOR VERSION AS OF" not in data_sql[1]


def test_validation_and_literal_roundtrip(fake):
    reader = ClearinghouseReader(fake)
    with pytest.raises(ValueError, match="hexadecimal"):
        reader.edges(JOIN, "g" * 64, "out")
    with pytest.raises(ValueError):
        ClearinghouseCapability(fake).links(JOIN, object_hashes=["1' OR 1=1"])
    assert not fake.calls
    text = "a'\\b?; SELECT * FROM kbaseincubator.clearinghouse.method"
    fake.insert(schema.METHOD_TABLE, [{"method_name": text}])
    assert reader.method(text)["method_name"] == text
    assert sql_literal(text) == "'a''\\b?; SELECT * FROM kbaseincubator.clearinghouse.method'"
    for refused in ["a" * 257, "a\x00b"]:
        with pytest.raises(ValueError):
            reader.method(refused)


def test_symmetric_and_directional_edges_share_two_endpoint_query(fake):
    table = schema.ONTOLOGY_TERM_X_ONTOLOGY_TERM
    fake.insert(table, [
        {"subject_hash": H, "object_hash": "a" * 64, "relation": "exact_match"},
        {"subject_hash": "a" * 64, "object_hash": H, "relation": "xref"},
        {"subject_hash": H, "object_hash": H, "relation": "broad_match"},
    ])
    reader = ClearinghouseReader(fake)
    rows = reader.edges(table, H, "both").rows
    matches = [row for row in rows if H in (row["subject_hash"], row["object_hash"])]
    assert {(row["relation"], row["orientation"], row["symmetric"]) for row in matches} == {
        ("exact_match", "out", True), ("xref", "in", False), ("broad_match", "out", False),
    }
    assert len(matches) == 3
    sql = next(sql for sql, _ in reversed(fake.calls) if "AS multiplicity" in sql)
    assert f"subject_hash = '{H}'" in sql and f"object_hash = '{H}'" in sql
    assert {row["relation"] for row in reader.edges(table, H, "in").rows} == {
        "xref", "broad_match",
    }


@pytest.mark.parametrize("sorted_by", [False, True])
def test_overlapping_bounds_remain_scan(fake, sorted_by):
    if sorted_by:
        _set_layout(fake, JOIN, "sorted_by = ARRAY['subject_hash']")
    reader = ClearinghouseReader(fake, scan_budget_bytes=100)
    layout = reader.layout(JOIN)
    assert layout.file_selectivity["subject_hash"] > 0.9
    assert layout.sort_columns == (("subject_hash",) if sorted_by else ())
    plan = reader.plan(JOIN, {"subject_hash": H})
    assert (plan.cost_class, plan.est_bytes, plan.allowed) == ("scan", UNSORTED_BYTES, False)
    with pytest.raises(ScanBudgetExceeded) as failure:
        reader.edges(JOIN, H, "out")
    assert failure.value.est_bytes == UNSORTED_BYTES
    assert str(UNSORTED_BYTES) in str(failure.value)


def test_nonoverlapping_bounds_selectivity_and_value_specific_bytes(fake):
    files = _rows(fake, f"files bounds {JOIN}")
    for index, row in enumerate(files):
        # At most one file covers each probe/key. The range endpoints are inclusive.
        bound = f"{index * 3:02x}" + "0" * 14
        row["lower_bounds"]["1"] = row["upper_bounds"]["1"] = bound
    reader = ClearinghouseReader(fake)
    layout = reader.layout(JOIN)
    frequency = layout.file_selectivity["subject_hash"]
    assert 0 < frequency <= 0.1
    diagnostic = reader.plan(JOIN, ["subject_hash"])
    assert diagnostic.cost_class == "pruned"
    assert diagnostic.est_bytes == pytest.approx(frequency * layout.total_bytes)
    key = files[0]["lower_bounds"]["1"] + "f" * 48
    plan = reader.plan(JOIN, {"subject_hash": key})
    assert (plan.cost_class, plan.est_bytes) == ("pruned", files[0]["file_size_in_bytes"])
    assert reader.plan(JOIN, {"subject_hash": Prefix(key[:16])}).est_bytes == plan.est_bytes


def test_unmappable_bounds_are_conservative(fake):
    files = _rows(fake, f"files bounds {JOIN}")
    for row in files:
        row["lower_bounds"]["3"] = "invalid_relation"
    reader = ClearinghouseReader(fake)
    assert reader.layout(JOIN).file_selectivity["subject_hash"] is None
    assert reader.plan(JOIN, {"subject_hash": H}).est_bytes == UNSORTED_BYTES


def test_bucket_is_pruned_for_layout_diagnostics(fake):
    ddl = _rows(fake, f"show create {JOIN}")[0]
    ddl["Create Table"] = ddl["Create Table"].replace("'method_name'", "'bucket(subject_hash, 256)'")
    reader = ClearinghouseReader(fake)
    assert reader.layout(JOIN).bucket_columns == {"subject_hash": 256}
    plan = reader.plan(JOIN, ["subject_hash"])
    assert (plan.cost_class, plan.est_bytes) == ("pruned", UNSORTED_BYTES / 256)
    # A current partition spec alone cannot eliminate existing files.
    assert reader.plan(JOIN, {"subject_hash": H}).est_bytes == UNSORTED_BYTES


def test_tied_leading_key_and_raw_findings(fake):
    rows = [
        {"subject_hash": H, "object_hash": GENOME, "relation": "occurs_in",
         "method_name": name, "link_key": "same", "observed_at": date, "ingest_batch_id": batch}
        for name, date, batch in (
            ("a", None, "a"), ("a", "2026-01-01T00:00:00Z", "b"),
            ("b", "2026-01-01T01:00:00Z", "a"), ("c", "2026-01-01T01:00:00Z", "a"),
        )
    ]
    fake.insert(JOIN, [*rows, rows[0]])
    reader = ClearinghouseReader(fake)
    found = _collect(lambda **kw: reader.table_rows(JOIN, where={"subject_hash": H}, **kw), 1)
    assert [(row["method_name"], row["ingest_batch_id"]) for row in found] == [
        ("a", "a"), ("a", "b"), ("b", "a"), ("c", "a"),
    ]
    assert found[0]["findings"] == ["duplicate", "null-key"]
    assert found[0]["multiplicity"] == 2


def test_cursors_bind_filters_and_snapshot(fake):
    reader = ClearinghouseReader(fake)
    page = reader.edges(JOIN, GENOME, "in")
    with pytest.raises(ValueError, match="different query"):
        reader.edges(JOIN, GENOME, "both", after=page.next_cursor)
    snapshots = _rows(fake, f"snapshots {JOIN}")
    snapshots.insert(0, {**snapshots[0], "snapshot_id": 999, "committed_at": "2027-01-01"})
    with pytest.raises(CursorStale):
        reader.edges(JOIN, GENOME, "in", after=page.next_cursor)

    current = reader.edges(JOIN, GENOME, "in")
    fake.snapshot_refs[JOIN] = snapshots[1]["snapshot_id"]
    with pytest.raises(CursorStale):
        reader.edges(JOIN, GENOME, "in", after=current.next_cursor)


def test_partition_budget_and_capped_count(fake):
    table = schema.PROTEIN_X_FUNCTION
    recorded = _rows(fake, f"partitions {table}")
    selected = min(recorded, key=lambda row: row["total_size"])
    name = selected["partition"]["method_name"]
    size = selected["total_size"]
    reader = ClearinghouseReader(fake, scan_budget_bytes=size)
    read = Read(table, {"method_name": name})
    plan = reader.plan(read)
    assert (plan.cost_class, plan.est_bytes, plan.allowed) == ("pruned", size, True)
    assert reader.plan([read, read]).est_bytes == 2 * size
    assert reader.plan([read, read]).engine == "skipped"
    with pytest.raises(ScanBudgetExceeded):
        reader.edge_counts(table, H, "out")
    assert not any(" AS capped" in sql for sql, _ in fake.calls)

    reader = ClearinghouseReader(fake)
    counts = reader.edge_counts(JOIN, GENOME, "in")
    assert set(counts.values()) == {"1000+"}
    assert len(counts) == 1
    sql, kwargs = fake.calls[-1]
    assert "LIMIT 1001) AS capped LIMIT 1" in sql
    assert kwargs["limit"] == 1


def test_methods_enumerate_to_empty_and_links_use_join_key(fake):
    cap = ClearinghouseCapability(fake)
    methods = cap.methods()
    assert len(methods) == 12
    queries = [sql for sql, _ in fake.calls if sql.startswith("SELECT method_name")]
    assert len(queries) == 2
    assert " > " in queries[-1]
    first = cap.links(JOIN, object_hashes=[GENOME], limit=2)
    key = tuple(first[-1][column] for column in schema.JOIN_KEY_COLUMNS)
    second = cap.links(JOIN, object_hashes=[GENOME], after=key, limit=2)
    assert len(first) == len(second) == 2
    assert second[0]["subject_hash"] > first[-1]["subject_hash"]


def test_in_pod_trino_binds_filter_and_typed_cursor():
    fake = FakeCapability(locus="in_pod")
    try:
        reader = ClearinghouseReader(fake)
        page = reader.edges(JOIN, GENOME, "in", limit=2)
        reader.edges(JOIN, GENOME, "in", limit=2, after=page.next_cursor)
        sql, kwargs = next(call for call in reversed(fake.calls) if "AS multiplicity" in call[0])
        assert GENOME not in sql
        assert "object_hash = ?" in sql
        assert kwargs["engine"] == "trino"
        assert GENOME in kwargs["params"]
        assert any(isinstance(param, datetime) for param in kwargs["params"])
    finally:
        fake.close()


def test_unavailable_files_are_reported_and_guarded(fake):
    reader = ClearinghouseReader(fake)
    table = schema.GENOME_X_GENOME
    assert reader.inventory()[table] == "present"
    plan = reader.plan(table)
    assert (plan.est_bytes, plan.allowed, plan.reason) == (None, False, "metadata-unavailable")
    with pytest.raises(ScanBudgetExceeded, match="metadata-unavailable"):
        reader.table_rows(table)


@pytest.mark.parametrize("status,error", [(401, BerdlAuthError), (403, BerdlForbidden),
                                            (503, BerdlTransportError)])
def test_transport_failures_are_typed(fake, monkeypatch, status, error):
    monkeypatch.setattr(fake, "query", lambda *a, **kw: {
        "success": False, "data": [], "error": f"{status} from BERDL",
    })
    with pytest.raises(error) as failure:
        ClearinghouseReader(fake).inventory()
    assert failure.value.status == status


def test_sample_uses_trino_syntax_and_reports_shortfall(fake):
    reader = ClearinghouseReader(fake)
    result = reader.sample(schema.METHOD_TABLE, n=20, where={"method_name": Prefix("absent")})
    assert result.rows == []
    assert result.shortfall == 20
    sql, kwargs = fake.calls[-1]
    assert "TABLESAMPLE BERNOULLI (" in sql
    assert "starts_with(method_name, 'absent')" in sql
    assert kwargs["limit"] == 20


def test_trino_timeout_cancels_cursor_and_closes_connection(monkeypatch):
    cancelled, closed, executing = Event(), Event(), Event()

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql):
            executing.set()
            cancelled.wait(2)

        def cancel(self):
            cancelled.set()

        def close(self):
            closed.set()

    class Transport:
        def trino_connection(self, *, connector):
            assert connector == "iceberg"
            return Connection()

    cap = BerdlCapability()
    monkeypatch.setattr(cap, "locus", lambda: "in_pod")
    monkeypatch.setattr(cap, "_get_transport", Transport)
    reader = ClearinghouseReader(cap, timeout_s=0.15)
    with pytest.raises(BerdlDeadlineExceeded):
        reader.inventory()
    assert executing.is_set() and cancelled.wait(1) and closed.wait(1)


def test_in_pod_trino_row_columns_become_dicts(monkeypatch):
    NamedRowTuple = pytest.importorskip("trino.types").NamedRowTuple
    partition = NamedRowTuple(["RAST", NamedRowTuple([1, 2], [None, None], ["integer", "integer"])],
                              ["method_name", "pair"], ["varchar", "row(integer, integer)"])

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql, params=None):
            if sql.startswith("SHOW TABLES"):
                self.description, self.rows = [("Table",)], [(schema.PROTEIN_X_FUNCTION,)]
            elif " WHERE " in sql:
                self.description, self.rows = [("partition",)], []
            else:
                self.description = [("partition",), ("record_count",), ("page_key",)]
                self.rows = [(partition, 7, "RAST")]

        def fetchall(self):
            return self.rows

        def close(self):
            pass

    class Transport:
        def trino_connection(self, *, connector):
            return Connection()

    cap = BerdlCapability()
    monkeypatch.setattr(cap, "locus", lambda: "in_pod")
    monkeypatch.setattr(cap, "_get_transport", Transport)
    rows = ClearinghouseReader(cap).partitions(schema.PROTEIN_X_FUNCTION)
    assert [row["partition"] for row in rows] == [{"method_name": "RAST", "pair": [1, 2]}]
    assert rows[0]["partition"].get("method_name") == "RAST"


def test_in_pod_spark_nested_rows_become_dicts():
    Row = pytest.importorskip("pyspark.sql").Row
    row = Row(partition=Row(method_name="RAST"), batches=[Row(id=1)])
    assert _plain(row.asDict()) == {"partition": {"method_name": "RAST"}, "batches": [{"id": 1}]}


def test_nonadvancing_metadata_page_is_rejected(fake, monkeypatch):
    original = fake.query

    def repeat(sql, **kw):
        return original(re.sub(r" WHERE file_path > '.*?' ORDER BY", " ORDER BY", sql), **kw)

    monkeypatch.setattr(fake, "query", repeat)
    with pytest.raises(CursorNotAdvancing):
        ClearinghouseReader(fake).layout(JOIN)


def test_integrity_counts_use_same_section_plan_and_one_fresh_spark_session(fake):
    read = Read(JOIN, {"object_hash": GENOME})
    off_pod = ClearinghouseReader(fake)
    plan, counts = off_pod.integrity_counts([read, read])
    assert plan.engine == "trino"
    assert counts == [3668, 3668]
    assert ClearinghouseReader(fake, scan_budget_bytes=0).integrity_counts([read])[1] is None

    fresh = object()
    acquisitions = []
    spark_calls = []
    query = fake.query

    class SparkParent:
        def newSession(self):
            acquisitions.append(fresh)
            return fresh

    class Transport:
        def spark_session(self):
            return SparkParent()

    def routed(sql, **kwargs):
        if kwargs.get("engine") == "spark":
            spark_calls.append((sql, kwargs))
            return [{"row_count": 3668}]
        return query(sql, **kwargs)

    fake.locus_name = "in_pod"
    fake._get_transport = Transport
    fake.query = routed
    in_pod = ClearinghouseReader(fake, scan_budget_bytes=0)
    plan, counts = in_pod.integrity_counts([read, read])
    assert plan.engine == "spark"
    assert counts == [3668, 3668]
    assert acquisitions == [fresh]
    for sql, kwargs in spark_calls:
        assert "`gene_x_genome`" in sql and sql.endswith(" LIMIT 1")
        assert kwargs["spark_session"] is fresh
        assert kwargs["spark_args"] == [GENOME]


def _ref_reads(fake, table):
    return sum(f'."{table}$refs"' in sql for sql, _ in fake.calls)


def _data_reads(fake, table):
    return sum(f"{schema.CLEARINGHOUSE_NAMESPACE}.{table} " in sql for sql, _ in fake.calls)


def test_pages_in_one_section_share_the_pre_read_snapshot(fake):
    reader = ClearinghouseReader(fake)
    reader.layout(JOIN)
    fake.calls.clear()
    with reader.section():
        rows = _collect(lambda **kwargs: reader.edges(JOIN, GENOME, "in", **kwargs), 999)
    pages = _data_reads(fake, JOIN)
    assert len(rows) == 3668 and pages == 4
    # One shared read before the first page, then one after each page.
    assert _ref_reads(fake, JOIN) == pages + 1

    fake.calls.clear()
    _collect(lambda **kwargs: reader.edges(JOIN, GENOME, "in", **kwargs), 999)
    assert _ref_reads(fake, JOIN) == 2 * _data_reads(fake, JOIN)


def test_commit_between_pages_of_one_section_is_still_detected(fake):
    reader = ClearinghouseReader(fake)
    with reader.section() as section:
        first = reader.edges(JOIN, GENOME, "in", limit=999)
        fake.snapshot_refs[JOIN] = 999
        with pytest.raises(CursorStale, match="during the page read"):
            reader.edges(JOIN, GENOME, "in", after=first.next_cursor, limit=999)
        assert JOIN not in section.snapshots
        assert reader.snapshot(JOIN) == 999


class _CountingTrino:
    """A transport whose connections record every query run through them."""

    def __init__(self, fail_on_reuse=False):
        self.opened = []
        self.fail_on_reuse = fail_on_reuse

    def trino_connection(self, *, connector):
        assert connector == "iceberg"
        transport = self

        class Connection:
            def __init__(self):
                self.queries = []
                transport.opened.append(self)

            def cursor(self):
                return self

            def execute(self, sql, params=None):
                reused = bool(self.queries)
                self.queries.append(sql)
                if reused and transport.fail_on_reuse:
                    raise OSError("connection reset by peer")
                if sql.startswith("SHOW TABLES"):
                    self.description = [("Table",)]
                    self.rows = [(schema.PROTEIN_X_FUNCTION,), (JOIN,)]
                else:
                    self.description = [("page_key",), ("snapshot_id",)]
                    self.rows = []

            def fetchall(self):
                return self.rows

            def close(self):
                pass

        return Connection()


def _in_pod(monkeypatch, transport, **kwargs):
    cap = BerdlCapability()
    monkeypatch.setattr(cap, "locus", lambda: "in_pod")
    monkeypatch.setattr(cap, "_get_transport", lambda: transport)
    return ClearinghouseReader(cap, **kwargs)


def test_in_pod_trino_reuses_one_connection_across_sequential_queries(monkeypatch):
    # In-pod a connection costs about a second to open and a query on an open
    # one tens of milliseconds, so the grid's ninety-odd sequential reads must
    # not open ninety-odd connections (KBUtilLib#145).
    transport = _CountingTrino()
    reader = _in_pod(monkeypatch, transport)
    for _ in range(5):
        reader.table_names(fresh=True)
    assert len(transport.opened) == 1
    assert len(transport.opened[0].queries) == 5


def test_in_pod_trino_does_not_pool_a_connection_a_deadline_cancelled(monkeypatch):
    cancelled, closed, executing = Event(), Event(), Event()

    class Connection:
        def cursor(self):
            return self

        def execute(self, sql):
            executing.set()
            cancelled.wait(2)

        def cancel(self):
            cancelled.set()

        def close(self):
            closed.set()

    class Transport:
        def trino_connection(self, *, connector):
            return Connection()

    reader = _in_pod(monkeypatch, Transport(), timeout_s=0.15)
    with pytest.raises(BerdlDeadlineExceeded):
        reader.inventory()
    assert executing.is_set() and cancelled.wait(1) and closed.wait(1)
    assert reader._pool == []


def test_in_pod_trino_retries_a_stale_pooled_connection_on_a_fresh_one(monkeypatch):
    # A pooled connection can have been closed by the server, or carry a token
    # that has since rotated. One retry, and only for a connection that came
    # from the pool -- a fresh one failing is a real failure.
    transport = _CountingTrino(fail_on_reuse=True)
    reader = _in_pod(monkeypatch, transport)
    first = reader.table_names(fresh=True)
    assert first and len(transport.opened) == 1
    assert reader.table_names(fresh=True) == first
    assert len(transport.opened) == 2


def test_in_pod_trino_drops_a_pooled_connection_past_its_age_bound(monkeypatch):
    import kbutillib.domains.kbase.berdl.clearinghouse_reader as module

    transport = _CountingTrino()
    reader = _in_pod(monkeypatch, transport)
    reader.table_names(fresh=True)
    assert len(reader._pool) == 1
    monkeypatch.setattr(module, "_POOL_MAX_AGE_S", -1.0)
    reader.table_names(fresh=True)
    assert len(transport.opened) == 2


def test_reader_close_drains_the_idle_pool(monkeypatch):
    transport = _CountingTrino()
    reader = _in_pod(monkeypatch, transport)
    reader.table_names(fresh=True)
    assert len(reader._pool) == 1
    reader.close()
    assert reader._pool == []
