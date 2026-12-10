"""The engine's DEFERRED path: submit, poll, collect, and every terminal state.

Driven through the real :class:`CouncilWorker` against a real SQLite store.
The only thing faked is the api type, and it is faked as a QUEUE rather than
as a function -- ``submit_deferred`` records a handle and answers nothing, and
the test decides when (and whether) that handle becomes ready.  A fake that
answered on submit would make every assertion here pass under a synchronous
implementation too, which is exactly the bug class this file has to be able
to catch.

No test makes a network call, spends a token or needs a GPU.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

import sqlalchemy as sa

from kbutillib.domains.ai.council.engine.worker import CouncilWorker
from kbutillib.domains.ai.council.store import schema as sch
from kbutillib.domains.ai.council.store.schema import DEFERRED_CALL_STATUS
from kbutillib.domains.ai.llm.types import (
    DeferredResults,
    DeferredState,
    DeferredSubmission,
    LLMResult,
)

from .engine_support import (
    critic_answer,
    endpoint_config,
    make_query,
    make_roster,
    make_task,
    meta_answer,
    proposer_answer,
    run,
)

PICK = "GO:0000001"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# A deferred api type that really defers
# ---------------------------------------------------------------------------


class DeferredFake:
    """An api type whose answers arrive only when this object is told to.

    THE SHAPE IS THE TEST INSTRUMENT.  ``submit_deferred`` stores the items
    and returns a handle; ``poll_deferred`` reports whatever
    ``self.states[handle]`` currently says; ``fetch_deferred`` returns the
    scripted answers.  Nothing is answered synchronously, so a worker that
    quietly called ``complete()`` instead would settle NOTHING and every
    assertion about a settled call would fail.
    """

    kind = "deferredfake"
    supports_deferred = True
    supports_web_search = False

    def __init__(
        self,
        *,
        answer: Optional[Mapping[str, Any]] = None,
        state: str = "ready",
        submit_ok: bool = True,
        submit_error: Any = None,
        poll_ok: bool = True,
        fetch_ok: bool = True,
        omit: Sequence[str] = (),
        usage: Optional[Mapping[str, int]] = None,
        bad_answers: Sequence[str] = (),
        truncate: Sequence[str] = (),
    ) -> None:
        self.answer = dict(answer or {})
        self.state = state
        self.submit_ok = submit_ok
        self.submit_error = submit_error
        self.poll_ok = poll_ok
        self.fetch_ok = fetch_ok
        self.omit = set(omit)
        self.usage = dict(usage) if usage is not None else None
        self.bad_answers = set(bad_answers)
        self.truncate = set(truncate)
        #: ``{handle: [custom_id, ...]}`` -- every submission, in order.
        self.submitted: Dict[str, List[str]] = {}
        self.polls: List[str] = []
        self.fetches: List[str] = []
        self.completes = 0
        self._n = 0

    # -- the interactive member, which must never be reached ---------------

    async def complete(self, request: Any) -> LLMResult:
        self.completes += 1
        return LLMResult(
            ok=False,
            error=None,
            text="a deferred endpoint must not be asked synchronously",
        )

    def effective_params(self, request: Any) -> Dict[str, Any]:
        return {"max_tokens": 256, "temperature": 0}

    # -- the deferred members ---------------------------------------------

    async def submit_deferred(self, items: Sequence[Any]) -> DeferredSubmission:
        if not self.submit_ok:
            return DeferredSubmission(ok=False, error=self.submit_error)
        self._n += 1
        handle = f"batches/h{self._n}"
        self.submitted[handle] = [item.custom_id for item in items]
        return DeferredSubmission(ok=True, handle=handle, accepted=len(items))

    async def poll_deferred(self, handle: str) -> DeferredState:
        self.polls.append(handle)
        if not self.poll_ok:
            return DeferredState(ok=False, state="pending")
        return DeferredState(ok=True, state=self.state, detail=self.state)

    async def fetch_deferred(self, handle: str) -> DeferredResults:
        self.fetches.append(handle)
        if not self.fetch_ok:
            return DeferredResults(ok=False)
        results: Dict[str, LLMResult] = {}
        for custom_id in self.submitted.get(handle, []):
            if custom_id in self.omit:
                continue
            parsed = {"nonsense": True} if custom_id in self.bad_answers else None
            results[custom_id] = LLMResult(
                ok=True,
                text="{}",
                parsed=parsed if parsed is not None else self._answer_for(custom_id),
                resolved_model="deferred-model",
                usage=dict(self.usage) if self.usage is not None else None,
                truncated=custom_id in self.truncate,
            )
        return DeferredResults(ok=True, results=results)

    def _answer_for(self, custom_id: str) -> Dict[str, Any]:
        return dict(self.answer)


class RoleAwareDeferredFake(DeferredFake):
    """A fake that answers each ROLE with that role's schema-valid shape.

    Needed for the whole-job test: the proposer, critic and meta schemas
    differ, so one fixed answer object cannot carry a job past its first
    round.  The role is recovered from the submitted custom_id by asking the
    store, which the test wires in.
    """

    def __init__(self, store: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.store = store

    def _answer_for(self, custom_id: str) -> Dict[str, Any]:
        role = _role_of(self.store, custom_id)
        if role == "proposer":
            return proposer_answer(PICK)
        if role == "critic":
            return critic_answer()
        return meta_answer(PICK)


def _role_of(store: Any, call_id: str) -> str:
    with store.transaction() as conn:
        row = conn.execute(
            sa.select(sch.calls.c.role).where(sch.calls.c.call_id == call_id)
        ).first()
    return str(row[0]) if row else ""


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------

WORKER_DEFAULTS: Dict[str, Any] = {
    "heartbeat_interval_s": 0.0,
    "poll_interval_s": 0.01,
    "retry_backoff_s": (0.02, 0.05),
    "retry_jitter": 0.0,
    "idle_grace_s": 0.2,
    "max_idle_s": 15.0,
}


def deferred_config(poll_s: float = 0.001, deadline_s: float = 3600.0) -> Dict[str, Any]:
    """A mapping-form config whose one endpoint is deferred.

    A millisecond poll interval, so :func:`sweep`'s 10ms wait is always past
    it and one sweep can submit while the next collects -- without the test
    pretending the interval is zero, which ``EndpointConfig`` refuses.
    """
    return endpoint_config(
        d1={
            "kind": "deferredfake",
            "deferred": True,
            "deferred_poll_interval_s": poll_s,
            "deferred_deadline_s": deadline_s,
            "account": "acct",
            "max_concurrency": 4,
        }
    )


def worker_for(store: Any, api: Any, **kwargs: Any) -> CouncilWorker:
    settings = dict(WORKER_DEFAULTS)
    settings.update(kwargs)
    config = settings.pop("config", None) or deferred_config()
    return CouncilWorker(store, config, {"d1": api}, "alice", "w-1", **settings)


def sweep(worker: CouncilWorker, job_id: str) -> Dict[str, Any]:
    """One deferred sweep, after waiting past the (millisecond) poll interval.

    The wait is why this is a helper: a submitted call's ``not_before`` is a
    real deadline in the store, so a sweep run in the same instant as the
    submission would correctly find nothing due and every collect assertion
    would fail for a reason that has nothing to do with the behaviour under
    test.
    """
    time.sleep(0.01)
    summary = _summary()
    run(worker._deferred_sweep(job_id, summary))
    return summary


def tasks(*item_ids: str) -> List[Any]:
    return [make_task(item_id, text=item_id) for item_id in item_ids]


#: Two is the minimum a ``Roster`` accepts (independence is the protocol's
#: premise), so every job here has two proposer seats -- which means two
#: served models, and therefore TWO deferred submissions per round.  That is
#: not incidental: it is what makes the grouping assertions below meaningful.
N_PROPOSERS = 2


def submit_job(worker: CouncilWorker, *item_ids: str, n_proposers: int = N_PROPOSERS) -> str:
    roster = make_roster(n_proposers, endpoint="d1")
    return worker.submit(make_query(), tasks(*item_ids), roster)


def calls(store: Any, job_id: str, role: Optional[str] = None) -> List[Dict[str, Any]]:
    return [
        row
        for row in store.get_calls(job_id)
        if role is None or row["role"] == role
    ]


def statuses(store: Any, job_id: str, role: str = "proposer") -> Dict[str, int]:
    """``{status: n}`` over one role's calls -- order-free, so a test asserts
    the population and not an accident of row ordering."""
    out: Dict[str, int] = {}
    for row in calls(store, job_id, role):
        out[row["status"]] = out.get(row["status"], 0) + 1
    return out


def seat_rows(store: Any, job_id: str, seat: str = "proposer_1") -> List[Dict[str, Any]]:
    """One seat's proposer rows: ONE served model, so one submission."""
    return [
        dict(row)
        for row in calls(store, job_id, "proposer")
        if row["seat_name"] == seat
    ]


