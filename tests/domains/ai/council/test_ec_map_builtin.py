"""``ec_map@1``: the one shipped query type with NO menu.

Strict-mode servability is NOT asserted here -- ``test_builtin_strict_schema``
walks :data:`BUILTIN_QUERY_TYPES` and covers every role of every shipped type,
``ec_map`` included, and it is matched exactly rather than used as a skip-list.
So this module tests only what is specific to ec_map:

* it loads and validates while declaring NO ``candidate_templates``, which a
  renderer-UNSET spec may not do;
* its prompts carry the annotation and no candidate block;
* the EC pattern accepts full, partial and preliminary numbers and rejects the
  malformed ones -- the format half of the validation contract;
* its adapter is the generic rename and maps ``ec`` -> ``id`` and ``final_ecs``
  -> ``final_ids``.

Nothing here makes a network call, spends a token or touches a live store.
"""

from __future__ import annotations

import re

import pytest
from jsonschema import Draft202012Validator

from kbutillib.domains.ai.council.queries.builtin import (
    load_builtin_spec,
    resolve_renderer,
)
from kbutillib.domains.ai.council.queries.errors import QuerySpecError
from kbutillib.domains.ai.council.queries.registry import validate_spec
from kbutillib.domains.ai.council.types import CouncilTask

#: A rank-padded, pipe-delimited candidate line as the menu-bearing builtins
#: render it -- `  1 | GO:0004337 | 0.515 | name` / `  1 | rxn00543 | ...`.
CANDIDATE_LINE = re.compile(r"^\s*\d+\s*\|\s*\S+\s*\|", re.M)

ANNOTATION = "alcohol dehydrogenase (EC 1.1.1.1)"
SOURCE = "clearinghouse.function_content"

BALLOTS = [
    {
        "seat": "proposer_1",
        "status": "ok",
        "picks": [{"id": "1.1.1.1", "confidence": "high", "why": "the string names it"}],
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
        "error": None,
    }
]


@pytest.fixture()
def spec():
    return validate_spec(load_builtin_spec("ec_map", "1"))


@pytest.fixture()
def task():
    return CouncilTask(
        item_id="abc123def456",
        evidence={"description": ANNOTATION, "source": SOURCE},
        menu=[],
    )


def test_it_ships_a_renderer_and_a_generic_rename_adapter(spec):
    """The renderer is what lets it have no menu. The adapter holds no logic --
    ec_map's answers ARE the generic shapes -- but it is NAMED, because every
    builtin pairs a renderer with an adapter and that invariant is asserted."""
    assert spec.renderer == "ec_map_v1@1"
    assert spec.adapter == "ec_map_v1@1"
    assert spec.id_field == "ec"
    assert spec.candidate_templates == {}
    assert spec.menu_fields == []


def test_a_menuless_spec_would_be_refused_without_a_renderer(spec):
    """Pin the reason ec_map cannot be a template spec.

    A renderer-UNSET spec must supply candidate_templates["full"] and ["short"];
    ec_map supplies neither, because there is no menu to show. If this ever
    stops raising, the template path has grown a menuless mode and ec_map could
    become YAML-only.
    """
    menuless = spec.model_copy(update={"renderer": None, "adapter": None})
    with pytest.raises(QuerySpecError, match="candidate_templates"):
        type(spec).model_validate(menuless.model_dump(by_alias=True))


@pytest.mark.parametrize("role", ["proposer", "critic", "meta"])
def test_every_role_renders_the_annotation_and_no_candidate_block(spec, task, role):
    context = {
        "proposer": {},
        "critic": {"votes": {"1.1.1.1": 1}, "ballots": BALLOTS},
        "meta": {
            "votes": {"1.1.1.1": 1},
            "ballots": BALLOTS,
            "critic": {"verdict": "strongly_consistent", "reason": "exact"},
        },
    }[role]
    system, user = spec.render(role, task, context)
    assert ANNOTATION in user
    assert SOURCE in user
    assert system.strip()
    # The giveaway of a candidate block in the other builtins is a rank-padded
    # pipe-delimited LINE (`  1 | GO:0004337 | 0.515 | ...`). ec_map must never
    # render one. A bare "|" is not the test -- the schema skeletons legitimately
    # contain `high|medium|low`, which is what a naive check trips on.
    assert not CANDIDATE_LINE.search(user), "a candidate block reached an ec_map prompt"
    assert "Candidates" not in user


