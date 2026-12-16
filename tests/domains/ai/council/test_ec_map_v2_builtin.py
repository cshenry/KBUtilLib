"""``ec_map@2``: the CLOSED-MENU sibling of ``ec_map@1``.

Modelled on ``test_ec_map_builtin.py``, and testing the opposite properties:
@1's module asserts that NO candidate block reaches a prompt, this one asserts
that one does, with the chemistry in it.

Strict-mode servability is NOT asserted here -- ``test_builtin_strict_schema``
walks :data:`BUILTIN_QUERY_TYPES`, covers every role of every shipped type, and
matches its exception table EXACTLY, so @2 being strict-clean is already a
registry-wide assertion and adding a second one here would let the two drift.

What IS here is what is specific to @2:

* it does NOT declare ``open_answer``, which is what gives it back the four
  closed-menu behaviours in the engine -- and @1 DOES, so the pair is pinned;
* all three roles render the menu, the proposer and meta with the retrieval
  score and the critic without it, and all three with the REACTION;
* the reaction is cut at ENZYME's ``;;`` separator and never mid-equation;
* a PARTIAL EC validates against the schema but is dropped by the engine's
  closed-menu filter, which is the one capability @2 does not have;
* its adapter is the generic rename and DROPS the critic's ``menu_gap``.

Nothing here makes a network call, spends a token or touches a live store.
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
    EC_REACTION_CHARS,
    ec_candidate_block,
    ec_reaction,
)
from kbutillib.domains.ai.council.queries.errors import QuerySpecError
from kbutillib.domains.ai.council.queries.registry import validate_spec
from kbutillib.domains.ai.council.types import CouncilTask, MenuEntry

from .engine_support import make_roster

ANNOTATION = "S-(hydroxymethyl)glutathione dehydrogenase (EC 1.1.1.284)"
SOURCE = "clearinghouse.function_content"

#: The real top of the real menu for this annotation, and the whole reason @2
#: exists: the retriever puts the WRONG answer first.  4.4.1.22 is a lyase whose
#: name differs from the annotation by one word and outscores the correct
#: 1.1.1.284; the reactions are what tell them apart.
MENU = [
    MenuEntry(
        id="4.4.1.22",
        label="S-(hydroxymethyl)glutathione synthase",
        description="S-(hydroxymethyl)glutathione = glutathione + formaldehyde",
        rank=1,
        score=2417.795,
        metadata={"origin": "bm25"},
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
        metadata={"origin": "bm25"},
    ),
    MenuEntry(
        id="1.1.1.306",
        label="S-(hydroxymethyl)mycothiol dehydrogenase",
        description="S-(hydroxymethyl)mycothiol + NAD+ = S-formylmycothiol + NADH + H+",
        rank=3,
        score=1313.348,
        metadata={"origin": "bm25"},
    ),
]

BALLOTS = [
    {
        "seat": "proposer_1",
        "status": "ok",
        "picks": [
            {
                "id": "1.1.1.284",
                "confidence": "high",
                "why": "the reaction consumes NAD(P)+ as a dehydrogenase must",
            }
        ],
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
        "error": None,
    }
]

CRITIC = {
    "verdict": "inconsistent",
    "reason": "4.4.1.22 was picked on name overlap; its reaction has no redox step",
    "overpicked": ["4.4.1.22"],
    "missed": [],
    "contentless_input": False,
    "menu_gap": False,
}


@pytest.fixture()
def spec():
    return validate_spec(load_builtin_spec("ec_map", "2"))


@pytest.fixture()
def spec_v1():
    return validate_spec(load_builtin_spec("ec_map", "1"))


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
        "critic": {"votes": {"1.1.1.284": 1}, "ballots": BALLOTS},
        "meta": {
            "votes": {"1.1.1.284": 1},
            "ballots": BALLOTS,
            "critic": CRITIC,
        },
    }[role]


def test_it_ships_a_renderer_and_an_adapter_and_shares_at_ones_id_space(spec, spec_v1):
    assert spec.renderer == "ec_map_v2@1"
    assert spec.adapter == "ec_map_v2@1"
    assert spec.candidate_templates == {}
    # One id space with @1, which is what makes the campaign's A/B comparable
    # without a translation step. Same entity field, so the same items feed both.
    assert spec.id_field == spec_v1.id_field == "ec"
    assert spec.entity_field == spec_v1.entity_field == "description"
    assert spec.evidence_fields == spec_v1.evidence_fields


def test_at_two_is_closed_menu_and_at_one_is_open(spec, spec_v1):
    """The single field the whole behavioural difference hangs on.

    ``open_answer`` switches off four closed-menu assumptions in
    ``engine.decide``: the empty-menu short-circuit, the off-menu pick filter,
    menu-ordered selection, and first-vote ordering. @2 has a real menu and
    wants all four back. Pinning BOTH values here means flipping either one is
    a failing test rather than a silent change of question.
    """
    assert spec.open_answer is False
    assert spec_v1.open_answer is True


@pytest.mark.parametrize("role", ["proposer", "critic", "meta"])
def test_every_role_renders_the_annotation_and_the_menu_with_chemistry(
    spec, task, role
):
    system, user = spec.render(role, task, context_for(role))
    assert system.strip()
    assert ANNOTATION in user
    assert SOURCE in user
    # Every menu id is offered to every role.
    for entry in MENU:
        assert entry.id in user
        assert entry.label in user
    # And every role sees the chemistry -- including the critic, whose first
    # named duty is to catch a pick made on wording rather than on chemistry.
    assert "NAD(P)+ = S-formylglutathione" in user


def test_the_critic_sees_the_reaction_but_not_the_retrieval_score(spec, task):
    """The one place @2's full/short split differs from ``go_mf``'s.

    The score is withheld from the auditor on purpose: the bias it is there to
    catch is deference to a high-ranked candidate.
    """
    _, proposer_user = spec.render("proposer", task, {})
    _, critic_user = spec.render("critic", task, context_for("critic"))
    _, meta_user = spec.render("meta", task, context_for("meta"))

    assert "2417.795" in proposer_user
    assert "2417.795" in meta_user
    assert "2417.795" not in critic_user
    assert "2417" not in critic_user


def test_the_later_roles_see_the_votes_the_ballots_and_the_critic(spec, task):
    _, critic_user = spec.render("critic", task, context_for("critic"))
    assert "1.1.1.284: 1" in critic_user
    assert "as a dehydrogenase must" in critic_user

    _, meta_user = spec.render("meta", task, context_for("meta"))
    assert "inconsistent" in meta_user
    assert "no redox step" in meta_user


def test_the_renderer_refuses_an_unknown_role(spec, task):
    with pytest.raises(QuerySpecError, match="cannot render role"):
        resolve_renderer("ec_map_v2@1")(spec, "nonesuch", task, {})


# ---------------------------------------------------------------------------
# The reaction column
# ---------------------------------------------------------------------------


def test_several_reactions_are_cut_at_the_separator_never_mid_equation():
    """A mid-equation truncation reads as a COMPLETE and WRONG equation.

    ``A + B = C + D`` cut to ``A + B = C`` is a chemical claim nobody made, and
    a seat asked to judge on the chemistry would be judging that claim. So the
    cut goes at ENZYME's ``;;`` and says how many were dropped.
    """
    reactions = " ;; ".join(f"S{n} + NAD+ = P{n} + NADH + H+" for n in range(1, 6))
    out = ec_reaction(reactions, limit=60)
    assert "..." not in out
    assert out.count(";;") < 4
    assert out.endswith("more)")
    # Whatever survived is a whole equation.
    for part in out.split(" (+")[0].split(" ;; "):
        assert part.count("=") == 1


def test_a_single_over_long_reaction_is_marked_as_incomplete():
    """The one case that must be cut mid-string keeps the visible marker."""
    out = ec_reaction("A" * 500, limit=100)
    assert len(out) == 100
    assert out.endswith("...")


def test_a_short_reaction_is_passed_through_untouched():
    one = "L-homoserine + NAD(P)+ = L-aspartate 4-semialdehyde + NAD(P)H + H+"
    assert ec_reaction(one) == one
    assert len(one) < EC_REACTION_CHARS


def test_an_entry_with_no_reaction_renders_without_a_trailing_separator():
    block = ec_candidate_block(
        [MenuEntry(id="1.1.1.1", label="alcohol dehydrogenase", rank=1, score=1.0)]
    )
    assert block == "   1 | 1.1.1.1 | 1.000 | alcohol dehydrogenase"


def test_the_block_numbers_by_position_when_the_menu_carries_no_rank():
    block = ec_candidate_block(
        [MenuEntry(id="1.1.1.1", label="a"), MenuEntry(id="1.1.1.2", label="b")],
        with_score=False,
    )
    assert block.splitlines() == ["   1 | 1.1.1.1 | a", "   2 | 1.1.1.2 | b"]


# ---------------------------------------------------------------------------
# The schemas, and the one thing @2 cannot express
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ec", ["1.1.1.284", "7.1.1.5", "1.14.13.237", "1.1.1.n5", "4.4.1.22"]
)
def test_the_pattern_accepts_the_well_formed_leaf_numbers(spec, ec):
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [{"ec": ec, "confidence": "high", "why": "x"}],
            "overall_confidence": "high",
            "no_functional_content": False,
            "notes": "none",
        }
    )


@pytest.mark.parametrize(
    "ec", ["1.1.1", "1.1.1.1.1", "0.1.1.1", "8.1.1.1", "EC 1.1.1.1", "", "-.-.-.-"]
)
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


def test_a_partial_ec_still_validates_but_the_engine_drops_it(spec, task):
    """@2's one real capability loss, pinned from both ends.

    The pattern is @1's, unchanged, so a partial VALIDATES -- tightening it
    would turn a partial answer into ``invalid_output``, which is retried twice
    (3x the calls) to punish something the engine discards for free. What
    actually happens is that the closed-menu filter drops it and RECORDS an
    ``off_menu`` note, so the loss is measurable rather than silent.

    If this test ever fails because the pick survived, @2 has started accepting
    partial ECs that no ENZYME leaf backs, and every verdict it produced needs
    re-reading.
    """
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [{"ec": "1.1.1.-", "confidence": "high", "why": "x"}],
            "overall_confidence": "high",
            "no_functional_content": False,
            "notes": "none",
        }
    )

    roster = make_roster(2)
    answer = {
        "picked": [
            {"ec": "1.1.1.-", "confidence": "high", "why": "sub-subclass only"},
            {"ec": "1.1.1.284", "confidence": "high", "why": "named"},
        ],
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
    }
    calls = [
        SettledCall(
            role="proposer",
            seat_name=seat.seat_name,
            status="ok",
            parsed=spec.postprocess("proposer", answer),
        )
        for seat in roster.proposers
    ]
    ballots, votes, errors, _usage = tally(task, roster, calls, open_answer=False)
    assert [pick.id for pick in ballots[0].picks] == ["1.1.1.284"]
    assert votes == {"1.1.1.284": 2}
    assert [e["kind"] for e in errors] == ["off_menu", "off_menu"]
    assert "1.1.1.-" in errors[0]["message"]

    # And the same two picks under open_answer=True -- which is @1's setting --
    # keep BOTH, so the drop is @2's closed menu and not something about the
    # pattern or the adapter.
    open_ballots, open_votes, open_errors, _u = tally(
        task, roster, calls, open_answer=True
    )
    assert [pick.id for pick in open_ballots[0].picks] == ["1.1.1.-", "1.1.1.284"]
    assert open_votes == {"1.1.1.-": 2, "1.1.1.284": 2}
    assert open_errors == []


def test_a_decline_is_a_valid_answer(spec):
    """A closed menu always offers something, so declining must stay cheap."""
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [],
            "overall_confidence": "high",
            "no_functional_content": True,
            "notes": "hypothetical protein; no catalytic activity named",
        }
    )


def test_the_three_ec_cap_is_a_prompt_instruction_not_validation(spec, task):
    Draft202012Validator(spec.answer_schema("proposer")).validate(
        {
            "picked": [
                {"ec": f"1.1.1.{n}", "confidence": "low", "why": "x"}
                for n in (1, 2, 3, 4)
            ],
            "overall_confidence": "low",
            "no_functional_content": False,
            "notes": "none",
        }
    )
    _, user = spec.render("proposer", task, {})
    assert "AT MOST 3" in user


def test_no_role_schema_declares_schema(spec):
    """``$schema`` is what ``go_mf@3`` was cut to remove.

    The claude CLI's ``--json-schema`` validator cannot resolve the 2020-12
    meta-schema ref and exits 1, so a critic or meta seat on that CLI fails on
    every item. ``ec_map@1`` still declares it on all three roles; @2 does not.
    """
    for role in ("proposer", "critic", "meta"):
        assert "$schema" not in spec.answer_schema(role)


def test_the_critic_must_answer_menu_gap(spec):
    """Required, so a strict seat cannot omit the retrieval measurement."""
    schema = spec.answer_schema("critic")
    assert "menu_gap" in schema["required"]
    assert schema["properties"]["menu_gap"] == {"type": "boolean"}
    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(
            {k: v for k, v in CRITIC.items() if k != "menu_gap"}
        )


# ---------------------------------------------------------------------------
# The adapter
# ---------------------------------------------------------------------------


def test_the_adapter_is_the_generic_rename(spec):
    out = spec.postprocess(
        "proposer",
        {
            "picked": [{"ec": "1.1.1.284", "confidence": "high", "why": "named"}],
            "overall_confidence": "high",
            "no_functional_content": False,
            "notes": "none",
        },
    )
    assert out["picked"] == [
        {"id": "1.1.1.284", "confidence": "high", "why": "named"}
    ]

    out = spec.postprocess(
        "meta",
        {
            "final_ecs": ["1.1.1.284"],
            "final_confidence": "high",
            "no_functional_content": False,
            "reasoning": "x",
        },
    )
    assert out["final_ids"] == ["1.1.1.284"]


def test_the_adapter_drops_menu_gap_from_the_generic_critic_shape(spec):
    """``menu_gap`` is asked for, and must not reach the engine.

    The generic critic shape has five fields; a sixth would invite the engine to
    interpret a signal about RETRIEVAL as a signal about the council. It
    survives in the store in ``calls.reply_parsed`` -- the treatment
    ``go_mf_adjudicate`` gives its research fields.
    """
    out = spec.postprocess("critic", CRITIC)
    assert set(out) == {
        "verdict",
        "reason",
        "overpicked",
        "missed",
        "contentless_input",
    }
    assert out["overpicked"] == ["4.4.1.22"]
    assert out["verdict"] == "inconsistent"
