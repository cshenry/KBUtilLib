from __future__ import annotations

import json

import pytest
from fake_capability import FIXTURE, FakeCapability

from kbutillib.clearinghouse_explorer import search as explorer
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl.clearinghouse_reader import (
    BerdlForbidden,
    ClearinghouseReader,
    CursorNotAdvancing,
    CursorStale,
    Page,
    ScanBudgetExceeded,
)

TOKEN = "fixture-token"
GENOME = "cd3bc72862c40271cd0797698b5b450e0daf9832208faa31a3e3ab4cde8cd3fb"
TEXT = "one-carbon metabolic"


@pytest.fixture(params=["off_pod", "in_pod"])
def reader(request, monkeypatch):
    monkeypatch.setenv("KBASE_AUTH_TOKEN", TOKEN)
    fake = FakeCapability(locus=request.param)
    yield ClearinghouseReader(fake)
    fake.close()


@pytest.fixture
def state(monkeypatch, tmp_path):
    path = tmp_path / "state.sqlite"
    monkeypatch.setenv("CLEARINGHOUSE_EXPLORER_STATE_PATH", str(path))
    return path


def test_exact_hash(reader, state):
    hits = explorer.search(reader, GENOME.upper())
    assert [(hit.route, hit.entity_type, hit.entity_hash) for hit in hits] == [
        ("hash", "genome", GENOME)
    ]


def test_gene_id(reader, state):
    hits = explorer.search(reader, "KBDL:cd3bc72862c40271.1.1918")
    assert [(hit.route, hit.entity_type) for hit in hits] == [
        ("gene_id", "gene"),
        ("gene_id", "genome"),
    ]
    assert hits[1].entity_hash == GENOME


def test_curie(reader, state):
    hits = explorer.search(reader, "SEED.ROLE:0000000053473")
    assert [(hit.route, hit.entity_type) for hit in hits] == [
        ("curie", "ontology_term")
    ]
    assert "isomerase" in hits[0].detail
    assert not explorer.search(reader, "SEED.ROLE:0000000053473 trailing")


def test_alias(reader, state):
    hits = explorer.search(reader, "FB:DvH")
    assert [(hit.route, hit.entity_type, hit.entity_hash) for hit in hits] == [
        ("alias", "genome", GENOME),
    ]
    assert "no matching id" in explorer.search(reader, "FB:no-such-alias")[0].detail


@pytest.mark.parametrize(
    "prefix,source", [("CDM", "cdm_genome"), ("PATRIC", "bvbrc_genome")]
)
def test_gene_and_alias_routes(reader, state, prefix, source):
    fake = reader.capability
    query = f"{prefix}:feature"
    fake.insert(
        schema.GENE_X_GENOME,
        [
            {"subject_hash": "1" * 64, "object_hash": GENOME, "link_key": query},
        ],
    )
    fake.insert(
        "genome_alias",
        [
            {
                "entity_type": "genome",
                "entity_hash": GENOME,
                "alias_source": source,
                "alias_id": "feature",
                "observation": "present",
                "observed_at": "2026-12-10T01:00:00Z",
                "ingest_batch_id": "fixture",
            }
        ],
    )
    hits = explorer.search(reader, query)
    assert [
        (hit.route, hit.entity_type, hit.entity_hash) for hit in hits if hit.entity_hash
    ] == [
        ("gene_id", "gene", "1" * 64),
        ("gene_id", "genome", GENOME),
        ("alias", "genome", GENOME),
    ]
    if prefix == "CDM":
        miss = next(hit for hit in hits if hit.entity_hash is None)
        assert "no alias rows of this source exist" in miss.detail


def test_hash_prefix_and_section_budget(reader, state):
    hits = explorer.search(reader, GENOME[:12].upper())
    assert [(hit.route, hit.entity_hash) for hit in hits] == [("hash_prefix", GENOME)]
    reader.scan_budget_bytes = 0
    hits = explorer.search(reader, GENOME[:12])
    assert not hits
    assert "genome_entity" in hits.skipped_tables


