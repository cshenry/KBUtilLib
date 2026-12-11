"""A scoped claim reaches its own job even when other jobs' calls sort ahead.

Background, measured on h100 2026-12-07.  A 50-item job with 150 claimable
calls could not be worked at all: ``run --job`` reported
``claimed=0, finished=0, released=5456`` in 60s and exited **0** with the job
at ``queued 0.0%``.

The cause is NOT volume.  ``CouncilWorker._claim`` takes
``row_limit = free_capacity * batch_size`` -- for an unbatched endpoint at
``max_concurrency: 4`` that is FOUR rows -- and scoping was done by claiming
store-wide and releasing whatever did not match.  Since the claim order is
store-wide (``priority DESC, submitted_at ASC, item_order, role, call_id``),
four claimable out-of-scope rows submitted earlier are enough to block a
scoped run for ever.  In the real incident they came from a six-call throwaway
probe job.

So the filter has to live in the CLAIM, not in a release-after pass.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")

from kbutillib.domains.ai.council.store.sqlite import SqliteStore  # noqa: E402

from .store_contract import call_row, item_row, job_row  # noqa: E402

EARLIER = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
LATER = EARLIER + timedelta(hours=1)
ENDPOINT = "gemini-paid"
# The worker's real row_limit for an unbatched endpoint at max_concurrency 4.
ROW_LIMIT = 4


def _job(store, item_ids, submitted_at, label):
    items = [item_row(i) for i in item_ids]
    calls = [
        call_row(i, seat, endpoint=ENDPOINT, role="proposer")
        for i in item_ids
        for seat in ("proposer_1", "proposer_2", "proposer_3")
    ]
    return store.create_job(
        job_row(label=label, submitted_at=submitted_at, query_name="go_mf",
                query_version="4"),
        items,
        calls,
    )


@pytest.fixture()
def store(tmp_path):
    s = SqliteStore(f"sqlite:///{tmp_path / 'claim.sqlite'}")
    s.init_schema()
    yield s
    s.close()


def test_an_unscoped_claim_is_filled_entirely_by_the_earlier_job(store):
    """The pre-fix behaviour, pinned so the regression is legible."""
    noise = _job(store, ["n1", "n2"], EARLIER, "earlier throwaway")   # 6 calls
    target = _job(store, [f"t{i}" for i in range(50)], LATER, "the real job")

    rows = store.claim_calls("w", {ENDPOINT}, ROW_LIMIT, LATER)
    assert len(rows) == ROW_LIMIT
    assert {r["job_id"] for r in rows} == {noise}, (
        "the earlier job's calls fill the whole claim window"
    )
    assert not any(r["job_id"] == target for r in rows)


def test_a_scoped_claim_reaches_the_target_job(store):
    _job(store, ["n1", "n2"], EARLIER, "earlier throwaway")
    target = _job(store, [f"t{i}" for i in range(50)], LATER, "the real job")

    rows = store.claim_calls("w", {ENDPOINT}, ROW_LIMIT, LATER, job_id=target)
    assert len(rows) == ROW_LIMIT
    assert {r["job_id"] for r in rows} == {target}


def test_repeated_scoped_claims_make_progress_rather_than_livelocking(store):
    """The actual failure was a livelock: claim, release, claim the same rows."""
    _job(store, ["n1", "n2"], EARLIER, "earlier throwaway")
    target = _job(store, [f"t{i}" for i in range(10)], LATER, "the real job")

    seen = set()
    for _ in range(8):
        rows = store.claim_calls("w", {ENDPOINT}, ROW_LIMIT, LATER, job_id=target)
        if not rows:
            break
        for r in rows:
            assert r["job_id"] == target
            assert r["call_id"] not in seen, "a claimed row was handed out twice"
            seen.add(r["call_id"])
    assert len(seen) == 30, f"expected all 30 target calls claimed, got {len(seen)}"


def test_scoping_does_not_widen_the_claim(store):
    """job_id must not override the other predicates."""
    target = _job(store, ["t1"], LATER, "the real job")
    store.set_job_status(target, "paused")
    assert store.claim_calls("w", {ENDPOINT}, ROW_LIMIT, LATER, job_id=target) == []

    other = _job(store, ["o1"], LATER, "other endpoint")
    assert store.claim_calls("w", {"not-this-endpoint"}, ROW_LIMIT, LATER, job_id=other) == []


def test_no_job_id_keeps_the_store_wide_behaviour(store):
    """A daemon claims across every job; omitting job_id must not change that."""
    a = _job(store, ["a1"], EARLIER, "job a")
    b = _job(store, ["b1"], LATER, "job b")
    rows = store.claim_calls("w", {ENDPOINT}, 6, LATER)
    assert {r["job_id"] for r in rows} == {a, b}
