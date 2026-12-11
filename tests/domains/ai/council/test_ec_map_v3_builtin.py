"""``ec_map@3``: the closed menu of ``@2`` PLUS selectable partial-EC roll-ups.

Modelled on ``test_ec_map_v2_builtin.py``.  @2's module pins that a partial
CANNOT be selected; this one pins that it CAN, and that the thing which makes it
possible is the roll-up being a real menu entry rather than any prompt wording.

Strict-mode servability is NOT asserted here -- ``test_builtin_strict_schema``
walks :data:`BUILTIN_QUERY_TYPES` and matches its exception table exactly, so
@3 being strict-clean is already a registry-wide assertion.

What IS here:

* @3 renders the menu in THREE sections and @2's renderer is untouched by the
  change that made that possible;
* a roll-up pick SURVIVES ``tally`` under @3 and is DROPPED under @2, with the
  same menu-shaped answer -- the two halves of the capability difference;
* roll-up lines carry no rank, no score and no reaction, and carry a coverage
  count instead;
* the adapter drops BOTH research fields (``menu_gap``, ``rollup_misuse``);
* the incoherent leaf+roll-up pair the engine cannot detect is pinned as a
  known hole, with the post-hoc rule that catches it.

Nothing here makes a network call, spends a token, reads ExPASy data or touches
a live store.
"""

from __future__ import annotations

import pytest
from jsonschema import Draft202012Validator

from kbutillib.domains.ai.council.engine.decide import SettledCall, tally
from kbutillib.domains.ai.council.queries.builtin import (
    load_builtin_spec,
    resolve_renderer,
)
from kbutillib.domains.ai.council.queries.builtin.renderers import (
    EC_NO_ROLLUPS,
    EC_ROLLUP_KINDS,
    ec_candidate_block,
    ec_is_rollup,
    ec_rollup_block,
)
from kbutillib.domains.ai.council.queries.errors import QuerySpecError
from kbutillib.domains.ai.council.queries.registry import validate_spec
from kbutillib.domains.ai.council.types import CouncilTask, MenuEntry

from .engine_support import make_roster

ANNOTATION = "S-(hydroxymethyl)glutathione dehydrogenase (EC 1.1.1.284)"
SOURCE = "clearinghouse.function_content"

#: Three real leaves and the two roll-up depths they generate, shaped exactly as
#: ``build_ec_menus_v3.py`` writes them.  The sub-subclass labels are QUALIFIED
#: by their parent's -- ENZYME's bare headings are not unique, and 1.1.1.- and
#: 1.8.1.- genuinely share the heading "With NAD(+) or NADP(+) as acceptor".
LEAVES = [
    MenuEntry(
        id="4.4.1.22",
        label="S-(hydroxymethyl)glutathione synthase",
        description="S-(hydroxymethyl)glutathione = glutathione + formaldehyde",
        rank=1,
        score=2417.795,
        metadata={"origin": "bm25", "kind": "leaf"},
    ),
    MenuEntry(
        id="1.1.1.284",
        label="S-(hydroxymethyl)glutathione dehydrogenase",
        description=(
            "S-(hydroxymethyl)glutathione + NAD(P)+ = S-formylglutathione "
            "+ NAD(P)H + H+"
        ),
        rank=2,
        score=2273.609,
        metadata={"origin": "bm25", "kind": "leaf"},
    ),
    MenuEntry(
        id="1.8.1.7",
        label="glutathione-disulfide reductase",
        description="2 glutathione + NADP+ = glutathione disulfide + NADPH + H+",
        rank=3,
        score=1085.370,
        metadata={"origin": "bm25", "kind": "leaf"},
    ),
]

