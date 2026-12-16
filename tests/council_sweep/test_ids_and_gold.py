"""Namespace normalisation and the frozen-test lock.

The EC case is the one that matters most: it is a MEASURED failure, not a
hypothetical.  On 2026-12-07 all 300 tuning golds read as absent from the
6,972-row retrieval universe because the universe keys on ``EC:1.1.1.1`` and
the gold column is bare.  The test pins the fix at the value that was wrong.
"""

from __future__ import annotations

import pytest

from kbutillib.domains.ai.council.sweep import gold as goldmod
from kbutillib.domains.ai.council.sweep.ids import (
    ec_id,
    go_id,
    normalise,
    normalise_set,
    rxn_id,
)


class TestEcId:
    @pytest.mark.parametrize(
        "raw,want",
        [
            ("EC:1.1.1.1", "1.1.1.1"),
            ("ec:1.1.1.1", "1.1.1.1"),
            ("1.1.1.1", "1.1.1.1"),
            ("  EC:4.1.1.81 ", "4.1.1.81"),
            ("1.1.1.-", "1.1.1.-"),      # roll-ups are legitimate answers
            ("1.1.-.-", "1.1.-.-"),
            ("1.1.1.n1", "1.1.1.n1"),    # preliminary EC numbers exist
        ],
    )
    def test_strips_prefix_and_keeps_partials(self, raw, want):
        assert ec_id(raw) == want

    def test_unrecognised_is_returned_not_dropped(self):
        # A menu defect must not become a scoring defect.
        assert ec_id("not-an-ec") == "not-an-ec"


class TestGoId:
    @pytest.mark.parametrize(
        "raw,want",
        [("GO:0048472", "GO:0048472"), ("0048472", "GO:0048472"), ("go:0048472", "GO:0048472")],
    )
    def test_canonical_prefix(self, raw, want):
        assert go_id(raw) == want


class TestRxnId:
    @pytest.mark.parametrize(
        "raw,want",
        [
            ("rxn01975_c", "rxn01975"),
            ("rxn01975", "rxn01975"),
            ("rxn01975_e", "rxn01975"),
            # Both non-rxn prefixes present in the frozen hard set.
            ("rxa45615", "rxa45615"),
            ("sul00003", "sul00003"),
        ],
    )
    def test_strips_compartment_for_any_prefix(self, raw, want):
        assert rxn_id(raw) == want


class TestNormaliseSet:
    def test_blanks_are_dropped_so_a_decline_stays_a_decline(self):
        # An empty selected set IS the decline signal; a set holding "" would
        # read as an answer.
        assert normalise_set(["", "  ", None], "rxn") == frozenset()

    def test_dedupes_across_spellings(self):
        assert normalise_set(["EC:1.1.1.1", "1.1.1.1"], "ec") == frozenset({"1.1.1.1"})

    def test_unknown_query_type_refused(self):
        with pytest.raises(ValueError, match="unknown query_type"):
            normalise("x", "proteins")


class TestFrozenTestLock:
    def test_reading_the_frozen_test_is_refused(self):
        with pytest.raises(goldmod.FrozenTestLeak, match="FROZEN test set"):
            goldmod.load_pilot(goldmod.FROZEN_TEST)

    def test_unlock_without_a_reason_is_still_refused(self):
        with pytest.raises(goldmod.FrozenTestLeak):
            goldmod.load_pilot(goldmod.FROZEN_TEST, unlock_frozen_test=True)

    def test_unlock_with_a_reason_records_it(self, tmp_path):
        # Built against a stub rather than the real test set: this suite must
        # not read test_500.tsv either.
        (tmp_path / "MANIFEST.json").write_text("{}")
        (tmp_path / goldmod.FROZEN_TEST).write_text(
            "item_id\tquery_string\tgold_ec\n" "x1\tsome role\t1.1.1.1\n"
        )
        p = goldmod.load_pilot(
            goldmod.FROZEN_TEST,
            pilots_dir=tmp_path,
            unlock_frozen_test=True,
            reason="finalist confirmation run, approved by Chris",
        )
        assert len(p) == 1
        assert "approved by Chris" in p.unlocked_reason

    def test_hash_mismatch_is_refused(self, tmp_path):
        (tmp_path / "MANIFEST.json").write_text(
            '{"files": {"tuning_300.tsv": {"sha256": "deadbeef"}}}'
        )
        (tmp_path / goldmod.TUNING).write_text(
            "item_id\tquery_string\tgold_ec\nx1\tr\t1.1.1.1\n"
        )
        with pytest.raises(RuntimeError, match="does not match MANIFEST"):
            goldmod.load_pilot(goldmod.TUNING, pilots_dir=tmp_path)
