"""Gene grid paging over the live fixture's full gene_x_genome capture."""

from __future__ import annotations

import pytest

from fake_capability import FakeCapability
from kbutillib.clearinghouse_explorer import views
from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl.clearinghouse_reader import ClearinghouseReader

GENOME = "cd3bc72862c40271cd0797698b5b450e0daf9832208faa31a3e3ab4cde8cd3fb"
JOIN = schema.GENE_X_GENOME


@pytest.fixture
def fake():
    capability = FakeCapability()
    yield capability
    capability.close()


def _occurrence_reads(fake):
    return sum(f"{schema.CLEARINGHOUSE_NAMESPACE}.{JOIN} " in sql for sql, _ in fake.calls)


def _grid(reader, offset):
    with reader.section():
        return views.genome_grid(reader, GENOME, offset)


def test_later_pages_reuse_the_occurrence_read_until_a_new_snapshot(fake):
    reader = ClearinghouseReader(fake)
    rows, methods, capped, issues, cursor = _grid(reader, 0)
    first_reads = _occurrence_reads(fake)
    assert len(rows) == 100 and cursor == 100 and not capped and not issues and methods
    # 3,668 occurrences at the 999-row REST page size.
    assert first_reads == 4

    second = _grid(reader, 100)
    assert _occurrence_reads(fake) == first_reads
    assert second[0][0]["gene_id"] != rows[0]["gene_id"]

    fake.snapshot_refs[JOIN] = 424242
    _grid(reader, 100)
    assert _occurrence_reads(fake) == 2 * first_reads


def test_grid_pages_cover_every_occurrence_once(fake):
    reader = ClearinghouseReader(fake)
    seen = []
    offset = 0
    while offset is not None:
        rows, _, _, issues, offset = _grid(reader, offset)
        assert not issues
        seen.extend(row["gene_id"] for row in rows)
    assert len(seen) == len(set(seen)) == 3668
    assert _occurrence_reads(fake) == 4


def test_occurrence_cache_is_per_reader(fake):
    first, second = ClearinghouseReader(fake), ClearinghouseReader(fake)
    _grid(first, 0)
    _grid(second, 0)
    assert _occurrence_reads(fake) == 8