def test_text_fallback_escapes_wildcards(reader, state, monkeypatch):
    reader.capability.insert(
        "function_content",
        [
            {"entity_hash": "1" * 64, "definition": "literal %_! marker"},
            {"entity_hash": "2" * 64, "definition": "literal ab! marker"},
        ],
    )
    hits = explorer.search(reader, "literal %_!")
    assert [hit.entity_hash for hit in hits] == ["1" * 64]
    assert explorer.search(reader, "IS")
    monkeypatch.setattr(explorer, "_TRIGRAM_ERROR", "trigram unavailable")
    assert explorer.index_status(reader).reason == "trigram unavailable"
    assert explorer.search(reader, TEXT)
    reader.scan_budget_bytes = 0
    with pytest.raises(ScanBudgetExceeded):
        explorer.search(reader, TEXT)


@pytest.fixture
def built(reader, state):
    if explorer._TRIGRAM_ERROR:
        pytest.skip(explorer._TRIGRAM_ERROR)
    return explorer.build_index(reader, page=31)


def test_local_text_index_ranking_and_status(reader, built):
    for table, count in built.row_counts.items():
        assert count == len(
            json.loads((FIXTURE / "clean" / f"{table}.json").read_text())
        )
        pages = [
            sql
            for sql, _ in reader.capability.calls
            if f"FROM {schema.CLEARINGHOUSE_NAMESPACE}.{table} WHERE" in sql
        ]
        assert len(pages) == (count + 30) // 31 + 1
        assert all(sql.endswith("LIMIT 32") for sql in pages)
    calls = len(reader.capability.calls)
    hits = explorer.search(reader, TEXT.upper())
    assert len(hits) >= 2
    assert {hit.entity_type for hit in hits} == {"function", "ontology_term"}
    assert all(hit.route == "text" for hit in hits)
    assert explorer.search(reader, TEXT, limit=1) == hits[:1]
    assert explorer.search(reader, TEXT, limit=1).truncated
    assert not explorer.search(reader, 'isomerase OR "nonexistent"*')
    assert len(reader.capability.calls) == calls + 1
    assert not explorer.index_status(reader).stale
    reader.capability.snapshot_refs["function_content"] = 123456
    status = explorer.index_status(reader)
    assert status.stale and status.snapshots_now["function_content"] == 123456
    assert status.snapshots_then == built.snapshots_then


def test_principal_scope_and_read_access(reader, built):
    assert not explorer.index_status(reader, token="another-principal").available
    fake = reader.capability
    original = fake.query

    def deny_metadata(sql, **kwargs):
        if "$refs" in sql:
            return {"success": False, "status": 403, "error": "access denied"}
        return original(sql, **kwargs)

    fake.query = deny_metadata
    with pytest.raises(BerdlForbidden):
        explorer.search(reader, TEXT)


def test_search_caps_hits_and_breaks_rank_ties_by_hash(reader, state):
    if explorer._TRIGRAM_ERROR:
        pytest.skip(explorer._TRIGRAM_ERROR)
    reader.capability.insert(
        "function_content",
        [
            {"entity_hash": f"{number:064x}", "definition": "fixture-marker"}
            for number in reversed(range(110))
        ],
    )
    explorer.build_index(reader)
    hits = explorer.search(reader, "fixture-marker", limit=999)
    assert len(hits) == 100 and hits.truncated
    assert [hit.entity_hash for hit in hits] == [
        f"{number:064x}" for number in range(100)
    ]


@pytest.mark.parametrize("always_changes", [False, True])
def test_index_retries_and_preserves_publication(
    reader, built, monkeypatch, always_changes
):
    original = explorer._current_snapshots
    calls = 0

    def change_snapshot(reader):
        nonlocal calls
        calls += 1
        result = original(reader)
        if calls == 2 or always_changes and calls == 4:
            result["function_content"] = calls
        return result

    with monkeypatch.context() as patch:
        patch.setattr(explorer, "_current_snapshots", change_snapshot)
        if always_changes:
            with pytest.raises(CursorStale):
                explorer.build_index(reader)
        else:
            assert explorer.build_index(reader).row_counts == built.row_counts
        assert calls == 4
    if always_changes:
        assert explorer.index_status(reader) == built


def test_non_advancing_index_page_preserves_publication(reader, built, monkeypatch):
    row = {"entity_hash": "1" * 64, "definition": "duplicate page"}
    monkeypatch.setattr(
        reader, "table_rows", lambda *args, **kwargs: Page([row], "same")
    )
    with pytest.raises(CursorNotAdvancing):
        explorer.build_index(reader)
    assert explorer.index_status(reader) == built
