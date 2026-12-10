"""The worker: submit a job, claim its calls, advance its items.

``CouncilWorker`` is the only thing in the council that both spends money and
writes to the store, and it is deliberately thin: every decision it makes is
either :func:`~.decide.decide`'s (what does this item need next?) or the
store's (which call may I claim?).  What is left is the four things that need
a clock, a network and a budget:

**submit** turns a query type, a list of tasks and a roster into one job, its
items and its first round of proposer calls -- in one store transaction, so a
job whose items landed but whose calls did not cannot exist.  An item with an
EMPTY menu is settled right there, from ``decide()``, without a single call.

**work** is the queue loop: reclaim what dead workers were holding, claim as
many due calls as there are free concurrency slots, run them concurrently,
and stop when the scope is idle or everything left is blocked.

**execute** runs one claimed call.  Before spending anything it tries three
ways not to: the route fingerprint must match this worker's own
configuration, an identical question answered by ANY user is reused, and two
identical questions in flight at once collapse into one call.  After spending
it normalises the answer (:mod:`.normalise` -- two measured reply defects,
repaired and recorded), validates it, records the attempt, counts the tokens,
enforces the endpoint's budget, and routes a typed failure to the one of five
outcomes it belongs to (retry with backoff, halt the endpoint, wait for a
model, fail the call, or settle it).

**advance** asks ``decide()`` what the item needs and does exactly that: add
the critic call, add the meta call, settle the verdict, or nothing.

Two columns the store contract could not write for itself are written here
(see ``note_call_error`` and ``set_job_status`` in the store): a PENDING
call's last error, which is what ``job_status`` reports its
``waiting_for_model`` and ``configuration_mismatch`` blockers from, and a
job reaching ``running`` or ``done``.  Both happen inside the same
transaction as the release or the settle they belong to.

Nothing here imports SQLAlchemy, a provider class or a query type.  The store
and the renderer are the protocols in :mod:`..protocols`; the model call goes
through the ONE public wrapper, :mod:`kbutillib.domains.ai.llm` -- the worker
names a ``kind`` and an endpoint mapping and never learns a provider's
constructor.  That is what lets the whole of this module be tested against a
SQLite file and a scripted fake, and it is also what makes a plug-in api type
usable by a council without a line changing here.

The wrapper makes exactly ONE attempt per call.  Everything that decides
whether to try again -- retries and backoff, the endpoint budget, the halt,
the per-endpoint and per-account concurrency limits, single-flight collapsing
and cross-user answer reuse -- stays here, because only this module knows what
a second attempt would cost.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import socket
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import (
    Any,
    AsyncIterator,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from ...llm import acomplete as llm_acomplete
from ...llm import get_api as llm_get_api
from ...llm import preflight_api as llm_preflight_api
from ...llm.types import DeferredItem, LLMRequest
from ..code_version import code_version
from ..config import (
    DEFAULT_DEFERRED_DEADLINE_S,
    DEFAULT_DEFERRED_POLL_INTERVAL_S,
    DEFAULT_MAX_CONCURRENCY,
)
# Re-exported (see ``__all__``): the definition moved to the query-spec
# module so the quote stage can reproduce a prompt hash without
# importing this module, which reaches the backends.
from ..queries.spec import renderer_id_version
from ..store.errors import StaleClaim
from ..store.schema import DEFERRED_CALL_STATUS
from ..types import (
    CLI_KINDS,
    BillingGuardRefused,
    CompletionRequest,
    ConfigError,
    CouncilError,
    CouncilTask,
    CouncilVerdict,
    MenuEntry,
    Roster,
    RosterError,
    SchemaIncompatible,
    SeatSpec,
    canonical_sha256,
    data_hash,
    default_reuse_namespace,
    entity_hash,
    prompt_hash,
    route_fingerprint,
    seat_generation_params,
)
from .decide import SettledCall, decide, tally
from .normalise import normalise

logger = logging.getLogger(__name__)

__all__ = ["CouncilWorker", "aevaluate", "evaluate", "renderer_id_version"]

#: Item statuses that are final.  Spelled here rather than imported from
#: ``store.queries`` so this module keeps its "no SQLAlchemy" property; the
#: two lists mean the same thing and a test pins that they agree.
SETTLED_ITEM_STATUSES = ("ok", "error", "cancelled")

#: What a reused call spent.  Zeroes rather than ``None``: the call WAS
#: measured -- at nothing -- and ``None`` means "unmeasurable", which is what
#: trips the budget guard.
ZERO_USAGE: Dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}

#: Concurrency for an endpoint whose config says nothing and whose kind is not
#: one of the four real ones (a ``fake`` endpoint in a test, say).
FALLBACK_MAX_CONCURRENCY = 4

#: Failure kinds that halt the whole endpoint for this user rather than fail
#: the one call: every other call to the same place would fail identically.
HALTING_KINDS = ("quota_exhausted", "auth", "billing_guard")

#: Failure kinds worth trying the same call again for.
RETRYABLE_KINDS = ("transport", "timeout")

#: How many calls go into ONE deferred submission.
#:
#: Not a provider limit -- Google accepts far more -- but a BLAST-RADIUS
#: limit.  One handle is settled as a unit when the provider reports the whole
#: batch failed, so a run of 10,000 calls submitted as one batch has a single
#: point of total loss; in 200-row batches it has fifty independent ones.  It
#: also bounds the JSONL held in memory while it is uploaded.
DEFERRED_SUBMIT_SIZE = 200

#: Not in :data:`..types.ERROR_KINDS` -- it is not a model failure at all, but
#: the worker noticing that its own configuration no longer matches the one
#: the call was created under.  ``store.queries.BLOCKER_BY_ERROR_KIND`` maps
#: it to the ``configuration_mismatch`` blocker.
CONFIGURATION_MISMATCH = "configuration_mismatch"

# ---------------------------------------------------------------------------
# The account-wide request pacer
# ---------------------------------------------------------------------------
#
# A CONCURRENCY CAP IS NOT A RATE LIMIT, and MAG's binding limit is a rate:
# 120 requests per minute, ACCOUNT-WIDE, alongside a 20-parallel cap that is
# also account-wide (measured 2026-10-21; a config asking 24 parallel errored
# 427 of 500 pilot items over 1,925 transport attempts).  The configuration
# measured to work -- "MAG queues summing to 6" -- is concurrency standing in
# for rate control: it lands near 100 req/min only because the measured
# service time is 3-4 s, and it overshoots the moment the gateway gets
# faster, which is the single most likely change to it.  And because the
# council RETRIES a 429, the overshoot spends the same per-minute budget and
# spirals.
#
# So :class:`_RateBucket` paces dispatch at the configured
# ``max_requests_per_minute`` and :class:`_AccountLimit` keeps the semaphore
# for the parallel cap.  The bucket lives on the ACCOUNT, beside that
# semaphore, because the account is the scope the gateway enforces at.

#: Burst allowance of an account's pacer, in requests.
#:
#: ONE, i.e. NO burst.  The limit being paced against is WINDOWED, which is
#: why a burst probe overestimated sustained throughput by ~3x (measured
#: 2026-10-21): tokens handed out at once are spent inside one window and the
#: window then refuses everything.  A capacity of 1 dispatches AT the
#: configured rate and never above it, which is what "discovering a ceiling
#: safely means a slow ramp" requires.
DEFAULT_RATE_BURST = 1.0

#: How long a rate-limit response stays "recent" for the SUSTAINED test.
RATE_LIMIT_WINDOW_S = 60.0

#: Rate-limit responses inside :data:`RATE_LIMIT_WINDOW_S`, on one account,
#: that make the limit SUSTAINED rather than incidental -- at which point the
#: endpoint is HALTED instead of retried into.
#:
#: A halt and not only a retry, because the pacer CANNOT SEE OTHER CONSUMERS
#: on the same account: another session, another machine or another person on
#: the same subscription spends the same per-minute budget, so a correctly
#: paced worker can still be refused.  Retrying into that is the spiral the
#: first pilot measured -- 1,925 transport attempts for 500 items, 427 of
#: them errored.
RATE_LIMIT_HALT_AFTER = 5


class _RateBucket:
    """A token bucket pacing one ACCOUNT's dispatch rate.

    Refills continuously at ``requests_per_minute / 60`` tokens per second up
    to :attr:`capacity` (:data:`DEFAULT_RATE_BURST`, i.e. one), and every
    dispatch takes one token before it is sent.  Every seat sharing the
    account shares the bucket, which is the whole point: per-model semaphores
    cannot express a limit the provider enforces across models.

    The lock is held ACROSS the sleep deliberately.  That serialises waiters
    FIFO and makes the dispatch rate exactly the configured one; releasing it
    first would let N waiters each compute "I only need to wait 0.1 s" from
    the same stale token count and then all fire together, which is the burst
    this class exists to prevent.
    """

    def __init__(
        self,
        key: str,
        requests_per_minute: float,
        *,
        capacity: float = DEFAULT_RATE_BURST,
        clock: Optional[Callable[[], float]] = None,
        sleep: Optional[Callable[[float], Any]] = None,
    ) -> None:
        if float(requests_per_minute) <= 0:
            raise ValueError(
                f"{key}: max_requests_per_minute={requests_per_minute!r}; a "
                "non-positive rate would pace every dispatch to never. Leave "
                "it unset to mean 'no separate per-minute limit known'."
            )
        self.key = key
        self.requests_per_minute = float(requests_per_minute)
        self.rate_per_s = self.requests_per_minute / 60.0
        self.capacity = max(1.0, float(capacity))
        #: Dispatches this bucket has handed a token to, and the total time
        #: callers spent waiting for one.  Read by :meth:`CouncilWorker.
        #: pacer_report`, which is how an operator sees that the pacer -- and
        #: not the gateway -- is what is limiting a run.
        self.dispatched = 0
        self.wait_seconds = 0.0
        self.waits = 0
        self._tokens = self.capacity
        self._updated: Optional[float] = None
        self._clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._lock: Optional[asyncio.Lock] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def _lock_for_loop(self) -> asyncio.Lock:
        """The lock for the RUNNING loop, built on first use.

        Same reason :meth:`_AccountLimit.semaphore` does this: one worker
        object may be used by two successive ``work()`` calls on two
        different loops, and an ``asyncio`` primitive bound to a closed loop
        raises when awaited.
        """
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock = asyncio.Lock()
            self._loop = loop
        return self._lock

    async def acquire(self) -> float:
        """Take one token, waiting for it if there is none.  Returns the wait."""
        waited = 0.0
        async with self._lock_for_loop():
            while True:
                now = self._clock()
                if self._updated is None:
                    self._updated = now
                self._tokens = min(
                    self.capacity,
                    self._tokens + max(0.0, now - self._updated) * self.rate_per_s,
                )
                self._updated = now
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    self.dispatched += 1
                    if waited:
                        self.waits += 1
                        self.wait_seconds += waited
                    return waited
                need = (1.0 - self._tokens) / self.rate_per_s
                waited += need
                await self._sleep(need)

    def report(self) -> Dict[str, Any]:
        """What this bucket has done, for diagnostics and ``RUN.json``."""
        return {
            "account": self.key,
            "requests_per_minute": self.requests_per_minute,
            "burst": self.capacity,
            "dispatched": self.dispatched,
            "waits": self.waits,
            "wait_seconds": round(self.wait_seconds, 3),
        }

# ---------------------------------------------------------------------------
# Batched invocation (t8)
# ---------------------------------------------------------------------------
#
# A batch is a set of claimed call rows sharing (job_id, role, seat_name,
# query_name, query_version) -- see :meth:`CouncilWorker._group_claimed`.
# ``batch_size`` (a queue-level setting, threaded through the constructor the
# same way ``concurrency`` already is) opts a worker into sending several
# items per backend invocation; ``batch_size <= 1`` (the default) leaves
# :meth:`CouncilWorker._group_claimed` returning one-row groups, bit for bit
# identical to the pre-batching behaviour.

#: CLI/model combinations with a VERIFIED effective output cap and a
#: DOCUMENTED mechanism for enforcing it.  Checked by
#: :meth:`CouncilWorker._effective_output_cap`.
#:
#: Empty today, and not because nobody looked: ``ClaudeCliBackend.argv``
#: (``llm/apis/cli.py``) passes ``-p``, ``--output-format``, ``--json-schema``,
#: ``--model``, ``--system-prompt``, ``--no-session-persistence`` and
#: ``--tools ""``, and ``CodexCliBackend.argv`` passes ``exec``, ``--model``,
#: ``--output-schema``, ``-o``, ``--ephemeral``, ``--ignore-user-config``,
#: ``--sandbox``, ``--skip-git-repo-check`` and ``-``.  NEITHER forwards an
#: output-token argument, so there is no flag to point at and no cap to
#: verify for either CLI kind on this commit.  A seat whose
#: ``(endpoint_kind, model)`` has no entry here is forced to run as singles
#: (see :meth:`CouncilWorker._batch_n`) -- that is the CORRECT, SAFE outcome
#: for every CLI seat today, not a bug to work around.
#:
#: Add an entry only once a real mechanism is found AND independently
#: measured end to end against the live CLI (see the t8 work record for what
#: "measure first" means here) -- never to make a config option "look"
#: enabled.  A test may monkeypatch this table to exercise the ceiling
#: arithmetic without waiting on that verification; production code must
#: never write to it.
VERIFIED_OUTPUT_CAPS: Dict[Tuple[str, str], int] = {}

#: The wrapper shape every batched reply must satisfy, checked SEPARATELY
#: from (and before) each element's own per-role answer schema -- see
#: :meth:`CouncilWorker._invoke_batch`.  Deliberately loose (just "there is an
#: ``answers`` array"): the per-role schema is what actually constrains an
#: element, via :data:`..queries.spec.wrap_batch_answer_schema` on the way out
#: and :func:`_validate_answer` per element on the way back in.
BATCH_WRAPPER_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {"answers": {"type": "array"}},
    "required": ["answers"],
}

#: Mirrors ``..queries.spec.BATCH_ITEM_KEY_FIELD`` -- duplicated as a bare
#: string rather than imported, so this module keeps its "nothing here
#: imports a query type" property at module scope (see the module docstring
#: and :meth:`CouncilWorker._invoke_batch`, which imports the SCHEMA/PROMPT
#: helpers lazily, only once a batch is actually being sent).
BATCH_ITEM_KEY_FIELD = "item_key"


@dataclass
class _BatchMember:
    """One claimed call row, prepared and ready to ride in a batch invocation.

    Built by :meth:`CouncilWorker._prepare_member`, which has already run
    every per-row check a single call would run BEFORE spending anything
    (route fingerprint, reuse, the permission gate) -- a member exists only
    for a row this worker is actually about to ask a model.
    """

    call: Dict[str, Any]
    token: Optional[str]
    job: Mapping[str, Any]
    roster: Roster
    seat: SeatSpec
    query: Any
    role: str
    system: str
    user: str
    schema: Dict[str, Any]
    context: Mapping[str, Any]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_endpoint_table(backends: Optional[Any]) -> Dict[str, Any]:
    """Normalise a ``backends`` argument into ``{alias: instance or None}``.

    Three shapes go in (see :class:`CouncilWorker`) and one comes out, so
    everything downstream can keep using ``set(self.backends)`` for "which
    endpoints do I claim calls for" and ``self.backends.get(alias)`` for "did
    somebody hand me an api type for this one".

    A mapping value that is not an api type at all is rejected here rather
    than at the first call: handing the worker the wrong thing is a
    programming mistake, and discovering it mid-batch would cost a claimed
    call and a confusing typed failure.
    """
    if backends is None:
        return {}
    if isinstance(backends, Mapping):
        table: Dict[str, Any] = {}
        for alias, api in backends.items():
            if api is not None and not callable(getattr(api, "complete", None)):
                raise TypeError(
                    f"backends[{alias!r}] is a {type(api).__name__}, which has no "
                    "complete(); pass an api type instance, None, or just the "
                    "endpoint aliases"
                )
            table[str(alias)] = api
        return table
    if isinstance(backends, str):
        return {backends: None}
    return {str(alias): None for alias in backends}


class _AccountLimit:
    """One concurrency budget, shared by every endpoint on the same account.

    Two endpoint aliases pointing at one subscription are one queue at the
    provider, so they must share one semaphore -- sized by the SMALLEST
    ``max_concurrency`` of the group, because the tightest declared limit is
    the real one.

    ``assigned`` counts calls this worker has taken responsibility for
    (claimed and not yet finished), which is what the claim loop sizes its
    next batch from; the semaphore counts calls actually in flight at the
    backend.  They differ while a claimed call waits for a slot, and
    conflating them would have the loop claim the whole queue at once.
    """

    def __init__(self, key: str, capacity: int) -> None:
        self.key = key
        self.capacity = max(1, int(capacity))
        self.assigned = 0
        #: The account's REQUEST PACER, or ``None`` when no endpoint on it
        #: declares ``max_requests_per_minute``.  ``None`` means "no separate
        #: per-minute limit known", NOT "unlimited" -- see
        #: :class:`..config.EndpointConfig`.  Set by
        #: :meth:`CouncilWorker._build_limits`, which is also where the two
        #: aliases of one subscription end up sharing this object and so
        #: sharing one bucket.
        self.pacer: Optional[_RateBucket] = None
        #: Monotonic timestamps of the rate-limit responses seen on this
        #: account, trimmed to :data:`RATE_LIMIT_WINDOW_S` -- the SUSTAINED
        #: test (see :meth:`CouncilWorker._note_rate_limit`).
        self.rate_limited_at: List[float] = []
        self._semaphore: Optional[asyncio.Semaphore] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def semaphore(self) -> asyncio.Semaphore:
        """The semaphore for the RUNNING loop, built on first use.

        A worker object may be used by two successive ``work()`` calls on two
        different loops (the sync wrappers each own one), and an
        ``asyncio.Semaphore`` bound to a closed loop raises when awaited.
        """
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._loop is not loop:
            self._semaphore = asyncio.Semaphore(self.capacity)
            self._loop = loop
        return self._semaphore


class CouncilWorker:
    """Submits council jobs and works their call rows through to verdicts.

    Args:
        store: anything implementing :class:`~..protocols.CouncilStore`.
        config: the council configuration.  Either a ``CouncilConfig`` (its
            ``endpoint(name)`` accessor is used) or a plain mapping of the
            same information, ``{"endpoints": {name: {...}}}`` -- the mapping
            form exists because ``CouncilConfig.endpoints`` cannot express a
            ``fake`` or ``replay`` endpoint, its ``kind`` being a Literal over
            the four real ones, and the engine's own tests are built on
            exactly those.  ``None`` means "no endpoint facts", which is
            usable but gives up budgets and shared-account concurrency.
        backends: the endpoints THIS worker serves.  It claims calls for no
            others.  Three accepted shapes:

            * an ITERABLE of endpoint aliases -- the normal M2 form.  Every
              call then goes through ``llm.acomplete``, which resolves the
              endpoint's ``kind`` to an api type.
            * a MAPPING ``{alias: None}`` -- the same thing, spelled as a
              mapping.
            * a MAPPING ``{alias: api type instance}`` -- an explicitly
              injected api type for that alias, used instead of resolving one.
              This is how the test suites drive a scripted fake, and how
              ``CouncilUtils`` hands over the clients it built once for a
              whole job rather than per call.
        complete: the callable every model call is made through.  Defaults to
            ``llm.acomplete`` itself when no api type instance was injected,
            and otherwise to this worker's adapter over the injected ones.
            Substituting it is how a test counts model calls without touching
            a council module.
        user: the PROVENANCE label written to ``jobs.submitted_by`` and to the
            workers row.  It scopes nothing: the store's queue is the store's,
            so this worker claims every due call in it whatever label the job
            carries (review round 3).
        worker_id: this worker's id in the ``workers`` table.  Generated from
            the hostname when absent.
        allow_unverified: permit seats whose model is not verified, and let a
            CLI backend whose billing preflight answers ``unknown`` through.
            Off by default: an unverified seat is one nobody has confirmed
            serves the model it claims to.
        worker_kind: ``foreground`` (the default, i.e. ``kbu council run``) or
            ``daemon``.  Recorded on the workers row.
        seats: optional partition -- when given (not ``None``), this worker
            claims calls for only these seats, passed straight through to
            ``store.claim_calls()``.  ``None`` (the default) claims across
            every seat, unchanged from a worker built before queue mode
            existed.
        roles: the same partition, for role (``proposer``/``critic``/
            ``meta``).  ``None`` claims every role.
        concurrency: the per-child budget in QUEUE mode -- a queue's own
            ``concurrency``, not the account's full ``max_concurrency``.
            Accepted as a plain parameter rather than read from ``config``,
            so the caller (which already knows which queue this worker is)
            decides the number once, instead of this class re-deriving it
            from a ``QueueConfig`` it would otherwise have to look up by
            name.  When given, it overrides the capacity :meth:`_build_limits`
            would otherwise compute for every account this worker serves --
            correct for queue mode, where a queue resolves to exactly one
            account.  ``None`` (the default) leaves ``_build_limits``'s
            account-capacity arithmetic exactly as it was before queue mode.
        batch_size: items per backend invocation, the same queue-level number
            as ``QueueConfig.batch_size`` (threaded through exactly like
            ``concurrency``, for the same reason: the caller already knows
            which queue this worker is).  ``1`` (the default) is BIT FOR BIT
            today's behaviour -- :meth:`_group_claimed` returns one-row groups
            and nothing about batching is engaged.  Above 1, a worker may
            send up to that many homogeneous claimed rows in one invocation,
            subject to the derived ceiling in :meth:`_batch_n`.
        requests_per_minute: this worker's share of its account's REQUEST
            RATE, in requests per minute.  Accepted as a plain parameter for
            exactly the reason ``concurrency`` is -- the caller already knows
            which queue this worker is, and an account's rate has to be
            apportioned across the account's queue CHILDREN, which are
            separate processes and cannot share an in-process bucket (see
            ``daemon._run_as_queue_worker``).  ``None`` (the default) derives
            the rate from the account's own endpoints
            (``max_requests_per_minute``, the smallest declared), which is
            correct for every un-partitioned worker -- the one process is the
            only consumer it can account for.
        max_output_tokens_per_item: the configured per-item output estimate
            used to derive the batch ceiling (``QueueConfig``'s field of the
            same name).  ``None`` (the default) falls back to this worker's
            own running mean of observed per-item output for a
            ``(seat, role, served_model)``; with neither available, batching
            is forced to singles rather than running on an unknown guess.
    """

    def __init__(
        self,
        store: Any,
        config: Any = None,
        backends: Optional[Any] = None,
        user: str = "",
        worker_id: Optional[str] = None,
        *,
        complete: Optional[Callable[..., Any]] = None,
        allow_unverified: bool = False,
        worker_kind: str = "foreground",
        heartbeat_interval_s: float = 30.0,
        retry_backoff_s: Sequence[float] = (2.0, 8.0),
        retry_jitter: float = 0.25,
        max_attempts: int = 3,
        model_wait_s: float = 60.0,
        mismatch_wait_s: float = 300.0,
        poll_interval_s: float = 0.02,
        idle_grace_s: float = 1.0,
        max_idle_s: float = 60.0,
        rng: Optional[random.Random] = None,
        seats: Optional[Iterable[str]] = None,
        roles: Optional[Iterable[str]] = None,
        concurrency: Optional[int] = None,
        batch_size: int = 1,
        max_output_tokens_per_item: Optional[int] = None,
        requests_per_minute: Optional[float] = None,
        deferred_submit_size: int = DEFERRED_SUBMIT_SIZE,
    ) -> None:
        if not user:
            raise ValueError("a council worker must know which user it works for")
        self.store = store
        self.config = config
        self.backends: Dict[str, Any] = _as_endpoint_table(backends)
        #: This worker's partition (``None`` means "every seat"/"every
        #: role", the pre-queue-mode behaviour).  Carried as plain attributes
        #: -- NOT folded into ``_claim``'s signature, which ``daemon.py``
        #: subclasses and calls with exactly ``(limit, job_id, summary)``.
        self.seats: Optional[set] = set(seats) if seats is not None else None
        self.roles: Optional[set] = set(roles) if roles is not None else None
        self._queue_concurrency: Optional[int] = (
            int(concurrency) if concurrency is not None else None
        )
        #: This worker's share of its account's request rate, or ``None`` to
        #: derive it from the account's endpoints.  See the class docstring.
        self._queue_requests_per_minute: Optional[float] = (
            float(requests_per_minute) if requests_per_minute is not None else None
        )
        #: Queue-level batching knobs; see the class docstring.  ``1`` means
        #: "not opted in" and must leave every code path this worker takes
        #: identical to the pre-batching one.
        self.batch_size: int = max(1, int(batch_size))
        #: How many calls go into one DEFERRED submission.  Unrelated to
        #: ``batch_size`` above (see the deferred section below): that one
        #: puts N items in ONE request, this one puts N requests in one
        #: provider-side batch.
        self.deferred_submit_size: int = max(1, int(deferred_submit_size))
        self.max_output_tokens_per_item: Optional[int] = (
            int(max_output_tokens_per_item)
            if max_output_tokens_per_item is not None
            else None
        )
        #: Running mean of OBSERVED per-item completion tokens, keyed by
        #: ``(seat_name, role, served_model)`` as ``(total_tokens,
        #: total_members)`` -- see :meth:`_per_item_output` and
        #: :meth:`_record_output_sample`.  Process-local and cold on every new
        #: worker: nothing here is persisted, which is fine, because an empty
        #: entry forces singles (never an unbounded guess) until this worker
        #: itself has observed something.
        self._output_samples: Dict[Tuple[str, str, str], Tuple[int, int]] = {}
        #: ``{(seat_name, role, tag)}`` already logged this worker's life, so
        #: a reduced or refused batch ceiling is reported once per seat per
        #: run rather than once per claimed group.
        self._logged_batch_notices: set = set()
        #: The one callable every model call is made through.  ``llm.acomplete``
        #: itself when nothing was injected -- identity a test can assert on,
        #: which is what makes "the worker goes through the wrapper" checkable
        #: rather than merely claimed.
        self._acomplete: Callable[..., Any] = complete or (
            self._acomplete_injected
            if any(api is not None for api in self.backends.values())
            else llm_acomplete
        )
        self.user = user
        self.worker_id = worker_id or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        self.allow_unverified = bool(allow_unverified)
        self.worker_kind = worker_kind
        self.heartbeat_interval_s = float(heartbeat_interval_s)
        self.retry_backoff_s = tuple(float(v) for v in retry_backoff_s) or (2.0,)
        self.retry_jitter = float(retry_jitter)
        self.max_attempts = max(1, int(max_attempts))
        self.model_wait_s = float(model_wait_s)
        self.mismatch_wait_s = float(mismatch_wait_s)
        self.poll_interval_s = float(poll_interval_s)
        self.idle_grace_s = float(idle_grace_s)
        self.max_idle_s = float(max_idle_s)
        self._rng = rng or random.Random()

        self._limits: Dict[str, _AccountLimit] = {}
        self._limit_by_endpoint: Dict[str, _AccountLimit] = {}
        self._build_limits()

        self._queries: Dict[Tuple[str, str], Any] = {}
        self._rosters: Dict[str, Roster] = {}
        #: ``{endpoint: preflight report}`` and ``{endpoint: seat state}``.
        #: Facts about THIS MACHINE, so they are cached for the worker's life;
        #: the PERMISSION to act on them is read from each call's own job and
        #: is never cached (see :meth:`_permission_gate`).
        self._billing_states: Dict[str, Dict[str, Any]] = {}
        self._endpoint_states: Dict[str, Dict[str, Any]] = {}
        self._single_flight: Dict[str, asyncio.Future] = {}
        self._registered = False

    # -- configuration ----------------------------------------------------

    def endpoint_config(self, endpoint: str) -> Dict[str, Any]:
        """The non-secret facts about *endpoint*, or ``{}`` if unknown.

        Reads a ``CouncilConfig`` through its own accessor and a mapping
        directly, so the engine never has to care which it was handed.  An
        unknown endpoint is not an error here: a shared store holds other
        users' jobs, and a worker that cannot describe an endpoint simply
        never claims calls for it.
        """
        config = self.config
        if config is None:
            return {}
        accessor = getattr(config, "endpoint", None)
        if callable(accessor):
            try:
                return dict(accessor(endpoint))
            except Exception:  # noqa: BLE001 - an unknown endpoint is not fatal
                return {}
        if isinstance(config, Mapping):
            section = config.get("endpoints")
            if not isinstance(section, Mapping):
                section = config
            value = section.get(endpoint)
            return dict(value) if isinstance(value, Mapping) else {}
        return {}

    def _build_limits(self) -> None:
        """Group this worker's endpoints into shared concurrency budgets.

        In QUEUE mode (:attr:`_queue_concurrency` not ``None``) the account
        arithmetic below still runs -- it is still how two endpoint aliases
        on one subscription end up sharing one semaphore -- but every
        resulting capacity is then OVERRIDDEN to the queue's own
        ``concurrency``.  A queue resolves to exactly one account (an
        enforced invariant once ``queues`` is configured), so this makes
        ``_free_slots()`` that account's child budget rather than the whole
        subscription's, which is the correction confront round 1 required:
        the account's full ``max_concurrency`` is what OTHER queues on the
        same account are allowed to use too, and this child must not claim
        more than its own share.

        THE SAME GROUPING BUILDS THE REQUEST PACER (see :class:`_RateBucket`).
        An account's rate is the SMALLEST ``max_requests_per_minute`` any of
        its endpoints declares -- the tightest declared limit is the real one,
        exactly as for concurrency -- and an account none of whose endpoints
        declares one gets NO bucket, because ``None`` there means "no
        separate per-minute limit known" and inventing a number would pace a
        gateway nobody has measured.
        """
        rates: Dict[str, float] = {}
        for endpoint in sorted(self.backends):
            cfg = self.endpoint_config(endpoint)
            account = str(cfg.get("account") or "") or f"endpoint:{endpoint}"
            declared = cfg.get("max_concurrency")
            capacity = int(
                declared
                if declared
                else DEFAULT_MAX_CONCURRENCY.get(
                    str(cfg.get("kind") or ""), FALLBACK_MAX_CONCURRENCY
                )
            )
            limit = self._limits.get(account)
            if limit is None:
                self._limits[account] = limit = _AccountLimit(account, capacity)
            else:
                limit.capacity = min(limit.capacity, max(1, capacity))
            self._limit_by_endpoint[endpoint] = limit
            rpm = cfg.get("max_requests_per_minute")
            if rpm:
                rates[account] = (
                    float(rpm) if account not in rates else min(rates[account], float(rpm))
                )
        if self._queue_concurrency is not None:
            for limit in self._limits.values():
                limit.capacity = max(1, self._queue_concurrency)
        for account, limit in self._limits.items():
            rate = (
                self._queue_requests_per_minute
                if self._queue_requests_per_minute is not None
                else rates.get(account)
            )
            if rate and float(rate) > 0:
                limit.pacer = _RateBucket(account, float(rate))

    def endpoint_mapping(self, endpoint: str) -> Dict[str, Any]:
        """The endpoint mapping the wrapper is given for *endpoint*.

        :meth:`endpoint_config` plus the two keys the wrapper needs that a
        bare mapping-form config may omit: ``kind`` (which api type to
        resolve) and ``name``.  ``name`` matters more than it looks: it is
        part of the wrapper's client cache key, so without it two aliases
        whose configs happened to be identical -- two ``fake`` endpoints in a
        test, two vLLM ports behind one URL -- would share ONE client, and the
        shared-account concurrency tests would silently be measuring one
        endpoint twice.

        Also threads ``cli_temp_root`` (a ``CouncilConfig``-level setting,
        not a per-endpoint one -- a CLI backend has no other way to see it)
        through as ``temp_root``, which is the key a CLI backend's own
        invocation of ``run_cli`` reads for where to create its per-call
        working directory.  ``None``/absent when unconfigured, which is
        unchanged behaviour.
        """
        cfg = dict(self.endpoint_config(endpoint))
        cfg.setdefault("name", endpoint)
        temp_root = getattr(self.config, "cli_temp_root", None)
        if temp_root and "temp_root" not in cfg:
            cfg["temp_root"] = temp_root
        return cfg

    def _api_for(self, seat: SeatSpec) -> Optional[Any]:
        """The api type instance serving *seat*, or ``None`` if there is none.

        An explicitly injected instance wins; otherwise the wrapper resolves
        the endpoint's ``kind``.  ``None`` means "this worker cannot describe
        that endpoint" -- an unregistered kind, or no config for it at all --
        which is not an error here: a worker that cannot reach an endpoint
        simply never claims calls for it, and the two callers below both have
        a defined answer for ``None``.
        """
        injected = self.backends.get(seat.endpoint)
        if injected is not None:
            return injected
        cfg = self.endpoint_mapping(seat.endpoint)
        kind = str(cfg.get("kind") or seat.endpoint_kind or "")
        cfg.setdefault("kind", kind)
        try:
            return llm_get_api(kind, cfg)
        except (KeyError, TypeError) as exc:
            logger.debug(
                "council worker %s: no api type for endpoint %r (kind %r): %s",
                self.worker_id,
                seat.endpoint,
                kind,
                exc,
            )
            return None

    async def _acomplete_injected(
        self, request: Any, *, api_type: str, endpoint: Mapping[str, Any]
    ) -> Any:
        """``llm.acomplete``'s signature, served from the injected api types.

        The default :attr:`_acomplete` when a caller handed this worker api
        type instances instead of bare aliases.  It exists for two reasons
        that are really one: a caller that has already built its clients for
        a whole job should not have them rebuilt per call, and the test suites
        drive scripted fakes that way.  Anything the table has no instance for
        falls through to ``llm.acomplete``, so a worker holding a mixture
        behaves as if it held neither.
        """
        api = self.backends.get(str(dict(endpoint).get("name") or ""))
        if api is None:
            return await llm_acomplete(request, api_type=api_type, endpoint=endpoint)
        return await api.complete(request)

    def _seat_request(self, seat: SeatSpec) -> LLMRequest:
        """A prompt-less :class:`LLMRequest` carrying *seat*'s call parameters.

        ``effective_params`` is a function of the generation parameters only,
        and it is needed at SUBMIT time for the route fingerprint -- which is
        computed per seat, before any role's prompts exist.  So the request
        handed to it carries the parameters and no prompts, which is exactly
        the information it reads.
        """
        return LLMRequest(
            model=seat.model,
            max_output_tokens=seat.max_output_tokens,
            temperature=seat.temperature,
            params=dict(seat.extra or {}),
            timeout_s=seat.timeout_s,
        )

    def _effective_params(self, seat: SeatSpec) -> Dict[str, Any]:
        """What the api type serving *seat* would actually send for it.

        Not the seat's REQUESTED parameters: ARGO forces ``temperature: 1`` on
        some models whatever was asked for, and a prompt hash keyed on the
        request would hand one cached answer to two materially different
        questions.  Falls back to the provider-independent parameters when no
        api type can be resolved, which keeps a worker built with no config at
        all (``CouncilWorker(store, None, [], user)``) usable.
        """
        api = self._api_for(seat)
        if api is not None:
            return dict(api.effective_params(self._seat_request(seat)))
        return seat_generation_params(seat)

    def _reuse_namespace(self, seat: SeatSpec) -> str:
        cfg = dict(self.endpoint_config(seat.endpoint))
        cfg.setdefault("kind", seat.endpoint_kind)
        return default_reuse_namespace(cfg, seat.model)

    def _route_fingerprint(self, seat: SeatSpec) -> str:
        cfg = dict(self.endpoint_config(seat.endpoint))
        cfg.setdefault("kind", seat.endpoint_kind)
        return route_fingerprint(seat, cfg, self._effective_params(seat))

    # -- submit -----------------------------------------------------------

    def submit(
        self,
        query: Any,
        tasks: Sequence[CouncilTask],
        roster: Roster,
        label: Optional[str] = None,
        priority: int = 100,
        profile_name: Optional[str] = None,
        options: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Submit a job.  The synchronous form of :meth:`asubmit`.

        Raises:
            RuntimeError: called from inside a running event loop -- await
                :meth:`asubmit` there instead of nesting loops.
        """
        return _run_coroutine(
            self.asubmit(query, tasks, roster, label, priority, profile_name, options)
        )

    async def asubmit(
        self,
        query: Any,
        tasks: Sequence[CouncilTask],
        roster: Roster,
        label: Optional[str] = None,
        priority: int = 100,
        profile_name: Optional[str] = None,
        options: Optional[Mapping[str, Any]] = None,
    ) -> str:
        """Create a job, its items and its first round of proposer calls.

        Everything that can be refused is refused HERE, before a row exists:
        a seating that is not independent, an unverified seat, a CLI whose
        billing guard says no, a repeated item whose content changed, a menu
        with a duplicate id.  A job in the queue is a job somebody is paying
        for, so the cheap refusals happen first.

        An item whose menu is EMPTY is settled as part of the same
        transaction, from ``decide()``, with zero calls -- and a job all of
        whose items settle that way is ``done`` on arrival rather than queued
        forever behind calls that will never exist.

        Returns:
            The job id.

        Raises:
            RosterError: the seating is invalid, or a seat is unverified.
            BillingGuardRefused: a CLI backend's billing preflight refused.
            ConfigError: ``config`` declares ``queues`` and this roster (the
                profile's own, or one a submission overrode) is not covered
                by the validated queue set -- refused before a job or any
                call exists, exactly like every other submit-time refusal.
            ValueError: a duplicate item id with different content, or a menu
                with a duplicate id.
        """
        self._check_roster_against_queues(roster)
        self._check_roster(roster)
        await self._preflight(roster)
        self._queries[(str(query.name), str(query.version))] = query

        now = _utcnow()
        item_rows: List[Dict[str, Any]] = []
        call_rows: List[Dict[str, Any]] = []
        fingerprints: Dict[str, str] = {}

        for task in tasks:
            menu_ids = [str(entry.id) for entry in (task.menu or [])]
            duplicates = sorted({mid for mid in menu_ids if menu_ids.count(mid) > 1})
            if duplicates:
                raise ValueError(
                    f"item {task.item_id!r} offers menu id(s) {duplicates} more than "
                    "once; a closed menu must be a set, or one candidate would be "
                    "counted twice in the vote table"
                )
            fingerprint = canonical_sha256(
                {
                    "evidence": dict(task.evidence or {}),
                    "menu": [entry.model_dump(mode="json") for entry in task.menu or []],
                }
            )
            if task.item_id in fingerprints:
                if fingerprints[task.item_id] != fingerprint:
                    raise ValueError(
                        f"item id {task.item_id!r} appears twice with DIFFERENT "
                        "content; an item id is how a verdict is attributed, so the "
                        "two answers could not be told apart"
                    )
                # An identical repeat is the same question asked twice.
                continue
            fingerprints[task.item_id] = fingerprint

            item_row = self._item_row(query, task, len(item_rows))
            # An empty menu is decided here, at submit, without creating a
            # single call -- UNLESS the query type is open-answer, where an
            # empty menu is the normal input and the seats are what produce the
            # ids. `decide` returns ("waiting", None) in that case, so reading
            # `verdict.status` would raise; more importantly, taking this branch
            # would settle every open-answer item as empty and never create a
            # proposer call at all. Measured on h100 2026-11-29: this is the
            # FOURTH closed-menu assumption on the ec_map path, after the
            # short-circuit in `decide`, the per-pick menu filter, and the two
            # menu-ordered selection sites.
            if not menu_ids and not getattr(query, "open_answer", False):
                what, verdict = decide(task, roster, query, [], now=now)
                item_row.update(
                    status=verdict.status,
                    verdict=verdict.model_dump(mode="json"),
                    decided_at=now,
                )
            else:
                for seat in roster.proposers:
                    call_rows.append(
                        self._call_row(query, "proposer", seat, task, item_row, {})
                    )
            item_rows.append(item_row)

        unsettled = [row for row in item_rows if row["status"] not in SETTLED_ITEM_STATUSES]
        job_row: Dict[str, Any] = {
            "label": label or "",
            "query_name": str(query.name),
            "query_version": str(query.version),
            "submitted_by": self.user,
            # Provenance, like submitted_by: WHERE the job was entered.  A
            # store is one machine's, so this is constant in practice -- it
            # matters when a store file is copied off that machine to be read
            # somewhere else, which is the only time the question is asked.
            "submitted_host": socket.gethostname(),
            # SUBMISSION provenance, like submitted_by and submitted_host:
            # which build of this package THIS process is running.  It says
            # nothing about the worker that later runs this job's critic and
            # meta calls, which can be another process from another checkout
            # -- see ``council.code_version``, which also explains why the
            # git fields are null unless this checkout really owns the
            # installed package.
            "code_version": code_version(),
            "submitted_at": now,
            "priority": int(priority),
            "status": "queued" if unsettled else "done",
            "roster": self._roster_payload(roster),
            "roster_fingerprint": roster.fingerprint(),
            "profile_name": profile_name,
            "options": dict(options or {}),
            "n_items": len(item_rows),
        }
        return self.store.create_job(job_row, item_rows, call_rows)

    def _check_roster_against_queues(
        self, roster: Roster, *, job_id: Optional[str] = None
    ) -> None:
        """Refuse *roster* if ``config`` declares ``queues`` and it falls
        outside the validated set.

        ``CouncilConfig.check_roster_against_queues`` is a predicate only --
        by its own docstring, "nothing in this module calls it" -- so it is
        wired in from here and from :meth:`_claim`, which are the two
        natural call sites its own docstring names: once at submission,
        before a job or any call row exists, and again before claiming an
        EXISTING job's pending calls, because a per-job ``roster()``
        override (or the special ``"proposers"`` override key, which
        replaces the whole bench) is keyed by seat name and can route a seat
        to an account no queue was ever validated against -- something
        config-LOAD validation cannot see, since it only resolves each
        profile with no overrides.

        A no-op for a plain mapping config (no ``check_roster_against_queues``
        method) and for a ``CouncilConfig`` with no ``queues`` declared --
        queue mode is opt-in.
        """
        checker = getattr(self.config, "check_roster_against_queues", None)
        if checker is None:
            return
        checker(roster, job_id=job_id)

    def _check_roster(self, roster: Roster) -> None:
        """Re-run the roster invariants, then the verification rule.

        Re-constructing the model is not redundant: a caller can mutate a
        ``Roster`` after it was built (pydantic validates on construction, not
        on assignment), and a council whose proposers stopped being
        independent is the one error that cannot be seen in its results.
        """
        Roster(
            proposers=list(roster.proposers),
            critic=roster.critic,
            meta=roster.meta,
            allow_meta_overlap=roster.allow_meta_overlap,
        )
        unverified = [seat.seat_name for _role, seat in roster.seats() if not seat.verified]
        if unverified and not self.allow_unverified:
            raise RosterError(
                f"seat(s) {unverified} are marked verified: false -- nobody has "
                "confirmed that endpoint serves the model they name. Verify them, "
                "or pass allow_unverified=True to spend anyway."
            )

    async def _preflight(self, roster: Roster) -> None:
        """Run each CLI endpoint's billing preflight once, before any spend.

        A CLI call is billed against an interactive subscription, so "which
        account is this going to charge?" is a question that must be answered
        before a batch runs, not discovered in the middle of one.  A refusal
        always raises; an ``unknown`` raises unless *allow_unverified*, since
        an unverifiable billing mode is exactly the case the guard exists for.

        Asked through ``llm.preflight_api``, so an api type with no preflight
        of its own reports ``ready`` rather than ``unknown`` -- there is
        nothing about it that could refuse, and treating "nothing to check" as
        "could not check" would refuse every job on a fake endpoint.
        """
        seen: set = set()
        for _role, seat in roster.seats():
            if seat.endpoint_kind not in CLI_KINDS or seat.endpoint in seen:
                continue
            seen.add(seat.endpoint)
            api = self._api_for(seat)
            if api is None:
                # Nothing to ask: this worker cannot even build an api type
                # for that endpoint, so it will never claim a call for it.
                continue
            report = await llm_preflight_api(api)
            state = str(report.get("state") or "unknown")
            if state == "ready":
                continue
            detail = report.get("detail") or report.get("message") or ""
            if state == "refused":
                raise BillingGuardRefused(
                    f"endpoint {seat.endpoint!r} refused the billing preflight: "
                    f"{detail or 'no reason given'}"
                )
            if self.allow_unverified:
                continue
            raise BillingGuardRefused(
                f"endpoint {seat.endpoint!r} could not confirm how it bills "
                f"({state}: {detail or 'no detail'}); pass allow_unverified=True "
                "to spend against it anyway"
            )

    def _item_row(self, query: Any, task: CouncilTask, order: int) -> Dict[str, Any]:
        """One item row, with the two content hashes that make it findable."""
        evidence = dict(task.evidence or {})
        entity = evidence.get(query.entity_field, "")
        rest = {k: v for k, v in evidence.items() if k != query.entity_field}
        return {
            "item_id": task.item_id,
            "entity_hash": entity_hash(entity),
            "data_hash": data_hash(rest, list(task.menu or [])),
            "evidence": evidence,
            "menu": [entry.model_dump(mode="json") for entry in task.menu or []],
            "item_order": order,
            "status": "pending",
        }

    def _roster_payload(self, roster: Roster) -> Dict[str, Any]:
        """The roster as the job stores it: seats plus their routes.

        Seat specs carry no credential, and ``route_fingerprints`` is a hash
        of where each seat was reached rather than the place itself, so this
        is safe in a store every user of the installation can read.
        """
        return {
            "proposers": [seat.model_dump(mode="json") for seat in roster.proposers],
            "critic": roster.critic.model_dump(mode="json"),
            "meta": roster.meta.model_dump(mode="json"),
            "allow_meta_overlap": bool(roster.allow_meta_overlap),
            "route_fingerprints": {
                seat.seat_name: self._route_fingerprint(seat)
                for _role, seat in roster.seats()
            },
        }

    def _call_row(
        self,
        query: Any,
        role: str,
        seat: SeatSpec,
        task: CouncilTask,
        item_row: Mapping[str, Any],
        context: Mapping[str, Any],
        upstream_digest: str = "",
    ) -> Dict[str, Any]:
        """One pending call row, with its prompt hash and its route.

        The prompt is rendered to HASH it and then thrown away: prompt text is
        never stored (the evidence a job was built from is in the item row,
        once), and the worker re-renders it from the item and the settled
        upstream calls when it actually runs.

        ``effective_params`` and ``reuse_namespace`` are recorded on the row
        as PROVENANCE -- what this call was actually made with.  Both are
        bound to locals here and used twice, once for the hash and once for
        the row, so the two cannot drift: a row that recorded a SECOND
        evaluation of either would be describing a call that was never made.
        Recording them is not a claim that the prompt can be re-derived or
        checked from the store; it cannot be (the prompt is not stored, and
        the renderer is code in this repo that no row pins).
        """
        system, user = query.render(role, task, dict(context))
        schema = query.answer_schema(role)
        reuse_namespace = self._reuse_namespace(seat)
        effective_params = self._effective_params(seat)
        return {
            "item_id": task.item_id,
            "role": role,
            "seat_name": seat.seat_name,
            "endpoint": seat.endpoint,
            "endpoint_kind": seat.endpoint_kind,
            "served_model": seat.model,
            "canonical_model": seat.canonical_model,
            "route_fingerprint": self._route_fingerprint(seat),
            "entity_hash": item_row.get("entity_hash"),
            "data_hash": item_row.get("data_hash"),
            "effective_params": effective_params,
            "reuse_namespace": reuse_namespace,
            "prompt_hash": prompt_hash(
                seat,
                reuse_namespace,
                effective_params,
                schema,
                str(query.name),
                str(query.version),
                renderer_id_version(query),
                role,
                system,
                user,
            ),
            "upstream_digest": upstream_digest,
            "submitted_by": self.user,
        }

    # -- the queue loop ---------------------------------------------------

    async def work(
        self,
        stop_event: Optional[Any] = None,
        job_id: Optional[str] = None,
        until_idle: bool = False,
        heartbeat: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        """Claim and run calls until there is nothing left to do.

        Args:
            stop_event: anything with ``is_set()``; checked every pass.
            job_id: restrict to one job.  Calls of OTHER jobs that the store
                hands out are released immediately and untouched -- the claim
                contract has no job filter, so the scoping is done here.
            until_idle: return once the scope has no pending or in-flight
                call left, or once everything that remains is blocked --
                where "blocked" means ``job_status`` reports a blocker and
                nothing becomes workable within ``idle_grace_s``.
            heartbeat: called every ``heartbeat_interval_s`` alongside the
                store heartbeat, for a caller with its own liveness file.

        Returns:
            ``{"claimed", "finished", "released", "blockers", "idle"}``.
        """
        self.register()
        summary: Dict[str, Any] = {
            "claimed": 0,
            "finished": 0,
            "released": 0,
            "blockers": [],
            "idle": False,
        }
        running: set = set()
        last_beat = 0.0
        idle_since: Optional[float] = None

        try:
            while True:
                last_beat = self._maybe_heartbeat(last_beat, heartbeat)
                if self._should_stop(stop_event):
                    break

                self.store.reclaim_stale()
                free = self._free_slots()
                # Deferred first: it settles answers that are already paid
                # for, and it claims from its own statuses, so it neither
                # competes with nor is competed with by the claim below.
                await self._deferred_sweep(job_id, summary)
                rows = self._claim(free, job_id, summary) if free > 0 else []
                summary["claimed"] += len(rows)
                for group in self._group_claimed(rows):
                    running.add(asyncio.ensure_future(self._run_group(group)))

                if running:
                    idle_since = None
                    done, pending = await asyncio.wait(
                        running,
                        timeout=self.poll_interval_s,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    running = set(pending)
                    for task in done:
                        # A raise here is a bug in the worker, not a call
                        # failure (a backend never raises for those), so it is
                        # re-raised rather than swallowed: nobody is watching.
                        task.result()
                        summary["finished"] += 1
                    continue
                if rows:
                    continue

                if not until_idle:
                    if stop_event is None:
                        break
                    await asyncio.sleep(self.poll_interval_s)
                    continue

                outstanding, blockers, due_in = self._scope_state(job_id)
                if not outstanding:
                    summary["idle"] = True
                    summary["blockers"] = blockers
                    break
                if blockers and (due_in is None or due_in > self.idle_grace_s):
                    # Everything left is blocked: either nothing this worker
                    # could run at all (a halted endpoint, a call for an
                    # endpoint it does not serve), or nothing that becomes due
                    # within the grace window -- a model-unavailable call
                    # parked for a minute and a configuration mismatch parked
                    # for five are blockers to REPORT, not delays to sit
                    # through.  A short retry backoff stays inside the window
                    # and is waited for, because nothing reports it.
                    summary["blockers"] = blockers
                    break
                now = time.monotonic()
                idle_since = now if idle_since is None else idle_since
                if now - idle_since > self.max_idle_s:
                    summary["blockers"] = blockers + [
                        {
                            "kind": "stalled",
                            "endpoint": "",
                            "detail": (
                                f"{outstanding} call(s) outstanding but none became "
                                f"workable in {self.max_idle_s:g}s"
                            ),
                        }
                    ]
                    break
                wait = due_in if due_in is not None else 1.0
                await asyncio.sleep(max(self.poll_interval_s, min(wait, 0.25)))
        finally:
            if running:
                # Calls already claimed are already being paid for; abandoning
                # them would leave claims to time out for ten minutes.
                await asyncio.gather(*running, return_exceptions=True)
        return summary

    def register(self) -> str:
        """Put this worker in the ``workers`` table (once per worker object)."""
        if not self._registered:
            self.store.register_worker(
                {
                    "worker_id": self.worker_id,
                    "user": self.user,
                    "kind": self.worker_kind,
                    "pid": os.getpid(),
                    "endpoints": sorted(self.backends),
                }
            )
            self._registered = True
        return self.worker_id

    def _maybe_heartbeat(
        self, last_beat: float, heartbeat: Optional[Callable[[], Any]]
    ) -> float:
        """Stamp the workers row if the interval has elapsed; return when."""
        now = time.monotonic()
        if last_beat and now - last_beat < self.heartbeat_interval_s:
            return last_beat
        self.store.heartbeat_worker(self.worker_id, _utcnow())
        if heartbeat is not None:
            heartbeat()
        return now

    def _should_stop(self, stop_event: Optional[Any]) -> bool:
        if stop_event is not None and stop_event.is_set():
            return True
        return bool(self.store.stop_requested(self.worker_id))

    def _free_slots(self) -> int:
        """How many more calls this worker may take responsibility for.

        Summed across every account this worker serves -- used ONLY to gate
        "is it worth claiming at all" in :meth:`work`'s loop.  The claim
        itself is no longer sized from this sum: see :meth:`_claim`, which
        claims PER ACCOUNT so that one saturated account's rows can never
        occupy the budget a different, free account was owed.
        """
        return sum(max(0, limit.capacity - limit.assigned) for limit in self._limits.values())

    def _endpoints_by_account(self) -> Dict[str, set]:
        """``{account: {endpoint, ...}}`` -- the inverse of ``_limit_by_endpoint``."""
        table: Dict[str, set] = {}
        for endpoint, limit in self._limit_by_endpoint.items():
            table.setdefault(limit.key, set()).add(endpoint)
        return table

    def _claim(
        self, limit: int, job_id: Optional[str], summary: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """Claim due calls, ACCOUNT BY ACCOUNT, keeping only those in scope.

        THE STARVATION FIX.  The old shape claimed ONCE, against the SUM of
        every account's free capacity: ``store.claim_calls(..., limit=sum)``.
        The claim query has no per-account quota of its own -- it returns the
        GLOBAL FIFO head -- so a saturated account's rows occupied the whole
        batch, and the unconditional ``assigned += 1`` below let that
        account's ``assigned`` run straight past its ``capacity``, which is
        what starved every other account behind it (measured: 92 calls
        claimed against ~20 slots, 66 of them one account's).

        The fix claims SEPARATELY per account, each call's ``endpoints``
        restricted to that account's own aliases and its ``limit`` to that
        account's own free capacity (never the cross-account sum).  A
        saturated account's rows can now never be returned against a
        different account's budget, because that budget was never asked for
        them -- the starvation is structurally impossible, not merely
        corrected after the fact.  ``assigned`` is incremented inside this
        same per-row loop (bounded by the per-account ``free`` the query was
        already given, and belt-and-braced again just before the increment),
        so it can never exceed ``capacity``.

        *limit* is accepted only for signature compatibility -- ``daemon.py``
        subclasses this worker and overrides ``_claim``, calling
        ``super()._claim(limit, job_id, summary)`` with exactly these three
        positional arguments, and changing that signature would break it
        silently.  It no longer sizes anything: each account's own
        ``capacity - assigned`` does.

        A row refused by :meth:`_roster_refusal` -- a per-job queue-roster
        mismatch discovered only now, at claim time -- is released exactly
        like an out-of-scope row: handed back unmarked, counted in
        ``summary['released']``, no attempt charged.

        FOR A BATCHED QUEUE (``batch_size > 1``), capacity is measured in
        INVOCATIONS, not rows (confront round 1, point i): up to
        ``free * batch_size`` candidate rows are claimed -- enough to
        assemble up to ``free`` homogeneous groups via the EXISTING
        :meth:`_group_claimed` seam, consumed here rather than re-derived --
        and ``assigned`` moves by ONE PER KEPT GROUP.  A group that would
        push ``assigned`` past ``capacity`` is surplus (over-claimed only to
        leave room for grouping) and is released WITHOUT an attempt charge,
        exactly like an out-of-scope row.  ``batch_size <= 1`` makes
        ``_group_claimed`` return one-row groups, which makes this bit for
        bit the unbatched per-row accounting above.
        """
        kept: List[Dict[str, Any]] = []
        checked_jobs: Dict[str, Optional[str]] = {}
        for account, endpoints in sorted(
            self._interactive_endpoints_by_account().items()
        ):
            account_limit = self._limits[account]
            free = max(0, account_limit.capacity - account_limit.assigned)
            if free <= 0:
                continue
            row_limit = free * max(1, self.batch_size)
            rows = self.store.claim_calls(
                self.worker_id,
                endpoints,
                row_limit,
                _utcnow(),
                seats=self.seats,
                roles=self.roles,
                # Scope the CLAIM, do not claim-then-release.  The
                # release-after branch below is kept as a safety net for a
                # store that ignores the filter, but it must never be the
                # mechanism: it livelocked a scoped run at released=5456,
                # claimed=0 (see queries.select_claimable).
                job_id=job_id,
            )
            survivors: List[Dict[str, Any]] = []
            for row in rows:
                if job_id is not None and row["job_id"] != job_id:
                    # Out of scope: hand it straight back, unmarked.  The
                    # claim contract has no job filter, so this is the only
                    # way to scope a run, and charging an attempt for it
                    # would be charging the call for this worker's scope.
                    self._release_quietly(row)
                    summary["released"] += 1
                    continue
                refusal = self._roster_refusal(row, checked_jobs)
                if refusal is not None:
                    logger.warning(
                        "council worker %s: refusing claimed call %s (job %s, "
                        "seat %s) -- %s",
                        self.worker_id,
                        row["call_id"],
                        row["job_id"],
                        row["seat_name"],
                        refusal,
                    )
                    self._release_quietly(row)
                    summary["released"] += 1
                    continue
                survivors.append(row)

            for group in self._group_claimed(survivors):
                if account_limit.assigned >= account_limit.capacity:
                    # Belt and braces for the unbatched case, and the REAL
                    # gate for the batched one: this account's invocation
                    # slots are spent, so every remaining group -- rows that
                    # were over-claimed only to leave room for grouping -- is
                    # surplus.  Release it whole, unmarked, no attempt
                    # charged: a group is not any one row's refusal.
                    for row in group:
                        self._release_quietly(row)
                        summary["released"] += 1
                    continue
                account_limit.assigned += 1
                kept.extend(group)
        for scoped_job in sorted({row["job_id"] for row in kept}):
            self.store.set_job_status(scoped_job, "running", only_if=("queued",))
        return kept

    def _roster_refusal(
        self, row: Mapping[str, Any], cache: Dict[str, Optional[str]]
    ) -> Optional[str]:
        """``None`` if *row*'s job's roster is still inside the validated
        queue set (see :meth:`_check_roster_against_queues`); otherwise the
        refusal message.

        Checked once per JOB per ``_claim`` call, not once per row: the
        predicate validates the whole roster, so a second claimed row of the
        same job would only repeat the same verdict.  A no-op (returns
        ``None``) for a plain mapping config, or a ``CouncilConfig`` with no
        ``queues`` declared.
        """
        checker = getattr(self.config, "check_roster_against_queues", None)
        if checker is None:
            return None
        job_id = row["job_id"]
        if job_id in cache:
            return cache[job_id]
        message: Optional[str] = None
        job = self.store.get_job(job_id)
        if job is not None:
            try:
                checker(self._roster_for(job), job_id=job_id)
            except ConfigError as exc:
                message = str(exc)
        cache[job_id] = message
        return message

    def _release_quietly(self, row: Mapping[str, Any]) -> None:
        try:
            self.store.release_call(
                row["call_id"], row["claim_token"], None, increment_attempt=False
            )
        except StaleClaim:  # pragma: no cover - another worker already has it
            pass

    def _group_claimed(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> List[List[Mapping[str, Any]]]:
        """Group one claim batch for the execution path.

        ``batch_size <= 1`` (not opted in, the default) returns ONE ROW PER
        GROUP -- behaviourally IDENTICAL to the pre-batching "one task per
        claimed row" loop, bit for bit: :meth:`_run_group` sends a
        single-row group straight through the unmodified :meth:`_run_one`
        path, never through any of the batched-invocation machinery below.

        Opted in (``batch_size > 1``), rows are grouped by the full
        homogeneity key ``(job_id, role, seat_name, query_name,
        query_version)`` -- homogeneity is free given a partitioned worker's
        single-seat claim, but it is ASSERTED here rather than assumed: two
        rows land in the same bucket only when every one of those five
        fields agrees, and each bucket is then split into one or more groups
        of size :meth:`_batch_n`, which may itself reduce to 1 (an unverified
        output cap, no per-item estimate, or a low derived ceiling all force
        singles -- see :meth:`_batch_n`).  A bucket whose job or seat cannot
        be resolved falls back to one-row groups for that bucket only.
        """
        if self.batch_size <= 1 or not rows:
            return [[row] for row in rows]

        order: List[tuple] = []
        buckets: Dict[tuple, List[Mapping[str, Any]]] = {}
        for row in rows:
            key = (
                str(row["job_id"]),
                str(row["role"]),
                str(row["seat_name"]),
                str(row.get("query_name") or ""),
                str(row.get("query_version") or ""),
            )
            if key not in buckets:
                buckets[key] = []
                order.append(key)
            buckets[key].append(row)

        groups: List[List[Mapping[str, Any]]] = []
        for key in order:
            groups.extend(self._split_bucket(key, buckets[key]))
        return groups

    def _split_bucket(
        self, key: tuple, bucket: List[Mapping[str, Any]]
    ) -> List[List[Mapping[str, Any]]]:
        """Split one homogeneous bucket into one or more sized groups."""
        job_id, role, seat_name = key[0], key[1], key[2]
        job = self.store.get_job(job_id)
        if job is None:  # pragma: no cover - a claimed row's job always exists
            return [[row] for row in bucket]
        roster = self._roster_for(job)
        try:
            seat = self._seat_for(roster, role, seat_name)
        except ValueError:  # pragma: no cover - claim_calls already filtered this
            return [[row] for row in bucket]

        n = self._batch_n(seat, role, len(bucket))
        if n <= 1:
            return [[row] for row in bucket]
        groups: List[List[Mapping[str, Any]]] = []
        remaining = list(bucket)
        while remaining:
            groups.append(remaining[:n])
            remaining = remaining[n:]
        return groups

    def _batch_n(self, seat: SeatSpec, role: str, rows_in_hand: int) -> int:
        """The size of the next batch for *seat*/*role*: ``1`` means singles.

        ``n = min(batch_size, rows_in_hand, derived_ceiling)``, where
        ``derived_ceiling = floor(effective_output_cap * 0.75 /
        per_item_output)``.  Three ways this forces (or reduces to) ``1``,
        each logged once per ``(seat, role)`` per worker run (confront round
        1, points a/b):

        * no VERIFIED effective output cap for this seat's
          ``(endpoint_kind, model)`` (see :data:`VERIFIED_OUTPUT_CAPS`) --
          batching is not merely unproven here, it is UNBUILDABLE: no CLI
          argv forwards an output-token ceiling today, so there is nothing to
          size a batch against;
        * no per-item output estimate (:attr:`max_output_tokens_per_item` nor
          a running mean) -- batching must never run on an unknown;
        * ``derived_ceiling < 1`` -- refused outright rather than assembling
          an empty batch, which would leave work spinning forever.

        A ceiling that is merely SMALLER than the configured ``batch_size``
        (but still ``>= 1``) reduces the batch instead of refusing it, and
        logs both numbers once.
        """
        desired = min(self.batch_size, max(0, rows_in_hand))
        if desired <= 1:
            return desired

        cap = self._effective_output_cap(seat)
        if cap is None:
            self._log_once(
                seat.seat_name,
                role,
                "no_cap",
                f"seat {seat.seat_name!r} role {role!r}: no VERIFIED effective "
                f"output cap for endpoint_kind={seat.endpoint_kind!r} "
                f"model={seat.model!r}; batching forced to singles until one is "
                "measured and verified (see worker.VERIFIED_OUTPUT_CAPS)",
            )
            return 1

        per_item = self._per_item_output(seat, role)
        if per_item is None or per_item <= 0:
            self._log_once(
                seat.seat_name,
                role,
                "no_estimate",
                f"seat {seat.seat_name!r} role {role!r}: no per-item output "
                "estimate yet (max_output_tokens_per_item is unset and no "
                "observation has been recorded); batching forced to singles",
            )
            return 1

        derived_ceiling = int(math.floor((cap * 0.75) / per_item))
        if derived_ceiling < 1:
            self._log_once(
                seat.seat_name,
                role,
                "ceiling_refused",
                f"seat {seat.seat_name!r} role {role!r}: derived_ceiling="
                f"{derived_ceiling} (< 1) from effective_output_cap={cap} and "
                f"per_item_output={per_item:.1f}; refusing batching this run, "
                "running as singles rather than assembling an empty batch",
            )
            return 1
        if derived_ceiling < desired:
            self._log_once(
                seat.seat_name,
                role,
                "ceiling_reduced",
                f"seat {seat.seat_name!r} role {role!r}: derived_ceiling="
                f"{derived_ceiling} < batch_size={self.batch_size}; reducing "
                f"this batch to {derived_ceiling} (effective_output_cap={cap}, "
                f"per_item_output={per_item:.1f})",
            )
            desired = derived_ceiling
        return max(1, desired)

    def _effective_output_cap(self, seat: SeatSpec) -> Optional[int]:
        """The lesser of a VERIFIED output cap and ``seat.max_output_tokens``.

        ``None`` when no cap for this seat's ``(endpoint_kind, model)`` is
        verified (see :data:`VERIFIED_OUTPUT_CAPS`) -- which, on this commit,
        is every CLI combination, because neither CLI backend's argv forwards
        an output-token ceiling at all.  A seat declaring batch support (an
        endpoint kind config validation already requires) does NOT by itself
        establish a cap.
        """
        verified = VERIFIED_OUTPUT_CAPS.get((seat.endpoint_kind, seat.model))
        if verified is None:
            return None
        return min(int(verified), int(seat.max_output_tokens))

    def _per_item_output(self, seat: SeatSpec, role: str) -> Optional[float]:
        """The per-item output estimate for *seat*/*role*, or ``None``.

        The configured :attr:`max_output_tokens_per_item` wins when set;
        otherwise the running mean of OBSERVED per-item completion tokens
        for this ``(seat, role, served_model)``, which
        :meth:`_record_output_sample` maintains -- ``None`` with no eligible
        observation yet, which is "unknown", not zero.
        """
        if self.max_output_tokens_per_item is not None:
            return float(self.max_output_tokens_per_item)
        total_tokens, total_members = self._output_samples.get(
            (seat.seat_name, role, seat.model), (0, 0)
        )
        if total_members <= 0:
            return None
        return total_tokens / total_members

    def _record_output_sample(
        self, seat_name: str, role: str, served_model: str, members: int, completion_tokens: int
    ) -> None:
        """Feed one SUCCESSFUL, COMPLETE invocation into the running mean.

        ``members`` is the number of items REQUESTED (the invocation's own
        batch size), not the number actually answered -- a model that
        answered 18 of 20 still cost roughly a 20-item invocation's worth of
        output, and dividing by 18 would overestimate the per-item cost the
        next ceiling is sized from.  Callers must only call this for an
        invocation that was ``ok``, not truncated, and whose usage was
        actually measured: including zero-cost or partial samples would drag
        the mean down and *enlarge* the next batch -- a feedback loop pointed
        straight at the truncation this heuristic exists to avoid.  Enforced
        HERE, at the one choke point every caller goes through, rather than
        trusted to each call site: a ``completion_tokens`` of zero or less is
        dropped rather than recorded, zero being exactly the sentinel a
        reused answer reports (:data:`ZERO_USAGE`) and also what an
        unmeasured-but-coerced usage dict would read as.
        """
        if members <= 0 or completion_tokens <= 0:
            return
        key = (seat_name, role, served_model)
        total_tokens, total_members = self._output_samples.get(key, (0, 0))
        self._output_samples[key] = (
            total_tokens + max(0, int(completion_tokens)),
            total_members + members,
        )

    def _log_once(self, seat_name: str, role: str, tag: str, message: str) -> None:
        """Log *message* at most once per ``(seat, role, tag)`` per worker run."""
        key = (seat_name, role, tag)
        if key in self._logged_batch_notices:
            return
        self._logged_batch_notices.add(key)
        logger.warning("council worker %s: %s", self.worker_id, message)

    async def _run_group(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Run a claimed GROUP: one unit against ``_AccountLimit``.

        A one-row group (today's only shape when ``batch_size <= 1``) runs
        through the unmodified :meth:`_run_one`.  A real batch (``len(rows) >
        1``) runs through :meth:`_run_batch_or_split`, which may bisect on a
        whole-invocation failure (:meth:`_invoke_batch`) -- however many
        backend invocations that recursion costs, ``assigned`` is released
        exactly ONCE here, when the whole group is done, because a batch is
        ONE in-flight unit against the account's capacity, not ``len(rows)``.
        """
        if len(rows) <= 1:
            for row in rows:
                await self._run_one(row)
            return
        endpoint = str(rows[0]["endpoint"])
        limit = self._limit_by_endpoint.get(endpoint)
        try:
            await self._run_batch_or_split(list(rows))
        finally:
            if limit is not None:
                limit.assigned = max(0, limit.assigned - 1)

    async def _run_one(self, row: Mapping[str, Any]) -> None:
        limit = self._limit_by_endpoint[row["endpoint"]]
        try:
            await self.execute(row)
        finally:
            limit.assigned = max(0, limit.assigned - 1)

    async def _run_one_within_group(self, call: Mapping[str, Any]) -> None:
        """Run one row through the unmodified single-call path, INSIDE a
        group whose ``assigned`` unit is managed by the group's own caller.

        This is how bisection bottoms out (see :meth:`_run_batch_or_split`):
        once a split reaches one row, that row is isolated and fails or
        succeeds exactly as it does today -- including the existing
        ``max_attempts`` retry/exhaustion gate, which this deliberately does
        NOT re-implement.
        """
        await self.execute(dict(call))

    # -- batched invocation -------------------------------------------------

    async def _run_batch_or_split(self, rows: List[Mapping[str, Any]]) -> None:
        """Run *rows* as one batched invocation, bisecting on failure.

        *rows* are already CLAIMED and stay that way across every recursive
        step: a whole-invocation failure (transport, timeout, truncation, or
        a wrapper-schema-invalid reply) is retried by splitting *rows* in
        half and recursing on each half directly under the SAME claims,
        sequentially -- never released back to the queue mid-split, because a
        re-queued half could recombine with the poison item and loop
        forever.  Recursion bottoms out at one row, which runs through
        :meth:`_run_one_within_group` -- the ordinary single-call path,
        including its own ``max_attempts`` gate -- so a poison item is
        isolated in ``log2(n)`` rounds and costs only its OWN attempts, never
        its batch-mates'.

        The ONE whole-invocation failure that is not bisected is a schema
        refusal, which :meth:`_invoke_batch` settles itself and reports as
        ``"batch_refused"`` -- see :meth:`_settle_batch_refused`.
        """
        if len(rows) <= 1:
            for row in rows:
                await self._run_one_within_group(row)
            return

        members: List[_BatchMember] = []
        for row in rows:
            member = await self._prepare_member(dict(row))
            if member is not None:
                members.append(member)
        if not members:
            return
        if len(members) <= 1:
            for member in members:
                await self._run_one_within_group(member.call)
            return

        outcome = await self._invoke_batch(members)
        if outcome != "batch_failed":
            return
        sent = [member.call for member in members]
        left, right = _bisect_rows(sent)
        await self._run_batch_or_split(left)
        await self._run_batch_or_split(right)

    async def _prepare_member(self, call: Dict[str, Any]) -> Optional[_BatchMember]:
        """Run one row's pre-spend checks and return it ready to batch.

        The same three checks :meth:`execute` runs for a single call, in the
        same order, because batching changes only the transport: a route
        fingerprint that no longer matches this worker's config parks the
        row (never included); an already-answered identical question is
        settled from reuse (never included); a job whose permission gate
        refuses this call settles or parks it here too.  ``None`` means the
        row was fully handled by one of those three and must not be sent to
        a model.  Single-flight collapsing is intentionally NOT applied to
        batch members (see the t8 work record).
        """
        token = call.get("claim_token")
        job = self.store.get_job(call["job_id"])
        if job is None:  # pragma: no cover - a claimed row's job always exists
            return None
        roster = self._roster_for(job)
        role = str(call["role"])
        try:
            seat = self._seat_for(roster, role, str(call["seat_name"]))
        except ValueError:  # pragma: no cover - claim_calls already filtered this
            return None

        expected_route = self._route_fingerprint(seat)
        if call.get("route_fingerprint") and call["route_fingerprint"] != expected_route:
            self._park(
                call,
                token,
                CouncilError(
                    kind=CONFIGURATION_MISMATCH,
                    message=(
                        f"call was created for route {call['route_fingerprint'][:12]}... "
                        f"but this worker's config for endpoint {call['endpoint']!r} "
                        f"now routes seat {seat.seat_name!r} to {expected_route[:12]}..."
                    ),
                ),
                wait_s=self.mismatch_wait_s,
            )
            return None

        query = self._query_for(job)
        item = self._item_for(call["job_id"], call["item_id"])
        if item is None:  # pragma: no cover - a claimed row's item always exists
            return None
        task = self._task_for(item)

        hash_key = str(call.get("prompt_hash") or "")
        if hash_key:
            reusable = self.store.find_reusable(hash_key)
            if reusable is not None and reusable["call_id"] != call["call_id"]:
                self._settle_reused(
                    call, token, reusable, query=query, roster=roster, role=role
                )
                return None

        gate = await self._permission_gate(call, token, seat, job)
        if gate is not None:
            return None

        context = self._context_for(role, call, query, roster)
        system, user = query.render(role, task, context)
        schema = query.answer_schema(role)
        return _BatchMember(
            call=call,
            token=token,
            job=job,
            roster=roster,
            seat=seat,
            query=query,
            role=role,
            system=system,
            user=user,
            schema=schema,
            context=context,
        )

    async def _invoke_batch(self, members: List[_BatchMember]) -> str:
        """Send ONE batched invocation for *members* and settle or fail it.

        Returns ``"ok"`` once every member has been individually settled
        (banked, released for retry, or terminally failed -- see
        :meth:`_settle_batch_answers`), or ``"batch_failed"`` when the
        invocation itself did not individually judge any item (transport,
        timeout, truncation, or a wrapper-schema-invalid reply), which the
        caller retries by bisection.  ``"batch_refused"`` is the third
        outcome: the invocation failed as a whole, but with an error no
        retry of any shape could survive, so every member was settled here
        (:meth:`_settle_batch_refused`) and the caller must NOT bisect.

        Usage is recorded exactly once per invocation, by ``invocation_id``
        -- never anchored on "the first call row", which may itself be
        missing, invalid or stale, and which a bisected child batch could
        share with its parent (confront round 1, point f).  This happens for
        a FAILED invocation too, whose spend the single-call retry path
        discards today.
        """
        first = members[0]
        endpoint = str(first.call["endpoint"])
        seat = first.seat
        mapping = self.endpoint_mapping(endpoint)
        api_type = str(mapping.get("kind") or seat.endpoint_kind or "")

        from ..queries.spec import (
            BATCH_SYSTEM_SUFFIX,
            render_batch_user,
            wrap_batch_answer_schema,
        )

        role_schema = first.schema
        wrapped_schema = wrap_batch_answer_schema(role_schema)
        system = f"{first.system}{BATCH_SYSTEM_SUFFIX}"
        user = render_batch_user(
            [(str(m.call["call_id"]), m.user) for m in members]
        )
        trace_id = f"batch|{first.role}|{seat.seat_name}|{len(members)}"

        request: Any = LLMRequest(
            model=seat.model,
            system=system,
            user=user,
            json_schema=wrapped_schema,
            max_output_tokens=seat.max_output_tokens,
            temperature=seat.temperature,
            params=dict(seat.extra or {}),
            timeout_s=seat.timeout_s,
            trace_id=trace_id,
        )
        if self.backends.get(endpoint) is not None:
            request = CompletionRequest(
                seat=seat,
                role=first.role,
                system=system,
                user=user,
                json_schema=wrapped_schema,
                trace_id=trace_id,
                deadline_s=seat.timeout_s,
            )

        queued_at = _utcnow()
        async with self._slot(endpoint):
            started = _utcnow()
            result = await self._acomplete(request, api_type=api_type, endpoint=mapping)
        finished = _utcnow()

        batch_error: Optional[CouncilError] = None
        parsed_wrapper: Any = None
        if not result.ok:
            batch_error = result.error or CouncilError(
                kind="transport", message="the backend reported failure with no error"
            )
        elif result.truncated:
            batch_error = CouncilError(
                kind="invalid_output",
                message=(
                    "the batched reply was truncated at the token ceiling "
                    f"({seat.max_output_tokens}); a cut-off batch cannot be "
                    "trusted for any of its items"
                ),
            )
        else:
            complaint = _validate_answer(result.parsed, BATCH_WRAPPER_SCHEMA)
            if complaint is not None:
                batch_error = CouncilError(
                    kind="invalid_output",
                    message=f"the batched reply did not satisfy the wrapper schema: {complaint}",
                )
            else:
                parsed_wrapper = result.parsed

        invocation_id = uuid.uuid4().hex
        member_call_ids = [str(m.call["call_id"]) for m in members]
        anchor = first
        anchor_attempt_no = int(anchor.call.get("attempt_count") or 0) + 1
        usage = dict(result.usage) if result.usage is not None else None

        if usage is not None:
            spent = _token_total(usage)
            if spent:
                self.store.add_tokens(endpoint, spent)
            self._enforce_budget(endpoint, usage)

        if batch_error is not None:
            if batch_error.kind == SchemaIncompatible.kind:
                # A SCHEMA REFUSAL IS NOT A POISON ITEM -- do not bisect.
                # See :meth:`_settle_batch_refused` for why splitting (or
                # falling back to singletons) can only multiply it.
                self._settle_batch_refused(
                    members,
                    invocation_id,
                    anchor,
                    anchor_attempt_no,
                    usage,
                    batch_error,
                    started,
                    finished,
                    queued_at,
                    reply_text=result.text,
                )
                return "batch_refused"
            if getattr(batch_error, "rate_limited", False):
                # The same SUSTAINED test the single-call path makes (see
                # :meth:`_note_rate_limit`).  The halt is set directly rather
                # than through :meth:`_halt_endpoint`, which releases ONE
                # call: here every member is released by
                # :meth:`_record_failed_invocation` below, and what the halt
                # has to stop is the NEXT claim.
                sustained = self._note_rate_limit(endpoint)
                if sustained is not None:
                    self.store.set_halt(
                        endpoint, sustained.kind, sustained.message
                    )
            self._record_failed_invocation(
                members,
                invocation_id,
                anchor,
                anchor_attempt_no,
                usage,
                batch_error,
                started,
                finished,
                queued_at,
                reply_text=result.text,
            )
            return "batch_failed"

        if usage is not None:
            self._record_output_sample(
                seat.seat_name,
                first.role,
                seat.model,
                len(members),
                int(usage.get("completion_tokens") or 0),
            )

        self._settle_batch_answers(
            members,
            parsed_wrapper,
            role_schema,
            invocation_id=invocation_id,
            anchor=anchor,
            anchor_attempt_no=anchor_attempt_no,
            usage=usage,
            started=started,
            finished=finished,
            queued_at=queued_at,
            reply_text=result.text,
        )
        return "ok"

    def _invocation_usage(
        self,
        invocation_id: str,
        member_call_ids: Sequence[str],
        anchor_call_id: str,
        anchor_attempt_no: int,
        usage: Optional[Mapping[str, Any]],
        *,
        is_anchor: bool,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """The audit-trail ``usage`` payload every member attempt carries.

        Every member references the SAME ``invocation_id``, ``batch_size``,
        ``member_call_ids`` and anchor -- so the invocation is reconstructible
        from any one of its members' attempt rows -- but only the anchor's
        own record carries the REAL measured token counts.  The others get
        the bookkeeping fields alone: duplicating the real numbers onto every
        member would invite a naive reader to sum them and multiply the
        invocation's true cost by ``len(members)``.

        The anchor's record carries the CLI backends' two informational cache
        keys as well, when the backend reported them.  They are a breakdown
        of ``prompt_tokens`` and are already inside it, so nothing here sums
        them -- they are copied so that a batched claude- or codex-CLI
        invocation's attempt row can still answer "how much of this was
        cache?", which is the question a subscription seat's cost is actually
        made of.  Dropping them here would lose that for every batched call
        while leaving single calls intact, i.e. an inconsistency in the audit
        trail rather than an honest absence.  Spend apportionment is
        untouched: it reads ``prompt_tokens``/``completion_tokens`` only.
        """
        payload: Dict[str, Any] = {
            "invocation_id": invocation_id,
            "batch_size": len(member_call_ids),
            "member_call_ids": list(member_call_ids),
            "anchor_call_id": anchor_call_id,
            "anchor_attempt_no": anchor_attempt_no,
        }
        if is_anchor and usage is not None:
            payload["prompt_tokens"] = usage.get("prompt_tokens")
            payload["completion_tokens"] = usage.get("completion_tokens")
            # Only when the backend actually reported them: an absent key
            # must stay absent rather than become a 0 that reads as "this
            # call used no cache".
            for key in ("cache_creation_prompt_tokens", "cache_read_prompt_tokens"):
                if key in usage:
                    payload[key] = usage.get(key)
        if extra:
            payload.update(dict(extra))
        return payload

    def _record_failed_invocation(
        self,
        members: List[_BatchMember],
        invocation_id: str,
        anchor: _BatchMember,
        anchor_attempt_no: int,
        usage: Optional[Mapping[str, Any]],
        error: CouncilError,
        started: datetime,
        finished: datetime,
        queued_at: datetime,
        reply_text: Optional[str] = None,
    ) -> None:
        """Audit a whole-invocation failure WITHOUT charging any row.

        Filed under a negative, UNCHARGED ``attempts.attempt_no`` (the same
        convention ``daemon.py``'s stop-deadline ``interrupted`` recording
        uses, via ``store.next_uncharged_attempt_no``): ``attempt_count``
        stays untouched, because a batch-level failure is not any one item's
        fault, and the single-item ``max_attempts`` budget must not be spent
        until a row is invoked ALONE (confront round 1, point h).  Claims are
        left exactly as they were -- this never releases or completes a
        call -- so the caller can bisect and retry under the same tokens.

        ``reply_text`` is the invocation's raw reply, written ONCE on the
        anchor attempt (see :meth:`_write_attempt`).  A truncated or
        wrapper-invalid reply has a body and this is the only place it is
        ever recorded -- the member rows are not completed here, so no
        ``calls.reply_text`` is written for any of them; a transport failure
        or a timeout with no body simply passes ``None`` and the column
        stays NULL.
        """
        member_call_ids = [str(m.call["call_id"]) for m in members]
        anchor_call_id = str(anchor.call["call_id"])
        with self.store.transaction():
            for member in members:
                call_id = str(member.call["call_id"])
                is_anchor = call_id == anchor_call_id
                payload = self._invocation_usage(
                    invocation_id,
                    member_call_ids,
                    anchor_call_id,
                    anchor_attempt_no,
                    usage,
                    is_anchor=is_anchor,
                    extra={"ancestor_failure": True},
                )
                attempt_no = self._uncharged_attempt_no(call_id)
                self._write_attempt(
                    call_id,
                    attempt_no,
                    started,
                    finished,
                    error.kind,
                    payload,
                    queued_at,
                    reply_text=reply_text if is_anchor else None,
                )

    def _uncharged_attempt_no(self, call_id: str) -> int:
        """A free, negative ``attempts.attempt_no`` that charges nothing.

        Mirrors ``daemon.py``'s ``_uncharged_attempt_no``: a store missing
        ``next_uncharged_attempt_no`` (a test double, say) falls back to a
        fixed ``-1``, which is wrong only if TWO uncharged rows are filed for
        the same call in one process lifetime -- acceptable for a fallback
        that exists purely so a minimal store double does not crash.
        """
        nxt = getattr(self.store, "next_uncharged_attempt_no", None)
        if callable(nxt):
            return int(nxt(call_id))
        return -1  # pragma: no cover - SqliteStore always has this method

    def _write_attempt(
        self,
        call_id: str,
        attempt_no: int,
        started: datetime,
        finished: datetime,
        outcome_kind: str,
        usage: Mapping[str, Any],
        queued_at: Optional[datetime],
        reply_text: Optional[str] = None,
    ) -> None:
        """``store.record_attempt``, tolerating a store built before
        ``queued_at`` or ``reply_text`` existed -- the same fallback
        :meth:`_record_attempt` already uses for the single-call path.

        THE ANCHOR EXCEPTION TO "FAILED ATTEMPTS ONLY".  A batched
        invocation has ONE reply for N member rows, so when anything about
        it fails -- the whole invocation, or any single member's answer --
        the raw reply is written once, on the invocation's ANCHOR attempt,
        and the other members' attempts keep ``reply_text`` NULL and point at
        the anchor through the ``anchor_call_id`` already in their usage
        payload.  That is true EVEN WHEN THE ANCHOR'S OWN OUTCOME IS 'ok':
        the text is the invocation's, not the anchor row's, and attaching it
        to a failed member instead would attribute a whole batch's reply to
        one item of it.  Deciding WHICH member is the anchor is the caller's
        (see the three settlement paths); this method only writes what it is
        given.

        What is written is always the model's untouched reply.  Parsed
        elements are never serialised back into it -- a repaired element
        would look exactly like something the model sent and would hide the
        defect the column exists to show.
        """
        try:
            self.store.record_attempt(
                call_id,
                attempt_no,
                started,
                finished,
                outcome_kind,
                usage=dict(usage),
                worker_id=self.worker_id,
                queued_at=queued_at,
                **({"reply_text": reply_text} if reply_text else {}),
            )
        except TypeError:
            self.store.record_attempt(
                call_id,
                attempt_no,
                started,
                finished,
                outcome_kind,
                usage=dict(usage),
                worker_id=self.worker_id,
            )

    def _settle_batch_refused(
        self,
        members: List[_BatchMember],
        invocation_id: str,
        anchor: _BatchMember,
        anchor_attempt_no: int,
        usage: Optional[Mapping[str, Any]],
        error: CouncilError,
        started: datetime,
        finished: datetime,
        queued_at: datetime,
        reply_text: Optional[str] = None,
    ) -> None:
        """Settle EVERY member terminally, at once, on a SCHEMA REFUSAL.

        ``schema_incompatible`` means the backend refused the ROLE's answer
        schema -- before anything ran, and without reading a single item (see
        ``llm.types.SchemaIncompatible`` and ``llm.apis.schema_compat``).
        That is a CONFIGURATION error, and it is identical for every member
        of this invocation: bisecting it would re-ask the same refusal for
        each half and then for each half of that, costing ``n - 1`` extra
        invocations to learn nothing the first refusal did not already say.
        Nor is a singleton fallback an escape -- bisection bottoms out in
        calls carrying the SAME role schema, which is the thing being
        refused, so each of those is refused too (``execute`` falls through
        to :meth:`_fail_call`, and it would arrive there ``n`` times).

        So each member is failed here exactly as :meth:`_fail_call` would:
        the call settled ``error`` carrying this error, ONE charged attempt
        (``attempt_count + 1``, not the negative uncharged number
        :meth:`_record_failed_invocation` files -- there is no later solo
        attempt to reserve the budget for, because the refusal is terminal),
        and the item advanced so the job can finish instead of waiting on a
        row nothing will ever answer.  The claims are consumed rather than
        released, for the same reason.

        The audit payload is the ordinary per-invocation one, so a refused
        invocation is reconstructible from any one of its members exactly as
        a successful or a bisected one is.

        ``reply_text`` follows the same anchor rule as the other two
        settlement paths, and in practice there is nothing to write: a
        schema refusal is raised BEFORE the backend is invoked (a
        ``CodexCliBackend`` that cannot serve a role's schema never spawns
        the CLI), so the result carries no text.  The parameter is passed
        through anyway rather than hard-coded to ``None``, so that an api
        type which some day refuses a schema with a body attached records
        that body instead of silently dropping it.
        """
        member_call_ids = [str(m.call["call_id"]) for m in members]
        anchor_call_id = str(anchor.call["call_id"])
        for member in members:
            call, token = member.call, member.token
            call_id = str(call["call_id"])
            is_anchor = call_id == anchor_call_id
            payload = self._invocation_usage(
                invocation_id,
                member_call_ids,
                anchor_call_id,
                anchor_attempt_no,
                usage,
                is_anchor=is_anchor,
            )
            attempt_no = int(call.get("attempt_count") or 0) + 1
            try:
                with self.store.transaction():
                    self.store.complete_call(
                        call_id,
                        token,
                        "error",
                        reply_text=None,
                        error=error.model_dump(),
                    )
                    self._write_attempt(
                        call_id,
                        attempt_no,
                        started,
                        finished,
                        error.kind,
                        payload,
                        queued_at,
                        reply_text=reply_text if is_anchor else None,
                    )
                    self.advance(call["job_id"], call["item_id"])
            except StaleClaim:  # pragma: no cover - another worker already has it
                continue

    def _settle_batch_answers(
        self,
        members: List[_BatchMember],
        parsed_wrapper: Any,
        role_schema: Mapping[str, Any],
        *,
        invocation_id: str,
        anchor: _BatchMember,
        anchor_attempt_no: int,
        usage: Optional[Mapping[str, Any]],
        started: datetime,
        finished: datetime,
        queued_at: datetime,
        reply_text: Optional[str] = None,
    ) -> None:
        """Settle every member of a WRAPPER-VALID batched reply, 1:N.

        The wrapper was already validated as a unit by :meth:`_invoke_batch`
        (there IS an ``answers`` array); this resolves each element to its
        call row by ``item_key``, strips that key, and validates the
        REMAINING payload against the role's OWN answer schema -- so
        ``_validate_answer`` and :mod:`.normalise` are reused unchanged per
        element, and one malformed element never fails its batch-mates
        (confront round 1, point c).  An unknown ``item_key`` is dropped with
        a warning; a repeated one keeps the first and drops the rest.

        ``reply_text`` is the invocation's raw reply.  It is written to the
        store only if at least one member is missing or invalid, and then
        only on the ANCHOR attempt (see :meth:`_write_attempt`): one reply
        produced N members' outcomes, so when any of them is wrong the whole
        reply is the evidence and it belongs to the invocation.  A batch
        every member of which answered well records nothing here -- each
        member's own ``calls.reply_text`` already holds its element.
        """
        known_keys = {str(m.call["call_id"]) for m in members}
        answers = (
            parsed_wrapper.get("answers")
            if isinstance(parsed_wrapper, Mapping)
            else None
        )
        by_key: Dict[str, Mapping[str, Any]] = {}
        for element in answers or ():
            if not isinstance(element, Mapping):
                continue
            key = element.get(BATCH_ITEM_KEY_FIELD)
            if not isinstance(key, str) or key not in known_keys:
                logger.warning(
                    "council worker %s: batched reply named unknown item_key %r; "
                    "dropped",
                    self.worker_id,
                    key,
                )
                continue
            if key in by_key:
                logger.warning(
                    "council worker %s: batched reply repeated item_key %r; first "
                    "wins",
                    self.worker_id,
                    key,
                )
                continue
            by_key[key] = element

        # JUDGED FIRST, SETTLED SECOND, because the anchor's attempt row
        # carries the raw reply whenever ANY member of the invocation failed
        # -- including when the anchor's own answer is the one that was fine.
        # The anchor is settled inside the loop below, so whether to give it
        # the reply has to be known before that loop starts; resolving every
        # element up front is the only way to know it.  Nothing here writes
        # to the store, so the two passes see the same facts.
        judged: List[Tuple[_BatchMember, str, Any, Any]] = []
        for member in members:
            call_id = str(member.call["call_id"])
            element = by_key.get(call_id)
            if element is None:
                judged.append(
                    (
                        member,
                        "missing",
                        None,
                        f"the batched reply did not include an answer for item "
                        f"{member.call['item_id']!r} (item_key {call_id!r})",
                    )
                )
                continue
            payload = {k: v for k, v in element.items() if k != BATCH_ITEM_KEY_FIELD}
            parsed, repairs = normalise(member.role, payload, role_schema, member.context)
            complaint = _validate_answer(parsed, role_schema)
            if complaint is not None:
                judged.append((member, "invalid_output", None, complaint))
                continue
            judged.append((member, "ok", parsed, repairs))

        anything_failed = any(outcome != "ok" for _m, outcome, _p, _x in judged)
        member_call_ids = [str(m.call["call_id"]) for m in members]
        anchor_call_id = str(anchor.call["call_id"])
        for member, outcome, parsed, extra in judged:
            call_id = str(member.call["call_id"])
            is_anchor = call_id == anchor_call_id
            base_usage = self._invocation_usage(
                invocation_id,
                member_call_ids,
                anchor_call_id,
                anchor_attempt_no,
                usage,
                is_anchor=is_anchor,
            )
            anchor_reply = reply_text if (is_anchor and anything_failed) else None
            if outcome == "ok":
                self._settle_batch_ok(
                    member,
                    base_usage,
                    parsed,
                    extra,
                    started,
                    finished,
                    queued_at,
                    reply_text=anchor_reply,
                )
                continue
            self._settle_batch_released(
                member,
                base_usage,
                started,
                finished,
                queued_at,
                outcome_kind=outcome,
                message=str(extra),
                reply_text=anchor_reply,
            )

    def _settle_batch_ok(
        self,
        member: _BatchMember,
        base_usage: Mapping[str, Any],
        parsed: Any,
        repairs: Sequence[Mapping[str, Any]],
        started: datetime,
        finished: datetime,
        queued_at: datetime,
        reply_text: Optional[str] = None,
    ) -> None:
        """Bank one member's valid, known answer.

        ``reply_text`` is NOT this member's answer -- a settled call's own
        reply goes on the call row below.  It is the whole invocation's raw
        reply, non-``None`` only when this member is the anchor of a batch
        some OTHER member of which failed, which is the one case where an
        'ok' attempt records one (see :meth:`_write_attempt`).
        """
        call, token = member.call, member.token
        attempt_no = int(call.get("attempt_count") or 0) + 1
        try:
            with self.store.transaction():
                self.store.complete_call(
                    call["call_id"],
                    token,
                    "ok",
                    reply_text=json.dumps(
                        {BATCH_ITEM_KEY_FIELD: call["call_id"], **parsed}, sort_keys=True
                    ),
                    reply_parsed=parsed,
                    fresh_usage=None,
                    error=None,
                    normalised=list(repairs or ()) or None,
                )
                self._write_attempt(
                    call["call_id"],
                    attempt_no,
                    started,
                    finished,
                    "ok",
                    base_usage,
                    queued_at,
                    reply_text=reply_text,
                )
                self.advance(call["job_id"], call["item_id"])
        except StaleClaim:  # pragma: no cover - another worker already has it
            return

    def _settle_batch_released(
        self,
        member: _BatchMember,
        base_usage: Mapping[str, Any],
        started: datetime,
        finished: datetime,
        queued_at: datetime,
        *,
        outcome_kind: str,
        message: str,
        reply_text: Optional[str] = None,
    ) -> None:
        """Release a MISSING or INVALID member for retry, or exhaust it.

        Both are treated identically to each other and symmetrically to the
        single-call retry path: released with ``attempt_count`` incremented
        while below ``max_attempts``, settled as ``error`` and its item
        advanced on exhaustion (confront round 1, points d and e) -- a
        finite budget, because an always-omitted or always-invalid item must
        not consume calls indefinitely.

        ``reply_text`` is the invocation's raw reply, and this member gets it
        only if it is the ANCHOR -- not merely because it is the member that
        failed.  There is one reply for the whole invocation; writing it onto
        each failed member would store the same text several times and
        attribute a batch's reply to one of its items.  A failed non-anchor
        member records ``NULL`` and points at the anchor through the
        ``anchor_call_id`` in its usage payload.
        """
        call, token = member.call, member.token
        failures = int(call.get("attempt_count") or 0) + 1
        error = CouncilError(kind=outcome_kind, message=message)
        if failures < self.max_attempts:
            try:
                with self.store.transaction():
                    self.store.note_call_error(call["call_id"], error.model_dump())
                    self._write_attempt(
                        call["call_id"], failures, started, finished, outcome_kind,
                        base_usage, queued_at, reply_text=reply_text,
                    )
                    self.store.release_call(
                        call["call_id"],
                        token,
                        _utcnow() + timedelta(seconds=self._backoff(failures)),
                        increment_attempt=True,
                    )
            except StaleClaim:  # pragma: no cover - another worker already has it
                return
            return
        try:
            with self.store.transaction():
                self.store.complete_call(
                    call["call_id"], token, "error", reply_text=None, error=error.model_dump()
                )
                self._write_attempt(
                    call["call_id"], failures, started, finished, outcome_kind,
                    base_usage, queued_at, reply_text=reply_text,
                )
                self.advance(call["job_id"], call["item_id"])
        except StaleClaim:  # pragma: no cover - another worker already has it
            return

    def _scope_state(
        self, job_id: Optional[str]
    ) -> Tuple[int, List[Dict[str, Any]], Optional[float]]:
        """Is there anything left to do in scope, and can anything run?

        Returns ``(outstanding, blockers, due_in)`` where *outstanding* counts
        live pending and claimed calls, *blockers* is ``job_status``'s answer
        for every job that has any, and *due_in* is the seconds until the
        soonest call this worker could run becomes due -- ``None`` when there
        is no such call at all, which with blockers present is the signal to
        stop rather than spin.
        """
        now = _utcnow()
        outstanding = 0
        blockers: List[Dict[str, Any]] = []
        due_in: Optional[float] = None
        halted: Dict[str, bool] = {}

        for scoped_job in self._scope_jobs(job_id):
            job_outstanding = 0
            for call in self.store.get_calls(scoped_job):
                if not call.get("live", True) or call["status"] not in (
                    "pending",
                    "claimed",
                    DEFERRED_CALL_STATUS,
                ):
                    continue
                job_outstanding += 1
                if call["status"] == "claimed":
                    continue
                # A SUBMITTED call is outstanding work and its ``not_before``
                # is a real wait, so it contributes to ``due_in`` below just
                # as a backed-off pending call does.  Omitting it would make a
                # worker with nothing BUT batches in flight report itself idle
                # and exit under ``until_idle`` -- abandoning answers the
                # provider had already been paid for, with the job left part
                # finished and no error anywhere.
                endpoint = str(call["endpoint"])
                if endpoint not in self.backends:
                    continue
                if endpoint not in halted:
                    halted[endpoint] = bool(
                        self.store.get_endpoint_state(endpoint)["halt_kind"]
                    )
                if halted[endpoint]:
                    continue
                not_before = call.get("not_before")
                wait = 0.0 if not_before is None else (not_before - now).total_seconds()
                wait = max(0.0, wait)
                due_in = wait if due_in is None else min(due_in, wait)
            outstanding += job_outstanding
            if job_outstanding:
                blockers.extend(self.store.job_status(scoped_job)["blockers"])
        return outstanding, blockers, due_in

    def _scope_jobs(self, job_id: Optional[str]) -> List[str]:
        if job_id is not None:
            return [job_id]
        # Every job in the store, not this worker's label: the claim contract
        # has no label filter either, so scoping the idle check by one would
        # report "nothing left to do" while claimable calls sat in the queue.
        return [
            job["job_id"]
            for job in self.store.list_jobs()
            if job["status"] not in ("done", "cancelled")
        ]

    # -- deferred (provider-side batch) execution -------------------------
    #
    # A DEFERRED endpoint (``EndpointConfig.deferred``) does not answer on the
    # call that asks.  Its calls are SUBMITTED to the provider's own batch
    # queue, which answers minutes to hours later at half the interactive
    # rate, and are collected by POLLING.  Two phases, both driven from the
    # ordinary work loop and both using the ordinary claim machinery:
    #
    #   submit:  claim due ``pending`` rows -> render -> one provider
    #            submission per (endpoint, served model) group -> record the
    #            handle, release the claim, set ``not_before`` to the first
    #            poll.  Status becomes ``submitted``.
    #   poll:    claim due ``submitted`` rows -> one poll per handle ->
    #            settle every member, or release them to ``submitted`` with
    #            the next poll time.
    #
    # WHY THIS IS A SEPARATE SWEEP AND NOT A BRANCH INSIDE ``_claim``.  The
    # interactive path's accounting is in IN-FLIGHT UNITS: ``_AccountLimit``
    # holds a slot from claim to settle, which is correct when that interval
    # is one HTTP request and ruinous when it is 24 hours -- a handful of
    # deferred calls would occupy the account's whole concurrency budget for
    # a day and starve every interactive seat behind them.  So ``_claim``
    # EXCLUDES deferred endpoints (:meth:`_interactive_endpoints_by_account`)
    # and this sweep runs beside it, holding a slot only across the two HTTP
    # requests a submission actually costs.
    #
    # WHAT IS DELIBERATELY NOT REUSED.  ``_group_claimed``/``_batch_n`` size a
    # SYNCHRONOUS batch by dividing one invocation's verified output ceiling
    # across its members -- the reason a CLI batch of 20 is refused when no
    # per-item estimate exists.  A deferred submission has no shared output
    # ceiling: each row is its own provider request with its own
    # ``max_tokens``.  Sizing it by that arithmetic would force singles for
    # want of an estimate that does not constrain anything here.
    #
    # NO DEFERRED ROW EVER RETURNS TO ``pending`` WITH A HANDLE ON PURPOSE,
    # and this is the invariant the whole design rests on.  ``_retry_later``
    # is not on any deferred path: a per-row failure inside a results file is
    # ``invalid_output`` (terminal) and a whole-batch failure is terminal for
    # every member, so the only route from ``submitted`` is to ``ok`` or to
    # ``error``.  A ``pending`` row that still carries a handle therefore has
    # exactly one cause -- ``reclaim_stale`` swept up a worker that died
    # mid-poll -- and :meth:`_submit_group` reads it as such and returns the
    # row to ``submitted`` instead of buying the same answer twice.

    @property
    def deferred_endpoints(self) -> Dict[str, Dict[str, float]]:
        """``{endpoint: {"poll": s, "deadline": s}}`` for every deferred one.

        Computed once per worker: the endpoint config is read from the same
        ``CouncilConfig`` the limits were built from and does not change
        under a running worker.
        """
        cached = getattr(self, "_deferred_endpoints_cache", None)
        if cached is not None:
            return cached
        table: Dict[str, Dict[str, float]] = {}
        for endpoint in sorted(self.backends):
            cfg = self.endpoint_config(endpoint)
            if not cfg.get("deferred"):
                continue
            # ``is None`` and not ``or``: a configured 0 is falsy, and ``or``
            # would silently replace it with the 60s default -- which reads as
            # the operator's setting being ignored with no symptom but a
            # slower run.  (``EndpointConfig`` refuses a non-positive value,
            # so this cannot arise from a LOADED config; the engine also
            # accepts a plain mapping, which never passes through that
            # validator.)
            poll = cfg.get("deferred_poll_interval_s")
            deadline = cfg.get("deferred_deadline_s")
            table[endpoint] = {
                "poll": float(
                    DEFAULT_DEFERRED_POLL_INTERVAL_S if poll is None else poll
                ),
                "deadline": float(
                    DEFAULT_DEFERRED_DEADLINE_S if deadline is None else deadline
                ),
            }
        self._deferred_endpoints_cache = table
        return table

    def _interactive_endpoints_by_account(self) -> Dict[str, set]:
        """:meth:`_endpoints_by_account` minus the deferred endpoints.

        What ``_claim`` scans.  A deferred endpoint's calls must never be
        picked up by the interactive path: ``execute`` would ask the model
        synchronously and the operator would be billed the interactive rate
        by the very endpoint they configured to avoid it -- silently, because
        the answer would be perfectly good.
        """
        deferred = self.deferred_endpoints
        if not deferred:
            return self._endpoints_by_account()
        table: Dict[str, set] = {}
        for account, endpoints in self._endpoints_by_account().items():
            live = {e for e in endpoints if e not in deferred}
            if live:
                table[account] = live
        return table

    async def _deferred_sweep(self, job_id: Optional[str], summary: Dict[str, Any]) -> None:
        """One tick of both deferred phases.  Poll first, then submit.

        POLL BEFORE SUBMIT, deliberately.  Polling settles calls and so can
        settle items, which is what lets a long run make progress; submitting
        first would add work to a queue whose finished work had not been
        collected, and on a run with more calls than one sweep can submit the
        collection would keep being deferred behind the submission.
        """
        if not self.deferred_endpoints or not self._deferred_store_ready():
            return
        await self._poll_deferred_due(job_id, summary)
        await self._submit_deferred_due(job_id, summary)

    def _deferred_store_ready(self) -> bool:
        """Does this store carry the optional deferred surface?

        Asked ONCE, before anything is claimed, and reported by naming
        exactly what is absent -- which is what
        ``council.protocols.CouncilStore`` promises for the three optional
        members.  The alternative, catching ``TypeError`` at each call site,
        is worse than it looks: a ``TypeError`` raised from INSIDE
        ``release_call``'s transaction (a bad argument anywhere beneath it)
        would be misread as "this store cannot defer", and the sweep would
        silently stop sweeping a store that was perfectly capable.

        A store that cannot defer is NOT an error on any call: the worker
        still runs every interactive seat it has, and says once why the
        deferred endpoints are idle.
        """
        import inspect

        missing: Optional[str] = None
        if not callable(getattr(self.store, "submit_deferred", None)):
            missing = "submit_deferred()"
        else:
            for method, keyword in (
                ("claim_calls", "status"),
                ("release_call", "to_status"),
            ):
                try:
                    params = inspect.signature(
                        getattr(self.store, method)
                    ).parameters
                except (TypeError, ValueError):  # pragma: no cover - exotic store
                    continue
                if keyword not in params:
                    missing = f"{method}({keyword}=...)"
                    break
        if missing is None:
            return True
        self._log_once(
            "-",
            "-",
            "deferred-store",
            f"this store does not support deferred execution (no {missing}), so "
            f"the deferred endpoints {sorted(self.deferred_endpoints)} will not "
            "be swept; every other endpoint is unaffected",
        )
        return False

    def _claim_deferred(
        self, status: str, limit: int, job_id: Optional[str]
    ) -> List[Dict[str, Any]]:
        """Claim up to *limit* due calls of *status* on deferred endpoints.

        Goes through the SAME ``claim_calls`` as the interactive path, with
        its ``status`` keyword -- so the halt check, the cancelled/paused job
        check, the seat/role partition and the ``job_id`` scoping all apply
        to a poll exactly as they do to a call, and a deferred run cannot
        drift away from them.  ``job_id`` is passed to the CLAIM rather than
        filtered afterwards, for the livelock reason recorded in
        ``queries.select_claimable``.

        The keyword's presence was established by
        :meth:`_deferred_store_ready` before the sweep began, so this calls
        it plainly.
        """
        endpoints = set(self.deferred_endpoints)
        if not endpoints or limit <= 0:
            return []
        return self.store.claim_calls(
            self.worker_id,
            endpoints,
            limit,
            _utcnow(),
            seats=self.seats,
            roles=self.roles,
            job_id=job_id,
            status=status,
        )

    # -- deferred: polling -------------------------------------------------

    async def _poll_deferred_due(
        self, job_id: Optional[str], summary: Dict[str, Any]
    ) -> None:
        """Poll every submitted batch that has come due, and settle what is in."""
        rows = self._claim_deferred(
            DEFERRED_CALL_STATUS, DEFERRED_SUBMIT_SIZE * 4, job_id
        )
        if not rows:
            return
        by_handle: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            by_handle.setdefault(str(row.get("deferred_handle") or ""), []).append(row)
        for handle, group in sorted(by_handle.items()):
            await self._poll_one_handle(handle, group, summary)

    async def _poll_one_handle(
        self, handle: str, rows: List[Dict[str, Any]], summary: Dict[str, Any]
    ) -> None:
        """Poll ONE batch and dispose of its *rows*.

        One poll per handle, never per row: the rows of a handle share one
        provider-side state, so polling each would multiply the request count
        by the batch size and answer the same question 200 times.
        """
        if not handle:
            # Unreachable through ``store.submit_deferred``, which refuses an
            # empty handle for exactly this reason -- such a row can never be
            # polled and can never be settled.  Failed terminally rather than
            # released, because releasing it would recreate the same state on
            # the next sweep, for ever.
            self._fail_deferred(
                rows,
                CouncilError(
                    kind="invalid_output",
                    message=(
                        "this call is marked submitted to a deferred queue but "
                        "carries no provider handle, so its answer can never be "
                        "collected; failing it rather than polling for ever"
                    ),
                ),
                summary,
            )
            return

        endpoint = str(rows[0]["endpoint"])
        api, refusal = self._deferred_api(endpoint)
        if api is None:
            self._park_deferred(rows, refusal, summary)
            return

        async with self._slot(endpoint):
            state = await api.poll_deferred(handle)

        if not state.ok:
            # THE POLL FAILED, WHICH SAYS NOTHING ABOUT THE BATCH.  A 500 or a
            # timeout against the status route is not evidence that work the
            # provider has already been paid for has been lost, so the rows go
            # back to ``submitted`` and are asked again -- unless the deadline
            # has passed, which is the one thing that does end the wait.
            self._requeue_deferred(rows, endpoint, state.error, summary)
            return
        if state.state == "pending":
            self._requeue_deferred(rows, endpoint, None, summary, detail=state.detail)
            return
        if state.state == "failed":
            self._fail_deferred(
                rows,
                CouncilError(
                    kind="invalid_output",
                    message=(
                        f"the provider reported deferred batch {handle} as failed "
                        f"({state.detail or 'no detail'}); it will never produce an "
                        "answer, so every call in it is failed rather than polled on"
                    ),
                ),
                summary,
            )
            return

        results = await api.fetch_deferred(handle)
        if not results.ok:
            # READY but not yet readable: the results file may be seconds
            # behind the state flip.  Retried like a failed poll, under the
            # same deadline.
            self._requeue_deferred(rows, endpoint, results.error, summary)
            return
        for row in rows:
            result = results.results.get(str(row["call_id"]))
            if result is None:
                # The batch finished and said NOTHING about this row.  A real
                # outcome, not a transport problem, so it is terminal: waiting
                # longer cannot produce an answer that the finished file does
                # not contain.
                self._fail_deferred(
                    [row],
                    CouncilError(
                        kind="invalid_output",
                        message=(
                            f"deferred batch {handle} finished without a result for "
                            f"custom_id {row['call_id']}; the answer does not exist "
                            "and cannot arrive later"
                        ),
                    ),
                    summary,
                )
                continue
            self._settle_deferred_result(row, result, summary)

    def _settle_deferred_result(
        self, call: Dict[str, Any], result: Any, summary: Dict[str, Any]
    ) -> None:
        """Settle one collected deferred answer, exactly as a fresh one.

        The checks and their ORDER are ``_invoke``'s: truncation, then
        :func:`normalise`, then the answer schema, then :meth:`_settle_ok`.
        Reusing those four rather than restating them is the point -- a
        deferred answer and an interactive one from the same model must be
        held to one standard, and a second copy of this ladder is where the
        two would diverge.
        """
        token = call.get("claim_token")
        now = _utcnow()
        try:
            query, role, schema, context, seat = self._deferred_answer_context(call)
        except Exception as exc:  # noqa: BLE001 - never lose a paid-for answer
            logger.warning(
                "council worker %s: cannot read the query context of deferred call "
                "%s: %s",
                self.worker_id,
                call["call_id"],
                exc,
            )
            self._fail_deferred(
                [call],
                CouncilError(
                    kind=CONFIGURATION_MISMATCH,
                    message=(
                        "a deferred answer came back but this worker can no longer "
                        f"read the call's query type or roster: {type(exc).__name__}: "
                        f"{exc}"
                    ),
                ),
                summary,
            )
            return

        if not result.ok:
            error = result.error or CouncilError(
                kind="transport",
                message="the deferred result reported failure with no error",
            )
            self._fail_call(call, token, error, now, now, result)
            summary["finished"] += 1
            return
        if result.truncated:
            self._fail_call(
                call,
                token,
                CouncilError(
                    kind="invalid_output",
                    message=(
                        "the deferred reply was truncated at the token ceiling "
                        f"({getattr(seat, 'max_output_tokens', '?')}); a cut-off "
                        "answer is not a vote"
                    ),
                ),
                now,
                now,
                result,
            )
            summary["finished"] += 1
            return
        parsed, repairs = normalise(role, result.parsed, schema, context)
        complaint = _validate_answer(parsed, schema)
        if complaint is not None:
            self._fail_call(
                call,
                token,
                CouncilError(kind="invalid_output", message=complaint),
                now,
                now,
                result,
            )
            summary["finished"] += 1
            return
        self._settle_ok(call, token, result, now, now, parsed, repairs)
        summary["finished"] += 1

    def _deferred_answer_context(
        self, call: Mapping[str, Any]
    ) -> Tuple[Any, str, Any, Any, Any]:
        """``(query, role, schema, context, seat)`` for a collected answer.

        READ-ONLY, and that is the difference from :meth:`_prepare_member`.
        ``_prepare_member`` is the PRE-SPEND path: it may park a row whose
        route no longer matches, settle one from reuse, or refuse one at the
        permission gate.  Every one of those is wrong AFTER the provider has
        answered and been paid -- parking would strand the handle, and
        settling from reuse would throw away an answer already bought -- so
        the collect path re-derives only what it needs to read the reply and
        changes nothing.
        """
        job = self.store.get_job(call["job_id"])
        roster = self._roster_for(job)
        role = str(call["role"])
        query = self._query_for(job)
        context = self._context_for(role, call, query, roster)
        seat = None
        try:
            seat = self._seat_for(roster, role, str(call["seat_name"]))
        except ValueError:  # pragma: no cover - the roster held it at submit
            seat = None
        return query, role, query.answer_schema(role), context, seat

    def _requeue_deferred(
        self,
        rows: Sequence[Mapping[str, Any]],
        endpoint: str,
        error: Optional[Any],
        summary: Dict[str, Any],
        detail: Optional[str] = None,
    ) -> None:
        """Put *rows* back to ``submitted``, or fail them if time is up.

        THE DEADLINE IS WHAT MAKES THIS SAFE.  Without it a provider that
        never finishes would leave every row ``submitted`` for ever: not
        ``pending``, so nothing re-queues it, and not settled, so the item
        never decides and the job never reaches ``done``.  The row would sit
        in a state no report counts and no retry reaches.  Past the deadline
        the rows are failed terminally instead, with the age in the message.
        """
        timing = self.deferred_endpoints.get(endpoint) or {
            "poll": DEFAULT_DEFERRED_POLL_INTERVAL_S,
            "deadline": DEFAULT_DEFERRED_DEADLINE_S,
        }
        now = _utcnow()
        for row in rows:
            submitted_at = row.get("deferred_submitted_at")
            age = (
                (now - submitted_at).total_seconds()
                if isinstance(submitted_at, datetime)
                else None
            )
            if age is not None and age >= timing["deadline"]:
                self._fail_deferred(
                    [row],
                    CouncilError(
                        kind="timeout",
                        message=(
                            f"deferred batch {row.get('deferred_handle')} has not "
                            f"finished {age / 3600.0:.1f}h after submission, past this "
                            f"endpoint's deadline of {timing['deadline'] / 3600.0:.1f}h; "
                            "failing the call rather than polling on indefinitely"
                        ),
                    ),
                    summary,
                )
                continue
            try:
                with self.store.transaction():
                    if error is not None:
                        # Recorded on the row so ``job_status`` and anyone
                        # reading the store can see WHY a batch is still out.
                        self.store.note_call_error(
                            row["call_id"], _as_error_dict(error)
                        )
                    self.store.release_call(
                        row["call_id"],
                        row.get("claim_token"),
                        now + timedelta(seconds=timing["poll"]),
                        increment_attempt=False,
                        to_status=DEFERRED_CALL_STATUS,
                    )
            except StaleClaim:  # pragma: no cover - another worker took the poll
                continue
            summary["released"] += 1
        if detail:
            logger.debug(
                "council worker %s: deferred batch still running (%s)",
                self.worker_id,
                detail,
            )

    def _fail_deferred(
        self,
        rows: Sequence[Mapping[str, Any]],
        error: Any,
        summary: Dict[str, Any],
    ) -> None:
        """Fail every row of *rows* terminally, and say so once in the log.

        ``_fail_call`` is used rather than a direct ``complete_call`` so a
        deferred failure writes the same attempt row, the same ``calls.error``
        and the same item advance as any other terminal failure -- the
        difference between a batch that died and a model that answered badly
        should be in the MESSAGE, not in how completely the store records it.
        """
        logger.warning(
            "council worker %s: failing %d deferred call(s) terminally: %s",
            self.worker_id,
            len(rows),
            getattr(error, "message", error),
        )
        now = _utcnow()
        for row in rows:
            try:
                self._fail_call(row, row.get("claim_token"), error, now, now, None)
            except StaleClaim:  # pragma: no cover - lost the claim mid-settle
                continue
            summary["finished"] += 1

    def _park_deferred(
        self, rows: Sequence[Mapping[str, Any]], error: Any, summary: Dict[str, Any]
    ) -> None:
        """Hand *rows* back unspent for a configuration fault.

        Used when the endpoint cannot be reached as a deferred endpoint at
        all -- no api type, or one that cannot defer.  ``_park`` with
        ``configuration_mismatch`` is what ``execute`` does for every other
        "this worker's config cannot run this call", and it charges no
        attempt, so a misconfiguration costs the call nothing and shows up as
        a blocker rather than as a burnt retry budget.
        """
        for row in rows:
            self._park(row, row.get("claim_token"), error, wait_s=self.mismatch_wait_s)
            summary["released"] += 1

    def _deferred_api(self, endpoint: str) -> Tuple[Optional[Any], Optional[Any]]:
        """``(api, None)`` if *endpoint* can defer, else ``(None, refusal)``.

        The config loader refuses ``deferred: true`` on a kind that cannot
        defer (``config._require_deferrable_kind``), so in a loaded
        configuration this never fires.  It is the backstop for the OTHER
        way a worker is configured -- a plain mapping, which the engine
        accepts and which never passes through that loader -- and for an
        injected test api type.
        """
        from ...llm import get_api, missing_deferred_members
        from ...llm.protocol import supports_deferred as api_supports_deferred

        mapping = self.endpoint_mapping(endpoint)
        api = self.backends.get(endpoint)
        if api is None:
            try:
                api = get_api(str(mapping.get("kind") or ""), mapping)
            except Exception as exc:  # noqa: BLE001 - reported, never raised
                return None, CouncilError(
                    kind=CONFIGURATION_MISMATCH,
                    message=(
                        f"endpoint {endpoint!r} is marked deferred but its api type "
                        f"could not be resolved: {type(exc).__name__}: {exc}"
                    ),
                )
        if api_supports_deferred(api):
            return api, None
        missing = missing_deferred_members(api)
        return None, CouncilError(
            kind=CONFIGURATION_MISMATCH,
            message=(
                f"endpoint {endpoint!r} is marked deferred but its api type "
                f"{mapping.get('kind')!r} cannot defer ("
                + (f"missing {', '.join(missing)}" if missing else "supports_deferred is false")
                + "); the call is handed back unspent"
            ),
        )

    # -- deferred: submitting ----------------------------------------------

    async def _submit_deferred_due(
        self, job_id: Optional[str], summary: Dict[str, Any]
    ) -> None:
        """Claim due pending calls on deferred endpoints and submit them."""
        rows = self._claim_deferred("pending", self.deferred_submit_size, job_id)
        if not rows:
            return
        summary["claimed"] += len(rows)
        for group in self._group_deferred(rows):
            await self._submit_group(group, summary)

    def _group_deferred(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> List[List[Dict[str, Any]]]:
        """Bucket *rows* into submissions by ``(endpoint, served_model)``.

        THOSE TWO FIELDS AND NOTHING ELSE, because that is the provider's
        actual constraint: Google derives ONE model from the input file (the
        created batch's ``metadata.model``), so a file mixing two served
        models is not a thing that can be submitted.  Grouping more finely --
        by seat, say, as ``_group_claimed`` does -- would send several small
        batches where one would do, for no provider reason; grouping less
        finely would send an invalid file.

        Rows that share a bucket may still differ in role, item and prompt:
        each is its own complete request inside the file, which is exactly
        what makes a deferred submission unlike a synchronous batched one.
        """
        buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        order: List[Tuple[str, str]] = []
        for row in rows:
            key = (str(row["endpoint"]), str(row.get("served_model") or ""))
            if key not in buckets:
                buckets[key] = []
                order.append(key)
            buckets[key].append(dict(row))
        groups: List[List[Dict[str, Any]]] = []
        for key in order:
            bucket = buckets[key]
            size = max(1, self.deferred_submit_size)
            for start in range(0, len(bucket), size):
                groups.append(bucket[start : start + size])
        return groups

    async def _submit_group(
        self, rows: List[Dict[str, Any]], summary: Dict[str, Any]
    ) -> None:
        """Submit one group of claimed rows to the provider's deferred queue."""
        already = [row for row in rows if row.get("deferred_handle")]
        if already:
            # THE DOUBLE-CHARGE GUARD.  These rows were claimed as
            # ``pending`` but already carry a handle, which has exactly one
            # cause: ``reclaim_stale`` returned a dead worker's POLL claim to
            # ``pending``, keeping every other column.  Re-submitting would
            # buy the same answers again and overwrite the handle that is
            # holding the first batch, making the paid-for results
            # unreachable.  They go back to ``submitted`` to be polled.
            endpoint = str(already[0]["endpoint"])
            logger.warning(
                "council worker %s: %d claimed pending call(s) already carry a "
                "deferred handle (a worker died mid-poll); returning them to %s "
                "rather than submitting again",
                self.worker_id,
                len(already),
                DEFERRED_CALL_STATUS,
            )
            self._requeue_deferred(already, endpoint, None, summary)
            rows = [row for row in rows if not row.get("deferred_handle")]
            if not rows:
                return

        endpoint = str(rows[0]["endpoint"])
        api, refusal = self._deferred_api(endpoint)
        if api is None:
            self._park_deferred(rows, refusal, summary)
            return

        members: List[_BatchMember] = []
        for row in rows:
            member = await self._prepare_member(row)
            if member is not None:
                members.append(member)
        if not members:
            # Every row was parked, reused or refused by the pre-spend checks.
            # Nothing to submit, and nothing is owed: each of those paths
            # settled or handed back its own row.
            return

        items = [
            DeferredItem(
                custom_id=str(member.call["call_id"]),
                request=LLMRequest(
                    model=member.seat.model,
                    system=member.system,
                    user=member.user,
                    json_schema=dict(member.schema or {}),
                    max_output_tokens=member.seat.max_output_tokens,
                    temperature=member.seat.temperature,
                    params=dict(member.seat.extra or {}),
                    timeout_s=member.seat.timeout_s,
                    trace_id=f"deferred|{member.role}|{member.seat.seat_name}",
                ),
            )
            for member in members
        ]

        async with self._slot(endpoint):
            submission = await api.submit_deferred(items)

        if not submission.ok or not submission.handle:
            error = submission.error or CouncilError(
                kind="transport",
                message="the deferred submission failed with no error reported",
            )
            if error.kind in HALTING_KINDS:
                # An auth or quota refusal of the SUBMISSION is a fact about
                # the endpoint, not about these calls: every other submission
                # would be refused identically, so the endpoint halts and the
                # rows are handed back unspent.
                for member in members:
                    self._halt_endpoint(member.call, member.token, error)
                    summary["released"] += 1
                return
            self._park_deferred([m.call for m in members], error, summary)
            return

        now = _utcnow()
        timing = self.deferred_endpoints.get(endpoint) or {
            "poll": DEFAULT_DEFERRED_POLL_INTERVAL_S
        }
        first_poll = now + timedelta(seconds=timing["poll"])
        recorded = 0
        for member in members:
            try:
                self.store.submit_deferred(
                    member.call["call_id"],
                    member.token,
                    submission.handle,
                    submitted_at=now,
                    not_before=first_poll,
                )
            except StaleClaim:  # pragma: no cover - lost the claim mid-submit
                continue
            recorded += 1
        logger.info(
            "council worker %s: deferred %d/%d call(s) to %s as %s, first poll in %.0fs",
            self.worker_id,
            recorded,
            len(members),
            endpoint,
            submission.handle,
            timing["poll"],
        )

    # -- running one call -------------------------------------------------

    async def execute(self, call: Mapping[str, Any]) -> str:
        """Run one CLAIMED call and settle, release or discard it.

        Returns the outcome: ``ok``, ``reused``, ``stale``, one of the
        ``CouncilError`` kinds, or ``configuration_mismatch``.  Never raises
        for a call failure -- a backend does not, and neither does this.
        """
        call = dict(call)
        token = call.get("claim_token")
        job = self.store.get_job(call["job_id"])
        roster = self._roster_for(job)
        role = str(call["role"])
        seat = self._seat_for(roster, role, str(call["seat_name"]))

        # 1. Is this call still OUR call?  A route fingerprint that no longer
        #    matches means the config changed under a queued call: running it
        #    would attribute an answer from one route to another.
        expected_route = self._route_fingerprint(seat)
        if call.get("route_fingerprint") and call["route_fingerprint"] != expected_route:
            return self._park(
                call,
                token,
                CouncilError(
                    kind=CONFIGURATION_MISMATCH,
                    message=(
                        f"call was created for route {call['route_fingerprint'][:12]}... "
                        f"but this worker's config for endpoint {call['endpoint']!r} "
                        f"now routes seat {seat.seat_name!r} to {expected_route[:12]}..."
                    ),
                ),
                wait_s=self.mismatch_wait_s,
            )

        if str(call["endpoint"]) not in self.backends:
            # pragma: no cover - claim_calls filters these out
            raise ValueError(
                f"this worker does not serve endpoint {call['endpoint']!r}; it "
                f"serves {sorted(self.backends)}"
            )

        # Only now is the query type needed.  A worker whose route no longer
        # matches parks the call above without it, which is what lets a
        # misconfigured machine hand work back rather than fail on a query
        # type it was never going to render.
        query = self._query_for(job)
        item = self._item_for(call["job_id"], call["item_id"])
        task = self._task_for(item)

        # 2. Has anybody, anywhere, already answered this exact question?
        hash_key = str(call.get("prompt_hash") or "")
        if hash_key:
            reusable = self.store.find_reusable(hash_key)
            if reusable is not None and reusable["call_id"] != call["call_id"]:
                return self._settle_reused(
                    call, token, reusable, query=query, roster=roster, role=role
                )

        # 3. Is an identical question in flight right now, in this worker?
        leader = False
        future = self._single_flight.get(hash_key) if hash_key else None
        if future is not None:
            source = await asyncio.shield(future)
            if source is not None:
                return self._settle_reused(
                    call, token, source, query=query, roster=roster, role=role
                )
            # The leader failed; ask for ourselves rather than inherit it.
        elif hash_key:
            future = asyncio.get_running_loop().create_future()
            self._single_flight[hash_key] = future
            leader = True

        try:
            outcome = await self._invoke(
                call, token, query, roster, seat, task, role, job
            )
        except BaseException:
            if leader:
                self._resolve_leader(hash_key, future, None)
            raise
        if leader:
            self._resolve_leader(
                hash_key,
                future,
                self._reusable_self(call) if outcome == "ok" else None,
            )
        return outcome

    def _resolve_leader(
        self, hash_key: str, future: Any, source: Optional[Mapping[str, Any]]
    ) -> None:
        """Hand the single-flight followers the leader's answer (or nothing)."""
        self._single_flight.pop(hash_key, None)
        if future is not None and not future.done():
            future.set_result(source)

    def _reusable_self(self, call: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Re-read the call we just completed, as a reuse source."""
        rows = self.store.get_calls(call["job_id"], call["item_id"])
        for row in rows:
            if row["call_id"] == call["call_id"] and row["status"] == "ok":
                return row
        return None

    async def _invoke(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        query: Any,
        roster: Roster,
        seat: SeatSpec,
        task: CouncilTask,
        role: str,
        job: Mapping[str, Any],
    ) -> str:
        """Render, call the model through the wrapper, and route the outcome.

        This is the ONLY place in the council that spends a token, and the
        only place that calls :attr:`_acomplete`.  The call is one attempt:
        everything that might lead to a second one -- the backoff, the halt,
        the budget, the model-unavailable park -- happens after it returns,
        from the taxonomy on the result.

        :meth:`_permission_gate` runs FIRST, before the prompts are even
        rendered: whether this call may be made at all is decided from its own
        job's options, and nothing about rendering changes that answer.
        """
        gate = await self._permission_gate(call, token, seat, job)
        if gate is not None:
            return gate
        context = self._context_for(role, call, query, roster)
        system, user = query.render(role, task, context)
        schema = query.answer_schema(role)
        trace_id = f"{call['item_id']}|{role}|{seat.seat_name}"
        endpoint = str(call["endpoint"])
        mapping = self.endpoint_mapping(endpoint)
        api_type = str(mapping.get("kind") or seat.endpoint_kind or "")

        request: Any = LLMRequest(
            model=seat.model,
            system=system,
            user=user,
            json_schema=dict(schema or {}),
            max_output_tokens=seat.max_output_tokens,
            temperature=seat.temperature,
            params=dict(seat.extra or {}),
            timeout_s=seat.timeout_s,
            trace_id=trace_id,
        )
        if self.backends.get(endpoint) is not None:
            # An explicitly injected api type is handed the council's own
            # CompletionRequest instead.  It carries the SEAT and the ROLE,
            # which an LLMRequest deliberately does not (the wrapper is
            # domain-neutral), and the api types a caller injects are the ones
            # that may read them -- every scripted fake in these suites keys
            # its answer on (role, seat_name).  The two records are
            # interchangeable to anything that only reads the request:
            # llm.types.as_llm_request converts one to the other.
            request = CompletionRequest(
                seat=seat,
                role=role,
                system=system,
                user=user,
                json_schema=schema,
                trace_id=trace_id,
                deadline_s=seat.timeout_s,
            )

        # SERVICE-TIME INSTRUMENTATION.  ``queued_at`` is stamped the instant
        # this call is ready to enter the endpoint's (possibly account-
        # shared) concurrency slot; ``started`` only AFTER the slot is
        # actually acquired.  Stamping ``started`` before the slot (as this
        # used to) conflates queue-wait with service time -- measured to
        # disagree by 65x between an honest uncontended reading and a
        # store median taken under real contention.  With the split:
        # service time is ``finished - started`` and queue wait is
        # ``started - queued_at``.
        queued_at = _utcnow()
        async with self._slot(endpoint):
            started = _utcnow()
            result = await self._acomplete(
                request, api_type=api_type, endpoint=mapping
            )
        finished = _utcnow()

        if result.ok:
            if result.truncated:
                return self._fail_call(
                    call,
                    token,
                    CouncilError(
                        kind="invalid_output",
                        message=(
                            "the reply was truncated at the token ceiling "
                            f"({seat.max_output_tokens}); a cut-off answer is not a vote"
                        ),
                    ),
                    started,
                    finished,
                    result,
                    queued_at=queued_at,
                )
            # Two measured reply defects are repaired BEFORE the gate (see
            # engine/normalise.py).  The context is the one already built for
            # the prompt, so the flag a meta reply omitted is derived from
            # exactly the vote table and critic audit that meta was shown.
            parsed, repairs = normalise(role, result.parsed, schema, context)
            complaint = _validate_answer(parsed, schema)
            if complaint is not None:
                return self._fail_call(
                    call,
                    token,
                    CouncilError(kind="invalid_output", message=complaint),
                    started,
                    finished,
                    result,
                    queued_at=queued_at,
                )
            return self._settle_ok(
                call, token, result, started, finished, parsed, repairs,
                queued_at=queued_at,
            )

        error = result.error or CouncilError(
            kind="transport", message="the backend reported failure with no error"
        )
        if error.kind in HALTING_KINDS:
            return self._halt_endpoint(call, token, error)
        if getattr(error, "rate_limited", False):
            # A RATE LIMIT IS NOT ONLY A RETRY.  A 429 arrives as a
            # ``transport`` error, which is retryable, and one of them should
            # be retried; a sustained run of them must halt instead (see
            # :meth:`_note_rate_limit`).  Checked before the retryable branch
            # for that reason.
            sustained = self._note_rate_limit(endpoint)
            if sustained is not None:
                return self._halt_endpoint(call, token, sustained)
        if error.kind == "model_unavailable":
            return self._park(call, token, error, wait_s=self.model_wait_s)
        if error.kind in RETRYABLE_KINDS:
            failures = int(call.get("attempt_count") or 0) + 1
            if failures < self.max_attempts:
                return self._retry_later(
                    call, token, error, failures, started, finished, result,
                    queued_at=queued_at,
                )
        return self._fail_call(
            call, token, error, started, finished, result, queued_at=queued_at
        )

    # -- the per-call permission gate -------------------------------------

    @staticmethod
    def job_permissions(job: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """What the JOB was submitted with.  The only authority on its calls.

        Read from ``jobs.options`` every time, for every call, because the
        permission belongs to the job and to nothing else (review round 3):
        a flag on this worker, or on a cached client, would let a job
        submitted with ``--allow-unverified`` admit the unknown calls of a
        job submitted without it -- a worker serves whatever is due in the
        queue, and the two jobs can be in flight at the same moment.
        """
        options = dict((job or {}).get("options") or {})
        return {
            "allow_unverified": bool(options.get("allow_unverified")),
            "allow_unavailable": bool(options.get("allow_unavailable")),
            "unservable_endpoints": dict(options.get("unservable_endpoints") or {}),
        }

    async def _permission_gate(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        seat: SeatSpec,
        job: Mapping[str, Any],
    ) -> Optional[str]:
        """May this call be made?  Returns an outcome if it settled it, else None.

        Three rules, all decided from the call's OWN job (see
        :meth:`job_permissions`):

        * An endpoint the job was told was **unservable** and still is: the
          call WAITS.  ``allow_unavailable`` let the job be created; it never
          made the endpoint reachable, and spending against it would only
          produce a transport failure.  Re-checked rather than taken on trust
          from the options, so a job queued while a gateway was down finishes
          once it is back.
        * A **refused** billing preflight: refused, always, and the endpoint
          is halted.  ``allow_unverified`` cannot reach this case -- "I know
          this bills the wrong way" is not "I could not tell".
        * An **unknown** billing state: admitted only if THIS job carries
          ``allow_unverified``.  Refused WITHOUT halting the endpoint,
          because the refusal is a fact about one job's permission and
          halting would stop another job that does have it.
        """
        permissions = self.job_permissions(job)
        endpoint = str(call["endpoint"])

        if endpoint in permissions["unservable_endpoints"]:
            state = await self._endpoint_state(endpoint, seat)
            if state["state"] == "unavailable":
                return self._park(
                    call,
                    token,
                    CouncilError(
                        kind="model_unavailable",
                        message=(
                            f"endpoint {endpoint!r} is unavailable on this machine, "
                            f"as it was when this job was submitted with "
                            f"allow_unavailable: {state['detail'] or 'no detail'}"
                        ),
                        retryable=True,
                    ),
                    wait_s=self.model_wait_s,
                )

        report = await self._billing_state(endpoint, seat)
        state = str(report.get("state") or "unknown")
        if state == "ready":
            return None
        detail = str(report.get("detail") or "no detail")
        if state == "refused":
            return self._halt_endpoint(
                call,
                token,
                BillingGuardRefused(
                    f"endpoint {endpoint!r} refused the billing preflight: {detail}"
                ).to_error(),
            )
        if permissions["allow_unverified"]:
            return None
        now = _utcnow()
        return self._fail_call(
            call,
            token,
            CouncilError(
                kind="billing_guard",
                message=(
                    f"endpoint {endpoint!r} could not confirm how it bills "
                    f"({state}: {detail}), and job {call['job_id']} was not "
                    "submitted with allow_unverified. Re-submit it with "
                    "allow_unverified=True (or `--allow-unverified`) to spend "
                    "against it."
                ),
                # NOT halting: another job in this store may legitimately
                # carry the permission this one does not, and a halt is the
                # whole endpoint's.
                halts_endpoint=False,
            ),
            now,
            now,
        )

    async def _billing_state(self, endpoint: str, seat: SeatSpec) -> Dict[str, Any]:
        """The endpoint's offline preflight report.  Free, and cached.

        Cached per endpoint for this worker's life: it is a fact about this
        machine's configuration files, not about a job, and re-reading four
        files per call in a 20k-item batch would be pure syscall overhead.
        Caching it is safe because it is only ever used to decide whether an
        UNKNOWN state is admitted -- the CLI api types re-run their own gate
        whenever one of the files it read changes, so a ``refused`` that
        appears mid-batch is still caught by the call itself.

        An api type with no ``preflight`` reports ``ready`` (through
        ``llm.preflight_api``): there is nothing about it that could refuse.
        An endpoint this worker cannot build an api type for also reports
        ``ready`` -- it will never be claimed for, and inventing a refusal
        here would be a verdict on a call that cannot happen.
        """
        cached = self._billing_states.get(endpoint)
        if cached is not None:
            return cached
        api = self._api_for(seat)
        report = (
            {"state": "ready", "detail": "no api type to ask", "reasons": []}
            if api is None
            else dict(await llm_preflight_api(api))
        )
        self._billing_states[endpoint] = report
        return report

    async def _endpoint_state(self, endpoint: str, seat: SeatSpec) -> Dict[str, Any]:
        """Is *endpoint* servable from this machine, for *seat*'s model?

        The same free check ``kbu council doctor`` and ``submit`` run
        (:mod:`..servable`), so "unavailable" means one thing in the council
        and not three.  Cached per endpoint for the worker's life, which makes
        a recovered endpoint picked up by the NEXT ``run`` rather than
        mid-sweep -- the alternative is a ``/models`` GET per parked call.
        """
        cached = self._endpoint_states.get(endpoint)
        if cached is not None:
            return cached
        from ..servable import probe_endpoint, seat_state

        probe = await probe_endpoint(endpoint, seat.endpoint_kind, self._api_for(seat))
        state = seat_state("", seat, probe, allow_unverified=True)
        self._endpoint_states[endpoint] = state
        return state

    @asynccontextmanager
    async def _slot(self, endpoint: str) -> AsyncIterator[None]:
        """Pace, then hold the endpoint's account-shared concurrency slot.

        THE ONE CHOKEPOINT EVERY DISPATCH PASSES THROUGH, which is why the
        account's request pacer lives here: :meth:`_invoke` and
        :meth:`_invoke_batch` each hold this exactly once per BACKEND
        INVOCATION, so one token is taken per request whether that request
        carries one item or twenty.  A pacer inside the api type could not do
        that -- the api types are per-ENDPOINT objects cached by the wrapper,
        so two aliases of one subscription would be two buckets, which is
        precisely the wrong granularity for a limit the provider enforces
        account-wide; and the wrapper is shared with non-council callers that
        have no account model at all.

        The token is taken BEFORE the semaphore, so a paced dispatch does not
        sit on a parallel slot it cannot use.  Either order records the wait
        as QUEUE WAIT rather than service time (``queued_at`` is stamped by
        the caller before entering here and ``started`` only after), which is
        the property that let the issue-84 claim-cost regression be
        identified at all: inflated service time with queue wait at 0.00.
        """
        limit = self._limit_by_endpoint.get(endpoint)
        if limit is None:  # pragma: no cover - endpoints come from backends
            yield
            return
        if limit.pacer is not None:
            await limit.pacer.acquire()
        async with limit.semaphore():
            yield

    def pacer_report(self) -> List[Dict[str, Any]]:
        """What each account's request pacer has done, newest state.

        Empty when no endpoint this worker serves declares a
        ``max_requests_per_minute``.  Exists so an operator reading a long
        run can tell "the pacer is holding dispatch back" apart from "the
        gateway is slow", which are the same symptom from outside.
        """
        return [
            limit.pacer.report()
            for _account, limit in sorted(self._limits.items())
            if limit.pacer is not None
        ]

    def _note_rate_limit(self, endpoint: str) -> Optional[CouncilError]:
        """Record a rate-limit response; return a HALT once it is SUSTAINED.

        A single 429 is a normal, expected consequence of pacing against a
        windowed limit with other consumers on the account, and it is
        retried.  :data:`RATE_LIMIT_HALT_AFTER` of them inside
        :data:`RATE_LIMIT_WINDOW_S` is not: it says the account's real
        available rate is below what this worker is configured for, and
        retrying into that spends the same per-minute budget the refusals are
        already competing for.  The first pilot reached 1,925 transport
        attempts for 500 items and errored 427 of them doing exactly that.

        Counted PER ACCOUNT, because that is the scope the gateway refuses
        at; halting is per endpoint, because that is the scope the store's
        halt has.
        """
        limit = self._limit_by_endpoint.get(endpoint)
        if limit is None:  # pragma: no cover - endpoints come from backends
            return None
        now = time.monotonic()
        limit.rate_limited_at = [
            at for at in limit.rate_limited_at if now - at <= RATE_LIMIT_WINDOW_S
        ]
        limit.rate_limited_at.append(now)
        if len(limit.rate_limited_at) < RATE_LIMIT_HALT_AFTER:
            return None
        paced = (
            f"{limit.pacer.requests_per_minute:g} req/min"
            if limit.pacer is not None
            else "no configured per-minute limit"
        )
        return CouncilError(
            kind="quota_exhausted",
            message=(
                f"account {limit.key!r} returned {len(limit.rate_limited_at)} "
                f"rate-limit responses within {RATE_LIMIT_WINDOW_S:g}s while "
                f"paced at {paced}. A SUSTAINED rate limit is a halt, not a "
                "retry: the pacer cannot see other consumers on this account, "
                "so retrying spends the same per-minute budget the refusals "
                "are competing for. Lower max_requests_per_minute (or the "
                "queue's share of it) and `kbu council endpoints reset-halt`."
            ),
            halts_endpoint=True,
        )

    # -- outcomes ---------------------------------------------------------

    def _settle_ok(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        result: Any,
        started: datetime,
        finished: datetime,
        parsed: Optional[Any] = None,
        repairs: Optional[Sequence[Mapping[str, Any]]] = None,
        *,
        queued_at: Optional[datetime] = None,
    ) -> str:
        """Record a good answer, its tokens, its budget and its consequence.

        *parsed* is the answer AFTER :func:`~.normalise.normalise` and
        *repairs* is what it changed.  The repaired answer is what gets
        stored, because it is the answer the council read; ``reply_text``
        keeps the model's untouched original, and *repairs* records every
        difference between the two.
        """
        usage = dict(result.usage) if result.usage is not None else None
        endpoint = str(call["endpoint"])
        if usage is not None:
            # A fresh SINGLETON observation for the batching running mean
            # (see :meth:`_per_item_output`) -- purely additive bookkeeping,
            # read by nothing when batch_size <= 1.  This is what lets a
            # batched queue bootstrap its own per-item estimate from ordinary
            # single-call traffic ("fresh singleton observations") rather
            # than being permanently stuck forcing singles for lack of one.
            # Never reached for a REUSED answer: that settles through
            # :meth:`_settle_reused`, not here.
            self._record_output_sample(
                str(call["seat_name"]),
                str(call["role"]),
                str(call.get("served_model") or ""),
                1,
                int(usage.get("completion_tokens") or 0),
            )
        try:
            with self.store.transaction():
                self.store.complete_call(
                    call["call_id"],
                    token,
                    "ok",
                    reply_text=result.text,
                    reply_parsed=parsed if parsed is not None else result.parsed,
                    fresh_usage=usage,
                    error=None,
                    normalised=list(repairs or ()) or None,
                )
                self._record_attempt(
                    call, started, finished, "ok", usage, queued_at=queued_at
                )
                spent = _token_total(usage)
                if spent:
                    self.store.add_tokens(endpoint, spent)
                self._enforce_budget(endpoint, usage)
                self.advance(call["job_id"], call["item_id"])
        except StaleClaim:
            return "stale"
        return "ok"

    def _settle_reused(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        source: Mapping[str, Any],
        *,
        query: Any,
        roster: Roster,
        role: str,
    ) -> str:
        """Settle a call from somebody else's identical, already-paid answer.

        ``normalise`` is re-applied to the reused reply, so a reused answer
        is repaired identically to a fresh one.  It is not merely copied,
        because a reuse source may predate normalisation -- a row written by
        an earlier build holds the raw reply, and inheriting it would give
        this call an answer its own schema would have refused.  Re-applying
        is safe either way: ``normalise`` is idempotent, so a source that has
        already been through it is repaired by nothing and reports nothing,
        and the source's OWN record is then carried across so that both calls
        say the same thing about the same answer.
        """
        started = _utcnow()
        parsed = source.get("reply_parsed")
        repairs: List[Mapping[str, Any]] = []
        if isinstance(parsed, Mapping):
            parsed, repairs = normalise(
                role,
                dict(parsed),
                query.answer_schema(role),
                self._context_for(role, call, query, roster),
            )
        if not repairs:
            repairs = [dict(entry) for entry in (source.get("normalised") or ())]
        try:
            with self.store.transaction():
                self.store.complete_call(
                    call["call_id"],
                    token,
                    "ok",
                    reply_text=source.get("reply_text"),
                    reply_parsed=parsed,
                    fresh_usage=dict(ZERO_USAGE),
                    error=None,
                    reused_from=source["call_id"],
                    normalised=list(repairs) or None,
                )
                self._record_attempt(
                    call, started, _utcnow(), "reused", dict(ZERO_USAGE)
                )
                self.advance(call["job_id"], call["item_id"])
        except StaleClaim:
            return "stale"
        return "reused"

    def _fail_call(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        error: CouncilError,
        started: datetime,
        finished: datetime,
        result: Any = None,
        *,
        queued_at: Optional[datetime] = None,
    ) -> str:
        """Settle a call as failed: the seat errors and the item will too.

        The failed reply goes on the ATTEMPT as well as on the call row.  On
        this path the two happen to agree, but they are not the same fact:
        ``calls.reply_text`` is overwritten by whatever finally settles the
        call, so only ``attempts.reply_text`` survives a later retry (see
        :meth:`_retry_later`, where the call row's copy is not written at
        all).
        """
        try:
            with self.store.transaction():
                self.store.complete_call(
                    call["call_id"],
                    token,
                    "error",
                    reply_text=getattr(result, "text", None),
                    error=error.model_dump(),
                )
                self._record_attempt(
                    call,
                    started,
                    finished,
                    error.kind,
                    None,
                    queued_at=queued_at,
                    reply_text=getattr(result, "text", None),
                )
                self.advance(call["job_id"], call["item_id"])
        except StaleClaim:
            return "stale"
        return error.kind

    def _retry_later(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        error: CouncilError,
        failures: int,
        started: datetime,
        finished: datetime,
        result: Any = None,
        *,
        queued_at: Optional[datetime] = None,
    ) -> str:
        """Put a transiently-failed call back with a jittered backoff.

        This is the path KBUtilLib#92 item 1 was written about: the released
        row keeps no reply of its own, so without ``attempts.reply_text`` the
        bad reply that caused the retry is gone the moment the retry answers
        -- and on the published run 105 of 113 retried items came back fine,
        which means the defect was in that lost reply.
        """
        delay = self._backoff(failures)
        try:
            with self.store.transaction():
                self.store.note_call_error(call["call_id"], error.model_dump())
                self._record_attempt(
                    call,
                    started,
                    finished,
                    error.kind,
                    None,
                    queued_at=queued_at,
                    reply_text=getattr(result, "text", None),
                )
                self.store.release_call(
                    call["call_id"],
                    token,
                    _utcnow() + timedelta(seconds=delay),
                    increment_attempt=True,
                )
        except StaleClaim:
            return "stale"
        return error.kind

    def _halt_endpoint(
        self, call: Mapping[str, Any], token: Optional[str], error: CouncilError
    ) -> str:
        """Stop using this endpoint for this user, and give the call back.

        The call is NOT failed and NOT charged an attempt: nothing is wrong
        with it, the place it was going is shut.  ``reset_halt`` plus another
        ``work()`` finishes the job without re-submitting anything.
        """
        return self._park(call, token, error, wait_s=None, halt=True)

    def _park(
        self,
        call: Mapping[str, Any],
        token: Optional[str],
        error: CouncilError,
        wait_s: Optional[float],
        halt: bool = False,
    ) -> str:
        """Release a call unspent, with its reason recorded on the row.

        One function for the three "not the call's fault" outcomes -- a halted
        endpoint, a model that is not loaded yet, and a route that no longer
        matches this worker's config.  ``calls.error`` is written in the SAME
        transaction as the release, because that column is where
        ``job_status`` reads the ``waiting_for_model`` and
        ``configuration_mismatch`` blockers from and a release alone would
        leave the job looking idle for no stated reason.

        No attempt row is written: ``attempts`` is keyed
        ``(call_id, attempt_no)`` and ``attempt_no`` comes from the call's
        ``attempt_count``, which these releases deliberately do not increment
        -- so there is no number to file one under.  The reason is on the call
        itself, which is what the operator and ``job_status`` read.
        """
        not_before = None if wait_s is None else _utcnow() + timedelta(seconds=wait_s)
        try:
            with self.store.transaction():
                if halt:
                    # The CAUSE travels on the error from where the HTTP
                    # response was in hand (see ``llm.halt_causes``); by here
                    # the response is long gone.  ``getattr`` rather than
                    # attribute access because a store or a test may hand in
                    # any error-shaped record, and a halt with no cause is
                    # correct and safe -- it reads as not resumable.
                    self.store.set_halt(
                        str(call["endpoint"]),
                        error.kind,
                        error.message,
                        cause=getattr(error, "halt_cause", None),
                    )
                self.store.note_call_error(call["call_id"], error.model_dump())
                self.store.release_call(
                    call["call_id"], token, not_before, increment_attempt=False
                )
        except StaleClaim:
            return "stale"
        return error.kind

    def _enforce_budget(self, endpoint: str, usage: Optional[Mapping[str, Any]]) -> None:
        """Halt a budgeted endpoint that has spent its budget, or cannot say.

        A soft threshold, checked AFTER the call: the council cannot know what
        a call will cost before it makes it, so the budget stops the next call
        rather than this one -- and the halt message carries the overshoot so
        the operator can see by how much.
        """
        budget = self.endpoint_config(endpoint).get("max_total_tokens")
        if not budget:
            return
        budget = int(budget)
        if usage is None:
            self.store.set_halt(
                endpoint,
                "budget_usage_unknown",
                f"endpoint has a {budget}-token budget but reported no usage for a "
                "completed call; an unmeasurable budget is unenforceable",
            )
            return
        spent = int(self.store.get_endpoint_state(endpoint)["epoch_tokens"])
        if spent >= budget:
            self.store.set_halt(
                endpoint,
                "budget_exhausted",
                f"spent {spent} of a {budget}-token budget "
                f"(overshoot {spent - budget}); reset_budget to continue",
            )

    def _record_attempt(
        self,
        call: Mapping[str, Any],
        started: datetime,
        finished: datetime,
        outcome_kind: str,
        usage: Optional[Mapping[str, Any]],
        *,
        queued_at: Optional[datetime] = None,
        reply_text: Optional[str] = None,
    ) -> None:
        """Record one try, plus -- when this attempt actually waited for a
        slot -- WHEN it started waiting.

        ``queued_at`` is ``None`` for anything that never went through
        :meth:`_slot` at all (a reused or single-flight-followed answer: see
        :meth:`_settle_reused`, which never calls this with one), which is
        exactly "nothing to say" for the ``attempts.queued_at`` column.

        ``reply_text`` is what the model sent on an attempt that produced no
        usable answer -- passed by :meth:`_fail_call` and
        :meth:`_retry_later`, the two outcomes that HAVE a failed result, and
        by nothing else: a successful or reused attempt's reply is already on
        the call row, so copying it here would store the same text twice.  An
        empty reply (a transport failure with no body) passes ``None``
        through and the column stays NULL.
        """
        extra: Dict[str, Any] = {}
        if queued_at is not None:
            extra["queued_at"] = queued_at
        if reply_text:
            extra["reply_text"] = reply_text
        try:
            self.store.record_attempt(
                call["call_id"],
                int(call.get("attempt_count") or 0) + 1,
                started,
                finished,
                outcome_kind,
                usage=dict(usage) if usage else None,
                worker_id=self.worker_id,
                **extra,
            )
        except TypeError:
            # A store built before `record_attempt` grew `queued_at` or
            # `reply_text` (or a test double standing in for one): fall back
            # rather than lose the attempt record over a column that is
            # instrumentation and provenance only.
            self.store.record_attempt(
                call["call_id"],
                int(call.get("attempt_count") or 0) + 1,
                started,
                finished,
                outcome_kind,
                usage=dict(usage) if usage else None,
                worker_id=self.worker_id,
            )

    def _backoff(self, failures: int) -> float:
        """The nth retry's delay, with +-25% jitter.

        Jitter matters even for one worker: N proposer seats on one endpoint
        fail together when that endpoint wobbles, and an un-jittered backoff
        would send all N back at the same instant.
        """
        base = self.retry_backoff_s[min(failures, len(self.retry_backoff_s)) - 1]
        spread = base * self.retry_jitter
        return max(0.0, base + self._rng.uniform(-spread, spread))

    # -- advancing an item ------------------------------------------------

    def advance(self, job_id: str, item_id: str) -> str:
        """Ask ``decide()`` what this item needs next, and do that.

        Called after every settled call, inside that call's transaction, so
        the reply, its attempt, its tokens and its consequence land together
        or not at all.

        Returns what was done: ``waiting``, ``need_critic``, ``need_meta``,
        ``verdict``, ``cancelled`` or ``settled``.
        """
        with self.store.transaction():
            job = self.store.get_job(job_id)
            if job is None or job["status"] == "cancelled":
                # A late reply to a cancelled job is still stored (it is paid
                # for, and reusable), but it creates nothing and settles
                # nothing.
                return "cancelled"
            item = self._item_for(job_id, item_id)
            if item is None or item["status"] in SETTLED_ITEM_STATUSES:
                return "settled"

            query = self._query_for(job)
            roster = self._roster_for(job)
            task = self._task_for(item)
            calls = [
                row
                for row in self.store.get_calls(job_id, item_id)
                if row.get("live", True)
            ]

            by_seat = {
                row["seat_name"]: row for row in calls if row["role"] == "proposer"
            }
            proposer_rows = [by_seat.get(seat.seat_name) for seat in roster.proposers]
            proposers = [
                SettledCall.from_call_row(row, query)
                if row is not None and row["status"] in ("ok", "error")
                else None
                for row in proposer_rows
            ]

            critic_digest = _upstream_digest(proposer_rows)
            critic_row = _live_call(
                calls, "critic", roster.critic.seat_name, critic_digest
            )
            critic_call = (
                SettledCall.from_call_row(critic_row, query)
                if critic_row is not None and critic_row["status"] in ("ok", "error")
                else None
            )
            meta_digest = _upstream_digest(list(proposer_rows) + [critic_row])
            meta_row = _live_call(calls, "meta", roster.meta.seat_name, meta_digest)
            meta_call = (
                SettledCall.from_call_row(meta_row, query)
                if meta_row is not None and meta_row["status"] in ("ok", "error")
                else None
            )

            what, verdict = decide(
                task, roster, query, proposers, critic_call, meta_call
            )
            if what == "waiting":
                return "waiting"
            if what == "need_critic":
                if critic_row is None:
                    ballots, votes, _errors, _usage = tally(
                        task, roster, proposers,
                        open_answer=bool(getattr(query, "open_answer", False)),
                    )
                    self.store.add_calls(
                        [
                            dict(
                                self._call_row(
                                    query,
                                    "critic",
                                    roster.critic,
                                    task,
                                    item,
                                    {"votes": votes, "ballots": ballots},
                                    upstream_digest=critic_digest,
                                ),
                                job_id=job_id,
                            )
                        ]
                    )
                return "need_critic"
            if what == "need_meta":
                if meta_row is None:
                    ballots, votes, _errors, _usage = tally(
                        task, roster, proposers,
                        open_answer=bool(getattr(query, "open_answer", False)),
                    )
                    self.store.add_calls(
                        [
                            dict(
                                self._call_row(
                                    query,
                                    "meta",
                                    roster.meta,
                                    task,
                                    item,
                                    {
                                        "votes": votes,
                                        "ballots": ballots,
                                        "critic": critic_call.parsed
                                        if critic_call is not None
                                        else None,
                                    },
                                    upstream_digest=meta_digest,
                                ),
                                job_id=job_id,
                            )
                        ]
                    )
                return "need_meta"

            self.store.settle_item(job_id, item_id, verdict.status, verdict)
            self._finish_job_if_done(job_id)
            return "verdict"

    def _finish_job_if_done(self, job_id: str) -> None:
        """Mark a job ``done`` once its last item is settled.

        Nothing in the store contract sets this status; the worker owns it and
        sets it inside the transaction that settled the final item, so a
        reader never sees "every item decided" and "still running" at once.
        ``only_if`` keeps it off a cancelled job.
        """
        items = self.store.get_items(job_id)
        if items and all(row["status"] in SETTLED_ITEM_STATUSES for row in items):
            self.store.set_job_status(
                job_id, "done", only_if=("queued", "running", "paused")
            )

    def _context_for(
        self, role: str, call: Mapping[str, Any], query: Any, roster: Roster
    ) -> Dict[str, Any]:
        """The council state a critic or meta prompt is rendered against.

        Rebuilt from the item's SETTLED calls rather than stored with the
        call: the prompt is not persisted anywhere, and rebuilding it from the
        same ``tally()`` the verdict uses is what makes the vote table a model
        was shown the vote table that was counted.
        """
        if role == "proposer":
            return {}
        calls = [
            row
            for row in self.store.get_calls(call["job_id"], call["item_id"])
            if row.get("live", True)
        ]
        item = self._item_for(call["job_id"], call["item_id"])
        task = self._task_for(item)
        by_seat = {row["seat_name"]: row for row in calls if row["role"] == "proposer"}
        proposers: List[Optional[SettledCall]] = []
        for seat in roster.proposers:
            row = by_seat.get(seat.seat_name)
            proposers.append(
                SettledCall.from_call_row(row, query)
                if row is not None and row["status"] in ("ok", "error")
                else None
            )
        ballots, votes, _errors, _usage = tally(
            task, roster, proposers,
            open_answer=bool(getattr(query, "open_answer", False)),
        )
        context: Dict[str, Any] = {"votes": votes, "ballots": ballots}
        if role == "meta":
            critic_row = _live_call(
                calls, "critic", roster.critic.seat_name, "", match_digest=False
            )
            context["critic"] = (
                SettledCall.from_call_row(critic_row, query).parsed
                if critic_row is not None and critic_row["status"] == "ok"
                else None
            )
        return context

    # -- lookups ----------------------------------------------------------

    def _query_for(self, job: Mapping[str, Any]) -> Any:
        """The query type a job was submitted against.

        Cached per ``(name, version)``, and otherwise read back out of the
        store through the registry -- which re-validates it, so a daemon on a
        machine that does not ship the renderer a shared job names refuses the
        job instead of rendering a different prompt.
        """
        key = (str(job["query_name"]), str(job["query_version"]))
        cached = self._queries.get(key)
        if cached is not None:
            return cached
        from ..queries import QueryRegistry

        query = QueryRegistry(self.store).get(key[0], key[1])
        self._queries[key] = query
        return query

    def _roster_for(self, job: Mapping[str, Any]) -> Roster:
        """The seating a job was submitted with, rebuilt from the job row."""
        cached = self._rosters.get(job["job_id"])
        if cached is not None:
            return cached
        raw = dict(job.get("roster") or {})
        roster = Roster(
            proposers=[SeatSpec(**seat) for seat in raw.get("proposers") or []],
            critic=SeatSpec(**raw["critic"]),
            meta=SeatSpec(**raw["meta"]),
            allow_meta_overlap=bool(raw.get("allow_meta_overlap")),
        )
        self._rosters[job["job_id"]] = roster
        return roster

    @staticmethod
    def _seat_for(roster: Roster, role: str, seat_name: str) -> SeatSpec:
        for seat_role, seat in roster.seats():
            if seat_role == role and seat.seat_name == seat_name:
                return seat
        raise ValueError(f"job roster has no {role} seat named {seat_name!r}")

    def _item_for(self, job_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        for row in self.store.get_items(job_id):
            if row["item_id"] == item_id:
                return row
        return None

    @staticmethod
    def _task_for(item: Mapping[str, Any]) -> CouncilTask:
        return CouncilTask(
            item_id=str(item["item_id"]),
            evidence=dict(item.get("evidence") or {}),
            menu=[MenuEntry(**entry) for entry in item.get("menu") or []],
        )


# ---------------------------------------------------------------------------
# Module helpers
# ---------------------------------------------------------------------------


def _upstream_digest(rows: Sequence[Optional[Mapping[str, Any]]]) -> str:
    """Identity of the answers a critic or meta call was created FROM.

    Stored on the downstream call so that a reply which arrives after its
    upstream changed -- a proposer reclaimed and re-answered, say -- can be
    told apart from one that is still current.  ``decide`` treats a
    non-matching call as missing, so the stale answer is ignored rather than
    counted against a vote table it never saw.
    """
    payload = [
        [
            str(row["call_id"]),
            row.get("reply_parsed"),
        ]
        for row in rows
        if row is not None
    ]
    return canonical_sha256(payload)


def _live_call(
    calls: Sequence[Mapping[str, Any]],
    role: str,
    seat_name: str,
    digest: str,
    match_digest: bool = True,
) -> Optional[Dict[str, Any]]:
    """The live call of *role*/*seat_name*, optionally matching *digest*."""
    for row in calls:
        if row["role"] != role or row["seat_name"] != seat_name:
            continue
        if match_digest and str(row.get("upstream_digest") or "") != digest:
            continue
        return dict(row)
    return None


def _token_total(usage: Optional[Mapping[str, Any]]) -> int:
    if not usage:
        return 0
    return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)


def _bisect_rows(
    rows: Sequence[Mapping[str, Any]]
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    """Split *rows* into two near-equal halves for bisection-on-failure.

    Ceiling split (``20 -> 10/10``, ``5 -> 3/2``, ``3 -> 2/1``, ``2 ->
    1/1``), which is the path the design's own worked example
    (``20->10->5->3->2->1``) walks.
    """
    mid = (len(rows) + 1) // 2
    return list(rows[:mid]), list(rows[mid:])


def _validate_answer(parsed: Any, schema: Mapping[str, Any]) -> Optional[str]:
    """Return a complaint about *parsed*, or ``None`` if it satisfies *schema*.

    Uses ``jsonschema`` when it is importable and falls back to a required-key
    and type check otherwise.  The fallback is deliberately weak and
    deliberately present: ``jsonschema`` is not a dependency of this package,
    and the alternative to a weak check is no check -- which would let a reply
    missing ``picked`` be counted as a vote for nothing.
    """
    if not isinstance(parsed, Mapping):
        return (
            f"the backend returned {type(parsed).__name__}, not a JSON object; "
            "there is no answer to count"
        )
    if not schema:
        return None
    try:
        import jsonschema
    except ImportError:  # pragma: no cover - jsonschema is usually installed
        jsonschema = None  # type: ignore[assignment]
    if jsonschema is not None:
        try:
            jsonschema.validate(instance=dict(parsed), schema=dict(schema))
        except jsonschema.ValidationError as exc:
            path = "/".join(str(part) for part in exc.absolute_path)
            where = f" at {path}" if path else ""
            return f"the reply does not satisfy the answer schema{where}: {exc.message}"
        except jsonschema.SchemaError as exc:  # pragma: no cover - a bad spec
            return f"the query type's answer schema is not valid JSON Schema: {exc.message}"
        return None
    for key in schema.get("required") or ():
        if key not in parsed:
            return f"the reply is missing the required key {key!r}"
    properties = schema.get("properties") or {}
    for key, declared in properties.items():
        if key not in parsed:
            continue
        expected = declared.get("type") if isinstance(declared, Mapping) else None
        if expected == "array" and not isinstance(parsed[key], (list, tuple)):
            return f"{key!r} is {type(parsed[key]).__name__}, expected an array"
        if expected == "boolean" and not isinstance(parsed[key], bool):
            return f"{key!r} is {type(parsed[key]).__name__}, expected a boolean"
        if expected == "string" and not isinstance(parsed[key], str):
            return f"{key!r} is {type(parsed[key]).__name__}, expected a string"
    return None


def _run_coroutine(coro: Any) -> Any:
    """Run *coro* on a loop this call owns, refusing to nest.

    Deliberately not ``asyncio.run``: that sets the thread's current event
    loop to ``None`` on the way out, which breaks other code in this
    repository that still calls ``asyncio.get_event_loop()``.  Owning a loop
    locally leaves the process-global asyncio state exactly as it was found.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        coro.close()
        raise RuntimeError(
            "this is the synchronous form and there is already an event loop "
            "running; await the async form (asubmit / aevaluate / work) instead"
        )
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------------------------------------------------------------------------
# One-shot convenience
# ---------------------------------------------------------------------------


async def aevaluate(
    task: CouncilTask,
    query: Any,
    roster: Roster,
    store: Any,
    backends: Any,
    *,
    user: str = "local",
    config: Any = None,
    worker_id: Optional[str] = None,
    allow_unverified: bool = False,
    label: str = "evaluate",
    **worker_kwargs: Any,
) -> CouncilVerdict:
    """Decide ONE item in the foreground, and return its verdict.

    Exactly a one-item job worked ``until_idle``: the same queue, the same
    reuse, the same budgets.  It is a convenience, not a second code path --
    which is what makes "a single evaluation" and "a 20k-item batch" behave
    identically.

    Raises:
        RuntimeError: the item did not reach a verdict (every remaining call
            is blocked); the message carries ``job_status``'s blockers.
    """
    worker = CouncilWorker(
        store,
        config,
        backends,
        user,
        worker_id,
        allow_unverified=allow_unverified,
        **worker_kwargs,
    )
    job_id = await worker.asubmit(query, [task], roster, label=label)
    summary = await worker.work(job_id=job_id, until_idle=True)
    rows = store.results(job_id, include_pending=True)
    for row in rows:
        if row["item_id"] == task.item_id and row.get("verdict"):
            return CouncilVerdict.model_validate(row["verdict"])
    raise RuntimeError(
        f"item {task.item_id!r} of job {job_id} reached no verdict; "
        f"blockers: {summary['blockers']}"
    )


def evaluate(
    task: CouncilTask,
    query: Any,
    roster: Roster,
    store: Any,
    backends: Any,
    **kwargs: Any,
) -> CouncilVerdict:
    """Decide one item in the foreground.  The synchronous :func:`aevaluate`."""
    return _run_coroutine(aevaluate(task, query, roster, store, backends, **kwargs))
