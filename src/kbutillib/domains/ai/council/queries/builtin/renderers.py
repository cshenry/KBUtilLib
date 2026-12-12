"""Verbatim ports of the two CONCORDIA prompt assemblies.

Both builtins render in Python rather than through :mod:`..template` because
the reference assemblies do things a ``string.Template`` cannot and should not
learn: fixed-width rank columns (``{rank:>2}``, ``{pos:>3}``), three-decimal
score formatting, a candidate segment that only appears when the entry carries
a definition, a top-20 cut that differs between the proposer and the later
roles, and -- for reaction pickup -- a system-prompt fragment and a pick cap
that both depend on how many candidates share the input's EC.  The PROMPTS
themselves are not here: they live in the query type's YAML, and this module
only reassembles them exactly as the reference did.

PROVENANCE.  Every string these functions interpolate into was read out of the
files below by ``yaml.safe_dump`` (see the ``attribution`` key of each shipped
YAML, which carries the same record), and the assembly logic below is a line
for line port of the cited ranges.  SHA-256 digests measured on poplar
(h100) on 2026-10-15.

GO molecular function -- renderer ``go_mf_v3``
    /scratch/chenry/go_council_v3/go_council_kit/go_council.py
    sha256 7a567823a1765f7fee93dd29a7a73a5c7f3c9509952cc72f36f43a1f26ca5ea1
    * 50-147   the six prompt constants (shipped in ``go_mf.yaml``)
    * 152-159  ``render_candidates()`` -> :func:`go_candidate_block`
    * 296-362  ``run_one()``: candidate blocks, vote table, reasoning block
    * 364-379  ``run_one()``: the critic prompt assembly
    * 431-448  ``run_one()``: the meta prompt assembly and the 1200-character
               JSON truncation of the critic payload

    Cross-check (SHA-256 pinned by the task, and it MATCHED):
    /scratch/jplfaria/CONCORDIA-live/scripts/go_council_pilot.py
    sha256 3563e97c9b32dce7934da341ce5b3ad2d072a215eabbfa5b4ff9306bc804559d
    Its PROPOSER_USER, CRITIC_SYSTEM, CRITIC_USER, META_SYSTEM and META_USER
    are byte-identical to the V3 kit's.  Its PROPOSER_SYSTEM and
    ``render_candidates()`` are NOT: the live pilot has moved past V3 to an
    origin-labelled menu ("retrieval" / "EC <n> lookup" / "name match").  That
    is a later generation of the query, so this renderer ports the V3 kit --
    the file the task names as the source -- and the divergence is recorded
    rather than silently merged.

Reaction pickup -- renderer ``reaction_pickup_v4``
    /scratch/jplfaria/CONCORDIA-live/concord/pickup_labeler_v4.py
    sha256 a6ecbe25217ae60fd01bd0227c70578797914999a79b5f4393328d01b364f36a
    * 29-95    SYSTEM_PROMPT_BASE, PROMISCUITY_HINT, USER_TEMPLATE
    * 98-130   ``_is_promiscuous()`` (EC threshold 4), ``_shuffled_candidates()``
               (V4 keeps upstream rank order), ``_render_candidates()``
    * 133-158  ``_call_one()``: the proposer assembly and the 5 -> 12 pick cap

    /scratch/jplfaria/CONCORDIA-live/concord/pickup_critic.py
    sha256 6d5d84440f5a4b9391bf7bf56378d4bae6ed4610497b69a9b8006058007ce6e4
    * 47-113   SYSTEM_PROMPT, USER_TEMPLATE
    * 116-169  ``_render_candidates_block()`` (top 20 by rank, the FULL
               rendering with equations, EC and scores -- not a short block),
               ``_render_vote_block()``, ``_render_rationale_block()``
    * 249-265  ``council_critique()``: the critic assembly

    /scratch/jplfaria/CONCORDIA-live/concord/pickup_meta.py
    sha256 f35ec296e045719fd600355ccfa94df004f4c6c61692cec2c2456cba972c2d97
    * 26-89    SYSTEM_PROMPT, USER_TEMPLATE
    * 92-174   the four block renderers, including ``_render_critic_block()``
    * 267-280  ``meta_reviewer()``: the meta assembly

    /scratch/jplfaria/CONCORDIA-live/concord/pickup_schema.py
    sha256 4e18d27d908dcc98f09522b210d013b7768561f88e42d6aca68aeb611762cfe4
    * 29-81    the answer field names, enums and caps the YAML's schemas encode

    /scratch/jplfaria/CONCORDIA-live/scripts/run_concordia_pickup_council_v4.py
    sha256 84101d14655502fcd991c5add772f615e0e8981d8531a25558e3785188e06951
    * 93-151   ``council_pick_v2()``: the vote table (every candidate id, zeros
               included), ``n_council_valid``, and the ``council_picks``
               payload the rationale block is rendered from

NOT A PORT: ``go_mf_adjudicate``.  The third renderer here asks a question
CONCORDIA never asked -- judge two finished ``go_mf`` mappings of one
annotation against a written mapping policy -- and its prompts were written
for ``go-mf-council-autoresearch-v1`` (Jane, 2026-11-16) rather than read out
of any reference file.  It reuses this module's assembly helpers because the
item it renders is the same item ``go_mf`` renders, which is the whole point:
same annotation, same menu, so the two councils are talking about one thing.
See ``go_mf_adjudicate_v1.yaml``'s ``attribution`` for the full record.

ALSO NOT A PORT: ``ec_map_v1``.  It asks for EC numbers, which CONCORDIA never
asked for, and it is the only renderer here that shows NO candidate block --
ec_map has no menu, because the seats GENERATE the EC numbers.  That is
precisely why it needs a renderer at all: a renderer-unset spec is required to
supply ``candidate_templates``, on the assumption that there is always a closed
menu to show.  Written by Miles on h100, 2026-11-29; see ``ec_map.yaml``'s
``attribution``.

AND ITS CLOSED-MENU SIBLING: ``ec_map_v2``, written 2026-11-30.  Same question,
same evidence, and a menu -- ``rank | EC | score | official name | reaction``,
modelled on ``go_mf@4``'s line with GO's definition column replaced by the
candidate's REACTION chemistry.  The pair exists so the campaign can measure
whether a retrieved menu helps EC assignment at all, so the two renderers are
deliberately the same assembly with and without a candidate block.  See
``ec_map_v2.yaml``'s ``attribution``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

from ...types import CouncilTask, MenuEntry
from ..errors import QuerySpecError
from ..template import (
    normalise_ballots,
    render_ballots,
    render_critic_json,
    render_votes,
)

__all__ = [
    "go_mf_v3",
    "go_mf_adjudicate",
    "reaction_pickup_v4",
    "ec_map_v1",
    "ec_map_v2",
    "ec_map_v3",
    "go_candidate_block",
    "ec_candidate_block",
    "ec_rollup_block",
    "ec_is_rollup",
    "ec_reaction",
    "EC_REACTION_CHARS",
    "EC_ROLLUP_KINDS",
    "EC_NO_ROLLUPS",
    "NO_TERMS",
    "pickup_candidate_block",
    "PICKUP_TOP_K",
    "PICKUP_PROMISCUITY_THRESHOLD",
    "PICKUP_PICK_CAP",
    "PICKUP_PROMISCUOUS_PICK_CAP",
    "reaction_pickup_v3",
    "pickup_v3_candidate_block",
    "pickup_v3_column_header",
    "PICKUP_V3_COLUMNS",
]

#: ``top_k`` in pickup_critic.council_critique and pickup_meta.meta_reviewer.
PICKUP_TOP_K = 20

#: ``threshold`` in pickup_labeler_v4._is_promiscuous -- lowered from 6 (v2)
#: to 4 (v3/v4) on the gold-62 failure analysis.
PICKUP_PROMISCUITY_THRESHOLD = 4

#: The prompt's pick caps.  Both are INSTRUCTIONS, not validation: the answer
#: schema allows 15, exactly as PickupOutput does in the reference.
PICKUP_PICK_CAP = 5
PICKUP_PROMISCUOUS_PICK_CAP = 12


def _ranked(menu: Sequence[MenuEntry]) -> List[MenuEntry]:
    """Menu entries in rank order.

    ``sorted(inp.candidates, key=lambda c: c.rank)`` in the reference, where
    ``rank`` is a required ``int >= 1``.  A council menu's rank is optional,
    so an entry without one sorts as 0 and keeps its relative position --
    Python's sort is stable, so an entirely unranked menu is left alone.
    """
    return sorted(menu or (), key=lambda entry: entry.rank if entry.rank is not None else 0)


def _n_valid(context: Mapping[str, Any]) -> int:
    """How many seats returned a usable ballot."""
    return sum(1 for b in normalise_ballots(context.get("ballots")) if b["status"] == "ok")


# ---------------------------------------------------------------------------
# GO molecular function
# ---------------------------------------------------------------------------


def go_candidate_block(
    menu: Sequence[MenuEntry], with_def: bool = True, with_score: bool = True
) -> str:
    """``go_council.render_candidates`` (lines 152-159).

    ``  {rank:>2} | {go_id} | {score:.3f} | {name}``, with ``| {def}``
    appended when the entry has a definition and *with_def* is set.  The short
    block the critic sees drops the score AND the definition
    (``go_council.run_one`` line 300).

    *with_score* is NOT in the reference and both reference callers leave it at
    its default, so ``go_mf``'s three versions render byte for byte as they
    did.  It exists for :func:`go_mf_adjudicate`, whose menu is
    ``rank | GO id | name | definition``: the adjudicators judge two finished
    mappings against a written policy, and a retrieval score is evidence about
    RETRIEVAL rather than about the policy -- showing it would nudge an
    adjudicator toward a high-scoring generic term in exactly the case
    (P3/P4) where the prompt asks them to report a menu gap instead.
    """
    lines = []
    for position, entry in enumerate(menu or (), start=1):
        rank = entry.rank if entry.rank is not None else position
        if not with_def:
            lines.append(f"  {rank:>2} | {entry.id} | {entry.label}")
            continue
        columns = [f"{rank:>2}", str(entry.id)]
        if with_score:
            score = 0.0 if entry.score is None else float(entry.score)
            columns.append(f"{score:.3f}")
        columns.append(str(entry.label))
        line = "  " + " | ".join(columns)
        if entry.description:
            line += f" | {entry.description}"
        lines.append(line)
    return "\n".join(lines)


def go_mf_v3(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one GO molecular-function prompt exactly as CONCORDIA V3 did."""
    evidence = task.evidence or {}
    text = str(evidence.get("text", "") or "")
    source = str(evidence.get("source", "") or "")

    if role == "proposer":
        role_spec = spec.roles["proposer"]
        return role_spec.system, role_spec.user.format(
            text=text, source=source, candidates=go_candidate_block(task.menu)
        )

    votes_block = render_votes(context.get("votes"))
    reasoning_block = render_ballots(context.get("ballots"))
    n_valid = _n_valid(context)

    if role == "critic":
        role_spec = spec.roles["critic"]
        return role_spec.system, role_spec.user.format(
            text=text,
            source=source,
            candidates=go_candidate_block(task.menu, with_def=False),
            votes=votes_block,
            n=n_valid,
            reasoning=reasoning_block,
        )

    if role == "meta":
        role_spec = spec.roles["meta"]
        return role_spec.system, role_spec.user.format(
            text=text,
            source=source,
            candidates=go_candidate_block(task.menu),
            votes=votes_block,
            n=n_valid,
            reasoning=reasoning_block,
            critic=render_critic_json(
                context.get("critic"), spec.critic_truncate_chars
            ),
        )

    raise QuerySpecError(f"go_mf_v3 cannot render role {role!r}")


