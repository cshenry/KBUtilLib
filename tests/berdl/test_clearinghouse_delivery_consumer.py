"""lw-7: the delivery consumer and the skani adapter.

The lake is :class:`StrictLake`. Unlike a permissive stand-in it REJECTS what the
real store would: a load into a table the schema does not declare, a row whose
columns are not exactly the declared columns, a NULL key, a query against an
undeclared table or column, and any statement that is not SELECT/DESCRIBE.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
from pathlib import Path

import pytest

from kbutillib.domains.kbase.berdl import clearinghouse_delivery as cd
from kbutillib.domains.kbase.berdl import clearinghouse_delivery_consumer as dc
from kbutillib.domains.kbase.berdl import clearinghouse_ingest as ci
from kbutillib.domains.kbase.berdl import clearinghouse_links as cl
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl import clearinghouse_skani_adapter as sk
from kbutillib.domains.kbase.berdl.capability import BerdlLoadRefusedError
from kbutillib.domains.kbase.berdl.clearinghouse_capability import ClearinghouseCapability

from . import delivery_fixture as fx
from .fake_spark import FakeSpark

FIXTURE = Path(__file__).parent / "fixtures" / "delivery_v1"
SKANI = Path(__file__).parent / "fixtures" / "skani_distances_live.json"
WRITE_NS = f"{schema.TENANT}.{schema.NAMESPACE}"
DECLARED = {c["name"]: [p.strip().split()[0] for p in c["schema_sql"].split(",")] for c in schema.table_configs()}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv(ci.STATE_DIR_ENV, str(tmp_path / "state"))
    monkeypatch.setenv(ci.LOCK_DIR_ENV, str(tmp_path / "locks"))


class StrictLake:
    def spark_session(self):
        return self._spark

    def __init__(self, rows=None, fail=None, locus="in_pod"):
        self._spark = FakeSpark()
        self.rows = {t: [dict(r) for r in rs] for t, rs in (rows or {}).items()}
        self.load_calls = []
        self.fail = fail  # (table, rows_that_land_first) -> raise on that load
        self._locus = locus

    def locus(self):
        return self._locus

    def resolve_write_namespace(self, *, dataset, tenant):
        return WRITE_NS

    def resolve_probe_namespace(self, *, dataset, tenant):
        return WRITE_NS

    def load(self, **kw):
        assert kw["namespace"] == WRITE_NS
        (table,) = kw["tables"]
        name = table["name"]
        assert table["mode"] == "append"
        assert name in DECLARED, f"load into undeclared table {name!r}"
        payload = kw["dataframes"][name]
        new = payload.rows if hasattr(payload, "rows") else list(payload)
        for r in new:
            assert set(r) == set(DECLARED[name]), f"{name}: columns {sorted(r)} != declared"
            if name in schema.JOIN_TABLES:
                for c in schema.JOIN_KEY_COLUMNS:
                    assert r[c] is not None, f"{name}: NULL key {c}"
            assert r.get("observed_at") is not None
        self.load_calls.append(name)
        if self.fail and self.fail[0] == name:
            landed, self.fail = self.fail[1], None
            self.rows.setdefault(name, []).extend(dict(r) for r in new[:landed])
            raise RuntimeError("simulated transport failure")
        self.rows.setdefault(name, []).extend(dict(r) for r in new)
        return {"ingest_result": {"success": True}, "tables": [{"name": name, "row_count": len(self.rows[name]), "new_snapshot_id": len(self.load_calls)}]}

    def query(self, sql, *, params=None, engine=None, **kw):
        flat = " ".join(sql.split())
        assert flat.startswith(("SELECT", "DESCRIBE")), f"non-read statement: {flat[:40]}"
        froms = [m for m in re.findall(r"(?:FROM|DESCRIBE)\s+(\S+)", flat) if m != "("]
        table = froms[0].split(".")[-1].strip("`\"")
        assert table in DECLARED, f"query against undeclared table {table!r}"
        if flat.startswith("DESCRIBE"):
            return [{"col_name": c} for c in DECLARED[table]]
        cols = [c.strip() for c in re.match(r"SELECT (?:DISTINCT )?(.+?) FROM", flat).group(1).split(",")]
        for c in cols:
            assert c in DECLARED[table], f"{table} has no column {c!r}"
        out = list(self.rows.get(table, []))
        for col, vals in re.findall(r"(\w+) IN \(([^)]*)\)", flat):
            assert col in DECLARED[table], f"{table} has no column {col!r}"
            if re.fullmatch(r"[?,\s]+", vals):
                allowed = set(params)
            else:
                allowed = set(re.findall(r"'((?:[^']|'')*)'", vals))
            out = [r for r in out if r.get(col) in allowed]
        for col, lo, hi in re.findall(r"(\w+) BETWEEN '([^']*)' AND '([^']*)'", flat):
            out = [r for r in out if lo <= r[col] <= hi]
        if "entity_hash = ?" in flat:
            out = [r for r in out if r["entity_hash"] == params[0]]
        res = [{c: r.get(c) for c in cols} for r in out]
        if "SELECT DISTINCT" in flat:
            seen, uniq = set(), []
            for r in res:
                k = tuple(sorted(r.items()))
                if k not in seen:
                    seen.add(k)
                    uniq.append(r)
            res = uniq
        return res


def _cap(lake):
    return ClearinghouseCapability(capability=lake)


def _lake(**kw):
    return StrictLake(**kw)


def _build(tmp_path, mutate=None, name="d"):
    tables = copy.deepcopy(fx.table_rows())
    if mutate:
        tables = mutate(tables) or tables
    out = tmp_path / name
    cd.build_delivery(out, tables, producer="t", observed_at=fx.OBSERVED_AT, standardizer_version=fx.STANDARDIZER_VERSION)
    return out


def _rows(tables, name):
    return next(rs for t, rs in tables if t == name)


def _expected_counts():
    return {t: len(rs) for t, rs in fx.table_rows()}


# ---------------------------------------------------------------------------
# golden fixture and order
# ---------------------------------------------------------------------------


def test_golden_fixture_loads_in_dependency_order_and_round_trips():
    lake = _lake()
    report = dc.consume_delivery(_cap(lake), FIXTURE)
    order = lake.load_calls
    rank = {"methods": 0, "entities": 1, "aliases": 2, "links": 3}
    assert [rank[cd.stage_of_table(t)] for t in order] == sorted(rank[cd.stage_of_table(t)] for t in order)
    assert order[:2] == ["parameter_set", "method"]
    for table, count in _expected_counts().items():
        assert len(lake.rows[table]) == count, table
    assert {r["action"] for r in report["batches"]} == {"committed"}
    link = lake.rows["genome_x_genome"][0]
    assert (link["subject_hash"], link["object_hash"], link["relation"]) == (fx.G1, fx.G2, "ani")
    assert json.loads(link["metadata"])["original_orientation"] == "reversed"
    # entities keep the delivery's batch id
    batch = next(b for b in cd.read_delivery(FIXTURE)["batches"] if b["table"] == "genome_entity")
    assert {r["ingest_batch_id"] for r in lake.rows["genome_entity"]} == {batch["batch_id"]}


def test_second_consume_writes_nothing():
    lake = _lake()
    cap = _cap(lake)
    dc.consume_delivery(cap, FIXTURE)
    before = len(lake.load_calls)
    again = dc.consume_delivery(cap, FIXTURE)
    assert len(lake.load_calls) == before
    assert {r["action"] for r in again["batches"]} == {"skipped"}


def test_dry_run_writes_nothing_and_reports_missing():
    lake = _lake()
    rep = dc.consume_delivery(_cap(lake), FIXTURE, dry_run=True)
    assert lake.load_calls == []
    assert sum(b["missing"] for b in rep["batches"]) == sum(_expected_counts().values())


def test_off_pod_is_refused_before_anything():
    with pytest.raises(BerdlLoadRefusedError):
        dc.consume_delivery(_cap(_lake(locus="off_pod")), FIXTURE)


def test_lake_union_accepts_link_whose_entities_and_method_are_only_in_the_store(tmp_path):
    # deliver ONLY the gene_x_genome link; its method and entities are committed.
    seed = _lake()
    dc.consume_delivery(_cap(seed), FIXTURE)
    only = _build(tmp_path, lambda t: [(n, r) for n, r in t if n == "gene_x_genome"])
    lake = _lake(rows={k: v for k, v in seed.rows.items() if k != "gene_x_genome"})
    dc.consume_delivery(_cap(lake), only)
    assert len(lake.rows["gene_x_genome"]) == 1


# ---------------------------------------------------------------------------
# refusals: whole delivery, before the first write
# ---------------------------------------------------------------------------


def _refused(tmp_path, mutate, pattern, lake=None):
    root = _build(tmp_path, mutate)
    lake = lake or _lake()
    with pytest.raises(cd.DeliveryError, match=pattern) as info:
        dc.consume_delivery(_cap(lake), root)
    assert lake.load_calls == [], "a refused delivery must write nothing"
    assert "Nothing has been written" in str(info.value)
    assert not (tmp_path / "state").exists(), "a refused delivery creates no ledger state"


def test_refuses_link_whose_entity_is_in_neither_delivery_nor_store(tmp_path):
    def drop(t):
        return [(n, [r for r in rs if r["entity_hash"] != fx.GN1] if n == "gene_entity" else rs) for n, rs in t]
    _refused(tmp_path, drop, "names no gene entity")


def test_refuses_unknown_method(tmp_path):
    def mut(t):
        _rows(t, "genome_x_genome")[0]["method_name"] = "ghost@1/none"
    _refused(tmp_path, mut, "unknown method")


def test_refuses_null_link_key(tmp_path):
    def mut(t):
        _rows(t, "gene_x_genome")[0]["link_key"] = None
    _refused(tmp_path, mut, "NULL link_key")


def test_refuses_bad_coordinate(tmp_path):
    def mut(t):
        row = _rows(t, "gene_x_genome")[0]
        meta = json.loads(row["metadata"])
        meta["begin"], meta["end"] = 300, 1
        row["metadata"] = cl.canonical_metadata(meta)
    _refused(tmp_path, mut, "begin < end")


def test_refuses_a_result_batch(tmp_path):
    def mut(t):
        t.append(("gene_result", []))
    root = _build(tmp_path, mut)
    lake = _lake()
    with pytest.raises(dc.DeliveryRefusedError, match="result payload"):
        dc.consume_delivery(_cap(lake), root)
    assert lake.load_calls == []


def test_refuses_link_conflicting_with_committed_row(tmp_path):
    seed = _lake()
    dc.consume_delivery(_cap(seed), FIXTURE)
    rows = {k: [dict(r) for r in v] for k, v in seed.rows.items()}
    rows["genome_x_genome"][0]["metadata"] = cl.canonical_metadata({"ani": "50", "af_query": "0.1", "af_reference": "0.1", "original_orientation": "forward"})
    lake = _lake(rows=rows)
    before = len(lake.load_calls)
    with pytest.raises(dc.DeliveryRefusedError, match="different metadata"):
        dc.consume_delivery(_cap(lake), FIXTURE)
    assert len(lake.load_calls) == before


def test_refuses_method_redefinition_against_committed(tmp_path):
    seed = _lake()
    dc.consume_delivery(_cap(seed), FIXTURE)
    rows = {k: [dict(r) for r in v] for k, v in seed.rows.items()}
    rows["method"][0]["source_dataset"] = "something-else"
    with pytest.raises(dc.DeliveryRefusedError, match="differ"):
        dc.consume_delivery(_cap(_lake(rows=rows)), FIXTURE)


def test_refuses_alias_held_by_another_committed_entity(tmp_path):
    rows = {"genome_alias": [{"entity_hash": fx.G2, "entity_type": "genome", "alias_source": "ncbi_assembly",
                              "alias_id": "GCF_000000001.1", "observation": "present",
                              "observed_at": "2026-01-01T00:00:00Z", "ingest_batch_id": "X"}],
            "genome_entity": [{"entity_hash": fx.G2, "entity_type": "genome", "standardizer_version": "2.0",
                               "observed_at": "2026-01-01T00:00:00Z", "ingest_batch_id": "X"}]}
    lake = _lake(rows=rows)
    with pytest.raises(dc.DeliveryRefusedError, match="currently held"):
        dc.consume_delivery(_cap(lake), FIXTURE)
    assert lake.load_calls == []


def test_refuses_entity_semantic_conflict_against_committed():
    rows = {"genome_entity": [{"entity_hash": fx.G1, "entity_type": "genome", "standardizer_version": "1.0",
                               "observed_at": "2026-01-01T00:00:00Z", "ingest_batch_id": "X"}]}
    lake = _lake(rows=rows)
    with pytest.raises(dc.DeliveryRefusedError, match="standardizer_version"):
        dc.consume_delivery(_cap(lake), FIXTURE)
    assert lake.load_calls == []


def test_refuses_tampered_file(tmp_path):
    root = tmp_path / "t"
    shutil.copytree(FIXTURE, root)
    f = next((root / "gene_x_genome").glob("*.parquet"))
    f.write_bytes(f.read_bytes() + b"x")
    lake = _lake()
    with pytest.raises(dc.DeliveryRefusedError):
        dc.consume_delivery(_cap(lake), root)
    assert lake.load_calls == []


def test_missing_table_refuses_before_any_load():
    lake = _lake()
    lake_cap = _cap(lake)
    lake.rows = {}
    # a table the schema declares but the namespace lacks: probe via DESCRIBE failing
    orig = lake.query

    def q(sql, **kw):
        if "DESCRIBE" in sql and "gene_x_genome" in sql:
            raise RuntimeError("table not found")
        return orig(sql, **kw)
    lake.query = q
    with pytest.raises(Exception, match="gene_x_genome"):
        dc.consume_delivery(lake_cap, FIXTURE)
    assert lake.load_calls == []


# ---------------------------------------------------------------------------
# manifest binding
# ---------------------------------------------------------------------------


def test_changed_manifest_under_the_same_delivery_id_is_refused(tmp_path):
    root = tmp_path / "m"
    shutil.copytree(FIXTURE, root)
    lake = _lake()
    dc.consume_delivery(_cap(lake), root)
    manifest = json.loads((root / "delivery.json").read_text())
    manifest["producer"] = "someone-else"  # same delivery_id, different manifest
    (root / "delivery.json").write_text(json.dumps(manifest))
    before = len(lake.load_calls)
    with pytest.raises(dc.DeliveryBindingError, match="new delivery identity"):
        dc.consume_delivery(_cap(lake), root)
    assert len(lake.load_calls) == before


def test_changed_content_without_new_identity_is_refused(tmp_path):
    root = tmp_path / "c"
    shutil.copytree(FIXTURE, root)
    manifest = json.loads((root / "delivery.json").read_text())
    manifest["batches"][0]["content_sha256"] = "0" * 64
    (root / "delivery.json").write_text(json.dumps(manifest))
    with pytest.raises(dc.DeliveryRefusedError):
        dc.consume_delivery(_cap(_lake()), root)


def test_ledger_is_bound_per_namespace_and_digest(tmp_path):
    lake = _lake()
    dc.consume_delivery(_cap(lake), FIXTURE)
    manifest = cd.read_delivery(FIXTURE)
    state = ci.execution_state_dir(dc._execution_id(WRITE_NS, manifest["delivery_id"]))
    binding = ci.read_execution(state)
    assert binding["namespace"] == WRITE_NS
    assert binding["manifest_sha256"] == dc.manifest_digest(manifest)
    other = ci.execution_state_dir(dc._execution_id("other.ns", manifest["delivery_id"]))
    assert other != state


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("landed", [0, 1])
def test_resume_after_failure_between_entity_and_link_commits(landed):
    # function_x_ontology_term has two rows: land 0 or 1 of them, then fail.
    lake = _lake(fail=("function_x_ontology_term", landed))
    cap = _cap(lake)
    with pytest.raises(RuntimeError, match="simulated"):
        dc.consume_delivery(cap, FIXTURE)
    # entities, aliases and methods committed; the interrupted link batch is 'failed' in the ledger
    assert len(lake.rows["genome_entity"]) == 2
    assert len(lake.rows.get("function_x_ontology_term", [])) == landed
    assert "genome_x_genome" not in lake.rows
    report = dc.consume_delivery(cap, FIXTURE)
    for table, count in _expected_counts().items():
        assert len(lake.rows[table]) == count, f"{table}: duplicated or missing after resume"
    resumed = {b["table"]: b for b in report["batches"]}
    assert resumed["function_x_ontology_term"]["written"] == 2 - landed
    assert resumed["genome_entity"]["action"] == "skipped"
    assert resumed["function_x_ontology_term"]["reconciled"] is True


def test_resume_refuses_a_landed_partial_row_that_diverges():
    lake = _lake(fail=("function_x_ontology_term", 1))
    cap = _cap(lake)
    with pytest.raises(RuntimeError):
        dc.consume_delivery(cap, FIXTURE)
    lake.rows["function_x_ontology_term"][0]["metadata"] = cl.canonical_metadata({"basis": "definition", "field": "other"})
    with pytest.raises(dc.DeliveryRefusedError, match="different metadata"):
        dc.consume_delivery(cap, FIXTURE)


# ---------------------------------------------------------------------------
# skani adapter
# ---------------------------------------------------------------------------

G_A, G_B = fx.h("skani-a"), fx.h("skani-b")
G_LOW, G_HIGH = sorted([G_A, G_B])


def _skani_lake(mapping):
    """alias rows (source, id) -> hash, plus genome_entity rows, in a StrictLake."""
    alias, ent = [], []
    for (src, aid), h in mapping.items():
        alias.append({"entity_hash": h, "entity_type": "genome", "alias_source": src, "alias_id": aid,
                      "observation": "present", "observed_at": "2026-01-01T00:00:00Z", "ingest_batch_id": "B"})
    for h in sorted({h for h in mapping.values()}):
        ent.append({"entity_hash": h, "entity_type": "genome", "standardizer_version": "2.0",
                    "observed_at": "2026-01-01T00:00:00Z", "ingest_batch_id": "B"})
    return _lake(rows={"genome_alias": alias, "genome_entity": ent})


def _src(genome_id, hits, **over):
    row = {"genome_id": genome_id, "source_catalog": "GTDB", "kbdl_object_id": "e" * 64, "db_name": "gtdb_r220_consolidated",
           "db_object_id": "ref:x", "n_hits": len(hits), "top_hit": None, "top_ani": 0.0,
           "distances": json.dumps(hits), "run_at": "2026-10-17T16:02:17Z"}
    row.update(over)
    return row


def _af(q, h, row):
    return ("0.9", "0.8")  # af relative to (query, hit)


def test_live_fixture_is_the_recorded_nested_schema():
    doc = json.loads(SKANI.read_text())
    assert doc["source"] == sk.SKANI_TABLE and doc["recorded_on"] == "2026-11-28"
    assert doc["total_count"] == doc["rows_pulled"] == len(doc["data"]) and doc["has_more"] is False
    assert doc["columns"] == [c["Column"] for c in doc["describe"]] == [
        "genome_id", "source_catalog", "kbdl_object_id", "db_name", "db_object_id", "n_hits", "top_hit", "top_ani", "distances", "run_at"]
    shapes = set()
    for row in doc["data"]:
        for hit in sk.parse_distances(row["distances"]):
            shapes.add("nested" if hit["raw"] else "flat")
    assert shapes == {"nested", "flat"}
    assert any(not sk.parse_distances(r["distances"]) for r in doc["data"])  # an empty '{}' row


def test_byte_ordering_and_af_swap_with_the_endpoints():
    # query is the HIGH hash: the pair swaps, so af_query/af_reference swap too.
    cap = _cap(_skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_HIGH, ("ncbi_assembly", "GCF_000000002.1"): G_LOW}))
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.0284})], cap, alignment_fractions=_af)
    (row,) = out["rows"]
    assert row["subject_hash"] == G_LOW < row["object_hash"] == G_HIGH
    meta = json.loads(row["metadata"])
    assert meta == {"ani": "97.16", "af_query": "0.8", "af_reference": "0.9", "original_orientation": "reversed"}
    # query is the LOW hash: no swap
    cap2 = _cap(_skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_LOW, ("ncbi_assembly", "GCF_000000002.1"): G_HIGH}))
    out2 = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.0284})], cap2, alignment_fractions=_af)
    meta2 = json.loads(out2["rows"][0]["metadata"])
    assert (meta2["af_query"], meta2["af_reference"], meta2["original_orientation"]) == ("0.9", "0.8", "forward")
    assert out2["rows"][0]["subject_hash"] == G_LOW


def test_rows_round_trip_through_register_links():
    lake = _skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_HIGH, ("ncbi_assembly", "GCF_000000002.1"): G_LOW})
    cap = _cap(lake)
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.0284})], cap, alignment_fractions=_af)
    rep = cap.register_links(out["table"], out["rows"], methods=out["methods"])
    assert rep["written"] == 1 and lake.rows["genome_x_genome"][0]["method_name"] == "skani@unknown/gtdb_r220_consolidated"
    assert out["methods"][0]["parameters_json"] == '{"parameter_status":"unknown"}'


def test_unresolved_ambiguous_missing_entity_and_self_hits_are_counted_not_emitted():
    mapping = {("ncbi_assembly", "GCF_000000001.1"): G_LOW, ("ncbi_assembly", "GCF_000000002.1"): G_HIGH,
               ("ncbi_assembly", "GCF_000000004.1"): fx.h("no-entity-row")}
    lake = _skani_lake(mapping)
    lake.rows["genome_entity"] = [r for r in lake.rows["genome_entity"] if r["entity_hash"] != fx.h("no-entity-row")]
    # GCF_000000003.1 is claimed by two entities -> ambiguous
    for h in (G_LOW, G_HIGH):
        lake.rows["genome_alias"].append({"entity_hash": h, "entity_type": "genome", "alias_source": "ncbi_assembly",
                                          "alias_id": "GCF_000000003.1", "observation": "present",
                                          "observed_at": "2026-01-01T00:00:00Z", "ingest_batch_id": "B"})
    hits = {"GCF_000000001.1_genomic.fna": 0.0,        # self hit
            "GCF_000000002.1_genomic.fna": 0.01,       # good
            "SAMD00194696": 0.02,                       # no alias shape: unresolved
            "GCF_000000003.1_genomic.fna": 0.03,       # ambiguous
            "GCF_000000004.1_genomic.fna": 0.04,       # alias but no entity
            "GCF_000000009.1_genomic.fna": 0.05}       # unknown alias
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", hits)], _cap(lake), alignment_fractions=_af)
    c = out["counts"]
    assert (c["self_hits"], c["unresolved_hit"], c["ambiguous"], c["entity_missing"], c["emitted_observations"]) == (1, 2, 1, 1, 1)
    assert len(out["rows"]) == 1


def test_withdrawn_alias_does_not_resolve():
    lake = _skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_LOW, ("ncbi_assembly", "GCF_000000002.1"): G_HIGH})
    lake.rows["genome_alias"].append({"entity_hash": G_HIGH, "entity_type": "genome", "alias_source": "ncbi_assembly",
                                      "alias_id": "GCF_000000002.1", "observation": "withdrawn",
                                      "observed_at": "2026-02-01T00:00:00Z", "ingest_batch_id": "B2"})
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.01})], _cap(lake), alignment_fractions=_af)
    assert out["rows"] == [] and out["counts"]["unresolved_hit"] == 1


def test_missing_alignment_fraction_emits_row_without_fraction_keys_and_counts_it():
    lake = _skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_LOW, ("ncbi_assembly", "GCF_000000002.1"): G_HIGH})
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.01})], _cap(lake))
    assert out["counts"]["rows_without_alignment_fraction"] == 1 and "missing_alignment_fraction" not in out["counts"]
    (row,) = out["rows"]
    meta = json.loads(row["metadata"])
    assert set(meta) == {"ani", "original_orientation"}  # never invented
    cl.validate_link_rows("genome_x_genome", out["rows"])


def test_supplied_fractions_are_emitted_and_swap_with_the_endpoints():
    lake = _skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_HIGH, ("ncbi_assembly", "GCF_000000002.1"): G_LOW})
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.01})], _cap(lake), alignment_fractions=_af)
    meta = json.loads(out["rows"][0]["metadata"])
    assert out["counts"]["rows_without_alignment_fraction"] == 0
    assert (meta["af_query"], meta["af_reference"], meta["original_orientation"]) == ("0.8", "0.9", "reversed")


def test_live_fixture_resolvable_pairs_are_emitted_without_fractions():
    doc = json.loads(SKANI.read_text())
    gtdb = [r for r in doc["data"] if r["source_catalog"] == "GTDB" and r["distances"] not in ("{}", "")]
    names = {r["genome_id"] for r in gtdb}
    for r in gtdb:
        names |= {h["hit"].split("_genomic")[0] for h in sk.parse_distances(r["distances"])}
    mapping = {("ncbi_assembly", n): fx.h(n) for n in sorted(names)}
    out = sk.adapt_skani_rows(gtdb, _cap(_skani_lake(mapping)))
    for row in out["rows"]:
        assert set(json.loads(row["metadata"])) == {"ani", "original_orientation"}
    assert out["counts"]["rows_without_alignment_fraction"] >= len(out["rows"]) > 0
    cl.validate_link_rows("genome_x_genome", out["rows"])


def test_reciprocal_identical_hits_collapse_and_differing_ones_key_separately():
    lake = _skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_LOW, ("ncbi_assembly", "GCF_000000002.1"): G_HIGH})
    cap = _cap(lake)
    same = [_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.01}),
            _src("GCF_000000002.1", {"GCF_000000001.1_genomic.fna": 0.01})]
    # reciprocal af values mirror each other, so canonical measurements agree
    def af(q, h, row):
        return ("0.9", "0.8") if q == "GCF_000000001.1" else ("0.8", "0.9")
    out = sk.adapt_skani_rows(same, cap, alignment_fractions=af)
    assert len(out["rows"]) == 1 and out["rows"][0]["link_key"] == "" and out["counts"]["collapsed_reciprocal"] == 1
    differ = [_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.01}),
              _src("GCF_000000002.1", {"GCF_000000001.1_genomic.fna": 0.02})]
    out2 = sk.adapt_skani_rows(differ, cap, alignment_fractions=af)
    assert len(out2["rows"]) == 2
    keys = sorted(r["link_key"] for r in out2["rows"])
    assert keys == ["2026-10-17T16:02:17Z:GCF_000000001.1>GCF_000000002.1_genomic.fna",
                    "2026-10-17T16:02:17Z:GCF_000000002.1>GCF_000000001.1_genomic.fna"]
    cl.validate_link_rows("genome_x_genome", out2["rows"])


def test_version_comes_from_run_metadata_else_unknown():
    lake = _skani_lake({("ncbi_assembly", "GCF_000000001.1"): G_LOW, ("ncbi_assembly", "GCF_000000002.1"): G_HIGH})
    out = sk.adapt_skani_rows([_src("GCF_000000001.1", {"GCF_000000002.1_genomic.fna": 0.01})], _cap(lake),
                              run_metadata={"skani_version": "0.2.2", "snapshot_id": "snap-1"}, alignment_fractions=_af)
    assert out["rows"][0]["method_name"] == "skani@0.2.2/gtdb_r220_consolidated"
    assert out["methods"][0]["source_dataset"] == "snap-1"


def test_nested_live_shape_hits_are_read_from_the_inner_genome_id():
    doc = json.loads(SKANI.read_text())
    nested = next(r for r in doc["data"] if r["genome_id"].startswith("ANME_1_cluster"))
    (hit,) = sk.parse_distances(nested["distances"])
    assert hit["hit"] == "GCA_003194425.1_genomic.fna" and sk.candidate_alias(hit["hit"]) == ("ncbi_assembly", "GCA_003194425.1")


def test_delivery_id_that_does_not_rederive_from_the_batches_is_refused(tmp_path):
    root = tmp_path / "id"
    shutil.copytree(FIXTURE, root)
    manifest = json.loads((root / "delivery.json").read_text())
    manifest["delivery_id"] = "0" * 26
    (root / "delivery.json").write_text(json.dumps(manifest))
    lake = _lake()
    with pytest.raises(dc.DeliveryRefusedError, match="re-derive"):
        dc.consume_delivery(_cap(lake), root)
    assert lake.load_calls == []


def test_writer_lock_is_held_across_prevalidation_and_every_write():
    lake = _lake()
    cap = _cap(lake)
    held = {"now": False, "acquired": 0}
    real = cap._writer_lock

    def spy(**kw):
        lock = real(**kw)
        held["now"] = True
        held["acquired"] += 1
        release = lock.release

        def rel():
            held["now"] = False
            release()

        lock.release = rel
        return lock

    cap._writer_lock = spy
    seen = []
    real_query, real_load = lake.query, lake.load
    lake.query = lambda *a, **k: (seen.append(("query", held["now"])), real_query(*a, **k))[1]
    lake.load = lambda **k: (seen.append(("load", held["now"])), real_load(**k))[1]
    dc.consume_delivery(cap, FIXTURE)
    assert held["acquired"] == 1 and held["now"] is False
    assert seen and all(flag for _kind, flag in seen), seen
    assert any(k == "load" for k, _ in seen) and any(k == "query" for k, _ in seen)
