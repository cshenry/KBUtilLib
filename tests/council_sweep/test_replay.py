"""Replay must hand every reviewer the same bytes, and prove it did."""

from __future__ import annotations

import pytest

from kbutillib.domains.ai.council.sweep.menus import ItemMenu, MenuEntry
from kbutillib.domains.ai.council.sweep.proposer import CallRecord
from kbutillib.domains.ai.council.sweep.replay import (
    ReplayRecord,
    assert_shared_inputs,
    build_ballots,
    freeze_inputs,
    majority_vote,
    prompt_digest,
    votes_from_ballots,
)


class FakeSpec:
    """Minimal stand-in: the real specs are exercised by the builtin tests."""

    name = "fake"
    version = "1"
    id_field = "ec"
    entity_field = "description"
    evidence_fields = ("description", "source")
    menu_fields = ()
    renderer = None

    def postprocess(self, role, parsed):
        out = dict(parsed)
        out["picked"] = [
            {"id": p.get("ec") or p.get("id"), "confidence": p.get("confidence"),
             "why": p.get("why", "")}
            for p in (parsed.get("picked") or ())
        ]
        return out

    def render(self, role, task, context):
        ballots = context.get("ballots") or ()
        votes = context.get("votes") or {}
        body = "\n".join(
            f"{b['seat']}: " + ",".join(f"{p['id']}@{p['confidence']}" for p in b["picks"])
            for b in ballots
        )
        crit = context.get("critic")
        return (
            f"SYSTEM {role}",
            f"item={task.item_id}\nvotes={sorted(votes.items())}\n{body}\ncritic={crit}",
        )

    def answer_schema(self, role):
        return {"type": "object"}


def rec(seat, *picks, ok=True, item_id="i1"):
    return CallRecord(
        item_id=item_id, query_type="ec", seat=seat, model="m", endpoint="e",
        ok=ok, status="ok" if ok else "timeout",
        parsed={"picked": [{"ec": p, "confidence": "high", "why": "because"} for p in picks]},
    )


def menu(item_id="i1"):
    return ItemMenu(
        item_id=item_id, query_type="ec", query_string="some role",
        entries=tuple(
            MenuEntry(id=f"1.1.1.{n}", label=f"e{n}", description="d", rank=n, score=1.0)
            for n in (1, 2, 3)
        ),
        gold=frozenset({"1.1.1.1"}),
    )


class TestBallots:
    def test_order_is_by_seat_not_arrival(self):
        a = build_ballots(FakeSpec(), [rec("zeta", "1.1.1.1"), rec("alpha", "1.1.1.2")])
        b = build_ballots(FakeSpec(), [rec("alpha", "1.1.1.2"), rec("zeta", "1.1.1.1")])
        assert [x["seat"] for x in a] == ["alpha", "zeta"] == [x["seat"] for x in b]

    def test_picks_keep_confidence_and_why(self):
        b = build_ballots(FakeSpec(), [rec("s1", "1.1.1.1")])
        assert b[0]["picks"] == [
            {"id": "1.1.1.1", "confidence": "high", "why": "because"}
        ]

    def test_hidden_names_are_positional_and_stable(self):
        b = build_ballots(
            FakeSpec(), [rec("zeta", "1.1.1.1"), rec("alpha", "1.1.1.2")],
            hide_seat_names=True,
        )
        # Sorted by real seat first, so the blinding is deterministic.
        assert [x["seat"] for x in b] == ["proposer_1", "proposer_2"]

    def test_failed_seat_is_recorded_not_dropped(self):
        b = build_ballots(FakeSpec(), [rec("s1", ok=False)])
        assert b[0]["status"] == "timeout" and b[0]["error"]["kind"] == "timeout"


class TestVotes:
    def test_a_seat_voting_twice_for_one_id_counts_once(self):
        b = build_ballots(FakeSpec(), [rec("s1", "1.1.1.1", "1.1.1.1")])
        assert votes_from_ballots(b) == {"1.1.1.1": 1}

    def test_failed_seats_do_not_vote(self):
        b = build_ballots(FakeSpec(), [rec("s1", "1.1.1.1", ok=False)])
        assert votes_from_ballots(b) == {}

    def test_counts_across_seats(self):
        b = build_ballots(
            FakeSpec(),
            [rec("s1", "1.1.1.1"), rec("s2", "1.1.1.1"), rec("s3", "1.1.1.2")],
        )
        assert votes_from_ballots(b) == {"1.1.1.1": 2, "1.1.1.2": 1}