def test_the_later_roles_see_the_votes_and_the_ballots(spec, task):
    _, critic_user = spec.render(
        "critic", task, {"votes": {"1.1.1.1": 1}, "ballots": BALLOTS}
    )
    assert "1.1.1.1" in critic_user
    assert "the string names it" in critic_user

    _, meta_user = spec.render(
        "meta",
        task,
        {
            "votes": {"1.1.1.1": 1},
            "ballots": BALLOTS,
            "critic": {"verdict": "strongly_consistent", "reason": "exact match"},
        },
    )
    assert "strongly_consistent" in meta_user
    assert "exact match" in meta_user


def test_the_renderer_refuses_an_unknown_role(spec, task):
    with pytest.raises(QuerySpecError, match="cannot render role"):
        resolve_renderer("ec_map_v1@1")(spec, "nonesuch", task, {})


@pytest.mark.parametrize(
    "ec",
    [
        "1.1.1.1",      # full
        "2.7.1.56",
        "1.1.1.-",      # partial at the serial level
        "1.1.-.-",
        "3.-.-.-",
        "7.1.1.1",      # translocases: class 7 exists since 2018
        "1.1.1.n5",     # preliminary
        "1.14.13.237",  # multi-digit fields
    ],
)
def test_the_pattern_accepts_well_formed_full_partial_and_preliminary(spec, ec):
    schema = spec.answer_schema("proposer")
    answer = {
        "picked": [{"ec": ec, "confidence": "high", "why": "x"}],
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
    }
    Draft202012Validator(schema).validate(answer)


@pytest.mark.parametrize(
    "ec",
    [
        "1.1.1",        # three fields
        "1.1.1.1.1",    # five
        "0.1.1.1",      # EC classes run 1-7
        "8.1.1.1",
        "EC 1.1.1.1",   # the tag is not part of the number
        "1.1.1.1 ",     # trailing space
        "x.1.1.1",
        "",
        "-.-.-.-",      # a wholly absent EC is a decline, not an id
    ],
)
def test_the_pattern_rejects_the_malformed(spec, ec):
    schema = spec.answer_schema("proposer")
    answer = {
        "picked": [{"ec": ec, "confidence": "high", "why": "x"}],
        "overall_confidence": "high",
        "no_functional_content": False,
        "notes": "none",
    }
    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(answer)


def test_a_decline_is_a_valid_answer(spec):
    """An empty pick list is how a non-enzyme is reported, so it must validate."""
    schema = spec.answer_schema("proposer")
    Draft202012Validator(schema).validate(
        {
            "picked": [],
            "overall_confidence": "high",
            "no_functional_content": True,
            "notes": "hypothetical protein; no catalytic activity named",
        }
    )


def test_the_adapter_is_the_generic_rename(spec):
    out = spec.postprocess(
        "proposer",
        {
            "picked": [{"ec": "1.1.1.1", "confidence": "high", "why": "named"}],
            "overall_confidence": "high",
            "no_functional_content": False,
            "notes": "none",
        },
    )
    assert out["picked"] == [{"id": "1.1.1.1", "confidence": "high", "why": "named"}]

    out = spec.postprocess(
        "meta",
        {
            "final_ecs": ["1.1.1.1", "1.1.1.-"],
            "final_confidence": "medium",
            "no_functional_content": False,
            "reasoning": "x",
        },
    )
    assert out["final_ids"] == ["1.1.1.1", "1.1.1.-"]


def test_the_three_ec_cap_is_a_prompt_instruction_not_validation(spec):
    """Four ECs must VALIDATE, because an over-generous answer is retried twice
    as invalid_output otherwise -- 3x the calls for an answer that was merely
    too long. The cap is stated in the prompt instead."""
    schema = spec.answer_schema("proposer")
    Draft202012Validator(schema).validate(
        {
            "picked": [
                {"ec": f"1.1.1.{n}", "confidence": "low", "why": "x"} for n in (1, 2, 3, 4)
            ],
            "overall_confidence": "low",
            "no_functional_content": False,
            "notes": "none",
        }
    )
    _, user = spec.render(
        "proposer",
        CouncilTask(item_id="i", evidence={"description": ANNOTATION, "source": SOURCE}),
        {},
    )
    assert "AT MOST 3" in user
