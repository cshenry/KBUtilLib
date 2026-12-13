"""lw-18: the Spark-native ingest of a STAGED delivery.

The deliveries here are REAL lw-17 output: ``transform_vault_shard`` run over
the checked-in vault fixture, so every staged column is STRING exactly as on
poplar. They are "staged" by putting each Parquet file's rows into the fake's
``s3a://`` store (the fake engine is the only thing that reads them back).

Every assertion is on ROW COUNTS and SNAPSHOT ``added-records``, never on the
absence of an exception (lw18 addendum section 2): a failed write also writes 0.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from kbutillib.domains.kbase.berdl import clearinghouse_delivery as cd
from kbutillib.domains.kbase.berdl import clearinghouse_ingest as ci
from kbutillib.domains.kbase.berdl import clearinghouse_staged_ingest as si
from kbutillib.domains.kbase.berdl import clearinghouse_vault_delivery as vd
from kbutillib.domains.kbase.berdl.clearinghouse_capability import (
    ClearinghouseCapability,
    ClearinghouseIngestFailedError,
    ClearinghouseLedgerAmbiguousError,
    ClearinghouseSchemaPreflightError,
)
from kbutillib.domains.kbase.berdl.clearinghouse_schema import table_configs

from tests.berdl import staged_spark_fake as fake
from tests.berdl.test_clearinghouse_vault_delivery import (
    OBSERVED_AT,
    main_vault,
    write_term_map,
)

TENANT = "kbaseincubator"
REHEARSAL = "clearinghouse_links_rehearsal"
REHEARSAL_NS = f"{TENANT}.{REHEARSAL}"
PRODUCTION_NS = f"{TENANT}.clearinghouse"
PREFIX = "s3a://cdm-lake/users-general-warehouse/chenry/w3-staging"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(ci.STATE_DIR_ENV, str(tmp_path / "state"))
    monkeypatch.setenv(ci.LOCK_DIR_ENV, str(tmp_path / "locks"))
    fake.install_fake_pyspark(monkeypatch)
    sleeps: list[float] = []
    monkeypatch.setattr(ClearinghouseCapability, "_staged_lock_sleep", staticmethod(sleeps.append))
    return sleeps


@pytest.fixture(scope="module")
def deliveries(tmp_path_factory):
    """Two REAL lw-17 shard deliveries (prefixes 00 and 06) from one fixture vault."""
    root = tmp_path_factory.mktemp("lw18")
    vault = main_vault(root / "vault")
    term_map = write_term_map(root / "term_function_map.tsv")
    out = {}
    for prefix in ("00", "06"):
        target = root / f"shard-{prefix}"
        vd.transform_vault_shard(vault, prefix, term_map, target, observed_at=OBSERVED_AT)
        out[prefix] = target
    return out


@pytest.fixture()
def shard(deliveries, tmp_path):
    """A private copy of each delivery (tests may edit vault-shard.json)."""
    copies = {}
    for prefix, src in deliveries.items():
        dst = tmp_path / f"delivery-{prefix}"
        shutil.copytree(src, dst)
        copies[prefix] = dst
    return copies


def _tables() -> list[str]:
    return [c["name"] for c in table_configs()]


@pytest.fixture()
def lake():
    lake = fake.FakeLake([REHEARSAL_NS, PRODUCTION_NS], _tables())
    return fake.FakeLakeCapability(lake)


def stage(lake_cap, delivery: Path, prefix: str) -> str:
    """Upload a delivery's Parquet to the fake s3a store; returns the staged prefix."""
    staged = f"{PREFIX}/{prefix}"
    for batch in cd.read_delivery(delivery)["batches"]:
        rows = pq.read_table(delivery / batch["file"]).to_pylist()
        lake_cap.spark.staged[f"{staged}/{batch['file']}"] = rows
    return staged


def rows_per_table(delivery: Path) -> dict[str, int]:
    return json.loads((delivery / vd.SHARD_MANIFEST).read_text())["rows_per_table"]


def cap_over(lake_cap) -> ClearinghouseCapability:
    return ClearinghouseCapability(capability=lake_cap)


def ingest(cap, delivery, staged, **kw):
    return cap.ingest_shards(delivery, staged_prefix=staged, tenant=TENANT, dataset=REHEARSAL, **kw)


def by_name(result):
    return {r["name"]: r for r in result["tables"]}


