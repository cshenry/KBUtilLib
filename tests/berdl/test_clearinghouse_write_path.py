"""lw-15: the ClearinghouseCapability write path hands load() REAL DataFrames.

NOTHING HERE HAS RUN AGAINST REAL PYSPARK (it is not installed). The session is
``fake_spark.FakeSpark``: ``.table(fqn).schema`` returns the table's declared
schema and ``.createDataFrame(rows, schema=...)`` records its arguments. The
in-pod rehearsal re-run is the first real test of F1/F2.

F1  every register_* verb converts its list payload using the TARGET table's own
    declared schema; unknown key -> error; missing column -> None; TIMESTAMP
    strings coerced; a failed ingest makes the verb RAISE.
F2  _alias_clock returns an aware UTC datetime.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from kbutillib.domains.kbase.berdl import clearinghouse_capability as cc
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl.clearinghouse_capability import (
    ClearinghouseCapability,
    ClearinghouseIngestFailedError,
    rows_to_spark_dataframe,
)

from . import delivery_fixture as fx
from .fake_spark import FakeDataFrame, FakeSpark, declared_schema
from .test_clearinghouse_alias_writes import _AliasFake, _row as alias_row
from .test_clearinghouse_capability import _FakeWriteCapability, _hash
from .test_clearinghouse_links import WRITE_NS, _cap, _isolated, _lake, _MiniLake, _rows_for  # noqa: F401


def _declared_names(table):
    return [f.name for f in declared_schema(table).fields]


def _assert_converted(fake, table, *, write_ns=WRITE_NS):
    """Every load() for ``table`` got a FakeDataFrame built from table's schema."""
    calls = [c for c in fake.load_calls if c["tables"][0]["name"] == table]
    assert calls, f"no load() for {table}"
    for call in calls:
        frame = call["dataframes"][table]
        assert isinstance(frame, FakeDataFrame), f"{table}: load() got {type(frame).__name__}, not a DataFrame"
        assert [f.name for f in frame.schema.fields] == _declared_names(table)
    spark = fake.spark if hasattr(fake, "spark") else fake._spark
    assert f"{write_ns}.{table}" in spark.tables_read
    created = [c for c in spark.created if c["schema"] is not None]
    assert created and all(
        [f.name for f in c["schema"].fields] == _declared_names(table)
        for c in created
        if len(c["rows"][0]) == len(_declared_names(table))
    )
    return calls[-1]["dataframes"][table]


# --- F1: every verb converts ------------------------------------------------


def test_register_entity_and_content_convert_with_the_declared_schema():
    fake = _FakeWriteCapability()
    cap = ClearinghouseCapability(fake)
    cap.register("gene", [{"entity_hash": _hash(1)}], kind="entity")
    frame = _assert_converted(fake, "gene_entity")
    assert frame.rows[0]["entity_hash"] == _hash(1)
    assert frame.rows[0]["standardizer_version"] is None  # missing column -> None
    created = fake.spark.created[-1]
    assert created["rows"][0] == tuple(frame.rows[0][n] for n in _declared_names("gene_entity"))


def test_register_result_converts_both_the_registry_and_the_result_rows():
    fake = _FakeWriteCapability()
    ClearinghouseCapability(fake).register(
        "gene", [{"entity_hash": _hash(1), "parameter_set": {}}], kind="result"
    )
    _assert_converted(fake, schema.PARAMETER_SET_TABLE)
    _assert_converted(fake, "gene_result")


def test_register_aliases_and_observe_alias_convert():
    fake = _AliasFake()
    cap = ClearinghouseCapability(fake)
    cap.register_aliases("genome", [alias_row()])
    frame = _assert_converted(fake, "genome_alias")
    # F2 through F1: observed_at reached the converter as a datetime.
    assert isinstance(frame.rows[0]["observed_at"], datetime)
    cap.observe_alias("genome", "ab" * 32, "arc_record", "r", "withdrawn")
    assert len(fake.spark.created) == 2


def test_register_methods_and_links_convert():
    lake = _lake()
    cap = _cap(lake)
    cap.register_methods(fx.method_rows())
    _assert_converted(lake, schema.METHOD_TABLE)
    _assert_converted(lake, schema.PARAMETER_SET_TABLE)
    cap.register_links("gene_x_genome", _rows_for("gene_x_genome"), methods=fx.method_rows())
    frame = _assert_converted(lake, "gene_x_genome")
    assert isinstance(frame.rows[0]["observed_at"], datetime)


def test_the_converted_namespace_is_the_write_namespace_not_fqn_prefix():
    fake = _FakeWriteCapability(write_ns="tenantx.scratch", probe_ns="tenantx.scratch")
    ClearinghouseCapability(fake).register("gene", [{"entity_hash": _hash(1)}], kind="entity")
    assert fake.spark.tables_read == ["tenantx.scratch.gene_entity"]
    assert fake.load_calls[0]["namespace"] == "tenantx.scratch"
    assert cc._FQN_PREFIX not in fake.spark.tables_read[0]


# --- the converter ----------------------------------------------------------


def test_unknown_row_key_is_an_error_naming_the_key():
    spark = FakeSpark()
    with pytest.raises(ValueError, match=r"'bogus_col'.*row 1|row 1.*'bogus_col'"):
        rows_to_spark_dataframe(
            spark, "a.b.gene_entity", [{"entity_hash": "x"}, {"entity_hash": "y", "bogus_col": 1}]
        )
    assert spark.created == []