ROLLUPS = [
    MenuEntry(
        id="1.1.1.-",
        label="Acting on the CH-OH group of donors / With NAD(+) or NADP(+) as acceptor",
        metadata={"kind": "rollup3", "covers_n_leaves": 1, "heading_resolved": True},
    ),
    MenuEntry(
        id="1.8.1.-",
        label="Acting on a sulfur group of donors / With NAD(+) or NADP(+) as acceptor",
        metadata={"kind": "rollup3", "covers_n_leaves": 1, "heading_resolved": True},
    ),
    MenuEntry(
        id="4.4.1.-",
        label="Carbon-sulfur lyases",
        metadata={"kind": "rollup3", "covers_n_leaves": 1, "heading_resolved": True},
    ),
    MenuEntry(
        id="1.1.-.-",
        label="Acting on the CH-OH group of donors",
        metadata={"kind": "rollup2", "covers_n_leaves": 1, "heading_resolved": True},
    ),
    MenuEntry(
        id="1.8.-.-",
        label="Acting on a sulfur group of donors",
        metadata={"kind": "rollup2", "covers_n_leaves": 1, "heading_resolved": True},
    ),
    MenuEntry(
        id="4.4.-.-",
        label="Carbon-sulfur lyases",
        metadata={"kind": "rollup2", "covers_n_leaves": 1, "heading_resolved": True},
    ),
]

MENU = LEAVES + ROLLUPS

BALLOTS = [
    {
        "seat": "proposer_1",
        "status": "ok",
        "picks": [
            {
                "id": "1.1.1.-",
                "confidence": "high",
                "why": "the string pins the acceptor but not the alcohol",
            }
        ],
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
        "error": None,
    }
]

CRITIC = {
    "verdict": "consistent",
    "reason": "the sub-subclass is settled; the serial number is not",
    "overpicked": [],
    "missed": [],
    "contentless_input": False,
    "menu_gap": False,
    "rollup_misuse": False,
}


@pytest.fixture()
def spec():
    return validate_spec(load_builtin_spec("ec_map", "3"))


@pytest.fixture()
def spec_v2():
    return validate_spec(load_builtin_spec("ec_map", "2"))


@pytest.fixture()
def task():
    return CouncilTask(
        item_id="011bf2514b2f",
        evidence={"description": ANNOTATION, "source": SOURCE},
        menu=MENU,
    )


def context_for(role: str) -> dict:
    return {
        "proposer": {},
        "critic": {"votes": {"1.1.1.-": 1}, "ballots": BALLOTS},
        "meta": {"votes": {"1.1.1.-": 1}, "ballots": BALLOTS, "critic": CRITIC},
    }[role]


# ---------------------------------------------------------------------------
# Identity, and that @2 is untouched
# ---------------------------------------------------------------------------


def test_the_three_arms_share_one_id_space_and_one_evidence_shape(spec, spec_v2):
    v1 = validate_spec(load_builtin_spec("ec_map", "1"))
    assert spec.renderer == "ec_map_v3@1"
    assert spec.adapter == "ec_map_v3@1"
    for other in (spec_v2, v1):
        assert spec.id_field == other.id_field == "ec"
        assert spec.entity_field == other.entity_field == "description"
        assert spec.evidence_fields == other.evidence_fields
    # @3 is closed-menu like @2, not open-answer like @1.
    assert spec.open_answer is False
    assert spec_v2.open_answer is False
    assert v1.open_answer is True
    # The answer PATTERN is identical across all three, which is what makes the
    # three arms comparable without translating ids.
    pattern = spec.answer_schema("proposer")["properties"]["picked"]["items"][
        "properties"
    ]["ec"]["pattern"]
    for other in (spec_v2, v1):
        assert (
            other.answer_schema("proposer")["properties"]["picked"]["items"][
                "properties"
            ]["ec"]["pattern"]
            == pattern
        )


def test_at_two_renders_identically_whether_or_not_rollups_exist(spec_v2):
    """@2 has a pilot running against its exact bytes; @3 must not have moved it.

    ``skip_rollups`` defaults FALSE precisely so @2's three render calls are
    unchanged. @2's menus carry no roll-up entry, so both settings must produce
    the same block -- if they ever diverge, @2's prompt_hash has moved and its
    pilot is no longer comparable with anything.
    """
    v2_menu = LEAVES  # a @2 menu: leaves only
    assert ec_candidate_block(v2_menu) == ec_candidate_block(
        v2_menu, skip_rollups=True
    )
    task = CouncilTask(
        item_id="x", evidence={"description": ANNOTATION, "source": SOURCE}, menu=v2_menu
    )
    _, user = spec_v2.render("proposer", task, {})
    assert "1.1.1.-" not in user
    assert "ROLL-UP" not in user.upper()


