"""Integrity checks against the referentially closed ce-1 extract."""

import json
import re
import sqlite3
from threading import Event
from time import monotonic, sleep

import pytest
from fake_capability import FIXTURE, FakeCapability

from kbutillib.clearinghouse_explorer import checks
from kbutillib.clearinghouse_explorer.state import (
    CheckJobs,
    State,
    check_router,
    is_current,
)
from kbutillib.domains.kbase.berdl.clearinghouse_reader import ClearinghouseReader


class IntegrityFixture(FakeCapability):
    """Use the clean extract and replay successful empty-table metadata."""

    def __init__(self):
        super().__init__()
        self.db.create_function(
            "regexp_like", 2, lambda value, pattern: bool(re.search(pattern, value))
        )
        table = checks.schema.GENE_X_GENOME
        self.update(f"DELETE FROM {table}")
        self.insert(
            table, json.loads((FIXTURE / "clean" / f"{table}.json").read_text())
        )
        for record in self.recordings.values():
            label = record["label"]
            if "error" in record and label.startswith("files agg "):
                record["response"] = {
                    "success": True,
                    "data": [
                        {
                            "file_count": 0,
                            "record_count": None,
                            "file_size_in_bytes": None,
                        }
                    ],
                }
            elif "error" in record and label.startswith("partitions "):
                record["response"] = {"success": True, "data": []}

    @staticmethod
    def _authorize(action, name, argument, database, trigger):
        if action == sqlite3.SQLITE_FUNCTION and argument in {"length", "regexp_like"}:
            return sqlite3.SQLITE_OK
        return FakeCapability._authorize(action, name, argument, database, trigger)

    def _data_sql(self, sql):
        # The existing registry/alias health rules quote FQN components.
        sql = re.sub(
            r'"kbaseincubator"\."clearinghouse"\."(\w+)"',
            r"kbaseincubator.clearinghouse.\1",
            sql,
        )
        sql = re.sub(r"TRY\((json_extract_scalar\(metadata, '\$\.\w+'\))\)", r"\1", sql)
        return super()._data_sql(sql)

    def update(self, sql, params=()):
        self.db.set_authorizer(None)
        try:
            self.db.execute(sql, params)
        finally:
            self.db.set_authorizer(self._authorize)

    def first(self, table):
        return dict(self.db.execute(f"SELECT * FROM {table} LIMIT 1").fetchone())


@pytest.fixture
def fixture_reader():
    cap = IntegrityFixture()
    yield cap, ClearinghouseReader(cap)
    cap.close()


@pytest.mark.parametrize("check_id", checks.CHECKS)
def test_clean_fixture(fixture_reader, check_id, tmp_path):
    _, reader = fixture_reader
    state = State(tmp_path / "state.sqlite")
    if check_id == "baseline-drift":
        state.baseline_capture("initial", reader)
    result = state.run(check_id, reader)
    assert result.status in {"pass", "advisory"}, result
    assert result.current
    assert len(result.details_rows) <= 20


@pytest.mark.parametrize(
    ("check_id", "table", "set_sql", "value", "identifier", "dup"),
    [
        (
            "join-orphans",
            "function_x_ontology_term",
            "object_hash = ?",
            "f" * 64,
            "object_hash",
            False,
        ),
        ("dup-keys", "function_x_ontology_term", None, None, "subject_hash", True),
        (
            "entity-content-1to1",
            "protein_content",
            "entity_hash = ?",
            "f" * 64,
            "entity_hash",
            False,
        ),
        (
            "relation-vocab",
            "function_x_ontology_term",
            "relation = ?",
            "unexpected-relation",
            "relation",
            False,
        ),
        (
            "metadata-keys",
            "function_x_ontology_term",
            "metadata = ?",
            "{}",
            "subject_hash",
            False,
        ),
        (
            "symmetric-order",
            "function_x_function",
            "subject_hash = object_hash, object_hash = subject_hash",
            None,
            "object_hash",
            False,
        ),
        (
            "hash-rederive",
            "protein_content",
            "sequence = ?",
            "WA",
            "entity_hash",
            False,
        ),
        (
            "translation",
            "gene_content",
            "sequence = ?",
            "ATGTGGTAA",
            "subject_hash",
            False,
        ),
        (
            "hash-format",
            "protein_entity",
            "entity_hash = ?",
            "g" * 64,
            "entity_hash",
            False,
        ),
        (
            "link-key-null",
            "function_x_ontology_term",
            "link_key = NULL",
            None,
            "subject_hash",
            False,
        ),
        (
            "metadata-canonical",
            "function_x_ontology_term",
            "metadata = ' ' || metadata",
            None,
            "subject_hash",
            False,
        ),
        (
            "method-grammar",
            "method",
            "method_name = ?",
            "invalid method",
            "method_name",
            False,
        ),
        (
            "parameter-set-orphans",
            "method",
            "parameter_set_hash = ?",
            "f" * 64,
            "issue",
            False,
        ),
        (
            "coordinates",
            "gene_x_genome",
            "metadata = ?",
            '{"begin":1,"end":2,"strand":1}',
            "subject_hash",
            False,
        ),
    ],
)
def test_mutation(fixture_reader, check_id, table, set_sql, value, identifier, dup):
    cap, reader = fixture_reader
    original = cap.first(table)
    if dup:
        cap.update(f"INSERT INTO {table} SELECT * FROM {table} WHERE rowid = 1")
    else:
        cap.update(
            f"UPDATE {table} SET {set_sql} WHERE rowid = 1", (value,) if value else ()
        )
    if check_id == "translation":
        offender = original["entity_hash"]
    elif check_id == "symmetric-order":
        offender = original["subject_hash"]
    elif check_id in {
        "join-orphans",
        "entity-content-1to1",
        "relation-vocab",
        "hash-format",
        "method-grammar",
        "parameter-set-orphans",
    }:
        offender = value
    else:
        offender = original[identifier]

    result = checks.run_check(check_id, reader)
    assert result.status == "fail", result
    assert any(offender in str(row.get(identifier)) for row in result.details_rows), (
        result
    )


