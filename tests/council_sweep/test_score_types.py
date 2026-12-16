"""Credit, decline accounting and the paired comparison.

The decline-vs-error tests are the load-bearing ones.  November's councils
declined 37-59% of items, so the decline policy is the biggest single lever in
the sweep; if a scorer counts an API failure as caution, the arm that measures
that lever is measuring the network.
"""

from __future__ import annotations

import pytest

from kbutillib.domains.ai.council.sweep.ontology import GoDag
from kbutillib.domains.ai.council.sweep.score_types import (
    ItemAnswer,
    compare_arms,
    credit_ec,
    credit_go,
    credit_rxn,
    mcnemar,
    reciprocal_rank,
    recall_at_k,
    score_arm,
    _binom_two_sided,
)


def ans(item_id, *selected, status="ok", ranked=()):
    return ItemAnswer(
        item_id=item_id,
        status=status,
        selected=frozenset(selected),
        ranked=tuple(ranked),
    )


@pytest.fixture
def dag():
    """A small hand-built MF slice.

    root -> catalytic -> lyase -> decarboxylase -> threonine-phosphate decarb.
    plus an unrelated branch (transporter) to test the no-credit case.
    """
    parents = {
        "GO:0003674": frozenset(),
        "GO:0003824": frozenset({"GO:0003674"}),
        "GO:0016829": frozenset({"GO:0003824"}),
        "GO:0016831": frozenset({"GO:0016829"}),
        "GO:0048472": frozenset({"GO:0016831"}),
        "GO:0005215": frozenset({"GO:0003674"}),
    }
    depth = {
        "GO:0003674": 0,
        "GO:0003824": 1,
        "GO:0016829": 2,
        "GO:0016831": 3,
        "GO:0048472": 4,
        "GO:0005215": 1,
    }
    return GoDag(
        parents=parents,
        alt_to_canonical={"GO:9999999": "GO:0048472"},
        namespace={k: "molecular_function" for k in parents},
        name={k: k for k in parents},
        depth=depth,
        source_release="test",
        source_sha256="test",
    )


class TestEcCredit:
    def test_exact(self):
        c = credit_ec(ans("i", "1.1.1.1"), frozenset({"1.1.1.1"}))
        assert c.exact and c.partial == 1.0
        assert c.extra["correct_at"][4] is True

    def test_prefix_spelling_still_exact(self):
        # The measured 0-of-300 failure, pinned.
        from kbutillib.domains.ai.council.sweep.ids import normalise_set

        a = ItemAnswer("i", selected=normalise_set(["EC:4.1.1.81"], "ec"))
        assert credit_ec(a, frozenset({"4.1.1.81"})).exact

    def test_wrong_leaf_gets_three_quarter_depth_credit(self):
        c = credit_ec(ans("i", "1.1.1.27"), frozenset({"1.1.1.1"}))
        assert not c.exact
        assert c.partial == pytest.approx(0.75)
        assert c.extra["shared_depth"] == 3
        assert c.extra["correct_at"] == {1: True, 2: True, 3: True, 4: False}

    def test_a_rollup_and_a_wrong_leaf_score_alike_but_are_distinguishable(self):
        # Both 0.75. The flag is what separates honest vagueness from
        # confident error, which is why partial credit is never reported alone.
        rollup = credit_ec(ans("i", "1.1.1.-"), frozenset({"1.1.1.1"}))
        wrong = credit_ec(ans("i", "1.1.1.27"), frozenset({"1.1.1.1"}))
        assert rollup.partial == wrong.partial == pytest.approx(0.75)
        assert rollup.extra["is_partial_answer"] is True
        assert wrong.extra["is_partial_answer"] is False

    def test_different_class_gets_nothing(self):
        c = credit_ec(ans("i", "2.1.1.1"), frozenset({"1.1.1.1"}))
        assert c.partial == 0.0