def all_submitted(api: Any) -> List[str]:
    return sorted(cid for ids in api.submitted.values() for cid in ids)


def column(store: Any, call_id: str, name: str) -> Any:
    with store.transaction() as conn:
        row = conn.execute(
            sa.select(sch.calls.c[name]).where(sch.calls.c.call_id == call_id)
        ).first()
    return row[0] if row else None


def set_column(store: Any, call_id: str, **values: Any) -> None:
    with store.transaction() as conn:
        conn.execute(
            sch.calls.update().where(sch.calls.c.call_id == call_id).values(**values)
        )


# ---------------------------------------------------------------------------
# The schema
# ---------------------------------------------------------------------------


class TestSchema:
    def test_the_two_columns_are_additive_and_nullable(self, store: Any) -> None:
        assert ("calls", "deferred_handle") in sch.ADDITIVE_COLUMNS
        assert ("calls", "deferred_submitted_at") in sch.ADDITIVE_COLUMNS
        assert sch.calls.c.deferred_handle.nullable
        assert sch.calls.c.deferred_submitted_at.nullable

    def test_schema_version_was_not_bumped(self) -> None:
        """Additive nullable columns need no bump, and bumping would make
        every existing store on the fleet refuse to open."""
        assert sch.SCHEMA_VERSION == 2

    def test_an_existing_store_gains_the_columns_on_migrate(
        self, store: Any, tmp_path: Any
    ) -> None:
        """The columns reach a store created before they existed.

        Dropping them and re-running ``migrate()`` is what the real upgrade
        does, so this fails if they were added to the table definition but
        not to ``ADDITIVE_COLUMNS``.
        """
        with store.transaction() as conn:
            conn.execute(sa.text("ALTER TABLE calls DROP COLUMN deferred_handle"))
            conn.execute(
                sa.text("ALTER TABLE calls DROP COLUMN deferred_submitted_at")
            )
        store.migrate()
        with store.transaction() as conn:
            cols = {
                row[1]
                for row in conn.execute(sa.text("PRAGMA table_info(calls)"))
            }
        assert {"deferred_handle", "deferred_submitted_at"} <= cols