# ---------------------------------------------------------------------------
# The three sections
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["proposer", "critic", "meta"])
def test_every_role_is_offered_leaves_and_both_rollup_depths(spec, task, role):
    system, user = spec.render(role, task, context_for(role))
    assert system.strip()
    assert ANNOTATION in user
    for entry in MENU:
        assert entry.id in user
    assert "SUB-SUBCLASS ROLL-UPS" in user
    assert "SUBCLASS ROLL-UPS" in user
    # The leaves keep their chemistry for every role, as in @2.
    assert "NAD(P)+ = S-formylglutathione" in user


def test_a_rollup_line_has_no_rank_no_score_and_a_coverage_count(spec, task):
    block = ec_rollup_block(MENU, "rollup3")
    assert block.splitlines() == [
        "  1.1.1.- | Acting on the CH-OH group of donors / With NAD(+) or NADP(+) as acceptor | 1 candidate above",
        "  1.8.1.- | Acting on a sulfur group of donors / With NAD(+) or NADP(+) as acceptor | 1 candidate above",
        "  4.4.1.- | Carbon-sulfur lyases | 1 candidate above",
    ]
    # No reaction, because a roll-up has none and synthesising one would be
    # fabricated chemistry in the column the prompts call primary evidence.
    assert "=" not in block
    # Singular/plural, because "1 candidates" reads as a bug in the menu.
    many = ec_rollup_block(
        [
            MenuEntry(
                id="1.1.1.-",
                label="h",
                metadata={"kind": "rollup3", "covers_n_leaves": 4},
            )
        ],
        "rollup3",
    )
    assert many == "  1.1.1.- | h | 4 candidates above"


def test_the_leaf_block_excludes_rollups_for_every_role(spec, task):
    for role in ("proposer", "critic", "meta"):
        _, user = spec.render(role, task, context_for(role))
        leaf_section = user.split("ROLL-UPS")[0]
        for rollup in ROLLUPS:
            assert rollup.id not in leaf_section


def test_the_critic_sees_the_reaction_but_not_the_retrieval_score(spec, task):
    _, proposer_user = spec.render("proposer", task, {})
    _, critic_user = spec.render("critic", task, context_for("critic"))
    assert "2417.795" in proposer_user
    assert "2417" not in critic_user
    assert "NAD(P)+ = S-formylglutathione" in critic_user


def test_an_empty_rollup_list_says_so_rather_than_rendering_blank(spec):
    """A delimited blank block reads as "this section is broken"."""
    assert ec_rollup_block(LEAVES, "rollup3") == EC_NO_ROLLUPS
    assert ec_rollup_block([], "rollup2") == EC_NO_ROLLUPS
    task = CouncilTask(
        item_id="x",
        evidence={"description": ANNOTATION, "source": SOURCE},
        menu=LEAVES,
    )
    _, user = spec.render("proposer", task, {})
    assert EC_NO_ROLLUPS.strip() in user


def test_rollup_kinds_are_the_two_the_renderer_knows(spec, task):
    assert EC_ROLLUP_KINDS == ("rollup3", "rollup2")
    with pytest.raises(QuerySpecError, match="unknown roll-up kind"):
        ec_rollup_block(MENU, "rollup1")
    # A missing `kind` is a LEAF, which is what keeps @2's menus renderable.
    assert not ec_is_rollup(MenuEntry(id="1.1.1.1", label="x"))
    assert ec_is_rollup(ROLLUPS[0])


def test_no_class_level_rollup_is_offered(spec, task):
    """``1.-.-.-`` is "Oxidoreductases", which is not an answer about a protein.

    Deliberately absent, so a seat has no always-defensible place to retreat to.
    """
    _, user = spec.render("proposer", task, {})
    for class_rollup in ("1.-.-.-", "2.-.-.-", "4.-.-.-", "7.-.-.-"):
        assert class_rollup not in user


