"""Each arm must vary exactly ONE factor, and the transforms must be faithful."""

from __future__ import annotations

import pytest

from kbutillib.domains.ai.council.sweep.arms import (
    ARMS,
    BASE,
    apply_item_transform,
    arm_by_name,
    OracleUnavailable,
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
    """The oracle entry must be INDISTINGUISHABLE, not merely present.

    The first implementation appended
    ``MenuEntry(id=gold, label="(gold, injected)", description=None)`` and the
    arm measured NOTHING: three models picked the injected entry 0 times across
    273 items. The old test asserted the ID was on the menu, which was true and
    passes under both hypotheses -- it could not distinguish "the answer is
    available" from "the answer is available but unpickable". These tests assert
    pickability instead.
    """

    LOOKUP = {
        "rxn00134": {"id": "rxn00134", "name": "ATP:adenosine 5'-phosphotransferase",
                     "equation": "(1) cpd00002[0] + (1) cpd00182[0] => (1) cpd00008[0]"},
        "rxn99999": {"id": "rxn99999", "name": "test reaction",
                     "equation": "(1) cpd00001[0] => (1) cpd00009[0]"},
    }

    def _rxn_menu(self, gold, n=25, item_id="i1"):
        return ItemMenu(
            item_id=item_id, query_type="rxn", query_string="some role",
            entries=tuple(
                MenuEntry(id=f"rxn{k:05d}", label=f"real name {k}",
                          description=f"(1) A[c] => (1) B{k}[c]", rank=k,
                          score=0.333, metadata={"skos": "relatedMatch"})
                for k in range(1, n + 1)
            ),
            gold=frozenset(gold),
        )

    def test_injected_label_is_the_real_name_not_a_placeholder(self):
        out = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        inj = [e for e in out.entries if e.id == "rxn00134"][0]
        assert inj.label == "ATP:adenosine 5'-phosphotransferase"
        for banned in ("inject", "gold", "oracle", "placeholder"):
            assert banned not in inj.label.lower()

    def test_injected_entry_carries_an_equation(self):
        out = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        inj = [e for e in out.entries if e.id == "rxn00134"][0]
        assert inj.description and "=>" in inj.description

    def test_injected_score_is_inside_the_menus_own_range(self):
        # 0.000 against a populated distribution is a tell on its own.
        out = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        inj = [e for e in out.entries if e.id == "rxn00134"][0]
        others = [e.score for e in out.entries if e.id != "rxn00134"]
        assert min(others) <= inj.score <= max(others)

    def test_injected_entry_matches_its_neighbours_match_vocabulary(self):
        out = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        inj = [e for e in out.entries if e.id == "rxn00134"][0]
        assert inj.metadata.get("skos") == "relatedMatch"

    def test_blank_neighbour_vocabulary_is_mirrored_as_blank(self):
        """v2 menus leave skos blank on every entry; the injection must too.

        Dropping blanks and defaulting to "relatedMatch" made the injected row
        render "| relatedMatch |" among blanks -- identifiable, which is the
        defect that invalidated the original placeholder. 0 of 121 injected v2
        entries matched their neighbours before the fix.
        """
        m = ItemMenu(
            item_id="i1", query_type="rxn", query_string="r",
            entries=tuple(
                MenuEntry(id=f"rxn{k:05d}", label=f"n{k}", description="(1) A[c] => (1) B[c]",
                          rank=k, score=0.5, metadata={"skos": ""})
                for k in range(1, 26)
            ),
            gold=frozenset({"rxn00134"}),
        )
        out = inject_gold(m, 25, lookup=self.LOOKUP)
        inj = [e for e in out.entries if e.id == "rxn00134"][0]
        assert inj.metadata.get("skos") == ""

    def test_injection_is_not_always_last(self):
        # Always-last is as strong a tell as always-first.
        positions = set()
        for n in range(12):
            m = self._rxn_menu(["rxn00134"], item_id=f"item{n}")
            out = inject_gold(m, 25, lookup=self.LOOKUP)
            inj = [e for e in out.entries if e.id == "rxn00134"][0]
            positions.add(inj.rank)
        assert len(positions) > 1, f"injection rank never varied: {positions}"
        assert positions != {26}, "injection is always last"

    def test_ranks_are_renumbered_contiguously_after_insertion(self):
        out = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        assert [e.rank for e in out.entries] == list(range(1, len(out.entries) + 1))

    def test_injection_is_deterministic(self):
        a = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        b = inject_gold(self._rxn_menu(["rxn00134"]), 25, lookup=self.LOOKUP)
        assert [e.id for e in a.entries] == [e.id for e in b.entries]

    def test_gold_already_present_is_left_alone(self):
        out = inject_gold(self._rxn_menu(["rxn00003"]), 25, lookup=self.LOOKUP)
        assert len(out.entries) == 25
        assert all((e.metadata or {}).get("origin") != "oracle" for e in out.entries)

    def test_oracle_makes_gold_reachable(self):
        m = self._rxn_menu(["rxn00134"])
        assert not m.gold_on_menu(25)
        assert inject_gold(m, 25, lookup=self.LOOKUP).gold_on_menu()

    def test_multi_gold_all_injected(self):
        m = self._rxn_menu(["rxn00134", "rxn99999"])
        out = inject_gold(m, 25, lookup=self.LOOKUP)
        assert out.gold <= {e.id for e in out.entries}

    def test_unresolvable_gold_is_refused_not_placeheld(self):
        # 15 of 549 gold reaction ids have no lookup row. Those items must be
        # EXCLUDED from the arm; a placeholder is the bug this class records.
        m = self._rxn_menu(["sul00003"])
        with pytest.raises(OracleUnavailable, match="absent from the reaction lookup"):
            inject_gold(m, 25, lookup=self.LOOKUP)

    def test_non_reaction_query_types_are_refused_rather_than_faked(self):
        m = ItemMenu(item_id="i1", query_type="ec", query_string="r",
                     entries=(MenuEntry(id="1.1.1.1", label="x", description="d",
                                        rank=1, score=1.0),),
                     gold=frozenset({"9.9.9.9"}))
        with pytest.raises(OracleUnavailable, match="not built"):
            inject_gold(m, 25, lookup=self.LOOKUP)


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


class TestBuilderQueryTypeMapping:
    """A retriever variant is not a new query type.

    The first v2 reaction build reported recall 0.000 at every k with zero
    empty menus, because the BUILDER key "rxn_v2" was used as the gold key and
    GoldItem.gold is keyed "rxn". Reporting that would have been a wrong
    conclusion about someone else's retriever.
    """

    def test_builder_keys_map_to_semantic_types(self):
        from kbutillib.domains.ai.council.sweep.menus import BUILDER_QUERY_TYPE

        assert BUILDER_QUERY_TYPE["rxn_v2"] == "rxn"
        assert BUILDER_QUERY_TYPE["rxn"] == "rxn"
        assert set(BUILDER_QUERY_TYPE.values()) <= {"ec", "go", "rxn"}

    def test_gold_resolves_through_the_mapping(self):
        from kbutillib.domains.ai.council.sweep import gold as goldmod
        from kbutillib.domains.ai.council.sweep.menus import BUILDER_QUERY_TYPE

        item = goldmod.sweep_items("rxn")[0]
        assert item.gold_for(BUILDER_QUERY_TYPE["rxn_v2"]), "gold must attach for rxn_v2"

    def test_all_empty_gold_is_refused(self):
        import pytest

        from kbutillib.domains.ai.council.sweep.menus import (
            ItemMenu,
            MenuEntry,
            assert_gold_attached,
        )

        bad = [
            ItemMenu(item_id=f"i{n}", query_type="rxn", query_string="r",
                     entries=(MenuEntry(id="rxn1", label="x", description="d",
                                        rank=1, score=1.0),),
                     gold=frozenset())
            for n in range(3)
        ]
        with pytest.raises(RuntimeError, match="EMPTY gold set"):
            assert_gold_attached(bad)
