"""Internal-consistency tests for the live_2026_12 clearinghouse fixture.

These read only the committed JSON; they never touch the lakehouse.

``clean/`` is a referentially closed extract (S1a); ``raw/`` holds the full
occurrence list and recorded production metadata (S1b). Whole-production
numbers from ``raw/`` are never compared with ``clean/`` row counts.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from kbutillib.domains.kbase.berdl.clearinghouse_links import GENE_ID_PATTERN
from kbutillib.domains.kbase.berdl.clearinghouse_schema import (
    ENTITY_TYPES,
    JOIN_KEY_COLUMNS,
    JOIN_TABLES,
    table_configs,
)

FIXTURE = Path(__file__).parent / "fixtures" / "live_2026_12"
CLEAN = FIXTURE / "clean"
RAW = FIXTURE / "raw"
GENOME = "cd3bc72862c40271cd0797698b5b450e0daf9832208faa31a3e3ab4cde8cd3fb"
HEX64 = re.compile(r"^[0-9a-f]{64}$")

# (subject entity type, object entity type) of each join table.
ENDPOINTS = {
    "function_x_ontology_term": ("function", "ontology_term"),
    "ontology_term_x_ontology_term": ("ontology_term", "ontology_term"),
    "function_x_function": ("function", "function"),
    "protein_x_function": ("protein", "function"),
    "gene_x_protein": ("gene", "protein"),
    "gene_x_genome": ("gene", "genome"),
    "genome_x_genome": ("genome", "genome"),
}
DECLARED = [c["name"] for c in table_configs()]


def _load(path: Path):
    return json.loads(path.read_text())


def _clean(name: str) -> list[dict]:
    p = CLEAN / f"{name}.json"
    return _load(p) if p.exists() else []


@pytest.fixture(scope="module")
def metadata() -> list[dict]:
    return _load(RAW / "metadata.json")


def _meta(metadata, label):
    hits = [m for m in metadata if m["label"] == label]
    assert len(hits) == 1, label
    assert "response" in hits[0], f"{label}: capture recorded an error: {hits[0].get('error')}"
    return hits[0]


def test_declared_table_count():
    assert len(DECLARED) == 29
    assert set(ENDPOINTS) == set(JOIN_TABLES)


def test_hashes_are_64_hex_everywhere():
    for t in ENDPOINTS:
        for r in _clean(t):
            assert HEX64.match(r["subject_hash"]) and HEX64.match(r["object_hash"]), t
    for et in ENTITY_TYPES:
        for kind in ("entity", "content"):
            for r in _clean(f"{et}_{kind}"):
                assert HEX64.match(r["entity_hash"]), (et, kind)


@pytest.mark.parametrize("et", ENTITY_TYPES)
def test_entity_content_one_to_one(et):
    ent = [r["entity_hash"] for r in _clean(f"{et}_entity")]
    con = [r["entity_hash"] for r in _clean(f"{et}_content")]
    assert len(ent) == len(set(ent)), "duplicate entity rows"
    assert len(con) == len(set(con)), "duplicate content rows"
    assert set(ent) == set(con)


@pytest.mark.parametrize("table", sorted(ENDPOINTS))
def test_clean_edge_endpoints_are_entities_in_the_fixture(table):
    s_type, o_type = ENDPOINTS[table]
    subjects = {r["entity_hash"] for r in _clean(f"{s_type}_entity")}
    objects = {r["entity_hash"] for r in _clean(f"{o_type}_entity")}
    rows = _clean(table)
    for r in rows:
        assert r["subject_hash"] in subjects, (table, r["subject_hash"])
        assert r["object_hash"] in objects, (table, r["object_hash"])


def test_clean_join_rows_have_unique_full_keys_and_known_methods():
    methods = {m["method_name"] for m in _clean("method")}
    for table in ENDPOINTS:
        keys = [tuple(r[c] for c in JOIN_KEY_COLUMNS) for r in _clean(table)]
        assert len(keys) == len(set(keys)), table
        for r in _clean(table):
            assert r["method_name"] in methods, (table, r["method_name"])


def test_symmetric_edges_stored_once_ordered():
    for table in ("function_x_function", "ontology_term_x_ontology_term"):
        for r in _clean(table):
            if r["relation"] == "alias" or r["relation"].endswith("_match"):
                assert r["subject_hash"] < r["object_hash"], table


def test_clean_genome_slice():
    assert [r["entity_hash"] for r in _clean("genome_entity")] == [GENOME]
    gxg = _clean("gene_x_genome")
    assert len(gxg) == 20
    assert {r["object_hash"] for r in gxg} == {GENOME}
    assert {r["subject_hash"] for r in gxg} == {r["entity_hash"] for r in _clean("gene_entity")}
    assert all(r["entity_hash"] == GENOME for r in _clean("genome_alias"))
    pat = re.compile(GENE_ID_PATTERN) if isinstance(GENE_ID_PATTERN, str) else GENE_ID_PATTERN
    for r in gxg:
        assert pat.match(r["link_key"]), r["link_key"]


def test_clean_is_first_20_of_raw_by_full_join_key():
    raw = _load(RAW / "gene_x_genome_full.json")
    assert [tuple(r[c] for c in JOIN_KEY_COLUMNS) for r in raw[:20]] == \
        [tuple(r[c] for c in JOIN_KEY_COLUMNS) for r in _clean("gene_x_genome")]


def test_protein_function_edges_are_complete_for_extracted_proteins():
    proteins = {r["entity_hash"] for r in _clean("protein_entity")}
    assert proteins == {r["object_hash"] for r in _clean("gene_x_protein")}
    assert {r["subject_hash"] for r in _clean("protein_x_function")} <= proteins
    functions = {r["entity_hash"] for r in _clean("function_entity")}
    assert functions == {r["object_hash"] for r in _clean("protein_x_function")}


def test_function_results_belong_to_extracted_functions_and_parameter_sets_present():
    functions = {r["entity_hash"] for r in _clean("function_entity")}
    results = _clean("function_result")
    assert {r["entity_hash"] for r in results} <= functions
    psets = {r["parameter_set_hash"] for r in _clean("parameter_set")}
    for r in _clean("method") + results:
        if r.get("parameter_set_hash"):
            assert r["parameter_set_hash"] in psets


def test_twelve_methods():
    assert len(_clean("method")) == 12


def test_raw_gene_x_genome_full_list_is_3668_rows():
    raw = _load(RAW / "gene_x_genome_full.json")
    assert len(raw) == 3668
    keys = [tuple(r[c] for c in JOIN_KEY_COLUMNS) for r in raw]
    assert len(keys) == len(set(keys))
    assert keys == sorted(keys)
    assert {r["object_hash"] for r in raw} == {GENOME}


def test_metadata_recorded_for_every_declared_table(metadata):
    show = _meta(metadata, "show tables")["response"]["data"]
    shown = {d["Table"] for d in show}
    assert set(DECLARED) <= shown
    counts = _load(RAW / "table_counts.json")["counts"]
    assert set(counts) == set(DECLARED)
    for t in DECLARED:
        for label in (f"show create {t}", f"describe {t}", f"snapshots {t}"):
            m = _meta(metadata, label)
            assert m["sql"] and m["response"]["success"] is True, label
        assert len(_meta(metadata, f"snapshots {t}")["response"]["data"]) <= 5
        if counts[t] > 0:
            agg = _meta(metadata, f"files agg {t}")["response"]["data"]
            assert len(agg) == 1 and set(agg[0]) == {"file_count", "record_count", "file_size_in_bytes"}
            assert agg[0]["record_count"] == counts[t]
            assert _meta(metadata, f"partitions {t}")["response"]["success"] is True
        else:
            # Observed 2026-12-10: $files/$partitions of EMPTY tables answer HTTP 503 off-pod.
            # The capture records the failure verbatim rather than inventing a response.
            for label in (f"files agg {t}", f"partitions {t}"):
                hit = [m for m in metadata if m["label"] == label]
                assert len(hit) == 1 and ("response" in hit[0] or "error" in hit[0]), label


@pytest.mark.parametrize("table", sorted(ENDPOINTS))
def test_join_tables_are_partitioned_by_method_name_only(metadata, table):
    ddl = _meta(metadata, f"show create {table}")["response"]["data"][0]["Create Table"]
    assert "partitioning = ARRAY['method_name']" in ddl
    assert "sorted_by" not in ddl


def test_six_advisories_recorded():
    adv = _load(RAW / "advisories.json")
    assert sorted(k[0] for k in adv) == list("123456")
    for v in adv.values():
        assert "observed" in v
