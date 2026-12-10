"""Two things Chris asked for on 2026-12-09, after the deferred build landed.

1. **Derived batch rates.** "Yes, half of interactive." A deferred line with
   no explicit ``batch:`` rate is priced at
   :data:`DEFERRED_RATE_MULTIPLE` x the interactive rate, LABELLED as derived,
   rather than reported ``unpriced``.
2. **Observability.** "Can we fix this?" -- a deferred run in flight used to
   look identical to a stalled one: items ``pending``, no call ``pending``,
   ``blockers`` empty. ``job_status`` now reports the calls out at a provider.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("sqlalchemy")

from kbutillib.domains.ai.council.config import RateConfig  # noqa: E402
from kbutillib.domains.ai.council.quote import (  # noqa: E402
    BATCH_RATE_PREFIX,
    DEFERRED_RATE_MULTIPLE,
    _resolve_rate,
)
from kbutillib.domains.ai.council.store.schema import DEFERRED_CALL_STATUS  # noqa: E402
from kbutillib.domains.ai.council.store.sqlite import SqliteStore  # noqa: E402

from .store_contract import call_row, item_row, job_row  # noqa: E402

GATEWAY = "gemini-paid"
MODEL = "google/gemini-4-carbon"


def _rates(**extra):
    r = {
        f"{GATEWAY}/{MODEL}": RateConfig(
            input_per_mtok=4.0,
            output_per_mtok=20.0,
            provenance="Google interactive list price, read 2026-12-06",
        )
    }
    r.update(extra)
    return r


# ---------------------------------------------------------------------------
# 1. Derived batch rates
# ---------------------------------------------------------------------------


def test_a_deferred_line_derives_half_the_interactive_rate():
    key, rate = _resolve_rate(_rates(), GATEWAY, MODEL, True)
    assert rate is not None, "a deferred line must not be unpriced when interactive is known"
    assert rate.input_per_mtok == pytest.approx(4.0 * DEFERRED_RATE_MULTIPLE)
    assert rate.output_per_mtok == pytest.approx(20.0 * DEFERRED_RATE_MULTIPLE)
    # 2.00/10.00 is exactly Chris's published batch card for this model, which
    # is why 0.5 is the multiple rather than a guess.
    assert (rate.input_per_mtok, rate.output_per_mtok) == (2.0, 10.0)
    assert "derived" in key


def test_the_derived_rate_says_it_is_derived_and_keeps_the_original_provenance():
    """The whole licence for deriving is that it cannot read as measured."""
    _, rate = _resolve_rate(_rates(), GATEWAY, MODEL, True)
    assert "DERIVED, not measured" in rate.provenance
    assert f"{GATEWAY}/{MODEL}" in rate.provenance
    assert "Google interactive list price, read 2026-12-06" in rate.provenance


def test_an_explicit_batch_rate_beats_the_derivation():
    explicit = RateConfig(
        input_per_mtok=1.23, output_per_mtok=4.56, provenance="an invoice"
    )
    key, rate = _resolve_rate(
        _rates(**{f"{BATCH_RATE_PREFIX}{GATEWAY}/{MODEL}": explicit}), GATEWAY, MODEL, True
    )
    assert rate.input_per_mtok == 1.23
    assert "derived" not in key


def test_deriving_does_not_mutate_the_interactive_rate():
    """The same rate object prices the interactive lines of the same quote."""
    rates = _rates()
    _resolve_rate(rates, GATEWAY, MODEL, True)
    key, rate = _resolve_rate(rates, GATEWAY, MODEL, False)
    assert (rate.input_per_mtok, rate.output_per_mtok) == (4.0, 20.0)
    assert "derived" not in key
    assert "DERIVED" not in rate.provenance


def test_a_floor_stays_a_floor_when_halved():
    rates = {
        f"{GATEWAY}/{MODEL}": RateConfig(
            input_per_mtok=4.0, output_per_mtok=20.0,
            provenance="vendor list standing in for an unknown gateway multiple",
            is_floor=True,
        )
    }
    _, rate = _resolve_rate(rates, GATEWAY, MODEL, True)
    assert rate.is_floor is True


def test_an_unknown_gateway_is_still_unpriced():
    """Derivation must not invent a price where no rate exists at all."""
    assert _resolve_rate(_rates(), "no-such-gateway", MODEL, True) == (None, None)


def test_an_interactive_line_is_never_derived_down():
    key, rate = _resolve_rate(_rates(), GATEWAY, MODEL, False)
    assert rate.input_per_mtok == 4.0, "halving an interactive line would understate it 2x"


# ---------------------------------------------------------------------------
# 2. Observability
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path):
    s = SqliteStore(f"sqlite:///{tmp_path / 'vis.sqlite'}")
    s.init_schema()
    yield s
    s.close()


def _job_with_deferred(store, n_deferred, submitted_at=None):
    """A job whose calls have been CLAIMED and then handed to a provider.

    Goes through the real claim path rather than writing the status directly:
    ``submit_deferred`` requires the caller to hold the claim, which is what
    stops a worker marking a row it no longer owns as submitted.
    """
    items = [item_row(f"i{i}") for i in range(n_deferred)]
    calls = [call_row(f"i{i}", endpoint=GATEWAY, endpoint_kind="google")
             for i in range(n_deferred)]
    job = store.create_job(job_row(query_name="go_mf", query_version="4"), items, calls)
    now = datetime.now(timezone.utc)
    claimed = store.claim_calls("w", {GATEWAY}, n_deferred, now, job_id=job)
    assert len(claimed) == n_deferred, "fixture precondition: every call claimable"
    for row in claimed:
        store.submit_deferred(
            row["call_id"],
            row["claim_token"],
            "batches/abc123",
            submitted_at=submitted_at or now,
        )
    return job


def test_calls_out_at_a_provider_are_reported(store):
    job = _job_with_deferred(store, 3)
    status = store.job_status(job)
    assert status["deferred_calls"] == 3, (
        "an in-flight deferred run must not look like a stalled one"
    )
    assert status["deferred_calls_by_role_endpoint"] == {"proposer": {GATEWAY: 3}}


def test_the_age_of_the_oldest_batch_is_reported(store):
    old = datetime.now(timezone.utc) - timedelta(hours=5)
    job = _job_with_deferred(store, 2, submitted_at=old)
    age = store.job_status(job)["deferred_oldest_age_s"]
    assert age is not None and 5 * 3600 - 120 < age < 5 * 3600 + 120


def test_deferred_calls_are_not_counted_as_pending(store):
    """They are neither waiting for a worker nor in flight locally."""
    job = _job_with_deferred(store, 2)
    status = store.job_status(job)
    assert status["pending_calls_by_role_endpoint"] == {}
    assert status["deferred_calls"] == 2


def test_a_job_with_nothing_at_a_provider_reports_none(store):
    items = [item_row("i0")]
    job = store.create_job(
        job_row(query_name="go_mf", query_version="4"), items, [call_row("i0")]
    )
    status = store.job_status(job)
    assert status["deferred_calls"] == 0
    assert status["deferred_calls_by_role_endpoint"] == {}
    assert status["deferred_oldest_age_s"] is None
    # The control: this job's call IS pending, so the two facets are distinct
    # rather than one being an alias of the other.
    assert status["pending_calls_by_role_endpoint"] == {"proposer": {"argo": 1}}