class TestStoreSurface:
    def test_submit_deferred_moves_the_row_and_clears_the_claim(
        self, store: Any
    ) -> None:
        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        row = calls(store, job_id, "proposer")[0]
        claimed = store.claim_calls("w-1", {"d1"}, 5, _utcnow())
        token = next(c["claim_token"] for c in claimed if c["call_id"] == row["call_id"])
        later = _utcnow() + timedelta(seconds=30)
        store.submit_deferred(
            row["call_id"], token, "batches/x", not_before=later
        )
        assert column(store, row["call_id"], "status") == DEFERRED_CALL_STATUS
        assert column(store, row["call_id"], "deferred_handle") == "batches/x"
        assert column(store, row["call_id"], "claim_token") is None
        assert column(store, row["call_id"], "deferred_submitted_at") is not None

    def test_submit_deferred_charges_no_attempt(self, store: Any) -> None:
        """A poll is not a try at the call.  Charging here would let a batch
        that takes three polls exhaust a three-attempt budget without the
        model having been asked anything."""
        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        row = calls(store, job_id, "proposer")[0]
        claimed = store.claim_calls("w-1", {"d1"}, 5, _utcnow())
        token = next(c["claim_token"] for c in claimed if c["call_id"] == row["call_id"])
        store.submit_deferred(row["call_id"], token, "batches/x")
        assert column(store, row["call_id"], "attempt_count") == 0

    def test_an_empty_handle_is_refused(self, store: Any) -> None:
        """A ``submitted`` row with no handle can never be polled and never
        be settled -- the one unrecoverable state in this design."""
        import pytest

        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        row = calls(store, job_id, "proposer")[0]
        claimed = store.claim_calls("w-1", {"d1"}, 5, _utcnow())
        token = next(c["claim_token"] for c in claimed if c["call_id"] == row["call_id"])
        with pytest.raises(ValueError, match="empty deferred handle"):
            store.submit_deferred(row["call_id"], token, "   ")

    def test_a_submitted_row_is_not_claimable_as_pending(self, store: Any) -> None:
        """THE REASON ``submitted`` IS ITS OWN STATUS.  Left pending, the row
        would be claimed and submitted again -- paying twice and overwriting
        the handle that holds the first batch's results."""
        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        row = calls(store, job_id, "proposer")[0]
        claimed = store.claim_calls("w-1", {"d1"}, 5, _utcnow())
        token = next(c["claim_token"] for c in claimed if c["call_id"] == row["call_id"])
        store.submit_deferred(row["call_id"], token, "batches/x")
        for other in claimed:
            if other["call_id"] != row["call_id"]:
                store.release_call(other["call_id"], other["claim_token"], None, False)
        again = store.claim_calls("w-2", {"d1"}, 10, _utcnow())
        assert row["call_id"] not in {c["call_id"] for c in again}

    def test_a_submitted_row_is_claimable_under_its_own_status(
        self, store: Any
    ) -> None:
        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        row = calls(store, job_id, "proposer")[0]
        claimed = store.claim_calls("w-1", {"d1"}, 5, _utcnow())
        token = next(c["claim_token"] for c in claimed if c["call_id"] == row["call_id"])
        store.submit_deferred(row["call_id"], token, "batches/x")
        polled = store.claim_calls(
            "w-2", {"d1"}, 10, _utcnow(), status=DEFERRED_CALL_STATUS
        )
        assert [c["call_id"] for c in polled] == [row["call_id"]]
        assert polled[0]["deferred_handle"] == "batches/x"

    def test_release_to_submitted_keeps_the_row_out_of_the_pending_queue(
        self, store: Any
    ) -> None:
        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        row = calls(store, job_id, "proposer")[0]
        claimed = store.claim_calls("w-1", {"d1"}, 5, _utcnow())
        token = next(c["claim_token"] for c in claimed if c["call_id"] == row["call_id"])
        store.submit_deferred(row["call_id"], token, "batches/x")
        polled = store.claim_calls(
            "w-2", {"d1"}, 10, _utcnow(), status=DEFERRED_CALL_STATUS
        )
        store.release_call(
            polled[0]["call_id"],
            polled[0]["claim_token"],
            None,
            increment_attempt=False,
            to_status=DEFERRED_CALL_STATUS,
        )
        assert column(store, row["call_id"], "status") == DEFERRED_CALL_STATUS
        assert column(store, row["call_id"], "deferred_handle") == "batches/x"


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------