def test_the_renderer_refuses_an_unknown_role(spec, task):
    with pytest.raises(QuerySpecError, match="cannot render role"):
        resolve_renderer("ec_map_v3@1")(spec, "nonesuch", task, {})


# ---------------------------------------------------------------------------
# The capability @3 adds, pinned from both sides
# ---------------------------------------------------------------------------


def _proposer_calls(spec, roster, picks):
    answer = {
        "picked": picks,
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
    }
    return [
        SettledCall(
            role="proposer",
            seat_name=seat.seat_name,
            status="ok",
            parsed=spec.postprocess("proposer", answer),
        )
        for seat in roster.proposers
    ]


def test_a_rollup_pick_survives_under_at_three_and_is_dropped_under_at_two(
    spec, spec_v2, task
):
    """The whole of @3, in one test, against the arm it replaces.

    ``engine/decide.py::tally`` keeps a pick only when its id is LITERALLY in
    ``menu_ids``. That is why @3 could not be a prompt change: the ONLY thing
    that makes "1.1.1.-" answerable is its being an entry. The same answer is
    run through the same function against a @3 menu and a @2 menu, so what is
    being tested is the MENU and not the wording.
    """
    roster = make_roster(2)
    picks = [{"ec": "1.1.1.-", "confidence": "high", "why": "sub-subclass only"}]

    ballots, votes, errors, _u = tally(
        task, roster, _proposer_calls(spec, roster, picks), open_answer=False
    )
    assert [p.id for p in ballots[0].picks] == ["1.1.1.-"]
    assert votes == {"1.1.1.-": 2}
    assert errors == []

    leaves_only = task.model_copy(update={"menu": LEAVES})
    ballots, votes, errors, _u = tally(
        leaves_only, roster, _proposer_calls(spec_v2, roster, picks), open_answer=False
    )
    assert [p.id for p in ballots[0].picks] == []
    assert votes == {}
    assert [e["kind"] for e in errors] == ["off_menu", "off_menu"]
    assert "1.1.1.-" in errors[0]["message"]


def test_an_off_menu_partial_is_still_dropped_under_at_three(spec, task):
    """@3 widened the menu, it did not stop checking membership.

    ``1.1.3.-`` is a well-formed sub-subclass that no leaf on this menu sits
    under, so it is NOT offered and must not be answerable.
    """
    roster = make_roster(2)
    calls = _proposer_calls(
        spec, roster, [{"ec": "1.1.3.-", "confidence": "high", "why": "guessed"}]
    )
    ballots, votes, errors, _u = tally(task, roster, calls, open_answer=False)
    assert [p.id for p in ballots[0].picks] == []
    assert votes == {}
    assert {e["kind"] for e in errors} == {"off_menu"}


def test_a_leaf_plus_its_own_rollup_is_NOT_caught_by_the_engine(spec, task):
    """The one known hole, pinned so nobody assumes it is handled.

    Every @3 prompt forbids picking a leaf and a roll-up that covers it, and the
    critic is asked to flag it -- but ``tally`` checks menu MEMBERSHIP and has no
    notion of EC prefixes, so the incoherent pair survives to the verdict. It has
    to be swept POST HOC, by the rule asserted at the bottom of this test.

    If this ever starts failing because the pair was filtered, the engine grew
    prefix awareness and the post-hoc sweep is redundant -- a good change, but
    one that would also affect @2's running pilot, which is why it was not made
    here.
    """
    roster = make_roster(2)
    calls = _proposer_calls(
        spec,
        roster,
        [
            {"ec": "1.1.1.284", "confidence": "high", "why": "the string names it"},
            {"ec": "1.1.1.-", "confidence": "medium", "why": "safety net"},
        ],
    )
    ballots, votes, errors, _u = tally(task, roster, calls, open_answer=False)
    assert [p.id for p in ballots[0].picks] == ["1.1.1.284", "1.1.1.-"]
    assert votes == {"1.1.1.284": 2, "1.1.1.-": 2}
    assert errors == []  # nothing complained

    # The post-hoc rule: an id is redundant iff another id is a strict
    # dashed-prefix generalisation of it.
    def incoherent(ids):
        def covers(broad, narrow):
            if broad == narrow:
                return False
            b, n = broad.split("."), narrow.split(".")
            return all(x == "-" or x == y for x, y in zip(b, n)) and "-" in b
        return sorted({b for b in ids for n in ids if covers(b, n)})

    assert incoherent(list(votes)) == ["1.1.1.-"]
    assert incoherent(["1.1.1.284", "1.8.1.-"]) == []
    assert incoherent(["1.1.1.284", "1.1.-.-", "1.1.1.-"]) == ["1.1.-.-", "1.1.1.-"]