def table_rows(lake_cap, table, ns=REHEARSAL_NS):
    return lake_cap.lake.tables[(ns, table)]["rows"]


# ===========================================================================
# The paired replay test (addendum section 2) -- full counts, then 0
# ===========================================================================


def test_first_write_lands_every_row_and_a_replay_writes_zero(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    expected = rows_per_table(shard["00"])
    assert sum(expected.values()) > 0

    first = ingest(cap, shard["00"], staged)
    reports = by_name(first)
    snapshots = {}
    for table, n in expected.items():
        report = reports[table]
        if n == 0:
            assert report["action"] == "empty"
            continue
        # FULL per-table count, from the producer's own report ...
        assert report["action"] == "ingest", report
        assert report["rows_ingested"] == n
        assert report["added_records"] == n
        assert len(table_rows(lake, table)) == n
        # ... and every landed row carries the unit's execution batch id.
        assert {r["ingest_batch_id"] for r in table_rows(lake, table)} == {report["batch_id"]}
        snapshots[table] = report["snapshot_ids"]
    assert first["rows_written"] == sum(expected.values())
    assert first["ok"] is True and first["failed_units"] == []

    calls_before = len(lake.load_calls)
    second = ingest(cap, shard["00"], staged)  # a NEW execution over a landed delivery
    assert second["execution_id"] != first["execution_id"]
    for table, n in expected.items():
        report = by_name(second)[table]
        if n == 0:
            continue
        assert report["rows_ingested"] == 0
        assert report["rows_dropped_present"] == n
        assert len(table_rows(lake, table)) == n  # nothing duplicated
        # ... AND the first write had committed a snapshot with added-records == n.
        summaries = {
            str(s["snapshot_id"]): s["summary"] for s in lake.lake.tables[(REHEARSAL_NS, table)]["snapshots"]
        }
        assert [int(summaries[sid]["added-records"]) for sid in snapshots[table]] == [n]
    assert second["rows_written"] == 0
    assert len(lake.load_calls) == calls_before  # load() called zero times on replay

    # Resuming the FIRST execution skips every unit from its ledger.
    resumed = ingest(cap, shard["00"], staged, run_id=first["execution_id"])
    assert {r["action"] for r in resumed["tables"]} <= {"skip", "empty"}
    assert resumed["rows_written"] == 0


def test_the_append_carries_the_declared_schema_sql_and_typed_columns(lake, shard):
    cap = cap_over(lake)
    ingest(cap, shard["00"], stage(lake, shard["00"], "00"))
    declared = {c["name"]: c["schema_sql"] for c in table_configs()}
    for call in lake.load_calls:
        assert call["table"]["schema_sql"] == declared[call["table"]["name"]]
        assert call["table"]["mode"] == "append"
        types = {f.name: f.dataType.typeName() for f in call["frame"].schema.fields}
        assert types["observed_at"] == "timestamp"
    entity = table_rows(lake, "protein_entity")[0]
    assert entity["observed_at"].isoformat().startswith("2026-12-05T00:00:00")


def test_the_fake_refuses_a_string_into_timestamp_append(lake, shard):
    """The guard the alignment exists for: the stand-in engine refuses it, as Spark does."""
    staged = stage(lake, shard["00"], "00")
    raw = lake.spark.read.parquet(f"{staged}/{cd.read_delivery(shard['00'])['batches'][0]['file']}")
    result = lake.load(dataset=REHEARSAL, tenant=TENANT,
                       tables=[{"name": "parameter_set", "mode": "append"}],
                       dataframes={"parameter_set": raw})
    assert result["ingest_result"]["success"] is False
    assert "CANNOT_SAFELY_CAST" in " ".join(result["ingest_result"]["errors"])
    assert table_rows(lake, "parameter_set") == []


def test_a_failed_ingest_that_load_returns_normally_fails_loudly(lake, shard):
    """addendum section 3: load() returning success=false must not read as an append."""
    cap = cap_over(lake)
    lake.fail_next_load = "simulated ingest failure"
    with pytest.raises(ClearinghouseIngestFailedError, match="success=False"):
        ingest(cap, shard["00"], stage(lake, shard["00"], "00"))
    ledger = ci.ExecutionLedger(ci.execution_state_dir(_only_execution()))
    states = [r["state"] for r in ledger.records().values()]
    assert ci.LEDGER_FAILED in states
    assert ci.LEDGER_COMMITTED not in states  # the first unit did not land


def _only_execution() -> str:
    root = ci.resolve_state_root()
    (only,) = [p.name for p in root.iterdir()]
    return only


def test_a_snapshot_whose_added_records_disagree_fails_the_unit(lake, shard):
    cap = cap_over(lake)
    lake.misreport_added = 1_000_000
    with pytest.raises(si.ClearinghouseStagedSnapshotError, match="added-records=1000000"):
        ingest(cap, shard["00"], stage(lake, shard["00"], "00"))
    records = ci.ExecutionLedger(ci.execution_state_dir(_only_execution())).records()
    (failed,) = [r for r in records.values() if r["state"] == ci.LEDGER_FAILED]
    assert failed["added_records"] == 1_000_000 and failed["expected_rows"] != 1_000_000


# ===========================================================================
# Fill-only reads the WRITE namespace, and nothing is pulled to the driver
# ===========================================================================


def test_fill_only_reads_the_write_namespace_not_production(lake, shard):
    """Production holds the shard already; the REHEARSAL load must still land it all."""
    staged = stage(lake, shard["00"], "00")
    expected = rows_per_table(shard["00"])
    production = fake.FakeLakeCapability(lake.lake)
    production.spark.staged = lake.spark.staged
    ClearinghouseCapability(capability=production).ingest_shards(
        shard["00"], staged_prefix=staged, tenant=TENANT, dataset="clearinghouse"
    )
    assert len(table_rows(lake, "protein_entity", PRODUCTION_NS)) == expected["protein_entity"]
    production_before = {t: len(table_rows(lake, t, PRODUCTION_NS)) for t in expected}

    result = ingest(cap_over(lake), shard["00"], staged)
    for table, n in expected.items():
        if n:
            assert by_name(result)[table]["rows_ingested"] == n
    assert {t: len(table_rows(lake, t, PRODUCTION_NS)) for t in expected} == production_before
    assert {c["namespace"] for c in lake.load_calls} == {REHEARSAL_NS}
    assert not [t for t in lake.spark.tables_read if t.startswith(PRODUCTION_NS + ".")]


def test_no_python_rows_and_no_driver_collected_keys(lake, shard):
    """The SPY: no createDataFrame, no pull of a non-aggregate frame, no key SQL."""
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    ingest(cap, shard["00"], staged)
    ingest(cap, shard["00"], staged)  # the replay too, where fill-only does the work
    assert lake.spark.created == []
    assert lake.spark.driver_pulls, "the integrity aggregate is pulled"
    assert all(p["aggregate"] for p in lake.spark.driver_pulls), lake.spark.driver_pulls
    for sql in lake.queries:  # only Iceberg metadata, never a key read
        assert sql.startswith("SELECT snapshot_id, summary FROM") and sql.endswith(".`snapshots`"), sql
    assert "left_anti" in lake.spark.joins
    assert all(paths and all(p.startswith(staged + "/") for p in paths) for paths in lake.spark.parquet_reads)
    # every persisted survivor set is released
    assert all(not f.persisted for f in lake.spark.persisted)


# ===========================================================================
# Link endpoints and metadata
# ===========================================================================


def _edit_staged(lake_cap, staged, delivery, table, edit):
    for batch in cd.read_delivery(delivery)["batches"]:
        if batch["table"] == table and batch["rows"]:
            path = f"{staged}/{batch['file']}"
            lake_cap.spark.staged[path] = [dict(r) for r in lake_cap.spark.staged[path]]
            edit(lake_cap.spark.staged[path])
            return
    raise AssertionError(f"no non-empty batch of {table}")


@pytest.mark.parametrize("column", ["subject_hash", "object_hash", "method_name"])
def test_a_link_with_an_unresolved_endpoint_refuses_the_unit(lake, shard, column):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    links = sorted(r["subject_hash"] for r in lake.spark.staged[
        next(f"{staged}/{b['file']}" for b in cd.read_delivery(shard["00"])["batches"]
             if b["table"] == "protein_x_function" and b["rows"])])

    def orphan(rows):
        row = next(r for r in rows if r["subject_hash"] != links[0] and r["subject_hash"] != links[-1])
        if column == "subject_hash":
            # inside [hash_min, hash_max], so the range check passes; no protein has it
            row["subject_hash"] = links[0][:-1] + ("f" if links[0][-1] != "f" else "e")
            assert links[0] < row["subject_hash"] < links[-1]
        elif column == "object_hash":
            row["object_hash"] = "f" * 64
        else:
            row["method_name"] = "unregistered@1.0/funcfinder-vault"

    _edit_staged(lake, staged, shard["00"], "protein_x_function", orphan)
    result = ingest(cap, shard["00"], staged)
    report = by_name(result)["protein_x_function"]
    assert report["action"] == "refused"
    assert report["endpoint_checks"][column]["resolved"] == report["endpoint_checks"][column]["distinct"] - 1
    assert any(column in f for f in report["failures"])
    assert table_rows(lake, "protein_x_function") == []  # nothing of the unit landed
    assert by_name(result)["protein_entity"]["rows_ingested"] == rows_per_table(shard["00"])["protein_entity"]


def test_a_committed_link_key_with_different_metadata_refuses(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    ingest(cap, shard["00"], staged)
    landed = len(table_rows(lake, "protein_x_function"))
    assert landed > 0

    def tamper(rows):
        rows[0]["metadata"] = json.dumps({"tampered": True})

    _edit_staged(lake, staged, shard["00"], "protein_x_function", tamper)
    report = by_name(ingest(cap, shard["00"], staged))["protein_x_function"]
    assert report["action"] == "refused"
    assert report["endpoint_checks"]["metadata_conflicts"] == 1
    assert len(table_rows(lake, "protein_x_function")) == landed


# ===========================================================================
# Integrity
# ===========================================================================


def test_a_non_casting_timestamp_is_counted_not_written_as_null(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_entity",
                 lambda rows: rows[0].__setitem__("observed_at", "yesterday"))
    report = by_name(ingest(cap, shard["00"], staged))["protein_entity"]
    assert report["action"] == "failed"
    assert any("observed_at" in f and "timestamp" in f for f in report["failures"])
    assert table_rows(lake, "protein_entity") == []


def test_staged_rows_that_disagree_with_the_manifest_fail_the_unit(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_alias", lambda rows: rows.pop())
    report = by_name(ingest(cap, shard["00"], staged))["protein_alias"]
    assert report["action"] == "failed"
    assert any("the manifest says" in f for f in report["failures"])
    assert table_rows(lake, "protein_alias") == []


def test_rows_per_table_must_match_the_manifest_before_anything_runs(lake, shard):
    report_path = shard["00"] / vd.SHARD_MANIFEST
    report = json.loads(report_path.read_text())
    report["rows_per_table"]["protein_entity"] += 1
    report_path.write_text(json.dumps(report))
    with pytest.raises(si.ClearinghouseStagedIngestError, match="rows_per_table"):
        ingest(cap_over(lake), shard["00"], stage(lake, shard["00"], "00"))
    assert lake.load_calls == []


def test_a_duplicate_key_inside_a_unit_is_refused(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")

    def duplicate_an_interior_key(rows):
        # rows are sorted by entity_hash; an INTERIOR row takes the first row's
        # key, so the row count and the [min, max] range are both unchanged and
        # only the one-row-per-key guard can see it.
        assert len(rows) >= 3
        rows[1]["entity_hash"] = rows[0]["entity_hash"]

    _edit_staged(lake, staged, shard["00"], "protein_entity", duplicate_an_interior_key)
    report = by_name(ingest(cap, shard["00"], staged))["protein_entity"]
    assert report["action"] == "refused"
    assert any("repeat a key" in f for f in report["failures"])
    assert table_rows(lake, "protein_entity") == []


@pytest.mark.parametrize("prefix", ["file:///home/chenry/w3", "/home/chenry/w3", "s3a://", "s3://bucket/x"])
def test_only_s3a_is_a_staged_source(lake, shard, prefix):
    with pytest.raises(si.ClearinghouseStagedIngestError):
        ingest(cap_over(lake), shard["00"], prefix)
    assert lake.load_calls == []


def test_a_target_table_missing_a_column_refuses_before_any_load(lake, shard, monkeypatch):
    original = fake.declared_fields

    def narrowed(table):
        fields = original(table)
        return [f for f in fields if f.name != "metadata"] if table == "protein_x_function" else fields

    monkeypatch.setattr(fake, "declared_fields", narrowed)
    with pytest.raises(ClearinghouseSchemaPreflightError, match="protein_x_function"):
        ingest(cap_over(lake), shard["00"], stage(lake, shard["00"], "00"))
    assert lake.load_calls == []


def test_driver_side_options_are_refused_on_the_staged_route(lake, shard):
    with pytest.raises(ValueError, match="do not apply"):
        ingest(cap_over(lake), shard["00"], stage(lake, shard["00"], "00"), unit="u1")
    with pytest.raises(ValueError, match="coverage_floor"):
        ingest(cap_over(lake), shard["00"], stage(lake, shard["00"], "00"), coverage_floor=0.5)


# ===========================================================================
# Layout, locking, resume, dry run
# ===========================================================================


def test_written_files_are_range_clustered_across_two_shards(lake, shard):
    cap = cap_over(lake)
    for prefix in ("00", "06"):
        result = ingest(cap, shard[prefix], stage(lake, shard[prefix], prefix))
        assert all(r["action"] in ("ingest", "empty") for r in result["tables"]), result["tables"]
    checked = 0
    for table in ("protein_entity", "protein_content", "protein_alias", "protein_x_function"):
        layout = cap.file_range_layout(table, tenant=TENANT, dataset=REHEARSAL)
        assert layout["files"], table
        assert layout["overlapping_pairs"] == 0, (table, layout["examples"])
        checked += len(layout["files"])
    assert checked >= 8
    # and the files of the two shards sit in their own prefixes
    links = cap.file_range_layout("protein_x_function", tenant=TENANT, dataset=REHEARSAL)["files"]
    assert {f["lo"][:2] for f in links} == {"00", "06"}
    assert lake.spark.range_repartitions


def test_the_namespace_lock_is_retried_with_backoff_then_taken(lake, shard, _isolated):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    holder = ci.NamespaceLock(REHEARSAL_NS)
    holder.acquire(execution_id="01J00000000000000000000000")
    released = []

    def sleep_then_release(delay):
        _isolated.append(delay)
        if not released:
            holder.release()
            released.append(delay)

    cap._staged_lock_sleep = sleep_then_release
    result = ingest(cap, shard["00"], staged)
    assert _isolated == [5.0]
    assert result["rows_written"] == sum(rows_per_table(shard["00"]).values())


def test_lock_contention_is_bounded(lake, shard, _isolated):
    cap = cap_over(lake)
    cap._staged_lock_attempts = 3
    holder = ci.NamespaceLock(REHEARSAL_NS)
    holder.acquire(execution_id="01J00000000000000000000000")
    try:
        with pytest.raises(ci.ClearinghouseNamespaceLockedError):
            ingest(cap, shard["00"], stage(lake, shard["00"], "00"))
    finally:
        holder.release()
    assert _isolated == [5.0, 10.0]
    assert lake.load_calls == []


def test_the_lock_is_held_per_unit_not_per_run(lake, shard, monkeypatch):
    acquired = []
    original = ci.NamespaceLock.acquire

    def spy(self, *, execution_id):
        acquired.append(self.namespace)
        return original(self, execution_id=execution_id)

    monkeypatch.setattr(ci.NamespaceLock, "acquire", spy)
    result = ingest(cap_over(lake), shard["00"], stage(lake, shard["00"], "00"))
    nonempty = [r for r in result["tables"] if r["action"] != "empty"]
    assert len(acquired) == len(nonempty) > 1


def test_a_unit_left_started_is_reconciled_by_its_exact_count(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    lake.crash_after_commit = KeyboardInterrupt("pod died after the commit")
    with pytest.raises(KeyboardInterrupt):
        ingest(cap, shard["00"], staged)
    execution = _only_execution()
    records = ci.ExecutionLedger(ci.execution_state_dir(execution)).records()
    (started,) = [r for r in records.values() if r["state"] == ci.LEDGER_STARTED]
    with pytest.raises(ClearinghouseLedgerAmbiguousError):
        ingest(cap, shard["00"], staged, run_id=execution)
    result = ingest(cap, shard["00"], staged, run_id=execution, reconcile=True)
    report = by_name(result)[started["table"]]
    assert report["action"] == "reconcile"
    assert report["rows_ingested"] == started["expected_rows"]
    expected = rows_per_table(shard["00"])
    for table, n in expected.items():
        assert len(table_rows(lake, table)) == n  # everything landed exactly once


def test_dry_run_writes_nothing_and_reports_what_would_land(lake, shard):
    cap = cap_over(lake)
    result = ingest(cap, shard["00"], stage(lake, shard["00"], "00"), dry_run=True)
    expected = rows_per_table(shard["00"])
    for table, n in expected.items():
        if n:
            assert by_name(result)[table]["would_ingest"] == n
    assert lake.load_calls == []
    assert not ci.resolve_state_root().exists() or not any(ci.resolve_state_root().iterdir())


def test_the_execution_is_bound_to_its_namespace_and_prefix(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    first = ingest(cap, shard["00"], staged)
    with pytest.raises(ci.ClearinghouseExecutionBindingError, match="staged_prefix"):
        ingest(cap, shard["00"], staged + "-elsewhere", run_id=first["execution_id"])


# ===========================================================================
# Pure helpers
# ===========================================================================


def test_units_are_in_dependency_order(deliveries):
    manifest, report = si.read_staged_delivery(deliveries["00"])
    order = [u["table"] for u in si.staged_units(manifest, report)]
    assert order == sorted(order, key=si.staged_load_rank)
    assert order[:2] == ["parameter_set", "method"]
    assert order.index("function_entity") < order.index("protein_entity")
    assert order.index("protein_entity") < order.index("protein_content") < order.index("protein_alias")
    assert order[-1] == "protein_x_function"


def test_overlap_detection_is_itself_sensitive():
    class _Cap:
        def __init__(self, files):
            self.files = files

        def _run(self, sql, params=None, engine=None):
            return self.files

    disjoint = [{"file_path": "a", "lo": "00", "hi": "05"}, {"file_path": "b", "lo": "06", "hi": "09"}]
    touching = [{"file_path": "a", "lo": "00", "hi": "06"}, {"file_path": "b", "lo": "06", "hi": "09"}]
    assert si.file_range_layout(_Cap(disjoint), "protein_entity", write_ns="t.d")["overlapping_pairs"] == 0
    assert si.file_range_layout(_Cap(touching), "protein_entity", write_ns="t.d")["overlapping_pairs"] == 1


# ===========================================================================
# The CLI entry point lw-19 uses
# ===========================================================================


def _cli(monkeypatch, cap, argv):
    from click.testing import CliRunner

    from kbutillib.cli import main
    from kbutillib.interfaces.cli import clearinghouse as ch

    monkeypatch.setattr(ch, "_capability", lambda: cap)
    try:
        runner = CliRunner(mix_stderr=False)
    except TypeError:
        runner = CliRunner()
    return runner.invoke(main, argv, catch_exceptions=False)


def test_cli_load_staged_reports_rows_from_the_snapshot(lake, shard, monkeypatch):
    staged = stage(lake, shard["00"], "00")
    result = _cli(monkeypatch, cap_over(lake), [
        "clearinghouse", "load", str(shard["00"]), "--staged-prefix", staged,
        "--dataset", REHEARSAL, "--json",
    ])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["mode"] == "staged"
    assert data["namespace"] == REHEARSAL_NS
    assert data["rows_written"] == sum(rows_per_table(shard["00"]).values())
    assert {c["namespace"] for c in lake.load_calls} == {REHEARSAL_NS}


def test_cli_load_staged_exits_nonzero_on_a_refused_unit(lake, shard, monkeypatch):
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_x_function",
                 lambda rows: rows[0].__setitem__("object_hash", "f" * 64))
    result = _cli(monkeypatch, cap_over(lake), [
        "clearinghouse", "load", str(shard["00"]), "--staged-prefix", staged,
        "--dataset", REHEARSAL, "--json",
    ])
    assert result.exit_code == 1
    tables = {t["name"]: t for t in json.loads(result.stdout)["data"]["tables"]}
    assert tables["protein_x_function"]["action"] == "refused"


def test_cli_dataset_without_a_staged_prefix_is_refused(lake, shard, monkeypatch):
    result = _cli(monkeypatch, cap_over(lake), [
        "clearinghouse", "load", str(shard["00"]), "--dataset", REHEARSAL,
    ])
    assert result.exit_code != 0
    assert lake.load_calls == []


def test_a_null_key_is_refused(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_entity",
                 lambda rows: rows[1].__setitem__("entity_hash", None))
    report = by_name(ingest(cap, shard["00"], staged))["protein_entity"]
    assert report["action"] == "failed"
    assert any("NULL key" in f for f in report["failures"])
    assert table_rows(lake, "protein_entity") == []


def test_a_range_that_disagrees_with_the_manifest_is_refused(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_entity",
                 lambda rows: rows[-1].__setitem__("entity_hash", "f" * 64))
    report = by_name(ingest(cap, shard["00"], staged))["protein_entity"]
    assert report["action"] == "failed"
    assert any("the manifest says [" in f for f in report["failures"])
    assert table_rows(lake, "protein_entity") == []


def test_without_a_shard_report_the_manifest_row_count_still_binds(lake, shard):
    (shard["00"] / vd.SHARD_MANIFEST).unlink()  # a non-vault (W4) delivery has none
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_alias", lambda rows: rows.pop())
    report = by_name(ingest(cap, shard["00"], staged))["protein_alias"]
    assert report["action"] == "failed"
    assert any("the manifest says" in f for f in report["failures"])


# ===========================================================================
# Review round 1 (maestro-reviewer, 2026-12-13): stop on a failed unit, a
# top-level verdict, and a NULL-safe metadata comparison
# ===========================================================================


def test_a_failed_unit_stops_the_run_so_dependents_never_land(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    original = None

    def null_key(rows):
        nonlocal original
        original = rows[1]["entity_hash"]
        rows[1]["entity_hash"] = None

    _edit_staged(lake, staged, shard["00"], "protein_entity", null_key)
    result = ingest(cap, shard["00"], staged)
    reports = by_name(result)
    assert reports["protein_entity"]["action"] == "failed"
    # every unit ranked after it -- content, aliases, links -- is not attempted
    for table in ("protein_content", "protein_alias", "protein_x_function"):
        assert reports[table]["action"] == "not_attempted", reports[table]
        assert any("protein_entity" in f for f in reports[table]["failures"])
        assert ((REHEARSAL_NS, table) not in lake.lake.tables
                or table_rows(lake, table) == []), table
    # ... and a Python caller that never reads per-unit actions still sees it
    assert result["ok"] is False
    assert result["failed_units"] == [
        "protein_entity", "protein_content", "protein_alias", "protein_x_function"]
    # units ranked BEFORE the failure did land
    assert reports["function_entity"]["action"] == "ingest"

    # fix the staged file and re-run the same execution: the ledger resumes
    _edit_staged(lake, staged, shard["00"], "protein_entity",
                 lambda rows: rows[1].__setitem__("entity_hash", original))
    again = ingest(cap, shard["00"], staged, run_id=result["run_id"])
    assert again["ok"] is True
    expected = rows_per_table(shard["00"])
    for table in ("protein_entity", "protein_content", "protein_alias", "protein_x_function"):
        assert len(table_rows(lake, table)) == expected[table], table


def test_a_dry_run_reports_every_unit_past_a_failure(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    _edit_staged(lake, staged, shard["00"], "protein_entity",
                 lambda rows: rows[1].__setitem__("entity_hash", None))
    result = ingest(cap, shard["00"], staged, dry_run=True)
    reports = by_name(result)
    assert reports["protein_entity"]["action"] == "failed"
    assert reports["protein_content"]["action"] == "would_ingest"
    assert result["ok"] is False and result["failed_units"] == ["protein_entity"]
    assert lake.load_calls == []


def test_a_committed_null_metadata_against_a_real_value_is_a_conflict(lake, shard):
    cap = cap_over(lake)
    staged = stage(lake, shard["00"], "00")
    kept = {}

    def null_metadata(rows):
        kept["metadata"] = rows[0]["metadata"]
        assert kept["metadata"] is not None
        rows[0]["metadata"] = None

    _edit_staged(lake, staged, shard["00"], "protein_x_function", null_metadata)
    first = ingest(cap, shard["00"], staged)
    assert by_name(first)["protein_x_function"]["action"] == "ingest"
    landed = len(table_rows(lake, "protein_x_function"))

    # the same key now arrives WITH metadata: SQL ``!=`` is NULL here and would
    # call it no conflict, and fill-only would then drop it silently
    _edit_staged(lake, staged, shard["00"], "protein_x_function",
                 lambda rows: rows[0].__setitem__("metadata", kept["metadata"]))
    report = by_name(ingest(cap, shard["00"], staged))["protein_x_function"]
    assert report["action"] == "refused"
    assert report["endpoint_checks"]["metadata_conflicts"] == 1
    assert len(table_rows(lake, "protein_x_function")) == landed