class TestStoreCapabilityCheck:
    """A store without the optional deferred surface is reported, not crashed.

    ``CouncilStore`` is ``runtime_checkable``, so the three deferred members
    could not be added to it without breaking every existing fake.  That
    makes "the store cannot defer" a real runtime possibility, and the only
    acceptable behaviour is to say so once and keep running every interactive
    seat.
    """

    def test_a_store_with_no_submit_deferred_is_reported_once_and_skipped(
        self, store: Any, caplog: Any
    ) -> None:
        import logging

        class NoSubmit:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def __getattr__(self, name: str) -> Any:
                if name == "submit_deferred":
                    raise AttributeError(name)
                return getattr(self._inner, name)

        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        worker.store = NoSubmit(store)
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                sweep(worker, job_id)
        assert "submit_deferred" in caplog.text
        assert caplog.text.count("does not support deferred execution") == 1
        # and nothing was claimed, settled or lost
        assert statuses(store, job_id) == {"pending": 2}

    def test_a_store_whose_claim_calls_lacks_status_is_skipped(
        self, store: Any, caplog: Any
    ) -> None:
        """A capability check that only looked for ``submit_deferred`` would
        pass here and then hand ``status=`` to a claim that cannot take it."""
        import logging

        class OldClaim:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            def claim_calls(self, *args: Any, **kwargs: Any) -> Any:
                kwargs.pop("status", None)
                return self._inner.claim_calls(*args, **kwargs)

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        worker = worker_for(store, DeferredFake())
        job_id = submit_job(worker, "item-1")
        worker.store = OldClaim(store)
        with caplog.at_level(logging.WARNING):
            sweep(worker, job_id)
        assert "claim_calls(status=...)" in caplog.text
        assert statuses(store, job_id) == {"pending": 2}

    def test_the_real_store_passes_the_check(self, store: Any) -> None:
        """The control: the check must not refuse the shipped store."""
        worker = worker_for(store, DeferredFake())
        assert worker._deferred_store_ready() is True