# ---------------------------------------------------------------------------
# GO molecular function -- adjudicating two rival mappings
# ---------------------------------------------------------------------------

#: What an absent or empty ``answer_a`` / ``answer_b`` is shown as.
#:
#: The CALLER renders both answers -- one ``GO:xxxxxxx | name`` per line, or
#: this string when a side picked nothing -- and this renderer inserts what it
#: is given without reformatting it.  The constant is the fallback for a
#: MISSING field only, spelled the same way the caller spells it, so an item
#: assembled without one does not reach a model as a blank delimited block
#: that reads as "the menu is empty" rather than "this side picked nothing".
NO_TERMS = "(no terms)"


def go_mf_adjudicate(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one GO adjudication prompt: two rival mappings, one policy.

    Modelled on :func:`go_mf_v3` -- same evidence fields, same
    :func:`go_candidate_block` menu, same vote/ballot/critic blocks from
    :mod:`..template` -- and different from it in three ways:

    * the SYSTEM prompt is formatted too, because
      :data:`...go_tuning.policy.MAPPING_POLICY` is spliced into all three of
      them.  Every role therefore judges against one wording of the standard.
    * ``answer_a`` and ``answer_b`` come out of ``task.evidence`` already
      rendered, and go in as given (see :data:`NO_TERMS`).  Neither side's
      REASONING is rendered anywhere: the adjudicators are asked to judge the
      terms against the policy, not to be argued into one side's framing.
    * the menu drops the retrieval score (see :func:`go_candidate_block`).

    All three roles are given one field map, so a template may name any of
    ``{text}``, ``{source}``, ``{candidates}``, ``{answer_a}``, ``{answer_b}``
    and ``{policy}``, plus ``{n}``/``{votes}``/``{reasoning}`` for the critic
    and meta and ``{critic}`` for meta.  A template naming something else
    raises ``KeyError`` on the first render rather than silently emptying a
    block.
    """
    from ...go_tuning.policy import MAPPING_POLICY

    evidence = task.evidence or {}
    fields: Dict[str, Any] = {
        "text": str(evidence.get("text", "") or ""),
        "source": str(evidence.get("source", "") or ""),
        "answer_a": str(evidence.get("answer_a", "") or "") or NO_TERMS,
        "answer_b": str(evidence.get("answer_b", "") or "") or NO_TERMS,
        "candidates": go_candidate_block(task.menu, with_score=False),
        "policy": MAPPING_POLICY,
    }

    if role == "proposer":
        role_spec = spec.roles["proposer"]
        return role_spec.system.format(**fields), role_spec.user.format(**fields)

    if role in ("critic", "meta"):
        fields["votes"] = render_votes(context.get("votes"))
        fields["reasoning"] = render_ballots(context.get("ballots"))
        fields["n"] = _n_valid(context)
        if role == "meta":
            fields["critic"] = render_critic_json(
                context.get("critic"), spec.critic_truncate_chars
            )
        role_spec = spec.roles[role]
        return role_spec.system.format(**fields), role_spec.user.format(**fields)

    raise QuerySpecError(f"go_mf_adjudicate cannot render role {role!r}")


# ---------------------------------------------------------------------------
# Reaction pickup
# ---------------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    """``x if len(x) <= limit else x[:limit - 3] + "..."``, as in the reference."""
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _skos(value: Any) -> str:
    """The SKOS predicate without its ``skos:`` prefix.

    The reference holds a ``SkosPredicate`` str-enum and renders
    ``c.skos.value.replace("skos:", "")``; a menu entry carries the same
    string in its metadata, so the prefix is stripped here instead.
    """
    return str(value or "").replace("skos:", "")


def _pickup_fields(entry: MenuEntry) -> Dict[str, str]:
    """The six candidate columns, truncated exactly as the reference does."""
    metadata = entry.metadata or {}
    return {
        "name": _clip(str(entry.label or ""), 140),
        "ec": str(metadata.get("ec") or "") or "-",
        "score": f"{0.0 if entry.score is None else float(entry.score):.3f}",
        "skos": _skos(metadata.get("skos")),
        "equation": _clip(str(metadata.get("equation") or ""), 220),
    }


def pickup_candidate_block(
    menu: Sequence[MenuEntry], top_k: int = 0, by_position: bool = False
) -> str:
    """The pickup candidate block.

    Two callers, one line format.  The PROPOSER
    (``pickup_labeler_v4._render_candidates``) numbers by POSITION over the
    whole menu; the critic and meta
    (``pickup_{critic,meta}._render_candidates_block``) print the entry's own
    rank and cut to the top *top_k*.  Both pad the number to width 3.
    """
    entries = _ranked(menu)
    if top_k:
        entries = entries[:top_k]
    lines = []
    for position, entry in enumerate(entries, start=1):
        number = position if by_position else (entry.rank if entry.rank is not None else position)
        f = _pickup_fields(entry)
        lines.append(
            f"  {number:>3} | {entry.id} | {f['name']} | {f['ec']} | "
            f"{f['score']} | {f['skos']} | {f['equation']}"
        )
    return "\n".join(lines)


def _pickup_is_promiscuous(entity_ec: str, menu: Sequence[MenuEntry]) -> Tuple[bool, int]:
    """``pickup_labeler_v4._is_promiscuous`` (lines 98-108).

    Counts candidates one of whose semicolon-separated ECs equals the input's,
    over the WHOLE menu rather than the top 20.
    """
    desc_ec = (entity_ec or "").strip()
    if not desc_ec:
        return False, 0
    n_same = 0
    for entry in menu or ():
        raw = str((entry.metadata or {}).get("ec") or "")
        if desc_ec in [part.strip() for part in raw.split(";")]:
            n_same += 1
    return n_same >= PICKUP_PROMISCUITY_THRESHOLD, n_same


def pickup_vote_block(menu: Sequence[MenuEntry], votes: Mapping[str, int]) -> str:
    """``pickup_{critic,meta}._render_vote_block``.

    Every top-20 candidate in rank order, ZEROS INCLUDED -- the critic is
    asked to judge the rejections as well as the picks, so an id missing from
    the table would be an id it cannot rule on.
    """
    votes = votes or {}
    return "\n".join(
        f"  {entry.id}: {int(votes.get(entry.id, 0))}"
        for entry in _ranked(menu)[:PICKUP_TOP_K]
    )


def pickup_rationale_block(ballots: Any) -> str:
    """``pickup_{critic,meta}._render_rationale_block``."""
    lines: List[str] = []
    for ballot in normalise_ballots(ballots):
        seat = ballot["seat"]
        if ballot["status"] != "ok":
            error = ballot["error"] or {}
            kind = str(error.get("kind") or "error")
            message = str(error.get("message") or "")
            lines.append(
                f"  - {seat}: ERROR " + (f"{kind}: {message}" if message else kind)
            )
            continue
        overall = ballot["overall_confidence"]
        if not ballot["picks"]:
            lines.append(f"  - {seat} [overall={overall}]: picked NOTHING")
            note = (ballot["notes"] or "").strip()
            if note:
                lines.append(f"      notes: {note[:200]}")
            continue
        lines.append(f"  - {seat} [overall={overall}]:")
        for pick in ballot["picks"]:
            lines.append(
                f"      {pick['id']} [{pick['confidence']}] -- {pick['why'][:240]}"
            )
    return "\n".join(lines)


def pickup_critic_block(critic: Mapping[str, Any]) -> str:
    """``pickup_meta._render_critic_block`` (lines 145-174).

    Reads the REFERENCE critic reply, which the pickup adapter keeps under
    ``"raw"`` precisely so this block can still be rendered after the reply
    has been mapped to the generic critic shape.
    """
    critic = dict(critic or {})
    critic = dict(critic.get("raw") or critic)
    if critic.get("error"):
        return f"  CRITIC FAILED: {critic['error']}"
    lines: List[str] = []
    overall_note = str(critic.get("overall_note") or "").strip()
    if overall_note:
        lines.append(f"  overall_note: {overall_note}")
    crits = critic.get("per_reaction_critique") or []
    if crits:
        lines.append("  per_reaction_critique:")
        for item in crits:
            rid = item.get("rxn_id", "?")
            votes = item.get("council_vote_count", 0)
            verdict = item.get("critic_verdict", "?")
            reason = str(item.get("critic_reason") or "")[:300]
            lines.append(f"    - {rid} (votes={votes}, verdict={verdict}): {reason}")
    missed = critic.get("missed_picks") or []
    if missed:
        lines.append(
            "  missed_picks (candidates with 0 council votes the critic thinks were missed):"
        )
        for item in missed:
            rid = item.get("rxn_id", "?")
            reason = str(item.get("reason") or "")[:300]
            lines.append(f"    - {rid}: {reason}")
    elif crits:
        lines.append("  missed_picks: none")
    if not lines:
        return "  (no critic output available)"
    return "\n".join(lines)


def reaction_pickup_v4(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one reaction-pickup prompt exactly as CONCORDIA V4 did."""
    evidence = task.evidence or {}
    gene_id = str(evidence.get("gene_id", "") or "")
    description = str(evidence.get("description", "") or "")
    raw_ec = str(evidence.get("ec", "") or "")
    ec = raw_ec if raw_ec else "(none)"

    if role == "proposer":
        role_spec = spec.roles["proposer"]
        promiscuous, n_same_ec = _pickup_is_promiscuous(raw_ec, task.menu)
        system = role_spec.system
        pick_cap = PICKUP_PICK_CAP
        if promiscuous:
            hint = role_spec.fragments.get("promiscuity_hint")
            if not hint:
                raise QuerySpecError(
                    f"query type {spec.name!r} names renderer reaction_pickup_v4 but "
                    "its proposer role ships no 'promiscuity_hint' fragment"
                )
            system = system + hint.format(
                n_same_ec=n_same_ec, top_k=len(task.menu or ()), ec=raw_ec
            )
            pick_cap = PICKUP_PROMISCUOUS_PICK_CAP
        return system, role_spec.user.format(
            gene_id=gene_id,
            description=description,
            ec=ec,
            candidates=pickup_candidate_block(task.menu, by_position=True),
            pick_cap=pick_cap,
        )

    candidates_block = pickup_candidate_block(task.menu, top_k=PICKUP_TOP_K)
    n_cands = min(PICKUP_TOP_K, len(task.menu or ()))
    # ``n_valid if n_valid else 5``: the reference falls back to its council
    # size when the aggregate did not record one.
    n_valid = _n_valid(context) or 5
    vote_block = pickup_vote_block(task.menu, context.get("votes") or {})
    rationale_block = pickup_rationale_block(context.get("ballots"))

    if role == "critic":
        role_spec = spec.roles["critic"]
        return role_spec.system, role_spec.user.format(
            gene_id=gene_id,
            description=description,
            ec=ec,
            n_cands=n_cands,
            n_valid=n_valid,
            candidates_block=candidates_block,
            vote_block=vote_block,
            rationale_block=rationale_block,
        )

    if role == "meta":
        role_spec = spec.roles["meta"]
        return role_spec.system, role_spec.user.format(
            gene_id=gene_id,
            description=description,
            ec=ec,
            n_cands=n_cands,
            n_valid=n_valid,
            candidates_block=candidates_block,
            vote_block=vote_block,
            rationale_block=rationale_block,
            critic_block=pickup_critic_block(context.get("critic") or {}),
        )

    raise QuerySpecError(f"reaction_pickup_v4 cannot render role {role!r}")


# ---------------------------------------------------------------------------
# Reaction pickup @3 -- CONTRACT-rev2-2026-12-10 section 5
# ---------------------------------------------------------------------------

#: The @3 candidate columns, in render order. PRESENCE is declared by the
#: spec's ``menu_fields``; ORDER is fixed here, because the order is part of
#: the prompt the column header promises.
#:
#: This is how the ladder's rungs differ in the candidate block without a
#: renderer per rung: L1-L3 declare ``[ec, equation]``, L4 adds ``aliases``,
#: L6 adds ``tags``. A rung is therefore a statement by its spec rather than a
#: flag read out of a runner, and the prompt hash distinguishes the rungs
#: because the rendered text differs.
PICKUP_V3_COLUMNS: Tuple[str, ...] = ("aliases", "ec", "tags", "equation")

#: Why the @2 columns are gone, each for a measured reason (contract section 5,
#: "Removed columns"): the retrieval score was labelled "[0,1]" in the prompt
#: and renders as 19.556, and the order already carries it; SKOS is blank on
#: every Type 1 entry by construction; the EC line in the header always read
#: "(none)"; and "shuffled order" was false -- V4 preserves upstream rank.
PICKUP_V3_DROPPED = ("fused_score", "skos", "header_ec", "shuffled_order_claim")


def _pickup_v3_fields(entry: MenuEntry) -> Dict[str, str]:
    """The @3 candidate columns, read from the menu rather than recomputed.

    ``menus v3`` resolves the equation (compound names, short compartment
    tags), the aliases and the TEMPLATE/CORE tags at BUILD time and stores
    them in metadata, so this renderer has no ModelSEEDDatabase dependency and
    a prompt is reproducible from the menus file alone.

    ``equation`` is read from ``metadata["equation"]`` -- the key @2 also read
    and which the v1/v2 menus never populated, leaving the column empty on all
    20,000 entries and making two arms identical to base. It is NOT clipped:
    a truncated equation reads as a COMPLETE and WRONG equation, so an
    over-long candidate is shortened by its compound names upstream instead.
    """
    metadata = entry.metadata or {}
    aliases = metadata.get("aliases") or ()
    if isinstance(aliases, str):
        aliases = [aliases]
    return {
        "name": _clip(str(entry.label or entry.id or ""), 140),
        "aliases": "; ".join(str(a) for a in aliases),
        "ec": str(metadata.get("ec") or "") or "-",
        "tags": str(metadata.get("tags") or "") or "-",
        "equation": str(metadata.get("equation") or ""),
    }


def pickup_v3_candidate_block(
    menu: Sequence[MenuEntry], columns: Sequence[str], top_k: int = 0
) -> str:
    """The @3 candidate table: one line per candidate, numbered by position."""
    show = [c for c in PICKUP_V3_COLUMNS if c in set(columns)]
    entries = _ranked(menu)
    if top_k:
        entries = entries[:top_k]
    lines = []
    for position, entry in enumerate(entries, start=1):
        f = _pickup_v3_fields(entry)
        line = f"  {position:>2} | {entry.id} | {f['name']}"
        if "aliases" in show and f["aliases"]:
            line += f" (also: {f['aliases']})"
        for column in show:
            if column == "aliases":
                continue
            line += f" | {f[column]}"
        lines.append(line)
    return "\n".join(lines)


def pickup_v3_column_header(columns: Sequence[str]) -> str:
    """The header line the candidate block promises, from the same column set."""
    show = [c for c in PICKUP_V3_COLUMNS if c in set(columns)]
    parts = ["  # ", "rxn_id", "name (also: other names)" if "aliases" in show else "name"]
    parts += [{"ec": "EC", "tags": "tags", "equation": "equation"}[c]
              for c in show if c != "aliases"]
    return " | ".join(parts)


def reaction_pickup_v3(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one ``reaction_pickup@3`` prompt (contract section 5).

    PROPOSER ONLY, deliberately. The contract puts the critic and meta roles
    out of scope -- "solo seats only" -- and a renderer that silently rendered
    a role the design excluded would let a council be run that nobody specified.

    Differences from @2 beyond the columns: no ``gene_id`` and no EC line in
    the user text (the EC header always read "(none)"), and no promiscuity
    fragment. The promiscuity hint relaxed the pick cap to 12 to encourage
    MORE picks; @3's output is one primary plus up to four "also", which is the
    contract's answer to the same over-production the hint was amplifying.
    """
    if role != "proposer":
        raise QuerySpecError(
            f"reaction_pickup_v3 renders the proposer role only; the contract "
            f"puts critic and meta out of scope (solo seats), so role {role!r} "
            "is refused rather than rendered"
        )
    evidence = task.evidence or {}
    description = str(evidence.get("description", "") or "")
    role_spec = spec.roles["proposer"]
    columns = list(spec.menu_fields or PICKUP_V3_COLUMNS)
    return role_spec.system, role_spec.user.format(
        description=description,
        header=pickup_v3_column_header(columns),
        candidates=pickup_v3_candidate_block(task.menu, columns),
    )


# ---------------------------------------------------------------------------
# EC assignment -- the one builtin with NO menu
# ---------------------------------------------------------------------------


def ec_map_v1(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one EC-assignment prompt.

    The only builtin renderer that shows NO candidate block, because ec_map has
    no menu: the seats generate EC numbers rather than picking from a closed
    list. That is also why ec_map cannot be a template-rendered spec -- a
    renderer-unset spec is required to supply ``candidate_templates``, on the
    assumption that there is always a menu to show.

    Otherwise this is ``go_mf_v3``'s shape with the candidates dropped: the
    proposer sees only the annotation, the critic adds the vote table and the
    ballots, and meta adds the critic's audit.
    """
    evidence = task.evidence or {}
    text = str(evidence.get("description", "") or "")
    source = str(evidence.get("source", "") or "")

    if role == "proposer":
        role_spec = spec.roles["proposer"]
        return role_spec.system, role_spec.user.format(text=text, source=source)

    votes_block = render_votes(context.get("votes"))
    reasoning_block = render_ballots(context.get("ballots"))
    n_valid = _n_valid(context)

    if role == "critic":
        role_spec = spec.roles["critic"]
        return role_spec.system, role_spec.user.format(
            text=text, source=source, votes=votes_block, n=n_valid,
            reasoning=reasoning_block,
        )

    if role == "meta":
        role_spec = spec.roles["meta"]
        return role_spec.system, role_spec.user.format(
            text=text, source=source, votes=votes_block, n=n_valid,
            reasoning=reasoning_block,
            critic=render_critic_json(context.get("critic"), spec.critic_truncate_chars),
        )

    raise QuerySpecError(f"ec_map_v1 cannot render role {role!r}")


# ---------------------------------------------------------------------------
# EC assignment -- the closed-menu sibling
# ---------------------------------------------------------------------------

#: How many characters of a candidate's reaction chemistry reach the prompt.
#:
#: Measured on ``candidates-current.tsv`` of
#: ``ec-foundation-v1-2026-10-26-explorenz-2026.07-r3``: the reaction field is
#: present on 100% of the 6,972 current entries, median 80 characters, p90 210,
#: max 1,765.  300 therefore passes the overwhelming majority intact and bounds
#: the tail, which is the column that would otherwise set the prompt's size.
EC_REACTION_CHARS = 300


def ec_reaction(text: str, limit: int = EC_REACTION_CHARS) -> str:
    """One menu line's worth of reaction chemistry, bounded at *limit*.

    ENZYME separates a candidate's several reactions with ``;;``.  Those are
    CUT AT THE SEPARATOR rather than mid-string, and the count of what was
    dropped is stated:

        ``A + B = C + D ;; E + F = G (+2 more)``

    That matters more here than a character budget usually does.  An equation
    truncated in the middle reads as a COMPLETE and WRONG equation -- "A + B =
    C" where the truth was "A + B = C + D" -- and a seat asked to judge the
    chemistry would be judging chemistry that was never claimed.  Only the
    degenerate case, a single reaction longer than *limit* on its own, is cut
    mid-string, and that one keeps the reference's ``"..."`` marker so it is
    visibly incomplete (``_clip``).
    """
    parts = [part.strip() for part in str(text or "").split(";;")]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    if len(parts) == 1:
        return _clip(parts[0], limit)
    kept: List[str] = []
    used = 0
    for part in parts:
        extra = len(part) + (4 if kept else 0)
        if kept and used + extra > limit:
            break
        kept.append(part)
        used += extra
    if not kept:  # the first reaction alone is over budget
        return _clip(parts[0], limit) + f" (+{len(parts) - 1} more)"
    line = " ;; ".join(kept)
    dropped = len(parts) - len(kept)
    return line + (f" (+{dropped} more)" if dropped else "")


#: ``metadata.kind`` of the two roll-up depths ``ec_map@3`` puts on its menu.
#:
#: ``"rollup3"`` is a sub-subclass (``1.1.1.-``), ``"rollup2"`` a subclass
#: (``1.1.-.-``).  A LEAF carries ``"leaf"`` or, as in every ``ec_map@2`` menu,
#: no ``kind`` at all -- so :func:`ec_is_rollup` answers False for an entry
#: built before this existed, which is what keeps @2 renderable byte for byte.
EC_ROLLUP_KINDS = ("rollup3", "rollup2")

#: What an EMPTY roll-up list is shown as.
#:
#: A delimited blank block reads as "this section is broken", and a model shown
#: one has to guess whether it may invent a roll-up.  Spelling it out costs one
#: line.  In practice it never fires on the 2026-11 corpus -- a 25-leaf menu
#: always yields at least one prefix at each depth -- so this is the defensive
#: case only.
EC_NO_ROLLUPS = "  (none offered for this item)"


def ec_is_rollup(entry: MenuEntry) -> bool:
    """Is *entry* a partial-EC roll-up rather than an ENZYME leaf?"""
    return str((entry.metadata or {}).get("kind") or "") in EC_ROLLUP_KINDS


def ec_rollup_block(menu: Sequence[MenuEntry], kind: str) -> str:
    """The roll-up section of an ``ec_map@3`` menu: ``EC | heading | coverage``.

    A different line format from :func:`ec_candidate_block`, on purpose.

    * NO RANK, because a roll-up is not retrieved.  It is derived from the
      leaves, so a rank column would be inventing an ordering and inviting the
      model to read one.
    * NO RETRIEVAL SCORE, for the same reason.
    * NO REACTION, because a roll-up HAS no single reaction and there is no
      honest thing to put there.  Synthesising one from the leaves it covers
      would be fabricated chemistry presented in the column the prompt tells
      every seat to treat as primary evidence -- the worst available option.
      Leaving it blank would waste the column and read as missing data.

      What goes there instead is HOW MANY leaf candidates on THIS menu fall
      under the roll-up.  That is derived from the menu itself, so it invents
      nothing, and it is the one number a seat actually needs: it says how much
      the roll-up is generalising over, which is exactly the judgement
      "is the chemistry settled at this level?" requires.

    The LABEL is ENZYME's own heading for that class node, read out of
    ``enzclass.txt`` by the menu builder (see the query type's ``attribution``
    for release and sha256).  A SUB-SUBCLASS label arrives already qualified by
    its parent subclass's heading -- ``"Acting on the CH-OH group of donors /
    With NAD(+) or NADP(+) as acceptor"`` -- because ENZYME's sub-subclass
    headings are not unique on their own: 43.5% of them are shared with another
    id, and before the fix 36.2% of the 5,000 menus offered two or more roll-ups
    whose labels were byte-identical.  That qualification happens in the BUILDER
    rather than here, because it needs the heading table and this function must
    not acquire a dependency on an ExPASy file.  An entry whose label the
    builder could not resolve says so rather than carrying a guessed one.
    """
    if kind not in EC_ROLLUP_KINDS:
        raise QuerySpecError(
            f"ec_rollup_block: unknown roll-up kind {kind!r}; "
            f"expected one of {', '.join(EC_ROLLUP_KINDS)}"
        )
    lines = []
    for entry in menu or ():
        if str((entry.metadata or {}).get("kind") or "") != kind:
            continue
        covers = (entry.metadata or {}).get("covers_n_leaves")
        try:
            n = int(covers)
        except (TypeError, ValueError):
            n = 0
        coverage = (
            f"{n} candidate{'' if n == 1 else 's'} above"
            if n
            else "no candidates above"
        )
        lines.append(f"  {entry.id} | {entry.label} | {coverage}")
    return "\n".join(lines) if lines else EC_NO_ROLLUPS


def ec_candidate_block(
    menu: Sequence[MenuEntry],
    with_reaction: bool = True,
    with_score: bool = True,
    reaction_chars: int = EC_REACTION_CHARS,
    skip_rollups: bool = False,
) -> str:
    """The EC menu block: ``rank | EC | score | official name | reaction``.

    :func:`go_candidate_block`'s shape with GO's definition column replaced by
    the candidate's reaction, because ``go_mf@4`` is the closest analogue --
    closed menu, one id per line, ``rank | id | score | name | definition`` --
    and a second line format would make the two councils in this campaign
    harder to read side by side than they need to be.

    THE TWO REDUCTIONS ARE NOT go_mf's, and the difference is deliberate.
    ``go_mf``'s critic drops the definition AND the score; ``ec_map@2``'s critic
    drops the SCORE and KEEPS THE REACTION (``rank | EC | official name |
    reaction``).

    * Keeping the reaction, which costs real tokens: the critic's FIRST named
      duty in this query type is to catch over-assignment to a candidate that
      resembles the annotation in wording and not in chemistry.  Asking a role
      to audit the chemistry while hiding the chemistry would make its prompt
      self-contradicting, and it would have to defer to the proposers'
      rationales -- i.e. audit the council's account of the evidence instead of
      the evidence.  GO's critic can drop its definitions because its job is
      stated in terms of wording overlap; this one's is not.
    * Dropping the score, which costs nothing: it is evidence about RETRIEVAL,
      and the bias the critic exists to catch is exactly deference to a
      high-ranked candidate.  Showing it would nudge the auditor toward the
      thing being audited.  Same reasoning, and the same ``with_score=False``,
      as :func:`go_candidate_block` applies for ``go_mf_adjudicate``.

    ``with_reaction=False`` is therefore unused by ``ec_map@2``'s three roles.
    It stays available because the reaction column is the one knob worth turning
    if a @2 run proves too expensive, and a role-level ablation should be a
    renderer change rather than a new candidate-block function.

    *skip_rollups* drops ``ec_map@3``'s partial-EC entries, which are rendered
    separately by :func:`ec_rollup_block` because they have a different line
    format and no reaction.  It defaults FALSE so that ``ec_map@2``'s three
    calls are provably unchanged: @2's menus carry no roll-up entry, so both
    settings render the same bytes for @2, and the default is the one that
    cannot have altered a spec with a pilot running against it.
    """
    lines = []
    position = 0
    for entry in menu or ():
        if skip_rollups and ec_is_rollup(entry):
            continue
        position += 1
        rank = entry.rank if entry.rank is not None else position
        columns = [f"{rank:>2}", str(entry.id)]
        if with_score:
            score = 0.0 if entry.score is None else float(entry.score)
            columns.append(f"{score:.3f}")
        columns.append(str(entry.label))
        line = "  " + " | ".join(columns)
        if with_reaction:
            reaction = ec_reaction(entry.description, reaction_chars)
            if reaction:
                line += f" | {reaction}"
        lines.append(line)
    return "\n".join(lines)


def ec_map_v2(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one closed-menu EC-assignment prompt.

    :func:`ec_map_v1`'s assembly -- same ``description``/``source`` evidence,
    same vote, ballot and critic blocks -- with the candidate block that @1 has
    no way to show put back in.  The proposer and meta see the full menu with
    the chemistry; the critic sees the short one.  See ``ec_map_v2.yaml``'s
    ``attribution`` for what else differs between the two versions.
    """
    evidence = task.evidence or {}
    text = str(evidence.get("description", "") or "")
    source = str(evidence.get("source", "") or "")

    if role == "proposer":
        role_spec = spec.roles["proposer"]
        return role_spec.system, role_spec.user.format(
            text=text, source=source, candidates=ec_candidate_block(task.menu)
        )

    votes_block = render_votes(context.get("votes"))
    reasoning_block = render_ballots(context.get("ballots"))
    n_valid = _n_valid(context)

    if role == "critic":
        role_spec = spec.roles["critic"]
        return role_spec.system, role_spec.user.format(
            text=text,
            source=source,
            candidates=ec_candidate_block(task.menu, with_score=False),
            votes=votes_block,
            n=n_valid,
            reasoning=reasoning_block,
        )

    if role == "meta":
        role_spec = spec.roles["meta"]
        return role_spec.system, role_spec.user.format(
            text=text,
            source=source,
            candidates=ec_candidate_block(task.menu),
            votes=votes_block,
            n=n_valid,
            reasoning=reasoning_block,
            critic=render_critic_json(
                context.get("critic"), spec.critic_truncate_chars
            ),
        )

    raise QuerySpecError(f"ec_map_v2 cannot render role {role!r}")


# ---------------------------------------------------------------------------
# EC assignment -- closed menu WITH selectable partial-EC roll-ups
# ---------------------------------------------------------------------------


def ec_map_v3(
    spec: Any, role: str, task: CouncilTask, context: Mapping[str, Any]
) -> Tuple[str, str]:
    """Render one EC prompt over a menu of leaves PLUS partial-EC roll-ups.

    :func:`ec_map_v2`'s assembly with the one menu block split into THREE, so
    each role is given ``{candidates}`` (the ENZYME leaves, as in @2),
    ``{rollups3}`` (sub-subclass, ``1.1.1.-``) and ``{rollups2}`` (subclass,
    ``1.1.-.-``).

    THREE BLOCKS RATHER THAN ONE, and that is the whole formatting decision.
    A roll-up line carries no rank, no score and no reaction, and means
    something different from a leaf line -- "the chemistry is settled to here"
    rather than "this enzyme". Interleaving the two in one list would put two
    kinds of claim under one set of column headings, which is how a model comes
    to read a roll-up's coverage count as a retrieval score. Separate sections
    also let the YAML carry the sentence that explains each one, which keeps
    every word a seat is shown inside the versioned query type.

    Leaves first, then sub-subclass, then subclass -- most specific first, so
    the ordering states the preference the prompt then spells out. It is also
    the order the engine will select in: a closed-menu verdict is menu-ordered
    (``decide.py``), so a leaf and a roll-up both surviving come out leaf-first.
    """
    evidence = task.evidence or {}
    fields: Dict[str, Any] = {
        "text": str(evidence.get("description", "") or ""),
        "source": str(evidence.get("source", "") or ""),
        "rollups3": ec_rollup_block(task.menu, "rollup3"),
        "rollups2": ec_rollup_block(task.menu, "rollup2"),
    }

    if role == "proposer":
        role_spec = spec.roles["proposer"]
        return role_spec.system, role_spec.user.format(
            candidates=ec_candidate_block(task.menu, skip_rollups=True), **fields
        )

    fields["votes"] = render_votes(context.get("votes"))
    fields["reasoning"] = render_ballots(context.get("ballots"))
    fields["n"] = _n_valid(context)

    if role == "critic":
        role_spec = spec.roles["critic"]
        return role_spec.system, role_spec.user.format(
            candidates=ec_candidate_block(
                task.menu, with_score=False, skip_rollups=True
            ),
            **fields,
        )

    if role == "meta":
        role_spec = spec.roles["meta"]
        fields["critic"] = render_critic_json(
            context.get("critic"), spec.critic_truncate_chars
        )
        return role_spec.system, role_spec.user.format(
            candidates=ec_candidate_block(task.menu, skip_rollups=True), **fields
        )

    raise QuerySpecError(f"ec_map_v3 cannot render role {role!r}")