class TestGoCredit:
    def test_exact(self, dag):
        c = credit_go(ans("i", "GO:0048472"), frozenset({"GO:0048472"}), dag)
        assert c.exact and c.partial == 1.0

    def test_alt_id_resolves_to_canonical(self, dag):
        c = credit_go(ans("i", "GO:9999999"), frozenset({"GO:0048472"}), dag)
        assert c.exact

    def test_parent_credited_in_proportion_to_depth(self, dag):
        # depth 3 answer against depth 4 gold -> 0.75
        c = credit_go(ans("i", "GO:0016831"), frozenset({"GO:0048472"}), dag)
        assert c.partial == pytest.approx(0.75)
        assert c.extra["is_ancestor_of_gold"] is True

    def test_the_root_is_credited_near_zero(self, dag):
        c = credit_go(ans("i", "GO:0003674"), frozenset({"GO:0048472"}), dag)
        assert c.partial == 0.0

    def test_overspecific_answer_credited_symmetrically(self, dag):
        c = credit_go(ans("i", "GO:0048472"), frozenset({"GO:0016831"}), dag)
        assert c.partial == pytest.approx(0.75)
        assert c.extra["is_descendant_of_gold"] is True

    def test_unrelated_branch_gets_no_ancestor_credit_but_some_jaccard(self, dag):
        c = credit_go(ans("i", "GO:0005215"), frozenset({"GO:0048472"}), dag)
        assert c.extra["ancestor_credit"] == 0.0
        # They share only the root, so Jaccard is small but nonzero -- a cousin
        # scores above a term from another ontology entirely.
        assert 0.0 < c.extra["closure_jaccard"] < 0.3


class TestRxnCredit:
    def test_exact_set(self):
        c = credit_rxn(ans("i", "rxn1", "rxn2"), frozenset({"rxn1", "rxn2"}))
        assert c.exact and c.partial == 1.0

    def test_compartment_suffix_normalised_by_caller(self):
        from kbutillib.domains.ai.council.sweep.ids import normalise_set

        a = ItemAnswer("i", selected=normalise_set(["rxn01975_c"], "rxn"))
        assert credit_rxn(a, frozenset({"rxn01975"})).exact

    def test_partial_overlap_is_jaccard(self):
        c = credit_rxn(ans("i", "rxn1", "rxn3"), frozenset({"rxn1", "rxn2"}))
        assert c.partial == pytest.approx(1 / 3)
        assert c.extra["set_recall"] == pytest.approx(0.5)
        assert c.extra["set_precision"] == pytest.approx(0.5)

    def test_recall_and_precision_separate_the_two_ways_to_be_wrong(self):
        greedy = credit_rxn(ans("i", "rxn1", "rxn2", "rxn9"), frozenset({"rxn1", "rxn2"}))
        shy = credit_rxn(ans("i", "rxn1"), frozenset({"rxn1", "rxn2"}))
        # Jaccard alone would hide which side each errs on.
        assert greedy.extra["set_recall"] == 1.0
        assert greedy.extra["set_precision"] == pytest.approx(2 / 3)
        assert shy.extra["set_recall"] == pytest.approx(0.5)
        assert shy.extra["set_precision"] == 1.0


class TestRankMetrics:
    def test_recall_at_k(self):
        assert recall_at_k(["a", "b", "c"], ["c"], 2) == 0.0
        assert recall_at_k(["a", "b", "c"], ["c"], 3) == 1.0
        assert recall_at_k(["a", "b"], ["a", "x"], 5) == pytest.approx(0.5)

    def test_mrr(self):
        assert reciprocal_rank(["a", "b", "c"], ["c"]) == pytest.approx(1 / 3)
        assert reciprocal_rank(["a"], ["z"]) == 0.0


class TestDeclineAccounting:
    def test_a_decline_is_an_ok_item_with_an_empty_set(self):
        assert ans("i").declined is True
        assert ans("i", "x").declined is False

    def test_an_error_is_not_a_decline(self):
        a = ans("i", status="timeout")
        assert a.declined is False
        assert a.errored is True

    def test_errors_leave_both_denominators(self):
        gold = {f"i{n}": frozenset({"1.1.1.1"}) for n in range(4)}
        answers = {
            "i0": ans("i0", "1.1.1.1"),            # right
            "i1": ans("i1", "2.2.2.2"),            # wrong
            "i2": ans("i2"),                        # declined
            "i3": ans("i3", status="error"),        # errored
        }
        s = score_arm("arm", "ec", answers, gold)
        assert s.n_items == 4
        assert s.n_errored == 1
        assert s.n_scorable == 3
        assert s.n_declined == 1
        # all: right/scorable = 1/3 ; answered: right/answered = 1/2
        assert s.accuracy_all == pytest.approx(1 / 3)
        assert s.accuracy_answered == pytest.approx(0.5)
        assert s.decline_rate == pytest.approx(1 / 3)

    def test_a_missing_item_counts_as_errored_not_absent(self):
        # An arm must not improve its score by not running hard items.
        gold = {"i0": frozenset({"1.1.1.1"}), "i1": frozenset({"1.1.1.1"})}
        s = score_arm("arm", "ec", {"i0": ans("i0", "1.1.1.1")}, gold)
        assert s.n_items == 2 and s.n_errored == 1 and s.accuracy_all == 1.0

    def test_a_fully_declining_arm_has_no_answered_accuracy(self):
        gold = {"i0": frozenset({"1.1.1.1"})}
        s = score_arm("arm", "ec", {"i0": ans("i0")}, gold)
        assert s.accuracy_all == 0.0
        assert s.accuracy_answered is None  # not 0.0: there is nothing to average


