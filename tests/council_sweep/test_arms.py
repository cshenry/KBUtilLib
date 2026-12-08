"""Each arm must vary exactly ONE factor, and the transforms must be faithful."""

from __future__ import annotations

import pytest

from kbutillib.domains.ai.council.sweep.arms import (
    ARMS,
    BASE,
    apply_item_transform,
    arm_by_name,
    inject_gold,
    overlay_decline,
    overlay_guideline,
    overlay_ranked,
    reaction_equation_plus_ec,
    restore_ec_in_query,
    strip_definitions,
)
from kbutillib.domains.ai.council.sweep.menus import ItemMenu, MenuEntry


def menu(query_type="ec", gold=("1.1.1.1",), n=50, with_ec=False):
    return ItemMenu(
        item_id="i1", query_type=query_type, query_string="some role",
        entries=tuple(
            MenuEntry(
                id=f"1.1.1.{k}" if query_type == "ec" else f"rxn{k:05d}",
                label=f"label{k}", description=f"def{k}", rank=k, score=1.0 / k,
                metadata={"ec": "1.2.3.4"} if with_ec else {},
            )
            for k in range(1, n + 1)
        ),
        gold=frozenset(gold),
    )


class TestRegistryHygiene:
    def test_arm_names_unique(self):
        names = [a.name for a in ARMS]
        assert len(names) == len(set(names))

    def test_every_arm_declares_one_factor(self):
        # A deviation touching two base keys is not a single-factor arm.
        for a in ARMS:
            keys = set(a.deviation)
            assert len(keys) <= 1, f"{a.name} varies {sorted(keys)}"

    def test_base_arm_has_no_deviation(self):
        assert arm_by_name("base").deviation == {}

    def test_deviation_keys_exist_in_base_or_are_declared_extras(self):
        extra = {"aggregation"}  # F5 is not a BASE knob; it replaces the meta
        for a in ARMS:
            for k in a.deviation:
                assert k in BASE or k in extra, f"{a.name}: {k} unknown"

    def test_unknown_arm_raises_with_the_list(self):
        with pytest.raises(KeyError, match="no arm"):
            arm_by_name("nope")


class TestMenuSizeArms:
    def test_sizes_are_exact_truncations_so_they_nest(self):
        m = menu()
        m10 = apply_item_transform(arm_by_name("menu-10"), m)
        m25 = apply_item_transform(arm_by_name("base"), m)
        m50 = apply_item_transform(arm_by_name("menu-50"), m)
        assert [e.id for e in m10.entries] == [e.id for e in m25.entries][:10]
        assert [e.id for e in m25.entries] == [e.id for e in m50.entries][:25]

    def test_menu_none_yields_no_entries(self):
        m = apply_item_transform(arm_by_name("menu-none"), menu())
        assert m.entries == ()


class TestOracleArm:
    def test_missing_gold_is_appended_not_promoted(self):
        # Gold absent from the top 25.
        m = menu(gold=("1.1.1.40",))
        out = inject_gold(m, 25)
        assert len(out.entries) == 26
        assert out.entries[-1].id == "1.1.1.40"
        assert out.entries[-1].metadata["origin"] == "oracle"
        # Putting it first would measure position bias, not selection.
        assert out.entries[0].id == "1.1.1.1"

    def test_gold_already_present_is_left_alone(self):
        out = inject_gold(menu(gold=("1.1.1.3",)), 25)
        assert len(out.entries) == 25
        assert all(e.metadata.get("origin") != "oracle" for e in out.entries)

    def test_oracle_makes_gold_reachable_by_construction(self):
        m = menu(gold=("1.1.1.44",))
        assert not m.gold_on_menu(25)
        assert inject_gold(m, 25).gold_on_menu(26)

    def test_multi_gold_all_injected(self):
        m = menu(gold=("1.1.1.40", "1.1.1.41"))
        out = inject_gold(m, 10)
        assert out.gold <= {e.id for e in out.entries}


class TestEntryFormatArms:
    def test_label_only_drops_definitions_and_keeps_ids(self):
        out = strip_definitions(menu(), 25)
        assert all(e.description is None for e in out.entries)
        assert [e.id for e in out.entries] == [f"1.1.1.{k}" for k in range(1, 26)]

    def test_reaction_equation_plus_ec_appends_ec(self):
        out = reaction_equation_plus_ec(menu("rxn", ("rxn00001",), with_ec=True), 5)
        assert all("[EC 1.2.3.4]" in (e.description or "") for e in out.entries)

    def test_entry_with_no_ec_is_unchanged(self):
        out = reaction_equation_plus_ec(menu("rxn", ("rxn00001",), with_ec=False), 5)
        assert all("[EC" not in (e.description or "") for e in out.entries)


class TestEcLeakArm:
    def test_restores_the_ec_into_the_query_string(self):
        out = restore_ec_in_query(menu(gold=("4.1.1.81",)), 25)
        assert out.query_string.endswith("(EC 4.1.1.81)")
        assert "some role" in out.query_string

    def test_is_a_no_op_for_other_query_types(self):
        m = menu("rxn", ("rxn00001",))
        out = restore_ec_in_query(m, 25)
        assert out.query_string == m.query_string

    def test_only_declared_for_ec(self):
        assert arm_by_name("ec-left-in").query_types == ("ec",)


class TestSpecOverlays:
    def _spec(self):
        return {
            "roles": {
                "proposer": {
                    "system": "BASE SYS",
                    "schema": {
                        "properties": {"picked": {"type": "array", "maxItems": 10}}
                    },
                },
                "critic": {"system": "CRITIC SYS"},
            }
        }

    def test_decline_appends_and_does_not_replace(self):
        out = overlay_decline(self._spec(), "strict")
        assert out["roles"]["proposer"]["system"].startswith("BASE SYS")
        assert "STRICT" in out["roles"]["proposer"]["system"]

    def test_decline_reaches_every_role(self):
        out = overlay_decline(self._spec(), "forced")
        assert "FORCED" in out["roles"]["critic"]["system"]

    def test_unknown_decline_level_refused(self):
        with pytest.raises(ValueError, match="unknown decline level"):
            overlay_decline(self._spec(), "whatever")

    def test_overlays_do_not_mutate_the_input(self):
        s = self._spec()
        overlay_decline(s, "strict")
        overlay_guideline(s)
        overlay_ranked(s)
        assert s["roles"]["proposer"]["system"] == "BASE SYS"
        assert s["roles"]["proposer"]["schema"]["properties"]["picked"]["maxItems"] == 10

    def test_ranked_changes_the_schema_as_well_as_the_words(self):
        # Asking for a ranked list while the schema caps the array at 1 yields a
        # schema-clean answer that silently discards the ranking.
        out = overlay_ranked(self._spec(), 5)
        assert out["roles"]["proposer"]["schema"]["properties"]["picked"]["maxItems"] == 5
        assert "RANKED" in out["roles"]["proposer"]["system"]

    def test_guideline_names_the_known_failure_classes(self):
        out = overlay_guideline(self._spec())
        sysmsg = out["roles"]["proposer"]["system"].lower()
        assert "subunit" in sysmsg and "transporter" in sysmsg
