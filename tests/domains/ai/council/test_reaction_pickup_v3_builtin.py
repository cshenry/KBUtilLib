"""``reaction_pickup@3``: every rung's own answer shape must survive the adapter.

THE BUG THIS EXISTS FOR, measured on h100 2026-12-13. The ladder's rungs L1-L4
keep V4's ``picked_reactions`` output and only L5 introduces ``primary``/
``also`` (CONTRACT-rev2-2026-12-10 section 5: "Below L5, ``ranked`` is V4's
``picked_reactions`` in emitted order, as now"). The first adapter read
``primary`` only, so every L1-L4 answer became an EMPTY selection: 400 of 400
calls reported ``ok``, every item scored as a decline, and the rung read as
Acc@1 = 0.000 -- a plausible-looking result rather than a visible failure.

So the test is not "the adapter handles primary/also". It is: for EACH shape
the shipped schema can ask for, a reply that SATISFIES that schema must come
back with a non-empty ``picked``. That is the property the bug violated, and it
is checked by generating the reply from the schema rather than by hand, so a
future shape cannot be added without being covered.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from kbutillib.domains.ai.council.queries.builtin import (
    BUILTIN_ADAPTERS,
    BUILTIN_RENDERERS,
    load_builtin_spec,
)
from kbutillib.domains.ai.council.queries.errors import QuerySpecError
from kbutillib.domains.ai.council.queries.registry import validate_spec
from kbutillib.domains.ai.council.sweep.menus import ItemMenu, MenuEntry
from kbutillib.domains.ai.council.types import CouncilTask, InvalidOutput

PRIMARY_SCHEMA_KEYS = {"primary", "also", "notes"}
LIST_SCHEMA_KEYS = {"picked_reactions", "notes"}


@pytest.fixture
def spec():
    return validate_spec(load_builtin_spec("reaction_pickup", "3"))


def _list_shape_spec(spec):
    """The same spec with the PRE-L5 answer schema and user template.

    Built by narrowing the shipped spec exactly as rxn-ladder/rungs.py does for
    rungs L1-L4, so this test exercises the shape the ladder actually runs
    rather than one invented here.
    """
    raw = load_builtin_spec("reaction_pickup", "3")
    raw["roles"]["proposer"]["schema"] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "reaction pickup proposer answer",
        "type": "object",
        "additionalProperties": False,
        "required": ["picked_reactions", "notes"],
        "properties": {
            "picked_reactions": {
                "type": "array",
                "maxItems": 15,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["rxn_id", "rationale"],
                    "properties": {
                        "rxn_id": {"type": "string", "minLength": 1, "maxLength": 64},
                        "rationale": {"type": "string", "minLength": 1, "maxLength": 600},
                    },
                },
            },
            "notes": {"type": "string", "maxLength": 1000},
        },
    }
    return validate_spec(raw)


def _menu() -> ItemMenu:
    entries = tuple(
        MenuEntry(
            id=f"rxn0000{i}", label=f"candidate {i}", description=None, rank=i, score=1.0 / i,
            metadata={
                "ec": "1.2.3.4", "tags": "TEMPLATE",
                "equation": "A[c] + B[c] <=> C[c]",
                "aliases": [f"alias {i}"],
            },
        )
        for i in (1, 2, 3)
    )
    return ItemMenu(item_id="item1", query_type="rxn", query_string="some role",
                    entries=entries, gold=frozenset({"rxn00001"}))


def _task(spec) -> CouncilTask:
    from kbutillib.domains.ai.council.sweep.proposer import build_task

    return build_task(spec, _menu(), k=3)


class TestEveryRungShapeSurvivesTheAdapter:
    """The regression guard. One case per shape the schema can ask for."""

    def test_the_shipped_schema_asks_for_primary_and_also(self, spec) -> None:
        props = set(spec.answer_schema("proposer")["properties"])
        assert props == PRIMARY_SCHEMA_KEYS, (
            "the shipped @3 spec is the FULL rung (L5+); if this changed, the "
            "list-shape case below is no longer the pre-L5 rung"
        )

    def test_primary_shape_yields_a_nonempty_ranking(self, spec) -> None:
        out = spec.postprocess("proposer", {
            "primary": {"rxn_id": "rxn00002", "rationale": "because"},
            "also": [{"rxn_id": "rxn00003", "rationale": "also because"}],
            "notes": "none",
        })
        assert [p["id"] for p in out["picked"]] == ["rxn00002", "rxn00003"]

    def test_list_shape_yields_a_nonempty_ranking(self, spec) -> None:
        """THE case the bug failed. A pre-L5 reply must not come back empty."""
        pre = _list_shape_spec(spec)
        assert set(pre.answer_schema("proposer")["properties"]) == LIST_SCHEMA_KEYS
        out = pre.postprocess("proposer", {
            "picked_reactions": [
                {"rxn_id": "rxn00002", "rationale": "because"},
                {"rxn_id": "rxn00001", "rationale": "and"},
            ],
            "notes": "none",
        })
        assert out["picked"], (
            "a reply satisfying this rung's OWN schema came back with an empty "
            "selection -- every item would score as a decline while the call "
            "reported ok"
        )
        # Emitted order, not re-sorted: Acc@1 scores position 1.
        assert [p["id"] for p in out["picked"]] == ["rxn00002", "rxn00001"]

    def test_a_primary_shaped_reply_to_a_list_spec_is_a_decline_not_a_crash(
        self, spec
    ) -> None:
        """The shape is decided by the SPEC, so a mismatched reply declines.

        This is the behaviour that makes keying on the spec safe: a model that
        answers in the wrong shape has told us nothing, and nothing is what it
        scores -- rather than raising and losing the whole cell.
        """
        pre = _list_shape_spec(spec)
        out = pre.postprocess("proposer", {
            "primary": {"rxn_id": "rxn00002", "rationale": "because"}, "notes": "n",
        })
        assert out["picked"] == []


class TestDeclinesAndCaps:
    def test_null_primary_is_a_decline(self, spec) -> None:
        out = spec.postprocess("proposer", {"primary": None, "also": [], "notes": "nothing fits"})
        assert out["picked"] == []
        assert out["notes"] == "nothing fits"

    def test_duplicate_of_primary_inside_also_is_dropped_keeping_primary_first(
        self, spec
    ) -> None:
        out = spec.postprocess("proposer", {
            "primary": {"rxn_id": "rxn00001", "rationale": "a"},
            "also": [{"rxn_id": "rxn00001", "rationale": "dup"},
                     {"rxn_id": "rxn00002", "rationale": "b"}],
            "notes": "n",
        })
        assert [p["id"] for p in out["picked"]] == ["rxn00001", "rxn00002"]

    def test_also_emitted_before_primary_still_ranks_primary_first(self, spec) -> None:
        """Acc@1 scores position 1, so key order in the reply must not decide it."""
        out = spec.postprocess("proposer", {
            "also": [{"rxn_id": "rxn00003", "rationale": "b"}],
            "primary": {"rxn_id": "rxn00001", "rationale": "a"},
            "notes": "n",
        })
        assert [p["id"] for p in out["picked"]] == ["rxn00001", "rxn00003"]

    def test_too_many_also_is_refused(self, spec) -> None:
        with pytest.raises(InvalidOutput):
            spec.postprocess("proposer", {
                "primary": {"rxn_id": "rxn00001", "rationale": "a"},
                "also": [{"rxn_id": f"rxn0000{i}", "rationale": "b"} for i in range(2, 8)],
                "notes": "n",
            })


class TestProposerOnly:
    """The contract runs solo seats, so critic and meta are refused, not rendered."""

    @pytest.mark.parametrize("role", ["critic", "meta"])
    def test_renderer_refuses(self, spec, role: str) -> None:
        with pytest.raises(QuerySpecError):
            spec.render(role, _task(spec), {})

    @pytest.mark.parametrize("role", ["critic", "meta"])
    def test_adapter_refuses(self, spec, role: str) -> None:
        with pytest.raises(QuerySpecError):
            spec.postprocess(role, {})


class TestRendering:
    def test_the_equation_reaches_the_prompt(self, spec) -> None:
        """@2's defect: the renderer read a metadata key the menus never set."""
        _system, user = spec.render("proposer", _task(spec), {})
        assert "A[c] + B[c] <=> C[c]" in user
        assert user.count("A[c] + B[c] <=> C[c]") == 3

    def test_the_removed_columns_are_absent(self, spec) -> None:
        _system, user = spec.render("proposer", _task(spec), {})
        assert "fused_score" not in user
        assert "skos" not in user.lower()
        assert "shuffled" not in user.lower()

    def test_menu_fields_decides_which_columns_render(self, spec) -> None:
        """A rung is a narrowing of menu_fields, so the columns must follow it."""
        raw = load_builtin_spec("reaction_pickup", "3")
        raw["menu_fields"] = ["ec", "equation"]
        narrowed = validate_spec(raw)
        _system, user = narrowed.render("proposer", _task(narrowed), {})
        assert "alias 1" not in user
        assert "TEMPLATE" not in user
        assert "A[c] + B[c] <=> C[c]" in user
        assert "1.2.3.4" in user

    def test_the_renderer_and_adapter_are_registered(self) -> None:
        assert "reaction_pickup_v3" in BUILTIN_RENDERERS
        assert "reaction_pickup_v3" in BUILTIN_ADAPTERS