class TestMajorityVote:
    def test_strict_majority_of_answering_seats(self):
        b = build_ballots(
            FakeSpec(),
            [rec("s1", "1.1.1.1"), rec("s2", "1.1.1.1"), rec("s3", "1.1.1.2")],
        )
        # 3 answered -> need 2. Only 1.1.1.1 clears it.
        assert majority_vote(b) == ("1.1.1.1",)

    def test_one_of_three_is_not_a_majority(self):
        b = build_ballots(
            FakeSpec(), [rec("s1", "1.1.1.9"), rec("s2"), rec("s3")]
        )
        assert majority_vote(b) == ()

    def test_threshold_override(self):
        b = build_ballots(FakeSpec(), [rec("s1", "1.1.1.9"), rec("s2"), rec("s3")])
        assert majority_vote(b, threshold=1) == ("1.1.1.9",)

    def test_no_answering_seats_yields_nothing(self):
        assert majority_vote(build_ballots(FakeSpec(), [rec("s1", ok=False)])) == ()


class TestPromptDigest:
    def test_moving_text_across_the_boundary_changes_the_digest(self):
        # Without an explicit separator these two would hash identically, and
        # they are different prompts.
        assert prompt_digest("ab", "cd") != prompt_digest("a", "bcd")

    def test_identical_pairs_match(self):
        assert prompt_digest("x", "y") == prompt_digest("x", "y")


class TestFreezeInputs:
    def test_renders_once_and_every_item_gets_a_digest(self):
        spec = FakeSpec()
        menus = {"i1": menu("i1"), "i2": menu("i2")}
        recs = {
            "i1": [rec("s1", "1.1.1.1", item_id="i1"), rec("s2", "1.1.1.2", item_id="i1")],
            "i2": [rec("s1", "1.1.1.3", item_id="i2")],
        }
        items = freeze_inputs(spec, "critic", menus, recs, query_type="ec", k=3)
        assert [i.item_id for i in items] == ["i1", "i2"]
        assert all(i.prompt_sha256 for i in items)
        assert items[0].votes == {"1.1.1.1": 1, "1.1.1.2": 1}

    def test_meta_without_critic_payload_omits_it(self):
        spec = FakeSpec()
        recs = {"i1": [rec("s1", "1.1.1.1")]}
        plain = freeze_inputs(spec, "meta", {"i1": menu()}, recs, query_type="ec")
        withc = freeze_inputs(
            spec, "meta", {"i1": menu()}, recs, query_type="ec",
            critic_payloads={"i1": {"verdict": "ok"}},
        )
        # The F4 arm: these are different questions and must differ in bytes.
        assert plain[0].prompt_sha256 != withc[0].prompt_sha256

    def test_hiding_names_changes_the_prompt(self):
        spec = FakeSpec()
        recs = {"i1": [rec("alpha", "1.1.1.1"), rec("zeta", "1.1.1.2")]}
        shown = freeze_inputs(spec, "critic", {"i1": menu()}, recs, query_type="ec")
        hidden = freeze_inputs(
            spec, "critic", {"i1": menu()}, recs, query_type="ec", hide_seat_names=True
        )
        assert shown[0].prompt_sha256 != hidden[0].prompt_sha256

    def test_only_critic_and_meta_are_replayable(self):
        with pytest.raises(ValueError, match="critic and meta"):
            freeze_inputs(FakeSpec(), "proposer", {}, {}, query_type="ec")


class TestAssertSharedInputs:
    def _r(self, seat, digest, item="i1"):
        return ReplayRecord(
            item_id=item, query_type="ec", role="critic", seat=seat, model="m",
            prompt_sha256=digest, ok=True, status="ok",
        )

    def test_passes_when_every_reviewer_saw_the_same_bytes(self):
        out = assert_shared_inputs([self._r("a", "d1"), self._r("b", "d1")])
        assert out == {"items": 1, "digests": 1}

    def test_refuses_divergent_digests(self):
        with pytest.raises(RuntimeError, match="byte-identical"):
            assert_shared_inputs([self._r("a", "d1"), self._r("b", "d2")])

    def test_different_items_may_differ(self):
        out = assert_shared_inputs(
            [self._r("a", "d1", "i1"), self._r("a", "d2", "i2")]
        )
        assert out["items"] == 2
