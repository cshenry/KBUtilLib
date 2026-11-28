"""Every SHIPPED query type's every role, linted for strict-mode servability.

Strict coverage already existed before this module, but it was per-query-type
and opt-in: ``go_mf_adjudicate@1`` is strict-clean because
``test_go_mf_adjudicate_builtin.py`` asserts it role by role, and ``go_mf@4``
because ``test_go_mf_v4_snapshot_pin.py`` does.  Nothing walked
:data:`BUILTIN_QUERY_TYPES`, so **adding a query type added no strict check at
all** -- the author had to know to hand-write one.

``reaction_pickup`` is what that costs.  ``@1`` shipped on 2026-10-19 with no
test file of its own, its proposer schema omitting ``notes`` from ``required``
and its meta schema omitting ``partial_agreement_resolutions``.  Two of the
three proposers in the 2026-11 frontier roster are codex seats, so the first
20-item smoke run came back ``all_errored``: 40 of 60 calls were refused
before a model was reached.  The defect was a one-line lint away the whole
time, and the lint (:func:`strict_problems`) was already in the tree -- it
was simply never pointed at the registry.

So this module asserts the registry-wide property instead of a per-type one:
every ``(name, version, role)`` in ``BUILTIN_QUERY_TYPES`` is strict-clean
EXCEPT the entries in :data:`KNOWN_NOT_STRICT`, each of which is a recorded
decision rather than an oversight.

The exception table is matched EXACTLY, not used as a skip-list.  A new
defect fails because its entry is absent; equally, FIXING a known entry also
fails, which is deliberate -- the reason a role is allowed to be unservable
on a codex seat is written down there, and it should not be possible to
delete the reason by making the problem go away quietly.  Every entry is a
FROZEN spec or a recorded trade, so a failure in either direction is a
change someone needs to read.

Nothing here makes a network call, spends a token, needs a CLI login, or
touches a live store.  The only input is the shipped YAML.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

import pytest

from kbutillib.domains.ai.council.queries.builtin import (
    BUILTIN_QUERY_TYPES,
    load_builtin_spec,
)
from kbutillib.domains.ai.council.queries.registry import validate_spec
from kbutillib.domains.ai.llm.apis.schema_compat import strict_problems

#: ``(name, version, role)`` -> the EXACT problems :func:`strict_problems`
#: reports, for the roles that are knowingly not servable under OpenAI strict
#: structured outputs.  Both entries are decisions recorded in the shipped
#: YAML; neither is a defect awaiting a fix.
#:
#: * ``go_mf@1`` proposer omits ``notes`` from ``required`` (issue #76).  It is
#:   FROZEN, not broken: ``@1``'s two finished jobs on poplar were decided
#:   under exactly these bytes, and the fix shipped as ``go_mf@3`` -- a new
#:   version, because ``put_query_type`` is immutable and a verdict only means
#:   anything against the spec that produced it.  Editing ``@1`` here would
#:   re-identify those jobs' ``prompt_hash`` and make every ``db init``
#:   against that store raise ``QueryTypeExists``.
#: * ``go_mf@4`` meta sets ``additionalProperties: true`` on purpose
#:   (2026-10-20).  Under ``@3``'s closed object, 25 of 184 meta calls were
#:   rejected for carrying one extra commentary key alongside a complete
#:   answer -- 13.6% of the meta seat discarded for a note field.  Six
#:   different extra-key names appeared, so enumerating them as optional
#:   properties would not have held.  The trade is explicit: that role cannot
#:   sit on a codex seat, and keeps its ARGO seat's answers instead.
#: * ``reaction_pickup@1`` proposer and meta are the DEFECT this module was
#:   written for, and they stay: ``@1`` is the byte-exact port of Jose
#:   Faria's CONCORDIA council, pinned as one by the reference fixtures in
#:   ``fixtures/queries/``, and the live store has held that exact spec since
#:   2026-10-19.  The fix shipped as ``reaction_pickup@2``.  Anything that
#:   needs a codex seat must name ``@2``; ``@1`` is ARGO-only and the entries
#:   here are what says so.
KNOWN_NOT_STRICT: Dict[Tuple[str, str, str], List[str]] = {
    ("go_mf", "1", "proposer"): [
        "$: required must list every key in properties (missing: notes)",
    ],
    ("go_mf", "4", "meta"): [
        "$: an object node must set additionalProperties to exactly false (True)",
    ],
    ("reaction_pickup", "1", "proposer"): [
        "$: required must list every key in properties (missing: notes)",
    ],
    ("reaction_pickup", "1", "meta"): [
        "$: required must list every key in properties "
        "(missing: partial_agreement_resolutions)",
    ],
}


def _every_role() -> List[Tuple[str, str, str]]:
    """``(name, version, role)`` for every role of every shipped query type."""
    out: List[Tuple[str, str, str]] = []
    for name, version in BUILTIN_QUERY_TYPES:
        spec = validate_spec(load_builtin_spec(name, version))
        out.extend((name, version, role) for role in sorted(spec.roles))
    return out


#: Collected at import so a query type that fails to LOAD is a collection
#: error naming itself, not a silently empty parametrisation.
EVERY_ROLE = _every_role()


@pytest.mark.parametrize(
    "name,version,role",
    EVERY_ROLE,
    ids=[f"{n}@{v}-{r}" for n, v, r in EVERY_ROLE],
)
def test_strict_problems_match_the_recorded_exceptions(
    name: str, version: str, role: str
) -> None:
    """Strict-clean, or failing in exactly the way the table records."""
    spec = validate_spec(load_builtin_spec(name, version))
    expected = KNOWN_NOT_STRICT.get((name, version, role), [])
    assert strict_problems(spec.answer_schema(role)) == expected


def test_the_exception_table_names_only_shipped_roles() -> None:
    """A stale exception outlives the role it excused, and must not.

    Without this, retiring a query type or renaming a role leaves an entry
    above that excuses nothing -- and the next reader takes it as evidence
    that some shipped role is still unservable when none is.
    """
    assert set(KNOWN_NOT_STRICT) <= set(EVERY_ROLE)