def test_metadata_defects(fixture_reader):
    cap, reader = fixture_reader
    describe = cap.recordings["describe protein_content"]["response"]["data"]
    describe[0]["Type"] = "bigint"
    drift = checks.schema_drift(reader)
    assert drift.status == "fail"
    assert drift.details_rows[0]["column"] == "entity_hash"

    files = cap.recordings["files agg protein_content"]["response"]["data"][0]
    files["record_count"] += 1
    counts = checks.entity_content_count(reader)
    assert counts.status == "fail"
    assert counts.details_rows[0]["table"] == "protein_content"

    partition = cap.recordings["partitions gene_x_genome"]["response"]["data"][0][
        "partition"
    ]
    partition["method_name"] = "unregistered@1/test"
    methods = checks.method_partitions(reader)
    assert methods.status == "fail"
    assert methods.details_rows[0]["method_name"] == "unregistered@1/test"

    catalog = cap.recordings["show tables"]["response"]["data"]
    catalog.remove({"Table": "protein_content"})
    inventory = checks.inventory(reader)
    assert inventory.status == "fail"
    assert inventory.details_rows[0] == {"table": "protein_content", "issue": "missing"}


def test_parameter_set_duplicates_and_conflicts(fixture_reader):
    cap, reader = fixture_reader
    cap.update("INSERT INTO parameter_set SELECT * FROM parameter_set WHERE rowid = 1")
    duplicate = checks.dup_keys(reader)
    assert duplicate.status == "advisory"
    assert (
        duplicate.details_rows[0]["parameter_set_hash"]
        == cap.first("parameter_set")["parameter_set_hash"]
    )
    cap.update("UPDATE parameter_set SET canonical_json = '{}' WHERE rowid = 1")
    assert checks.dup_keys(reader).status == "fail"
    assert checks.parameter_set_orphans(reader).status == "fail"


def test_conditional_metadata_keys(fixture_reader):
    cap, reader = fixture_reader
    row = cap.first("function_x_ontology_term")
    meta = json.loads(row["metadata"])
    del meta["evidence" if meta["basis"] == "inferred" else "field"]
    cap.update(
        "UPDATE function_x_ontology_term SET metadata = ? WHERE rowid = 1",
        (json.dumps(meta),),
    )
    result = checks.metadata_keys(reader)
    assert result.status == "fail"
    assert result.metrics["mismatched"] == 1
    assert result.details_rows[0]["subject_hash"] == row["subject_hash"]


def test_cache_snapshot_and_baseline_import(fixture_reader, tmp_path):
    cap, reader = fixture_reader
    state = State(tmp_path / "state.sqlite")
    result = state.run("method-grammar", reader)
    assert state.current_result("method-grammar", reader) == result
    cap.snapshot_refs["method"] = 123
    assert not is_current(result, reader)
    assert state.current_result("method-grammar", reader) is None

    path = tmp_path / "baseline.json"
    path.write_text(json.dumps({"verify_result": {"counts": {"method": 12}}}))
    baseline = state.baseline_import("Albert", path)
    assert baseline == state.latest_baseline()
    result = state.run("baseline-drift", reader)
    assert result.status == "advisory"
    assert result.baseline_id == baseline.baseline_id
    assert "protein_entity" in result.metrics["unbaselined"]
    state.baseline_import("new", path)
    assert state.current_result("baseline-drift", reader) is None
    path.write_text(json.dumps({"method": 13}))
    state.baseline_import("decrease", path)
    result = state.run("baseline-drift", reader)
    assert result.status == "fail"
    assert result.details_rows[0]["delta"] == -1


def test_refusal_with_recorded_unavailable_files():
    cap = FakeCapability()
    try:
        reader = ClearinghouseReader(cap)
        result = checks.join_orphans(reader)
        assert result.status == "skipped"
        assert "metadata-unavailable" in result.summary
        assert "genome_x_genome" in result.summary
        assert not any(" LEFT JOIN " in sql for sql, _ in cap.calls)
    finally:
        cap.close()


