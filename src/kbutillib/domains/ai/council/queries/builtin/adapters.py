"""Builtin answer adapters: reference reply shapes -> the generic shapes.

An adapter is the other half of a builtin renderer.  The renderer asks the
reference's question; the adapter turns the reference's answer into the three
shapes the engine counts votes on, so the engine never learns a domain's field
names.  A query type with neither gets the plain rename in
:func:`..spec.generic_postprocess`.

The three shipped adapters are very different in weight, and that is the
point:

* ``go_mf_v3`` is the rename and nothing else.  CONCORDIA's GO council already
  answers in the generic shape with ``go_id`` for ``id`` and ``final_go_ids``
  for ``final_ids``, which is why the generic shapes look the way they do.
* ``go_mf_adjudicate`` is the same rename over a flatter proposer answer, plus
  one derivation: the adjudicate proposer has no content flag of its own, so
  the engine's is read off ``failure_type``
  (:data:`CONTENTLESS_FAILURE_TYPE`).  It also DROPS the adjudication's own
  research fields rather than smuggling them into the generic shape; they are
  read back later from ``calls.reply_parsed``.
* ``reaction_pickup_v4`` is a real translation.  The pickup council answers in
  three shapes that share no field name with the generic ones, and its critic
  does not emit a verdict at all -- it emits a per-reaction table that a
  verdict has to be DERIVED from.  That derivation is the approval rule below.

Provenance for the reply shapes these read is recorded in
:mod:`.renderers` (same files, same SHA-256s, same line ranges).
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

from ...types import InvalidOutput
from ..errors import QuerySpecError
from ..spec import generic_postprocess

__all__ = [
    "go_mf_v3",
    "go_mf_adjudicate",
    "reaction_pickup_v4",
    "reaction_pickup_v3",
    "PICKUP_V3_MAX_ALSO",
    "ec_map_v1",
    "ec_map_v2",
    "ec_map_v3",
    "pickup_critic_approved",
    "PICKUP_MAX_PICKS",
    "CONSISTENT_VERDICTS",
    "CONTENTLESS_FAILURE_TYPE",
]

#: ``PickupOutput.picked_reactions`` is capped at 15 in pickup_schema.py.  The
#: 5-pick cap (12 for a promiscuous EC cluster) that the proposer prompt
#: states is an INSTRUCTION and is deliberately not enforced here -- enforcing
#: it would silently discard the extra picks of exactly the promiscuous cases
#: the V4 prompt exists to catch.
PICKUP_MAX_PICKS = 15

#: The two critic verdicts that count as the council having got it right.
CONSISTENT_VERDICTS = frozenset({"consistent", "strongly_consistent"})


def go_mf_v3(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """GO: rename ``go_id`` -> ``id`` and ``final_go_ids`` -> ``final_ids``.

    Named as a builtin rather than left to the default so that ``go_mf``'s
    stored spec states which adapter decided its answers, and so an
    installation without this adapter version refuses the query instead of
    quietly applying whatever the default has become.
    """
    return generic_postprocess(spec, role, parsed)


# ---------------------------------------------------------------------------
# GO molecular function -- adjudicating two rival mappings
# ---------------------------------------------------------------------------

#: The one ``failure_type`` that says the ANNOTATION states no function.
#:
#: The adjudicate proposer has no ``no_functional_content`` field of its own --
#: it is not asked whether the string is contentless, it is asked what the
#: policy calls for -- so the engine's content flag has to be read off the
#: fields it does have.  ``contentless_assigned`` is the failure a losing
#: answer commits by assigning terms to a string that states no function
#: (policy rule P5), so an adjudicator naming it has said the input is
#: contentless.
CONTENTLESS_FAILURE_TYPE = "contentless_assigned"


def _adjudicate_ids(values: Any) -> List[str]:
    """A GO id list, de-duplicated, first occurrence winning."""
    out: List[str] = []
    for value in values or ():
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def go_mf_adjudicate(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """Map one adjudication reply onto the generic shape for *role*.

    The same rename ``go_mf_v3`` performs (``go_id`` -> ``id``,
    ``final_go_ids`` -> ``final_ids``) over a DIFFERENT proposer shape: an
    adjudicator answers with a flat ``correct_go_ids`` array rather than a
    ``picked`` list of objects, because its per-term rationale is one
    policy-level ``why`` for the whole call and not one sentence per term.
    Each id becomes a generic pick so the engine tallies votes on exactly the
    terms the adjudicators said the policy calls for.

    EVERY OTHER FIELD IS DROPPED ON PURPOSE, not lost: ``prefers``,
    ``failure_type``, ``rules_cited``, ``correct_term_off_menu``,
    ``off_menu_description`` and ``misapplied_rules`` are the research
    payload, they are what the tuning pass reads, and the engine has no use
    for them -- a generic shape carrying extra keys would invite the engine to
    start interpreting them.  They survive in full in the store, in
    ``calls.reply_parsed``, which holds the reply in this query type's OWN
    vocabulary (see ``tests/.../test_go_mf_adjudicate_council.py``).
    """
    parsed = dict(parsed or {})

    if role == "proposer":
        correct = _adjudicate_ids(parsed.get("correct_go_ids"))
        confidence = str(parsed.get("confidence", "") or "medium")
        why = str(parsed.get("why", "") or "")
        return {
            "picked": [
                {"id": go_id, "confidence": confidence, "why": why}
                for go_id in correct
            ],
            "overall_confidence": parsed.get("confidence"),
            # Both clauses, deliberately. An adjudicator that named
            # `contentless_assigned` AND still listed correct ids has
            # contradicted itself, and the conservative read of a
            # contradiction is "not contentless": the engine's content flag
            # skips the whole council, so inferring it from half an answer
            # costs an item its verdict.
            "no_functional_content": (
                not correct
                and str(parsed.get("failure_type", "") or "")
                == CONTENTLESS_FAILURE_TYPE
            ),
            "notes": str(parsed.get("notes", "") or ""),
        }

    if role == "critic":
        return {
            "verdict": parsed.get("verdict"),
            "reason": str(parsed.get("reason", "") or ""),
            "overpicked": _adjudicate_ids(parsed.get("overpicked")),
            "missed": _adjudicate_ids(parsed.get("missed")),
            "contentless_input": bool(parsed.get("contentless_input")),
        }

    if role == "meta":
        return {
            "final_ids": _adjudicate_ids(parsed.get("final_go_ids")),
            "final_confidence": parsed.get("final_confidence"),
            "no_functional_content": bool(parsed.get("no_functional_content")),
            "reasoning": str(parsed.get("reasoning", "") or ""),
        }

    raise QuerySpecError(f"go_mf_adjudicate cannot postprocess role {role!r}")


# ---------------------------------------------------------------------------
# Reaction pickup
# ---------------------------------------------------------------------------


def _critique_rows(parsed: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The critic's per-reaction table, normalised."""
    rows: List[Dict[str, Any]] = []
    for item in parsed.get("per_reaction_critique") or ():
        if not isinstance(item, Mapping):
            continue
        try:
            votes = int(item.get("council_vote_count", 0))
        except (TypeError, ValueError):
            votes = 0
        rows.append(
            {
                "rxn_id": str(item.get("rxn_id", "") or "").strip(),
                "votes": votes,
                "verdict": str(item.get("critic_verdict", "") or "").strip().lower(),
            }
        )
    return [row for row in rows if row["rxn_id"]]


