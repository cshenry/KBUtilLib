"""Gold scoring for all three query types of the tuning sweep.

This EXTENDS ``go_tuning/score.py`` rather than replacing it.  That module's
primitives are reused unchanged and are not re-derived here:

* :func:`..go_tuning.score.paired_bootstrap` -- already fully generic over
  ``{item_id: bool}`` plus an entity grouping, so it serves all three query
  types without modification.  Its grouping argument matters here for the same
  reason it mattered there: two menus for one protein are correlated, and
  treating them as independent shrinks the interval until a protein that
  happens to appear twice can decide an arm.
* Its decline convention -- an ``ok`` item with an EMPTY selected set is a
  DECLINE; an item that errored is NOT a decline, because nobody decided it.
  Collapsing the two lets a model whose calls fail look like a model that got
  cautious.

WHAT IS NEW, AND THE JUDGEMENT IN EACH.

**EC -- exact plus depth credit.**  ``shared_depth / 4``, where shared depth is
the number of leading fields the answer and the gold agree on.  Reported
ALONGSIDE exact accuracy and never instead of it, because depth credit is
generous in a specific way: a confidently wrong leaf (``1.1.1.27`` for gold
``1.1.1.1``) and an honestly vague roll-up (``1.1.1.-``) both score 0.75, and
those are different behaviours.  :data:`ECScore.answer_depth` separates them,
and per-level correctness is reported so the conventional "correct to 3
fields" figure is available without recomputation.

**GO -- exact plus ancestor-aware credit.**  Three quantities, because no one
of them is honest alone.  ``ancestor_credit`` rewards a parent in proportion
to how far up it sits (``depth(answer)/depth(gold)``) and treats an
OVER-specific answer symmetrically; ``closure_jaccard`` is the graceful
fallback that scores a cousin term above an unrelated one; ``exact`` is the
primary.  Credit flows over ``is_a``/``part_of`` only -- see
:mod:`.ontology` for why ``regulates`` is excluded.

**Reactions -- exact set plus Jaccard.**  Gold is a SET (a role may map to
several template reactions), so exact means set equality, and Jaccard is the
partial.

**McNemar, implemented here.**  Exact two-sided binomial on the discordant
pairs, with no SciPy import: discordant counts in this study are at most a few
hundred, so the exact sum is cheap, and keeping the dependency out preserves
this package's rule that importing it stays free.  McNemar answers the
question the sweep actually asks of two arms on the same items -- "did the
change flip more items to right than to wrong" -- which a bootstrap on the
difference of means does not, because it conditions on the discordant pairs
rather than on the accuracy difference.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from .ids import normalise_set
from .ontology import GoDag, ec_depth, ec_is_ancestor, ec_shared_depth

#: ``status`` values that mean the seat produced a usable decision.
OK = "ok"


@dataclass(frozen=True)
class ItemAnswer:
    """One arm's answer to one item.

    *ranked* is the ordered id list when the arm was asked for a ranked
    output; empty for single-answer arms.  *selected* is the unordered set the
    verdict settled on.  Both are normalised by the caller via
    :func:`.ids.normalise_set`, so an ``EC:`` prefix or a ``_c`` compartment
    suffix cannot reach a comparison.
    """

    item_id: str
    status: str = OK
    selected: FrozenSet[str] = frozenset()
    ranked: Tuple[str, ...] = ()

    @property
    def declined(self) -> bool:
        return self.status == OK and not self.selected

    @property
    def errored(self) -> bool:
        return self.status != OK


# ---------------------------------------------------------------------------
# per-item credit, by query type
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Credit:
    """What one item earned, with every component kept separate."""

    item_id: str
    exact: bool
    partial: float
    extra: Mapping[str, object] = field(default_factory=dict)
    declined: bool = False
    errored: bool = False

    @property
    def scorable(self) -> bool:
        """An errored item is not a measurement; a decline is."""
        return not self.errored


def _best(selected: Iterable[str], gold: Iterable[str], key) -> Tuple[str, float]:
    """The selected id scoring highest against any gold id, and its score."""
    best_id, best = "", 0.0
    for s in selected:
        for g in gold:
            v = key(s, g)
            if v > best:
                best_id, best = s, v
    return best_id, best


def credit_ec(answer: ItemAnswer, gold: FrozenSet[str]) -> Credit:
    """Exact match, plus ``shared_depth / 4`` partial credit."""
    sel = answer.selected
    exact = bool(sel) and sel == gold
    best_id, shared = _best(sel, gold, lambda s, g: float(ec_shared_depth(s, g)))
    gold_one = next(iter(sorted(gold)), "")
    return Credit(
        item_id=answer.item_id,
        exact=exact,
        partial=1.0 if exact else shared / 4.0,
        declined=answer.declined,
        errored=answer.errored,
        extra={
            "shared_depth": int(shared),
            # Level-wise correctness: the conventional "correct to k fields"
            # reporting, so it never has to be recomputed from partial credit.
            "correct_at": {k: bool(shared >= k) for k in (1, 2, 3, 4)},
            "answer_depth": ec_depth(best_id),
            "gold_depth": ec_depth(gold_one),
            # A roll-up that is a true partial of the gold, as opposed to a
            # wrong leaf that happens to share three fields.
            "is_partial_answer": bool(best_id) and ec_is_ancestor(best_id, gold_one),
            "n_selected": len(sel),
        },
    )


def credit_go(answer: ItemAnswer, gold: FrozenSet[str], dag: GoDag) -> Credit:
    """Exact match, plus ancestor-aware credit and closure Jaccard."""
    sel = frozenset(dag.canonical(s) for s in answer.selected)
    gold = frozenset(dag.canonical(g) for g in gold)
    exact = bool(sel) and sel == gold

    def _anc_credit(s: str, g: str) -> float:
        if s == g:
            return 1.0
        ds, dg = dag.depth.get(s, 0), dag.depth.get(g, 0)
        if s in dag.ancestors(g):          # answer is vaguer than gold
            return (ds / dg) if dg else 0.0
        if g in dag.ancestors(s):          # answer is more specific than gold
            return (dg / ds) if ds else 0.0
        return 0.0

    def _jaccard(s: str, g: str) -> float:
        cs, cg = dag.closure(s), dag.closure(g)
        union = cs | cg
        return (len(cs & cg) / len(union)) if union else 0.0

    _, anc = _best(sel, gold, _anc_credit)
    _, jac = _best(sel, gold, _jaccard)
    best_id, _ = _best(sel, gold, _jaccard)
    gold_one = next(iter(sorted(gold)), "")
    return Credit(
        item_id=answer.item_id,
        exact=exact,
        partial=1.0 if exact else anc,
        declined=answer.declined,
        errored=answer.errored,
        extra={
            "ancestor_credit": 1.0 if exact else anc,
            "closure_jaccard": 1.0 if exact else jac,
            "is_ancestor_of_gold": bool(best_id) and best_id in dag.ancestors(gold_one),
            "is_descendant_of_gold": bool(best_id)
            and gold_one in dag.ancestors(best_id),
            "answer_depth": dag.depth.get(best_id, 0),
            "gold_depth": dag.depth.get(gold_one, 0),
            "n_selected": len(sel),
        },
    )


def credit_rxn(
    answer: ItemAnswer,
    gold: FrozenSet[str],
    equiv: Optional[Mapping[str, object]] = None,
) -> Credit:
    """Exact SET match, plus Jaccard over the two sets, plus Acc@1.

    **Acc@1 is the reaction task's PRIMARY metric** as of
    CONTRACT-rev2-2026-12-10 D1: the FIRST answer is in the gold set, and a
    decline counts wrong. It lives in ``extra`` rather than in ``exact``
    because ``exact`` is set equality and the contract requires both, side by
    side, in every table -- exact-set is the required secondary and swapping
    which one is headline is precisely the disclosure the paper has to make.

    ``acc_at_1`` reads ``answer.ranked[0]``. An arm that returns an unordered
    set has no first answer, so it is ``None``, NOT ``False``: a metric that
    cannot be computed must not aggregate as a zero.

    *equiv* maps a reaction id to a chemistry-class key (contract section 3
    step 4's key: compound names normalised, H+/H2O ignored, compartments
    kept). With it, ``acc_at_1_chem`` credits a first pick whose chemistry
    equals some gold reaction's under a different ModelSEED id -- the thing
    that makes reaction scoring differ from EC and GO, where an id IS the
    answer. Without it the key is ``None`` and not silently equal to
    ``acc_at_1``.
    """
    sel = answer.selected
    exact = bool(sel) and sel == gold
    union = sel | gold
    jac = (len(sel & gold) / len(union)) if union else 0.0
    first = answer.ranked[0] if answer.ranked else None
    acc1: Optional[bool] = None
    acc1_chem: Optional[bool] = None
    if answer.ranked or answer.declined:
        # A decline IS a measurement and it is wrong (D1), so an empty ranked
        # list scores False here rather than None -- but only when the seat
        # actually answered; an errored item stays unscorable.
        acc1 = first in gold if first is not None else False
        if equiv is not None:
            gold_chem = {equiv.get(g, ("nokey", g)) for g in gold}
            acc1_chem = (
                acc1 or (equiv.get(first, ("nokey", first)) in gold_chem)
                if first is not None
                else False
            )
    return Credit(
        item_id=answer.item_id,
        exact=exact,
        partial=1.0 if exact else jac,
        declined=answer.declined,
        errored=answer.errored,
        extra={
            "jaccard": jac,
            "n_selected": len(sel),
            "n_gold": len(gold),
            "hits": len(sel & gold),
            # Set-recall and set-precision, because Jaccard alone hides which
            # side an arm errs on: a model that returns every reaction it can
            # think of and one that returns too few score alike.
            "set_recall": (len(sel & gold) / len(gold)) if gold else 0.0,
            "set_precision": (len(sel & gold) / len(sel)) if sel else 0.0,
            "acc_at_1": acc1,
            "acc_at_1_chem": acc1_chem,
            "first": first,
        },
    )


def credit(
    answer: ItemAnswer,
    gold: FrozenSet[str],
    query_type: str,
    dag: Optional[GoDag] = None,
    equiv: Optional[Mapping[str, object]] = None,
) -> Credit:
    """Dispatch to the per-type credit function.

    *equiv* is the reaction chemistry-equivalence map and is ignored by the
    other two types, exactly as *dag* is ignored by ``ec`` and ``rxn``.
    """
    if query_type == "ec":
        return credit_ec(answer, gold)
    if query_type == "rxn":
        return credit_rxn(answer, gold, equiv)
    if query_type == "go":
        if dag is None:
            raise ValueError("go credit needs a GoDag for ancestor-aware scoring")
        return credit_go(answer, gold, dag)
    raise ValueError(f"unknown query_type {query_type!r}")


# ---------------------------------------------------------------------------
# rank metrics
# ---------------------------------------------------------------------------


def recall_at_k(ranked: Sequence[str], gold: Iterable[str], k: int) -> float:
    """Fraction of gold ids appearing in the first *k* ranked positions."""
    gold = frozenset(gold)
    if not gold:
        return 0.0
    return len(gold & frozenset(ranked[:k])) / len(gold)


def reciprocal_rank(ranked: Sequence[str], gold: Iterable[str]) -> float:
    """``1/rank`` of the FIRST gold id in *ranked*; 0.0 when absent."""
    gold = frozenset(gold)
    for i, rid in enumerate(ranked, start=1):
        if rid in gold:
            return 1.0 / i
    return 0.0


# ---------------------------------------------------------------------------
# arm-level aggregation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmScore:
    """Every number the screen table needs for one arm x one query type."""

    arm: str
    query_type: str
    n_items: int
    n_scorable: int
    n_errored: int
    n_declined: int
    decline_rate: Optional[float]
    accuracy_all: Optional[float]
    accuracy_answered: Optional[float]
    partial_all: Optional[float]
    partial_answered: Optional[float]
    recall_at_k: Mapping[int, Optional[float]] = field(default_factory=dict)
    mrr: Optional[float] = None
    per_item: Mapping[str, bool] = field(default_factory=dict)
    extra: Mapping[str, object] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, object]:
        return {
            "arm": self.arm,
            "query_type": self.query_type,
            "n_items": self.n_items,
            "n_scorable": self.n_scorable,
            "n_errored": self.n_errored,
            "n_declined": self.n_declined,
            "decline_rate": self.decline_rate,
            "accuracy_all": self.accuracy_all,
            "accuracy_answered": self.accuracy_answered,
            "partial_all": self.partial_all,
            "partial_answered": self.partial_answered,
            "recall_at_k": {str(k): v for k, v in self.recall_at_k.items()},
            "mrr": self.mrr,
            "extra": dict(self.extra),
        }


def _mean(values: Sequence[float]) -> Optional[float]:
    return (sum(values) / len(values)) if values else None


def score_arm(
    arm: str,
    query_type: str,
    answers: Mapping[str, ItemAnswer],
    gold: Mapping[str, FrozenSet[str]],
    *,
    dag: Optional[GoDag] = None,
    ks: Sequence[int] = (1, 5, 10, 25),
) -> ArmScore:
    """Score one arm on one query type.

    ACCURACY IS REPORTED TWICE, and the pair is the point.  ``accuracy_all``
    counts a decline as wrong; ``accuracy_answered`` ignores declined items
    entirely.  November's councils declined 37-59% of items, so a single
    accuracy number is ambiguous between a cautious arm and an accurate one --
    which is exactly the lever the decline-policy arms are varying.

    An ERRORED item is excluded from both denominators: it is not a decision.
    Its count travels in ``n_errored`` so an arm cannot improve its score by
    failing on the items it is bad at without that being visible.
    """
    item_ids = sorted(gold)
    credits: List[Credit] = []
    for item_id in item_ids:
        ans = answers.get(item_id)
        if ans is None:
            # Absent is not the same as errored: the arm never ran this item.
            credits.append(
                Credit(item_id=item_id, exact=False, partial=0.0, errored=True)
            )
            continue
        credits.append(credit(ans, gold[item_id], query_type, dag))

    scorable = [c for c in credits if c.scorable]
    answered = [c for c in scorable if not c.declined]
    n_declined = sum(1 for c in scorable if c.declined)

    ranked_present = [
        (answers[i].ranked, gold[i])
        for i in item_ids
        if i in answers and answers[i].ranked
    ]
    rk: Dict[int, Optional[float]] = {}
    mrr: Optional[float] = None
    if ranked_present:
        for k in ks:
            rk[k] = _mean([recall_at_k(r, g, k) for r, g in ranked_present])
        mrr = _mean([reciprocal_rank(r, g) for r, g in ranked_present])

    return ArmScore(
        arm=arm,
        query_type=query_type,
        n_items=len(item_ids),
        n_scorable=len(scorable),
        n_errored=len(credits) - len(scorable),
        n_declined=n_declined,
        decline_rate=(n_declined / len(scorable)) if scorable else None,
        accuracy_all=_mean([1.0 if c.exact else 0.0 for c in scorable]),
        accuracy_answered=_mean([1.0 if c.exact else 0.0 for c in answered]),
        partial_all=_mean([c.partial for c in scorable]),
        partial_answered=_mean([c.partial for c in answered]),
        recall_at_k=rk,
        mrr=mrr,
        per_item={c.item_id: c.exact for c in scorable},
        extra={"credits": {c.item_id: dict(c.extra) for c in credits}},
    )


# ---------------------------------------------------------------------------
# paired comparison between arms
# ---------------------------------------------------------------------------


def _binom_two_sided(k: int, n: int, p: float = 0.5) -> float:
    """Exact two-sided binomial p-value, by summing tail probabilities.

    No SciPy: *n* here is a discordant-pair count (hundreds at most), so the
    exact sum costs nothing and the dependency stays out of this package.
    """
    if n <= 0:
        return 1.0

    def pmf(i: int) -> float:
        return math.comb(n, i) * (p**i) * ((1.0 - p) ** (n - i))

    obs = pmf(k)
    # Sum every outcome at least as extreme as the observed one, with a
    # relative tolerance so floating-point ties at the mirror point are not
    # dropped (which would halve the p-value of a symmetric table).
    total = sum(pmf(i) for i in range(n + 1) if pmf(i) <= obs * (1.0 + 1e-9))
    return min(1.0, total)


def mcnemar(
    candidate: Mapping[str, bool], baseline: Mapping[str, bool]
) -> Dict[str, object]:
    """Exact McNemar on the items BOTH arms scored.

    ``b`` is the count the candidate got right and the baseline wrong; ``c``
    the reverse.  The test conditions on the ``b + c`` discordant pairs, so
    items both arms agree on contribute nothing -- which is why it detects a
    change a difference-of-means test on the same data can miss.
    """
    shared = sorted(set(candidate) & set(baseline))
    b = sum(1 for i in shared if candidate[i] and not baseline[i])
    c = sum(1 for i in shared if baseline[i] and not candidate[i])
    both = sum(1 for i in shared if candidate[i] and baseline[i])
    neither = len(shared) - b - c - both
    return {
        "n": len(shared),
        "both_right": both,
        "both_wrong": neither,
        "candidate_only": b,
        "baseline_only": c,
        "discordant": b + c,
        "p_value": _binom_two_sided(min(b, c), b + c),
        "net_flips": b - c,
        "accuracy_delta": (
            ((both + b) - (both + c)) / len(shared) if shared else None
        ),
    }


def compare_arms(
    candidate: ArmScore,
    baseline: ArmScore,
    *,
    groups: Optional[Mapping[str, str]] = None,
    resamples: int = 1000,
    seed: object = 20261207,
) -> Dict[str, object]:
    """McNemar plus the reused paired bootstrap, on one query type.

    *groups* maps item id to the entity it belongs to.  When omitted each item
    is its own group, which is correct for these pilots -- one item is one RAST
    role -- but the argument is kept because the reaction set draws 300 tuning
    plus 100 hard items and a future pilot may repeat an entity.
    """
    from ..go_tuning.score import paired_bootstrap

    if candidate.query_type != baseline.query_type:
        raise ValueError(
            f"cannot compare {candidate.query_type!r} against "
            f"{baseline.query_type!r}: different questions"
        )
    a, b = candidate.per_item, baseline.per_item
    groups = groups or {i: i for i in set(a) | set(b)}
    return {
        "candidate": candidate.arm,
        "baseline": baseline.arm,
        "query_type": candidate.query_type,
        "mcnemar": mcnemar(a, b),
        "paired_bootstrap": paired_bootstrap(
            a, b, groups, resamples=resamples, seed=seed
        ),
    }