# ---------------------------------------------------------------------------
# Schemas and the adapter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ec", ["1.1.1.284", "1.1.1.-", "1.1.-.-", "7.5.2.-", "1.1.1.n5", "1.14.13.237"]
)
def test_the_pattern_accepts_leaves_and_both_rollup_depths(spec, ec):
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [{"ec": ec, "confidence": "high", "why": "x"}],
            "overall_confidence": "high",
            "no_functional_content": False,
            "notes": "none",
        }
    )


@pytest.mark.parametrize("ec", ["1.1.1", "0.1.1.1", "8.1.1.1", "", "-.-.-.-"])
def test_the_pattern_rejects_the_malformed(spec, ec):
    with pytest.raises(Exception):
        Draft202012Validator(spec.answer_schema("proposer")).validate(
            {
                "picked": [{"ec": ec, "confidence": "high", "why": "x"}],
                "overall_confidence": "high",
                "no_functional_content": False,
                "notes": "none",
            }
        )


def test_a_decline_is_still_a_valid_answer(spec):
    """A roll-up is not a licence to answer: a non-enzyme has no EC at any level."""
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [],
            "overall_confidence": "high",
            "no_functional_content": True,
            "notes": "hypothetical protein; no catalytic activity named",
        }
    )


def test_no_role_schema_declares_schema(spec):
    for role in ("proposer", "critic", "meta"):
        assert "$schema" not in spec.answer_schema(role)


def test_the_critic_must_answer_both_research_fields(spec):
    schema = spec.answer_schema("critic")
    for field in ("menu_gap", "rollup_misuse"):
        assert field in schema["required"]
        assert schema["properties"][field] == {"type": "boolean"}
    for omit in ("menu_gap", "rollup_misuse"):
        with pytest.raises(Exception):
            Draft202012Validator(schema).validate(
                {k: v for k, v in CRITIC.items() if k != omit}
            )


def test_the_adapter_renames_ids_and_drops_both_research_fields(spec):
    out = spec.postprocess(
        "proposer",
        {
            "picked": [{"ec": "1.1.1.-", "confidence": "high", "why": "settled"}],
            "overall_confidence": "high",
            "no_functional_content": False,
            "notes": "none",
        },
    )
    assert out["picked"] == [{"id": "1.1.1.-", "confidence": "high", "why": "settled"}]

    out = spec.postprocess(
        "meta",
        {
            "final_ecs": ["1.1.1.-"],
            "final_confidence": "high",
            "no_functional_content": False,
            "reasoning": "x",
        },
    )
    assert out["final_ids"] == ["1.1.1.-"]

    out = spec.postprocess("critic", CRITIC)
    assert set(out) == {
        "verdict",
        "reason",
        "overpicked",
        "missed",
        "contentless_input",
    }


def test_the_three_pick_cap_is_a_prompt_instruction_not_validation(spec, task):
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [
                {"ec": e, "confidence": "low", "why": "x"}
                for e in ("1.1.1.1", "1.1.1.2", "1.1.1.3", "1.1.1.4")
            ],
            "overall_confidence": "low",
            "no_functional_content": False,
            "notes": "none",
        }
    )
    _, user = spec.render("proposer", task, {})
    assert "AT MOST 3" in user