class TestMcNemar:
    def test_exact_p_value_matches_hand_computation(self):
        # b=10 candidate-only, c=2 baseline-only -> 2*P(X<=2 | n=12) = 158/4096
        cand = {f"c{i}": True for i in range(10)}
        base = {f"c{i}": False for i in range(10)}
        for i in range(2):
            cand[f"b{i}"] = False
            base[f"b{i}"] = True
        r = mcnemar(cand, base)
        assert r["candidate_only"] == 10 and r["baseline_only"] == 2
        assert r["discordant"] == 12 and r["net_flips"] == 8
        assert r["p_value"] == pytest.approx(158 / 4096)

    def test_symmetric_table_is_p_one(self):
        r = mcnemar({"a": True, "b": False}, {"a": False, "b": True})
        assert r["p_value"] == pytest.approx(1.0)

    def test_concordant_items_do_not_move_the_p_value(self):
        cand = {"a": True, "b": True, "c": True}
        base = {"a": False, "b": True, "c": True}
        r = mcnemar(cand, base)
        assert r["discordant"] == 1 and r["both_right"] == 2
        assert r["p_value"] == pytest.approx(1.0)  # 2*P(X<=0|n=1) = 1.0

    @pytest.mark.parametrize(
        "k,n,want", [(0, 5, 0.0625), (0, 1, 1.0), (2, 12, 158 / 4096), (0, 0, 1.0)]
    )
    def test_binomial_tail(self, k, n, want):
        assert _binom_two_sided(k, n) == pytest.approx(want)


class TestCompareArms:
    def _arm(self, name, right):
        gold = {f"i{i}": frozenset({"1.1.1.1"}) for i in range(6)}
        answers = {
            f"i{i}": ans(f"i{i}", "1.1.1.1" if i in right else "9.9.9.9")
            for i in range(6)
        }
        return score_arm(name, "ec", answers, gold)

    def test_reports_both_tests(self):
        a = self._arm("cand", {0, 1, 2, 3})
        b = self._arm("base", {0, 1})
        out = compare_arms(a, b, resamples=200)
        assert out["mcnemar"]["candidate_only"] == 2
        assert out["mcnemar"]["baseline_only"] == 0
        assert out["paired_bootstrap"]["point"] == pytest.approx(2 / 6)
        assert out["paired_bootstrap"]["n"] == 6

    def test_mismatched_query_types_refused(self):
        a = self._arm("cand", {0})
        b = score_arm("base", "rxn", {}, {"i0": frozenset({"rxn1"})})
        with pytest.raises(ValueError, match="different questions"):
            compare_arms(a, b)


class TestUsageTokens:
    """Provider token-key conventions differ, and the difference is silent.

    Measured 2026-12-07: ALCF gpt-oss-120b returned
    {"prompt_tokens": 2614, "completion_tokens": 321} while the reader looked
    only for input_tokens/output_tokens, so every call recorded None tokens --
    and a spend check fed by that silence bills nothing.
    """

    def test_openai_convention(self):
        from kbutillib.domains.ai.council.sweep.proposer import _usage_tokens

        assert _usage_tokens({"prompt_tokens": 2614, "completion_tokens": 321}) == (
            2614, 321, 2935,
        )

    def test_anthropic_convention(self):
        from kbutillib.domains.ai.council.sweep.proposer import _usage_tokens

        assert _usage_tokens({"input_tokens": 10, "output_tokens": 4}) == (10, 4, 14)

    def test_explicit_total_wins_over_sum(self):
        from kbutillib.domains.ai.council.sweep.proposer import _usage_tokens

        assert _usage_tokens(
            {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 99}
        ) == (10, 4, 99)

    def test_empty_usage_is_all_none(self):
        from kbutillib.domains.ai.council.sweep.proposer import _usage_tokens

        assert _usage_tokens(None) == (None, None, None)