class TestSubmit:
    def test_a_deferred_endpoint_is_submitted_and_never_asked_synchronously(
        self, store: Any
    ) -> None:
        """THE CENTRAL CLAIM, and the one assertion that cannot pass by
        accident: ``completes == 0`` fails the moment the interactive path
        picks up a deferred row, which is precisely what a missing exclusion
        in ``_claim`` would cause -- and the operator's symptom would be a
        full-price bill and a perfectly good answer."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        assert api.completes == 0
        # Two seats, two served models, so two submissions of two rows each.
        assert len(api.submitted) == 2
        assert statuses(store, job_id) == {DEFERRED_CALL_STATUS: 4}

    def test_the_custom_id_is_the_call_id(self, store: Any) -> None:
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        assert all_submitted(api) == sorted(
            r["call_id"] for r in calls(store, job_id, "proposer")
        )

    def test_the_handle_and_submitted_at_are_recorded_on_every_member(
        self, store: Any
    ) -> None:
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        for handle, members in api.submitted.items():
            for call_id in members:
                assert column(store, call_id, "deferred_handle") == handle
                assert column(store, call_id, "deferred_submitted_at") is not None

    def test_the_claim_is_released_so_no_slot_is_held_for_the_wait(
        self, store: Any
    ) -> None:
        """A deferred wait is hours.  A held claim would occupy the account's
        concurrency budget for all of it and starve every interactive seat."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        row = calls(store, job_id, "proposer")[0]
        assert column(store, row["call_id"], "claim_token") is None
        assert worker._free_slots() == worker._limits["acct"].capacity

    def test_not_before_is_the_poll_interval_not_a_retry_backoff(
        self, store: Any
    ) -> None:
        api = DeferredFake(state="pending")
        worker = worker_for(store, api, config=deferred_config(poll_s=600.0))
        job_id = submit_job(worker, "item-1")
        before = _utcnow()
        sweep(worker, job_id)
        after = _utcnow()
        row = calls(store, job_id, "proposer")[0]
        due = column(store, row["call_id"], "not_before")
        # Bracketed by the two clock reads rather than compared to one of
        # them: the interval is measured from the submission instant, which
        # falls between.  A retry backoff would be seconds, not minutes, so
        # the lower bound is what makes this falsifiable.
        assert (due - after).total_seconds() <= 600
        assert (due - before).total_seconds() > 500

    def test_rows_are_grouped_by_served_model_not_by_seat(self, store: Any) -> None:
        """Google derives ONE model from the input file, so a file mixing two
        served models is not submittable; grouping by seat would send several
        small batches for no provider reason."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        roster = make_roster(3, endpoint="d1")
        job_id = worker.submit(make_query(), tasks("item-1", "item-2"), roster)
        rows = [dict(r) for r in calls(store, job_id, "proposer")]
        groups = worker._group_deferred(rows)
        # three seats, three distinct served models, two items each
        assert sorted(len(g) for g in groups) == [2, 2, 2]
        assert all(len({r["served_model"] for r in g}) == 1 for g in groups)

    def test_one_submission_mixes_roles_and_items_freely(self, store: Any) -> None:
        """Unlike a synchronous batch, each row of a deferred submission is
        its own complete request, so sharing a model is the only constraint."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2", "item-3")
        groups = worker._group_deferred(seat_rows(store, job_id))
        assert len(groups) == 1
        assert len(groups[0]) == 3

    def test_the_submit_size_bounds_one_submission(self, store: Any) -> None:
        api = DeferredFake(state="pending")
        worker = worker_for(store, api, deferred_submit_size=2)
        job_id = submit_job(worker, "item-1", "item-2", "item-3", "item-4", "item-5")
        groups = worker._group_deferred(seat_rows(store, job_id))
        assert sorted(len(g) for g in groups) == [1, 2, 2]

    def test_a_submission_failure_hands_the_rows_back_unspent(
        self, store: Any
    ) -> None:
        from kbutillib.domains.ai.council.types import CouncilError

        api = DeferredFake(
            submit_ok=False,
            submit_error=CouncilError(kind="transport", message="gateway down"),
        )
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        rows = calls(store, job_id, "proposer")
        assert statuses(store, job_id) == {"pending": 4}
        for row in rows:
            assert column(store, row["call_id"], "deferred_handle") is None
            assert column(store, row["call_id"], "attempt_count") == 0

    def test_an_auth_refusal_of_the_submission_halts_the_endpoint(
        self, store: Any
    ) -> None:
        """Every other submission would be refused identically, so this is a
        fact about the endpoint and not about these calls."""
        from kbutillib.domains.ai.council.types import CouncilError

        api = DeferredFake(
            submit_ok=False,
            submit_error=CouncilError(kind="auth", message="key rejected"),
        )
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        assert store.get_endpoint_state("d1")["halt_kind"] == "auth"
        assert statuses(store, job_id) == {"pending": 2}

    def test_an_api_type_that_cannot_defer_parks_rather_than_spends(
        self, store: Any
    ) -> None:
        """The config loader refuses this, but a MAPPING-form config never
        passes through the loader, so the engine needs its own backstop."""

        class CannotDefer(DeferredFake):
            supports_deferred = False

        api = CannotDefer()
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        row = calls(store, job_id, "proposer")[0]
        assert column(store, row["call_id"], "status") == "pending"
        assert column(store, row["call_id"], "attempt_count") == 0
        assert api.completes == 0
        error = column(store, row["call_id"], "error") or {}
        assert error.get("kind") == "configuration_mismatch"