def test_whole_check_budget(fixture_reader):
    cap, reader = fixture_reader
    schema = checks.schema
    plan = reader.plan(
        [
            checks.Read(table)
            for table in (schema.GENE_X_PROTEIN, "gene_content", "protein_content")
        ]
    )
    reader.scan_budget_bytes = plan.est_bytes - 1
    result = checks.translation(reader)
    assert result.status == "skipped"
    assert "run in-pod" in result.summary
    assert not any(" LEFT JOIN " in sql for sql, _ in cap.calls)


def test_stale_at_birth_even_if_snapshot_reverts(fixture_reader, tmp_path, monkeypatch):
    cap, reader = fixture_reader
    initial = reader.snapshot_vector(["method"])["method"]
    query = cap.query

    def advance(sql, **kwargs):
        if sql.startswith("SELECT * FROM kbaseincubator.clearinghouse.method "):
            cap.snapshot_refs["method"] = 99
        return query(sql, **kwargs)

    monkeypatch.setattr(cap, "query", advance)
    state = State(tmp_path / "state.sqlite")
    result = state.run("method-grammar", reader)
    assert result.status == "pass"
    assert not result.current
    assert "stale at birth" in result.summary
    cap.snapshot_refs["method"] = initial
    assert state.latest_result("method-grammar") == result
    assert state.current_result("method-grammar", reader) is None


def test_fresh_spark_session_for_each_over_budget_check(fixture_reader, monkeypatch):
    cap, _ = fixture_reader
    sessions, calls = [], []
    query = cap.query
    cap.locus_name = "in_pod"

    class SparkParent:
        def newSession(self):
            session = object()
            sessions.append(session)
            return session

    def routed(sql, **kwargs):
        if kwargs.get("engine") == "spark":
            calls.append((sql, kwargs["spark_session"]))
            sql = sql.replace("`", "")
        return query(sql, **kwargs)

    monkeypatch.setattr(cap, "spark_session", SparkParent, raising=False)
    monkeypatch.setattr(cap, "query", routed)
    reader = ClearinghouseReader(cap, scan_budget_bytes=0)

    for _ in range(2):
        result = checks.symmetric_order(reader)
        assert result.status == "pass"
        assert result.engine == "spark"
    assert len(sessions) == 2
    assert len(calls) == 2 * len(checks.CHECKS["symmetric-order"].tables)
    assert [session for _, session in calls] == [
        session for session in sessions for _ in checks.CHECKS["symmetric-order"].tables
    ]


def test_background_job_coalescing_and_badge(fixture_reader, tmp_path, monkeypatch):
    cap, reader = fixture_reader
    state = State(tmp_path / "state.sqlite")
    jobs = CheckJobs(state)
    entered, finish = Event(), Event()
    run = state.run

    def block(check_id, reader):
        entered.set()
        assert finish.wait(5)
        return run(check_id, reader)

    monkeypatch.setattr(state, "run", block)
    try:
        job = jobs.start("hash-format", reader)
        assert entered.wait(5)
        assert jobs.poll(job)["status"] == "running"
        assert jobs.start("hash-format", reader) == job
    finally:
        finish.set()
        jobs.close()
    assert jobs.poll(job)["result"]["status"] == "pass"
    assert state.current_result("hash-format", reader).status == "pass"

    cap.update("UPDATE protein_entity SET entity_hash = 'invalid' WHERE rowid = 1")
    cap.snapshot_refs["protein_entity"] = 90
    assert run("hash-format", reader).status == "fail"
    badge = state.table_badge("protein_entity", reader)
    assert badge["color"] == "red"
    assert "hash-format: fail" in badge["tooltip"]
    cap.snapshot_refs["protein_entity"] = 91
    assert state.table_badge("protein_entity", reader)["color"] == "amber"


def test_routes(fixture_reader, tmp_path):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    _, reader = fixture_reader
    state = State(tmp_path / "state.sqlite")
    app = fastapi.FastAPI()
    app.include_router(check_router(state, reader))
    with TestClient(app) as client:
        response = client.post("/api/checks/method-grammar/run")
        assert response.status_code == 202
        url = f"/api/jobs/{response.json()['job_id']}"
        deadline = monotonic() + 5
        while monotonic() < deadline:
            job = client.get(url).json()
            if job["status"] in {"complete", "error"}:
                break
            sleep(0.01)
        assert job["result"]["status"] == "pass"
        assert client.get("/api/jobs/missing").status_code == 404
        badge = client.get("/api/tables/method/badge").json()
        assert badge["color"] == "amber"
        assert "method-grammar: pass" in badge["tooltip"]


def test_translation_unevaluable_rows_are_skipped(fixture_reader):
    cap, reader = fixture_reader
    cap.update("UPDATE gene_x_protein SET metadata = ?", ('{"translation_table":123}',))
    result = checks.translation(reader)
    assert result.status == "skipped"
    assert result.metrics["evaluated"] == 0
    assert result.metrics["unevaluable"] == 20
    assert not result.current
