"""``reaction_pickup@2`` is ``@1`` plus exactly three changes, and nothing else.

``@1`` is a VERBATIM port of Jose Faria's CONCORDIA pickup council: its
prompts' wording, its candidate rendering, its 5 -> 12 pick cap and its
promiscuity logic are his, and
``test_queries.py::TestBuiltinRenderingIsByteIdentical`` pins the rendered
text against the reference's own output.  ``@2`` exists because ``@1`` cannot
be served by a CLI (codex) seat at all -- its proposer schema omits ``notes``
from ``required`` and its meta schema omits
``partial_agreement_resolutions``, and OpenAI strict structured outputs refuse
such a schema before a model is reached.

The value of ``@2`` depends entirely on it being ``@1`` in every respect that
is not that fix.  A test asserting only that ``@2`` is strict-clean would pass
just as well on a ``@2`` whose prompts had drifted, so that is not the test
here: this module diffs the two specs and names every key that is ALLOWED to
differ, which makes any fourth change a failure.

This mirrors ``test_go_mf_v4_builtin.py``, which does the same job for
``go_mf@4`` against ``@3`` ("identical except one schema field").

Nothing here makes a network call, spends a token, or touches a live store.
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from kbutillib.domains.ai.council.queries.builtin import load_builtin_spec
from kbutillib.domains.ai.council.queries.registry import validate_spec
from kbutillib.domains.ai.llm.apis.schema_compat import strict_problems

ROLES = ("proposer", "critic", "meta")


@pytest.fixture()
def v1() -> Dict[str, Any]:
    return load_builtin_spec("reaction_pickup", "1")


@pytest.fixture()
def v2() -> Dict[str, Any]:
    return load_builtin_spec("reaction_pickup", "2")


class TestTheDeltaIsExactlyTheThreeChanges:
    def test_only_the_expected_top_level_keys_differ(self, v1, v2):
        """``version``, ``description``, ``attribution`` and ``roles``.

        ``description`` and ``attribution`` carry the written record of the
        change; ``roles`` holds the change itself.  Anything else differing
        -- ``renderer``, ``adapter``, ``entity_field``, ``menu_fields``,
        ``critic_truncate_chars`` -- would mean @2 asks or scores a different
        question, which is the whole thing this file exists to prevent.
        """
        assert set(v1) == set(v2)
        differing = {key for key in v1 if v1[key] != v2[key]}
        assert differing == {"version", "description", "attribution", "roles"}

    def test_the_renderer_and_adapter_are_the_same_versions(self, v1, v2):
        assert v2["renderer"] == v1["renderer"]
        assert v2["adapter"] == v1["adapter"]

    @pytest.mark.parametrize("role", ROLES)
    def test_the_system_prompt_is_byte_identical(self, v1, v2, role):
        assert v2["roles"][role]["system"] == v1["roles"][role]["system"]

    @pytest.mark.parametrize("role", ("critic", "meta"))
    def test_only_the_proposer_user_prompt_changed(self, v1, v2, role):
        assert v2["roles"][role]["user"] == v1["roles"][role]["user"]

    def test_the_proposer_user_prompt_differs_only_in_the_notes_line(self, v1, v2):
        """One line, and it is the ``notes`` skeleton line.

        Asserted as a line-by-line comparison rather than a substring check,
        so a change elsewhere in the template cannot hide behind this.
        """
        before = v1["roles"]["proposer"]["user"].splitlines()
        after = v2["roles"]["proposer"]["user"].splitlines()
        assert len(before) == len(after)
        changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
        assert len(changed) == 1
        (index,) = changed
        assert '"notes"' in before[index]
        assert "optional" in before[index]
        # The replacement must ASK for the field, not merely stop calling it
        # optional: ARGO does not enforce a response schema server-side, so a
        # field that is required by the schema and unmentioned in the prompt
        # is omitted by the model and fails validation instead.
        assert "REQUIRED" in after[index]
        assert "none" in after[index]

    def test_the_fragments_are_byte_identical(self, v1, v2):
        """The promiscuity hint is prompt text too, and is Jose's wording."""
        assert v2.get("fragments") == v1.get("fragments")
        for role in ROLES:
            assert v2["roles"][role].get("fragments") == v1["roles"][role].get(
                "fragments"
            )


class TestTheSchemaDeltaIsTwoRequiredKeys:
    def test_the_proposer_schema_differs_only_by_requiring_notes(self, v1, v2):
        before = copy.deepcopy(v1["roles"]["proposer"]["schema"])
        after = copy.deepcopy(v2["roles"]["proposer"]["schema"])
        assert set(after["required"]) - set(before["required"]) == {"notes"}
        assert set(before["required"]) - set(after["required"]) == set()
        # Everything that is not `required` is untouched, properties included:
        # a widened `required` must not come with a retyped or re-described
        # field.
        before.pop("required"), after.pop("required")
        assert before == after

    def test_the_meta_schema_differs_only_by_requiring_the_resolutions_array(
        self, v1, v2
    ):
        before = copy.deepcopy(v1["roles"]["meta"]["schema"])
        after = copy.deepcopy(v2["roles"]["meta"]["schema"])
        assert set(after["required"]) - set(before["required"]) == {
            "partial_agreement_resolutions"
        }
        assert set(before["required"]) - set(after["required"]) == set()
        before.pop("required"), after.pop("required")
        assert before == after

    def test_the_critic_schema_is_untouched(self, v1, v2):
        assert v2["roles"]["critic"]["schema"] == v1["roles"]["critic"]["schema"]

    def test_the_resolutions_array_is_required_without_being_nullable(self, v2):
        """An array can be required and come back empty; no null type needed.

        Worth pinning because the obvious alternative -- making the field
        nullable to satisfy strict mode -- would change what a meta answer is
        allowed to say, and the adapter would then have to tell ``null`` from
        ``[]``.
        """
        field = v2["roles"]["meta"]["schema"]["properties"][
            "partial_agreement_resolutions"
        ]
        assert field["type"] == "array"


class TestV2IsServableAndV1IsNot:
    """The reason @2 exists, asserted from both sides."""

    @pytest.mark.parametrize("role", ROLES)
    def test_every_v2_role_is_strict_clean(self, role):
        spec = validate_spec(load_builtin_spec("reaction_pickup", "2"))
        assert strict_problems(spec.answer_schema(role)) == []

    @pytest.mark.parametrize(
        "role,missing",
        [("proposer", "notes"), ("meta", "partial_agreement_resolutions")],
    )
    def test_v1_is_still_refused_for_the_documented_reason(self, role, missing):
        """@1 stays broken ON PURPOSE -- it is frozen, not pending a fix.

        If this ever passes clean, someone has edited the verbatim port, and
        the live store's 2026-10-19 ``reaction_pickup@1`` row will no longer
        match what the package ships -- making ``db init`` raise
        ``QueryTypeExists`` on the one store that matters.
        """
        spec = validate_spec(load_builtin_spec("reaction_pickup", "1"))
        problems = strict_problems(spec.answer_schema(role))
        assert len(problems) == 1
        assert f"missing: {missing}" in problems[0]