# ---------------------------------------------------------------------------
# Collect
# ---------------------------------------------------------------------------


class TestCollect:
    def test_a_ready_batch_settles_every_member_from_its_own_result(
        self, store: Any
    ) -> None:
        api = DeferredFake(
            answer=proposer_answer(PICK), usage={"prompt_tokens": 11, "completion_tokens": 4}
        )
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)  # submit
        sweep(worker, job_id)  # poll + collect
        assert statuses(store, job_id) == {"ok": 4}
        for row in calls(store, job_id, "proposer"):
            assert column(store, row["call_id"], "reply_parsed")["picked"]
            assert column(store, row["call_id"], "fresh_usage") == {
                "prompt_tokens": 11,
                "completion_tokens": 4,
            }

    def test_the_tokens_reach_the_endpoint_budget(self, store: Any) -> None:
        """A deferred answer costs real money, so its usage has to be banked
        like any other -- otherwise a budgeted endpoint would spend without
        the budget ever moving."""
        api = DeferredFake(
            answer=proposer_answer(PICK),
            usage={"prompt_tokens": 100, "completion_tokens": 20},
        )
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        sweep(worker, job_id)
        # 2 items x 2 proposer seats x 120 tokens
        assert store.get_endpoint_state("d1")["epoch_tokens"] == 480

    def test_one_poll_per_handle_not_one_per_row(self, store: Any) -> None:
        """Rows of a handle share one provider-side state; polling each would
        multiply the request count by the batch size."""
        api = DeferredFake(answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2", "item-3")
        sweep(worker, job_id)
        # Two handles carrying six proposer rows between them.
        first_round = dict(api.submitted)
        assert len(first_round) == 2
        assert sum(len(v) for v in first_round.values()) == 6
        sweep(worker, job_id)
        # SIX rows, TWO polls and TWO fetches: one per handle, not one per
        # row.  Polling per row would make these six and six.
        assert len(api.polls) == 2
        assert len(api.fetches) == 2

    def test_a_still_running_batch_is_polled_again_and_not_resubmitted(
        self, store: Any
    ) -> None:
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        sweep(worker, job_id)
        sweep(worker, job_id)
        assert len(api.submitted) == 2
        assert len(api.polls) == 4  # two sweeps x two handles
        assert statuses(store, job_id) == {DEFERRED_CALL_STATUS: 2}

    def test_a_failed_poll_does_not_settle_anything(self, store: Any) -> None:
        """A 500 against the status route is not evidence that work the
        provider has been paid for is lost."""
        api = DeferredFake(poll_ok=False)
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        sweep(worker, job_id)
        assert statuses(store, job_id) == {DEFERRED_CALL_STATUS: 2}
        assert api.fetches == []

    def test_a_ready_but_unreadable_results_file_is_retried_not_failed(
        self, store: Any
    ) -> None:
        api = DeferredFake(fetch_ok=False)
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        sweep(worker, job_id)
        assert statuses(store, job_id) == {DEFERRED_CALL_STATUS: 2}

    def test_a_truncated_deferred_reply_is_not_a_vote(self, store: Any) -> None:
        api = DeferredFake(answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        api.truncate = set(all_submitted(api))
        sweep(worker, job_id)
        assert statuses(store, job_id) == {"error": 2}
        row = calls(store, job_id, "proposer")[0]
        assert "truncated" in column(store, row["call_id"], "error")["message"]

    def test_a_schema_invalid_deferred_reply_fails_the_call(self, store: Any) -> None:
        """A deferred answer is held to the same standard as an interactive
        one; a second, laxer ladder here is how the two would diverge."""
        api = DeferredFake(answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        api.bad_answers = set(all_submitted(api))
        sweep(worker, job_id)
        assert statuses(store, job_id) == {"error": 2}
        row = calls(store, job_id, "proposer")[0]
        assert column(store, row["call_id"], "error")["kind"] == "invalid_output"

    def test_the_item_advances_so_the_job_can_finish(self, store: Any) -> None:
        """Collecting must drive ``advance()``; without it every call would
        settle and no item would ever decide."""
        api = RoleAwareDeferredFake(store, answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        for _ in range(12):
            sweep(worker, job_id)
            if store.job_status(job_id)["status"] == "done":
                break
        status = store.job_status(job_id)
        assert status["status"] == "done", status
        assert api.completes == 0


# ---------------------------------------------------------------------------
# Terminal states -- a batch must never park every call for ever
# ---------------------------------------------------------------------------


class TestTerminalStates:
    def test_a_wholesale_batch_failure_fails_every_member_visibly(
        self, store: Any
    ) -> None:
        """A provider-reported failure is FINISHED: it will never produce
        results, so polling on would park every call for ever -- not pending,
        so nothing re-queues it, and not settled, so the item never decides."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        api.state = "failed"
        sweep(worker, job_id)
        assert statuses(store, job_id) == {"error": 4}
        for row in calls(store, job_id, "proposer"):
            error = column(store, row["call_id"], "error")
            assert "failed" in error["message"]
            assert column(store, row["call_id"], "finished_at") is not None

    def test_a_result_missing_from_a_finished_batch_is_terminal(
        self, store: Any
    ) -> None:
        """The file is finished; the answer does not exist and cannot arrive
        later, so waiting longer is waiting for nothing."""
        api = DeferredFake(answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        sweep(worker, job_id)
        api.omit = {all_submitted(api)[0]}
        sweep(worker, job_id)
        assert statuses(store, job_id) == {"error": 1, "ok": 3}

    def test_a_batch_past_its_deadline_is_failed_rather_than_polled_for_ever(
        self, store: Any
    ) -> None:
        """THE PARKED-FOR-EVER GUARD.  A provider that never finishes would
        otherwise leave every row ``submitted`` indefinitely, in a state no
        report counts and no retry reaches."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api, config=deferred_config(deadline_s=60.0))
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        row = calls(store, job_id, "proposer")[0]
        set_column(
            store,
            row["call_id"],
            deferred_submitted_at=_utcnow() - timedelta(seconds=300),
        )
        sweep(worker, job_id)
        assert column(store, row["call_id"], "status") == "error"
        error = column(store, row["call_id"], "error")
        assert error["kind"] == "timeout"
        assert "deadline" in error["message"]

    def test_inside_the_deadline_it_is_still_polled(self, store: Any) -> None:
        """The control for the test above: without it, a deadline of zero
        would pass the deadline test and break everything else."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api, config=deferred_config(deadline_s=3600.0))
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        row = calls(store, job_id, "proposer")[0]
        set_column(
            store,
            row["call_id"],
            deferred_submitted_at=_utcnow() - timedelta(seconds=300),
        )
        sweep(worker, job_id)
        assert column(store, row["call_id"], "status") == DEFERRED_CALL_STATUS

    def test_a_submitted_row_with_no_handle_is_failed_not_polled(
        self, store: Any
    ) -> None:
        """Unreachable through ``store.submit_deferred``, which refuses an
        empty handle -- but if such a row ever exists it must end, because
        releasing it would recreate the same state on every sweep."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        row = calls(store, job_id, "proposer")[0]
        set_column(store, row["call_id"], deferred_handle=None)
        sweep(worker, job_id)
        assert column(store, row["call_id"], "status") == "error"
        assert "no provider handle" in column(store, row["call_id"], "error")["message"]


class TestDoubleChargeGuard:
    def test_a_reclaimed_pending_row_with_a_handle_is_not_resubmitted(
        self, store: Any
    ) -> None:
        """THE CRASH CASE.  ``reclaim_stale`` returns a dead worker's POLL
        claim to ``pending`` and keeps every other column, so without this
        guard the submit path would buy the same answers again AND overwrite
        the handle holding the first batch -- making results already paid for
        unreachable.  ``len(api.submitted) == 1`` is the assertion that fails
        under the missing guard.
        """
        api = DeferredFake(state="pending")
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        row = calls(store, job_id, "proposer")[0]
        handle = column(store, row["call_id"], "deferred_handle")
        submissions_before = len(api.submitted)
        # Exactly what reclaim_stale does: back to pending, columns intact.
        set_column(store, row["call_id"], status="pending", not_before=None)
        sweep(worker, job_id)
        # UNCHANGED is the assertion.  Without the guard this is
        # submissions_before + 1, the row carries a NEW handle, and the batch
        # the old handle was holding is paid for and unreachable.
        assert len(api.submitted) == submissions_before
        assert column(store, row["call_id"], "status") == DEFERRED_CALL_STATUS
        assert column(store, row["call_id"], "deferred_handle") == handle

    def test_no_deferred_row_ever_returns_to_pending_carrying_a_handle(
        self, store: Any
    ) -> None:
        """The invariant the guard above rests on, asserted over every
        terminal and non-terminal outcome this fake can produce.

        If a future change routed a deferred row through ``_retry_later``, it
        would land ``pending`` with a stale handle and the guard would bounce
        it back to ``submitted`` for ever -- a livelock.  This test is what
        catches that.
        """
        for state, omit in (("pending", False), ("ready", True), ("failed", False)):
            api = DeferredFake(answer=proposer_answer(PICK), state="pending")
            worker = worker_for(store, api)
            job_id = submit_job(worker, f"item-{state}")
            sweep(worker, job_id)
            api.state = state
            if omit:
                api.omit = set(next(iter(api.submitted.values())))
            sweep(worker, job_id)
            for row in calls(store, job_id, "proposer"):
                status = column(store, row["call_id"], "status")
                handle = column(store, row["call_id"], "deferred_handle")
                assert not (status == "pending" and handle), (state, status, handle)


class TestIdleAccounting:
    def test_a_worker_with_only_batches_in_flight_is_not_idle(
        self, store: Any
    ) -> None:
        """WITHOUT THIS, ``run --until-idle`` exits while batches are out --
        abandoning answers the provider has already been paid for, with the
        job part finished and no error anywhere."""
        api = DeferredFake(state="pending")
        worker = worker_for(store, api, config=deferred_config(poll_s=600.0))
        job_id = submit_job(worker, "item-1")
        sweep(worker, job_id)
        assert statuses(store, job_id) == {DEFERRED_CALL_STATUS: 2}
        outstanding, _blockers, due_in = worker._scope_state(job_id)
        assert outstanding == 2
        assert due_in is not None and due_in > 0

    def test_a_settled_job_is_idle_again(self, store: Any) -> None:
        """The control: ``outstanding`` must not be permanently non-zero just
        because ``submitted`` was added to the set it counts."""
        api = RoleAwareDeferredFake(store, answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1")
        for _ in range(12):
            sweep(worker, job_id)
            if store.job_status(job_id)["status"] == "done":
                break
        outstanding, _blockers, _due = worker._scope_state(job_id)
        assert outstanding == 0

    def test_a_deferred_endpoint_is_excluded_from_the_interactive_claim(
        self, store: Any
    ) -> None:
        api = DeferredFake()
        worker = worker_for(store, api)
        assert worker._interactive_endpoints_by_account() == {}
        assert set(worker.deferred_endpoints) == {"d1"}

    def test_the_interactive_claim_returns_nothing_for_a_deferred_endpoint(
        self, store: Any
    ) -> None:
        """``_claim`` IS CALLED DIRECTLY, with pending, due rows waiting.

        The sweep-level tests cannot catch a missing exclusion: the sweep runs
        BEFORE ``_claim`` in ``work()`` and submits everything, so by the time
        ``_claim`` runs there is nothing left for it to wrongly take.
        Measured: removing the exclusion left every one of those tests green.
        This asks ``_claim`` the question with the rows still there, so a
        deferred row reaching ``execute`` -- and being billed at the
        interactive rate the operator configured this endpoint to avoid --
        fails here.
        """
        api = DeferredFake()
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        pending = statuses(store, job_id)
        assert pending == {"pending": 4}, "the rows must be claimable in principle"
        assert worker._claim(10, job_id, _summary()) == []
        assert statuses(store, job_id) == {"pending": 4}
        assert api.completes == 0

    def test_the_whole_work_loop_submits_and_collects(self, store: Any) -> None:
        """END TO END through ``work()`` rather than through the sweep, so the
        wiring into the loop is covered and not just the methods."""
        api = RoleAwareDeferredFake(store, answer=proposer_answer(PICK))
        worker = worker_for(store, api)
        job_id = submit_job(worker, "item-1", "item-2")
        run(worker.work(job_id=job_id, until_idle=True))
        status = store.job_status(job_id)
        assert status["status"] == "done", status
        assert api.completes == 0
        assert len(api.submitted) >= 1


def _summary() -> Dict[str, Any]:
    return {"claimed": 0, "finished": 0, "released": 0, "blockers": [], "idle": False}