def _missed_ids(parsed: Mapping[str, Any]) -> List[str]:
    """The ids the critic listed under ``missed_picks``, in order."""
    out: List[str] = []
    for item in parsed.get("missed_picks") or ():
        if not isinstance(item, Mapping):
            continue
        rid = str(item.get("rxn_id", "") or "").strip()
        if rid and rid not in out:
            out.append(rid)
    return out


def pickup_critic_approved(parsed: Mapping[str, Any]) -> bool:
    """Did the pickup critic approve the council's set?

    The reference critic never says yes or no; it rates every candidate and
    lists what it thinks was missed.  Chris's rule (adopted 2026-10-10) reads
    an approval off that table, and all three clauses have to hold:

    1. every reaction with at least one vote is rated ``consistent`` or
       ``strongly_consistent``,
    2. no reaction with zero votes is rated either of those -- a zero-vote
       reaction the critic thinks is right is a reaction the council missed,
       whether or not the critic also listed it, and
    3. ``missed_picks`` is empty.

    Clause 1 is judged over the rows the critic actually returned.  A voted
    reaction the critic omitted entirely is not evidence of approval, but it
    is also not a rating, and inventing one here would be the adapter making
    the critic's judgement for it.
    """
    rows = _critique_rows(parsed)
    if any(row["votes"] >= 1 and row["verdict"] not in CONSISTENT_VERDICTS for row in rows):
        return False
    if any(row["votes"] < 1 and row["verdict"] in CONSISTENT_VERDICTS for row in rows):
        return False
    return not _missed_ids(parsed)


