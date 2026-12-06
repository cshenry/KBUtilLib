"""lw-15 F4: register(fill_only=True) makes W1's write path idempotent.

``load_kbdl_genomes`` filters with ``_held_values(table, "entity_hash", ...)``
itself; ``register()`` is a plain append by default (unchanged). ``fill_only``
is the opt-in that gives W1 callers the same behaviour.
"""

from __future__ import annotations

import pytest

from .test_clearinghouse_capability import _hash
from .test_clearinghouse_links import _cap, _isolated, _MiniLake  # noqa: F401



def _entity(i):
    return {"entity_hash": _hash(i), "entity_type": "gene", "standardizer_version": "v1"}


def test_register_fill_only_skips_held_entities_and_a_rerun_writes_nothing():
    lake = _MiniLake(rows={"gene_entity": [_entity(1)]})
    cap = _cap(lake)
    first = cap.register("gene", [_entity(1), _entity(2), _entity(3)], kind="entity", fill_only=True)
    assert first["written"] == 2 and first["already_present"] == 1
    assert sorted(r["entity_hash"] for r in lake.rows["gene_entity"]) == sorted(_hash(i) for i in (1, 2, 3))
    loads = len(lake.load_calls)
    second = cap.register("gene", [_entity(1), _entity(2), _entity(3)], kind="entity", fill_only=True)
    assert second["written"] == 0 and second["already_present"] == 3
    assert len(lake.load_calls) == loads  # no load() at all
    assert len(lake.rows["gene_entity"]) == 3


def test_register_fill_only_applies_to_content_and_refuses_result():
    lake = _MiniLake()
    cap = _cap(lake)
    row = {"entity_hash": _hash(1)}
    assert cap.register("gene", [row], kind="content", fill_only=True)["written"] == 1
    assert cap.register("gene", [row], kind="content", fill_only=True)["written"] == 0
    with pytest.raises(ValueError, match="fill_only"):
        cap.register("gene", [{"entity_hash": _hash(1), "parameter_set": {}}], kind="result", fill_only=True)


def test_register_default_is_still_a_plain_append():
    lake = _MiniLake(rows={"gene_entity": [_entity(1)]})
    cap = _cap(lake)
    result = cap.register("gene", [_entity(1)], kind="entity")
    assert "already_present" not in result
    assert len(lake.rows["gene_entity"]) == 2  # duplicate, as before: opt-in only
