"""Ancestor structure for partial credit: GO from the DAG, EC from its digits.

WHERE THE GO DAG COMES FROM, AND WHY NOT ``go-basic.obo``.

The design names ``go-basic.obo`` as the source for ancestor-aware GO credit.
It is not on this host, but it does not need to be: Vibhav Setlur's
``go-candidates.jsonl`` -- the SAME file the GO menus are retrieved from --
carries ``typed_parents`` for all 41,378 terms, each edge labelled with its
relation, plus ``alt_ids``, ``depth``, ``namespace`` and ``definition``.  It
records ``source_release 2026-07-26`` and the ``source_sha256`` of the obo it
was derived from.

Deriving the closure from that file rather than a freshly downloaded obo is
the better choice on the merits, not merely the available one: the menus and
the scorer then share one ontology vintage.  Had I fetched today's obo, a term
obsoleted between July and December would be scorable but unreachable on the
menu, and the arm would lose points for a defect in neither the model nor the
prompt.  Measured on the frozen pilots: all 300 tuning gold GO terms are
present in this file, and all 300 are ``molecular_function``.

WHICH EDGES COUNT AS "ANCESTOR".

``is_a`` and ``part_of`` only, which is the GO consortium's own propagation
rule for annotation ("the true path rule" holds over exactly these two).  The
file also carries ``regulates``, ``positively_regulates`` and
``negatively_regulates`` (8,230 edges in total).  Those are DELIBERATELY
excluded: a term that regulates a function is not a less specific statement of
that function, and crediting it would reward an answer that is not merely
vaguer but about a different activity.  The included relations are recorded in
:data:`ANCESTOR_RELATIONS` and travel in every score payload, so a later
reader can tell which rule produced a number.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Tuple

from .ids import ec_id, go_id

GO_CANDIDATES = Path(
    "/home/chenry/Dropbox/Projects/VibhavOntology/program/studies"
    "/01_function_to_go/data/candidate/go-candidates.jsonl"
)

#: The two relations over which GO annotation propagates to parents.
ANCESTOR_RELATIONS = ("is_a", "part_of")


@dataclass(frozen=True)
class GoDag:
    """GO terms, their parents, and the ancestor closure over them."""

    parents: Mapping[str, FrozenSet[str]]
    alt_to_canonical: Mapping[str, str]
    namespace: Mapping[str, str]
    name: Mapping[str, str]
    depth: Mapping[str, int]
    source_release: str
    source_sha256: str
    relations: Tuple[str, ...] = ANCESTOR_RELATIONS
    #: Memo for :meth:`ancestors`.  A plain dict rather than ``lru_cache``
    #: because this dataclass holds mappings and is therefore unhashable, so a
    #: cached METHOD cannot key on ``self``.  Mutating the dict is permitted on
    #: a frozen dataclass; rebinding the field is not.
    _memo: Dict[str, FrozenSet[str]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def canonical(self, value: object) -> str:
        gid = go_id(value)
        return self.alt_to_canonical.get(gid, gid)

    def ancestors(self, term: str) -> FrozenSet[str]:
        """Every ancestor of *term*, EXCLUDING the term itself.

        Iterative rather than recursive, and guarded with a seen-set: the file
        declares a ``cycle_affected`` flag on some terms, so the graph is not
        assumed acyclic.
        """
        start = self.canonical(term)
        hit = self._memo.get(start)
        if hit is not None:
            return hit
        seen: set = set()
        stack = list(self.parents.get(start, ()))
        while stack:
            node = stack.pop()
            if node in seen or node == start:
                continue
            seen.add(node)
            stack.extend(self.parents.get(node, ()))
        out = frozenset(seen)
        self._memo[start] = out
        return out

    def closure(self, term: str) -> FrozenSet[str]:
        """*term* together with its ancestors."""
        return frozenset({self.canonical(term)}) | self.ancestors(term)

    def identity(self) -> Dict[str, object]:
        return {
            "source": str(GO_CANDIDATES),
            "source_release": self.source_release,
            "source_sha256": self.source_sha256,
            "terms": len(self.parents),
            "ancestor_relations": list(self.relations),
        }


def load_go_dag(
    path: Path = GO_CANDIDATES,
    *,
    relations: Iterable[str] = ANCESTOR_RELATIONS,
) -> GoDag:
    """Build the DAG from ``go-candidates.jsonl``.

    Obsolete terms are KEPT.  A model may legitimately answer with a term that
    was current when an annotation was made, and dropping it here would turn
    a scorable wrong answer into a crash.
    """
    keep = frozenset(relations)
    parents: Dict[str, FrozenSet[str]] = {}
    alt: Dict[str, str] = {}
    ns: Dict[str, str] = {}
    names: Dict[str, str] = {}
    depth: Dict[str, int] = {}
    release = ""
    digest = ""
    with open(path, encoding="utf8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            gid = go_id(r.get("go_id"))
            if not gid:
                continue
            parents[gid] = frozenset(
                go_id(p.get("parent"))
                for p in (r.get("typed_parents") or ())
                if p.get("relation") in keep and p.get("parent")
            )
            ns[gid] = str(r.get("namespace") or "")
            names[gid] = str(r.get("name") or "")
            if r.get("depth") is not None:
                depth[gid] = int(r["depth"])
            for a in r.get("alt_ids") or ():
                alt[go_id(a)] = gid
            release = release or str(r.get("source_release") or "")
            digest = digest or str(r.get("source_sha256") or "")
    if not parents:
        raise RuntimeError(
            f"{path} yielded no GO terms; refusing to score ancestor credit "
            "against an empty DAG (every partial credit would read 0.0)."
        )
    return GoDag(
        parents=parents,
        alt_to_canonical=alt,
        namespace=ns,
        name=names,
        depth=depth,
        source_release=release,
        source_sha256=digest,
        relations=tuple(keep),
    )


# ---------------------------------------------------------------------------
# EC depth
# ---------------------------------------------------------------------------


def ec_fields(value: object) -> Tuple[str, ...]:
    """``"1.1.1.1"`` -> ``("1", "1", "1", "1")``; ``"-"`` fields are kept."""
    return tuple(ec_id(value).split(".")) if ec_id(value) else ()


def ec_depth(value: object) -> int:
    """How many of the four EC fields are specified (``1.1.1.-`` -> 3)."""
    fields = ec_fields(value)
    if len(fields) != 4:
        return 0
    n = 0
    for f in fields:
        if f == "-":
            break
        n += 1
    return n


def ec_shared_depth(a: object, b: object) -> int:
    """How many leading EC fields *a* and *b* agree on.

    ``1.1.1.1`` vs ``1.1.1.27`` -> 3; vs ``1.2.1.1`` -> 1; vs ``2.1.1.1`` -> 0.
    A ``-`` field never matches a digit, so ``1.1.1.-`` vs ``1.1.1.1`` shares
    3 -- which is the whole point of offering roll-ups on the menu.
    """
    fa, fb = ec_fields(a), ec_fields(b)
    n = 0
    for x, y in zip(fa, fb):
        if x != y or x == "-":
            break
        n += 1
    return n


def ec_is_ancestor(candidate: object, gold: object) -> bool:
    """True when *candidate* is a correct PARTIAL of *gold*.

    ``1.1.1.-`` is an ancestor of ``1.1.1.27``.  A full EC is never an
    ancestor of another full EC, and a term is not its own ancestor.
    """
    cd, gd = ec_depth(candidate), ec_depth(gold)
    if cd == 0 or gd == 0 or cd >= gd:
        return False
    return ec_shared_depth(candidate, gold) == cd