def _pickup_critic(parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """Map the pickup critic's table onto the generic critic shape."""
    rows = _critique_rows(parsed)
    overpicked = [
        row["rxn_id"]
        for row in rows
        if row["votes"] >= 1 and row["verdict"] not in CONSISTENT_VERDICTS
    ]
    zero_vote_endorsed = [
        row["rxn_id"]
        for row in rows
        if row["votes"] < 1 and row["verdict"] in CONSISTENT_VERDICTS
    ]
    missed = _missed_ids(parsed)
    for rid in zero_vote_endorsed:
        if rid not in missed:
            missed.append(rid)
    return {
        "verdict": "consistent" if pickup_critic_approved(parsed) else "inconsistent",
        "reason": str(parsed.get("overall_note", "") or ""),
        "overpicked": overpicked,
        "missed": missed,
        # The pickup task has no contentless input: an annotation with no
        # functional content yields no candidates, so there is no menu and no
        # item.  The reference asks nobody about it, so nothing is inferred.
        "contentless_input": False,
        # Kept so the meta prompt can still be rendered with the reference's
        # structured critic block (pickup_meta._render_critic_block), which
        # reads per_reaction_critique / missed_picks / overall_note.
        "raw": dict(parsed),
    }


def reaction_pickup_v4(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """Map one reaction-pickup reply onto the generic shape for *role*."""
    parsed = dict(parsed or {})

    if role == "proposer":
        raw_picks = list(parsed.get("picked_reactions") or ())
        if len(raw_picks) > PICKUP_MAX_PICKS:
            raise InvalidOutput(
                f"reaction_pickup proposer returned {len(raw_picks)} picks; the "
                f"answer schema allows at most {PICKUP_MAX_PICKS}"
            )
        picked: List[Dict[str, Any]] = []
        seen = set()
        for pick in raw_picks:
            if not isinstance(pick, Mapping):
                continue
            rid = str(pick.get("rxn_id", "") or "").strip()
            # First wins: the duplicate carries a second rationale for a
            # reaction already picked, and dropping the FIRST would discard
            # the one the model led with.
            if not rid or rid in seen:
                continue
            seen.add(rid)
            picked.append(
                {
                    "id": rid,
                    "confidence": str(pick.get("confidence", "") or "medium"),
                    "why": str(pick.get("rationale", "") or ""),
                }
            )
        return {
            "picked": picked,
            "overall_confidence": parsed.get("overall_confidence"),
            "no_functional_content": False,
            "notes": str(parsed.get("notes", "") or ""),
        }

    if role == "critic":
        return _pickup_critic(parsed)

    if role == "meta":
        final_ids: List[str] = []
        for rid in parsed.get("final_picked_rxn_ids") or ():
            value = str(rid or "").strip()
            if value and value not in final_ids:
                final_ids.append(value)
        return {
            "final_ids": final_ids,
            "final_confidence": parsed.get("final_confidence"),
            "no_functional_content": False,
            "reasoning": str(parsed.get("meta_reasoning", "") or ""),
        }

    raise QuerySpecError(f"reaction_pickup_v4 cannot postprocess role {role!r}")


#: Contract section 5: "also" is capped at 4, so ``ranked`` holds at most 5.
PICKUP_V3_MAX_ALSO = 4


def _pickup_v3_shape(spec: Any) -> str:
    """Which output shape this spec's proposer asks for: ``primary`` or ``list``.

    Read from the SPEC's schema, not from the reply's keys. The ladder runs the
    same adapter over two output shapes -- contract section 5: "Below L5,
    ``ranked`` is V4's ``picked_reactions`` in emitted order, as now" -- and
    sniffing the reply cannot tell "this rung does not use primary" from "the
    model omitted primary", which is a decline. Keying on the spec makes a
    missing key mean the same thing it means in the schema that asked for it.
    """
    try:
        properties = spec.roles["proposer"].json_schema["properties"]
    except Exception:  # noqa: BLE001 -- a spec without a proposer schema
        return "primary"
    return "primary" if "primary" in properties else "list"


def reaction_pickup_v3(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """``ranked = [primary] + also``, or ``picked_reactions`` below L5.

    (CONTRACT-rev2-2026-12-10 section 5.)

    TWO SHAPES, because the ladder's rungs L1-L4 keep V4's output schema and
    only L5 introduces primary/also. Below L5 ``ranked`` is
    ``picked_reactions`` IN EMITTED ORDER, which the contract states
    explicitly; from L5 up it is ``[primary] + also``.

    Getting this wrong is silent and total: an adapter that reads only
    ``primary`` turns every L1-L4 answer into an empty selection, so all 400
    items score as declines, the calls all report ``ok``, and the rung reads
    as Acc@1 = 0.000 rather than as a bug. Measured on h100 2026-12-13 --
    L1's two ALCF cells came back 400/400 ok with decline_rate 1.000.

    The ORDER is the whole point of this adapter, and it is why @3 cannot reuse
    @2's. Acc@1 -- the contract's primary metric (D1) -- scores ``ranked[0]``,
    so "which pick came first" has to survive into the generic shape. @2's
    reply was an unordered ``picked_reactions`` list whose order was whatever
    the model emitted and whose semantics the prompt explicitly disclaimed
    ("Do not artificially limit to one"); @3 asks for ONE primary and names the
    rest as secondary, so first position now carries a declared meaning.

    A null primary is a DECLINE, not an error: the prompt offers it
    ("if no candidate is credible, set primary to null and say why in notes")
    and D1 counts a decline as wrong. Returning it as an empty selection is
    what makes it score that way, rather than dropping the item from the
    denominator -- which would quietly turn caution into accuracy.

    A duplicate of the primary inside ``also`` is dropped rather than refused.
    The prompt forbids it, but a model that disobeys has still told us its
    first choice, and failing the whole item would discard a usable Acc@1
    measurement over a secondary-list defect.
    """
    if role != "proposer":
        raise QuerySpecError(
            f"reaction_pickup_v3 postprocesses the proposer role only; the "
            f"contract puts critic and meta out of scope, so role {role!r} is "
            "refused"
        )
    parsed = dict(parsed or {})
    picked: List[Dict[str, Any]] = []
    seen = set()

    def add(entry: Any, confidence: str) -> None:
        if not isinstance(entry, Mapping):
            return
        rid = str(entry.get("rxn_id", "") or "").strip()
        if not rid or rid in seen:
            return
        seen.add(rid)
        picked.append(
            {"id": rid, "confidence": confidence,
             "why": str(entry.get("rationale", "") or "")}
        )

    # "high" for the primary and "medium" for the rest is a RECORDING of the
    # prompt's own two-tier shape, not a model-reported confidence: @3 does not
    # ask for one. The 2026-12 mining showed the @2 confidence field carried no
    # usable signal (filtering to "high" LOWERED Acc@1 on two of three seats),
    # which is why @3 stopped asking and why nothing downstream may read these
    # as if the model had said them.
    if _pickup_v3_shape(spec) == "primary":
        add(parsed.get("primary"), "high")
        also = list(parsed.get("also") or ())
        if len(also) > PICKUP_V3_MAX_ALSO:
            raise InvalidOutput(
                f"reaction_pickup@3 proposer returned {len(also)} 'also' entries; "
                f"the answer schema allows at most {PICKUP_V3_MAX_ALSO}"
            )
        for entry in also:
            add(entry, "medium")
    else:
        picks = list(parsed.get("picked_reactions") or ())
        if len(picks) > PICKUP_MAX_PICKS:
            raise InvalidOutput(
                f"reaction_pickup@3 proposer returned {len(picks)} picks; the "
                f"answer schema allows at most {PICKUP_MAX_PICKS}"
            )
        # Emitted order, deliberately: below L5 the prompt does not nominate a
        # primary, so position 1 is whatever the model led with, and that is
        # what Acc@1 scores. Re-sorting here would invent an ordering the model
        # was never asked for and would make L5's "name a primary" change
        # unmeasurable against it.
        for entry in picks:
            add(entry, "medium")

    return {
        "picked": picked,
        "overall_confidence": None,
        "no_functional_content": False,
        "notes": str(parsed.get("notes", "") or ""),
    }


def ec_map_v1(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """EC: the generic rename, named so that the builtin invariant holds.

    ec_map's answer shapes ARE the package's generic ones with ``id_field: ec``
    -- ``picked[].ec`` and ``final_ecs`` -- so there is genuinely nothing to
    translate, and :func:`generic_postprocess` already does the whole job off
    ``id_field``.

    It exists as a NAMED adapter anyway because every builtin pairs a renderer
    with an adapter (``test_every_builtin_names_a_renderer_and_an_adapter_that
    _exist``), and satisfying that invariant explicitly is better than being the
    one builtin that relies on the unset-adapter fallback. A reader comparing
    ec_map with its neighbours should find the same two slots filled, and find
    here the reason this one is empty of logic rather than wondering whether a
    translation was forgotten.
    """
    return generic_postprocess(spec, role, parsed)


def ec_map_v2(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """EC, closed menu: the generic rename, and ``menu_gap`` dropped.

    The proposer and meta shapes are @1's and so are the package's generic ones
    with ``id_field: ec``; :func:`generic_postprocess` does all of that.

    The CRITIC answers with a sixth field @1 has no use for.  ``menu_gap`` says
    the annotation had a clear EC assignment and the MENU DID NOT CONTAIN IT --
    a retrieval failure rather than a council failure, and the cheap corpus-wide
    measurement of whether k=25 over ``candidates-current.tsv`` was deep enough.
    It is asked for because it is worth knowing, and DROPPED here because the
    engine's generic critic shape has five fields: a sixth reaching the engine
    would invite it to start interpreting a signal that is about retrieval, not
    about the council.  It is not lost -- ``calls.reply_parsed`` holds the reply
    in this query type's own vocabulary, which is where ``go_mf_adjudicate``'s
    research fields survive for the same reason.

    ``generic_postprocess`` is called rather than reimplemented, so the drop is
    a consequence of the generic shape having five keys rather than a list of
    fields kept here that would drift from it.
    """
    return generic_postprocess(spec, role, parsed)


def ec_map_v3(spec: Any, role: str, parsed: Mapping[str, Any]) -> Dict[str, Any]:
    """EC, closed menu WITH partial roll-ups: the rename, two critic fields gone.

    :func:`ec_map_v2`'s shape with a second research field on the critic.  @3's
    critic answers SEVEN fields; the engine's generic critic shape has five, and
    both extras are dropped:

    * ``menu_gap`` -- the annotation has a clear assignment the menu does not
      contain AT ANY LEVEL.  Narrower than @2's field of the same name by
      design: under @3 a missing leaf whose correct roll-up IS offered is not a
      gap.  A measurement about RETRIEVAL.
    * ``rollup_misuse`` -- the council answered at the wrong LEVEL of
      specificity, in either direction.  This is the measurement that decides
      whether @3 is an improvement on @2 or merely vaguer, and it cannot be read
      off the final ids: a set can sit at the wrong level while every id in it
      is chemically reasonable.  A measurement about the ANSWER'S LEVEL.

    Neither is about whether the COUNCIL was right, which is all the engine
    counts, and a generic shape carrying them would invite the engine to start
    interpreting them.  Both survive in full in ``calls.reply_parsed``, which
    holds the reply in this query type's own vocabulary -- the treatment
    ``go_mf_adjudicate`` gives its research fields and ``ec_map_v2`` gives
    ``menu_gap``.

    NOT HANDLED HERE, because this is the wrong layer: a verdict containing both
    a leaf and a roll-up that covers it.  An adapter sees one seat's reply, not
    the final set, and ``tally`` checks menu MEMBERSHIP with no notion of EC
    prefixes.  It is a post-hoc sweep over ``selected_ids``; see the query
    type's ``attribution``.
    """
    return generic_postprocess(spec, role, parsed)