def test_missing_column_is_none_and_order_follows_the_schema():
    spark = FakeSpark()
    frame = rows_to_spark_dataframe(
        spark, "a.b.gene_entity", [{"ingest_batch_id": "B", "entity_hash": "x"}]
    )
    names = _declared_names("gene_entity")
    assert spark.created[0]["rows"] == [tuple({"ingest_batch_id": "B", "entity_hash": "x"}.get(n) for n in names)]
    assert frame.rows[0]["entity_type"] is None


def test_timestamp_strings_are_coerced_and_other_strings_left_alone():
    spark = FakeSpark()
    frame = rows_to_spark_dataframe(
        spark,
        "a.b.gene_entity",
        [
            {"entity_hash": "2026-01-01T00:00:00Z", "observed_at": "2026-12-02T10:11:12.123456Z"},
            {"entity_hash": "y", "observed_at": datetime(2026, 1, 2, tzinfo=timezone.utc)},
            {"entity_hash": "z", "observed_at": None},
        ],
    )
    assert frame.rows[0]["observed_at"] == datetime(2026, 12, 2, 10, 11, 12, 123456, tzinfo=timezone.utc)
    assert frame.rows[0]["entity_hash"] == "2026-01-01T00:00:00Z"  # STRING column untouched
    assert frame.rows[1]["observed_at"] == datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert frame.rows[2]["observed_at"] is None


def test_a_dataframe_passes_through_and_a_list_without_a_session_refuses():
    spark = FakeSpark()
    ready = FakeDataFrame([], declared_schema("gene_entity"))
    assert rows_to_spark_dataframe(spark, "a.b.gene_entity", ready) is ready
    assert spark.created == [] and spark.tables_read == []
    with pytest.raises(RuntimeError, match="no Spark session"):
        rows_to_spark_dataframe(None, "a.b.gene_entity", [{"entity_hash": "x"}])


def test_a_register_verb_with_no_session_raises_and_writes_nothing():
    fake = _FakeWriteCapability()
    fake.spark_session = lambda: None
    with pytest.raises(RuntimeError, match="no Spark session"):
        ClearinghouseCapability(fake).register("gene", [{"entity_hash": _hash(1)}], kind="entity")
    assert fake.load_calls == []


# --- F1b: a failed ingest is never "written" --------------------------------

_FAILED = {"success": False, "tables": []}


def _failing(cls):
    class _Failing(cls):
        def load(self, **kwargs):
            result = super().load(**kwargs)
            # the shape measured in the rehearsal: outer per-table reports are
            # fine, the ingest itself failed and wrote nothing.
            return {**result, "ingest_result": dict(_FAILED)}

    return _Failing


def test_register_raises_on_a_failed_ingest():
    fake = _failing(_FakeWriteCapability)()
    with pytest.raises(ClearinghouseIngestFailedError, match="success=False"):
        ClearinghouseCapability(fake).register("gene", [{"entity_hash": _hash(1)}], kind="entity")


def test_register_result_raises_and_does_not_report_the_registry_as_written():
    fake = _failing(_FakeWriteCapability)()
    with pytest.raises(ClearinghouseIngestFailedError):
        ClearinghouseCapability(fake).register(
            "gene", [{"entity_hash": _hash(1), "parameter_set": {}}], kind="result"
        )
    assert len(fake.load_calls) == 1  # stopped at the registry append


def test_register_aliases_and_observe_alias_raise_on_a_failed_ingest():
    cap = ClearinghouseCapability(_failing(_AliasFake)())
    with pytest.raises(ClearinghouseIngestFailedError):
        cap.register_aliases("genome", [alias_row()])
    with pytest.raises(ClearinghouseIngestFailedError):
        cap.observe_alias("genome", "ab" * 32, "arc_record", "r", "withdrawn")


def test_register_methods_and_links_raise_and_report_nothing_written():
    lake = _failing(_MiniLake)(rows=_lake().rows)
    cap = _cap(lake)
    report = None
    with pytest.raises(ClearinghouseIngestFailedError):
        report = cap.register_methods(fx.method_rows())
    assert report is None
    lake2 = _failing(_MiniLake)(rows=_lake().rows)
    lake2.rows["method"] = [dict(m, observed_at=fx.OBSERVED_AT, ingest_batch_id="PRE") for m in fx.method_rows()]
    with pytest.raises(ClearinghouseIngestFailedError):
        _cap(lake2).register_links("gene_x_genome", _rows_for("gene_x_genome"), methods=fx.method_rows())


def test_an_ingest_that_reports_no_table_for_the_requested_one_raises():
    check = ClearinghouseCapability._check_postflight
    ok_outer = [{"name": "gene_entity", "row_count": 3}]
    with pytest.raises(ClearinghouseIngestFailedError, match="no table"):
        check({"ingest_result": {"success": True, "tables": []}, "tables": ok_outer}, ["gene_entity"])
    with pytest.raises(ClearinghouseIngestFailedError, match="not"):
        check(
            {"ingest_result": {"success": True, "tables": [{"name": "other"}]}, "tables": ok_outer},
            ["gene_entity"],
        )
    good = {"ingest_result": {"success": True, "tables": [{"name": "gene_entity"}]}, "tables": ok_outer}
    assert check(good, ["gene_entity"]) is good
    # a string ingest_result (a bare test double) is not judged either way
    assert check({"ingest_result": "ok", "tables": ok_outer}, ["gene_entity"])


# --- F2 ---------------------------------------------------------------------


def test_alias_clock_returns_an_aware_utc_datetime():
    observed_at, batch = ClearinghouseCapability._alias_clock()
    assert isinstance(observed_at, datetime)
    assert observed_at.tzinfo is not None and observed_at.utcoffset() == timedelta(0)
    assert isinstance(batch, str) and len(batch) == 26
