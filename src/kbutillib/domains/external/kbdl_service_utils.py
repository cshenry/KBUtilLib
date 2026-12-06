"""Client for the KBDL job-running service (``kbdl_service``).

The KBDL job service (see the ``KBDLJobRunningPrototype`` repo, PRD
``kbdl-job-service-v0``) runs longer genome-annotation / model-reconstruction
/ fitness-analysis / SKANI / upload jobs behind a small FastAPI app. The
service binds an ANL-internal interface and is reached directly from any
host inside the ANL perimeter (including KBase JupyterHub pods); no SSH
tunnel is involved. This module is the KBUtilLib-side
client for that service's HTTP contract, so agents that already reach for
KBUtilLib's other external-service clients (:mod:`bvbrc_utils`,
:mod:`kb_uniprot_utils`, :mod:`patric_ws_utils`, :mod:`rcsb_pdb_utils`) find
this capability in the same place instead of hand-writing HTTP calls.

Wire-contract-only, load-bearing: this module MUST NOT import
``kbdl_service`` at any scope. The service and client are independently
deployable and share only the documented JSON/multipart contract (see
``kbdl_service.job_api``, ``kbdl_service.schemas.*``, and
``ops/DEPLOY.md`` in the service repo, read there -- not imported from
here -- while building this client). Request/response shapes are encoded
directly in this module rather than imported.

Endpoint & auth
----------------
**The endpoint needs no configuration and no SSH tunnel.** It defaults to the
deployed service, ``http://poplar.cels.anl.gov:8791``, which is reached
*directly* over the ANL-internal network from any ANL-networked host --
including BERDL JupyterHub pods. Override with the ``KBDL_SERVICE_URL``
environment variable or the ``base_url`` constructor argument (e.g.
``http://127.0.0.1:8791`` if you are deliberately working over a tunnel).
The endpoint is expected to move into KBase infrastructure eventually, at
which point only :data:`DEFAULT_BASE_URL` changes. The
KBase auth token is taken from the
environment the same way :class:`~kbutillib.domains.external.patric_ws_utils.PatricWSUtils`
and friends take theirs -- via :meth:`SharedEnvUtils.get_token` (namespace
``"kbase"``, populated from ``KB_AUTH_TOKEN``/``KBASE_AUTH_TOKEN``,
``~/.kbase/token``, or an explicit ``token=`` kwarg) -- and sent as
``Authorization: Bearer <token>``. There is no ``username`` parameter
anywhere in this module: the service derives identity from the token alone
(see ``kbdl_service.identity``), and a client-supplied username would be
ignored server-side even if one were accepted here.

Endpoints encoded here (as of the service's ``job_api.py``/``schemas/*``
at KBDLJobRunningPrototype commit ``a024b55``)::

    POST   /jobs                    submit a job envelope -> 202 {"job_id"}
    GET    /jobs                    list the caller's jobs
    GET    /jobs/{job_id}           full status record
    GET    /jobs/{job_id}/result    result JSON (409 if not completed)
    DELETE /jobs/{job_id}           clear a finished job -> 204
    POST   /objects                 multipart upload (with an optional
                                     ``transform``) -> 202 {"job_id"} or
                                     201 {"object_id"} if content already
                                     hashes to a registered object
    GET    /objects                 list the caller's objects
    GET    /objects/{object_id}     object metadata
    GET    /objects/{object_id}/content  the object's BYTES, streamed
    GET    /objects/{object_id}/files   archive entry listing (409 if the
                                     object is not an archive type)
    DELETE /objects/{object_id}     delete (owner-only) -> 204

The DATASET MIRROR routes (PRD ``kbdl-dataset-mirror-v1``), which serve
versioned full-snapshot parquet copies of BERDL lakehouse tables to external
partners. All need a valid token; the four POSTs additionally need the caller
on the service's ``KBDL_DATASET_PUBLISHERS`` list and answer 403 otherwise::

    GET    /datasets                      every dataset + its latest version
    GET    /datasets/{name}/latest        {"version", "manifest"}; 410 with
                                           the SAME body when retired
    GET    /datasets/{name}/versions      every version, newest first,
                                           retired included, no manifests
    GET    /datasets/{name}/versions/{v}  as /latest, for one version
    POST   /datasets/{name}/versions      REGISTER a version (201 new, 200
                                           idempotent repeat, 409+tombstone
                                           when the manifest is retired's)
    POST   /datasets/{name}/versions/{v}/retire   withdraw (metadata only)
    POST   /datasets/{name}/versions/{v}/hold     {"reason": text} holds,
                                           {"reason": null} releases
    POST   /datasets/{name}/reclaim       delete retired versions' objects

Registration is the ONLY step that makes a dataset version's files and
manifest public, which is why the publisher uploads everything ``private``
first; see
:mod:`kbutillib.domains.kbase.berdl.dataset_publish`. The files themselves
download through the ordinary ``GET /objects/{id}/content`` path, i.e.
:meth:`KBDLServiceUtils.download_object`, whose content-addressing check
applies to them unchanged.

Deliberately NOT implemented:

- Any ACL/grant call. The service exposes no grant endpoint (see
  ``job_api.py``'s module docstring in the service repo) --
  ``ObjectStore.grant()`` is not owner-gated and adding a route for it
  would be a privilege-escalation hole, so this client does not invent
  one either.
- Any requeue call. Operator requeue (``kbdl-operator-requeue-v1``)
  deliberately has no HTTP route -- it is admin-CLI only on the service
  host, and owner self-service retry was explicitly deferred. This is
  called out because reading the service's recent commit history could
  reasonably suggest a client method is missing here; it is not missing,
  it is out of scope by design.

Job submission envelope is ``{"schema_version": "1", "job_type": <name>,
"params": {...}}`` for the nine job types: ``KBDLGenomeAnnotation``,
``KBDLModelReconstruction``, ``KBDLFitnessModelAnalysis``, ``KBDLSKANI``,
``KBDLCheckM2``, ``KBDLBuildGenome``, ``KBDLBuildSKANIDB``,
``KBDLStoreLoad``, ``KBDLUploadObject`` (the last of which is only ever
submitted as a side effect of :meth:`KBDLServiceUtils.upload_object`'s
multipart call -- there is no standalone JSON path to it, since its
params alone carry no bytes).

Contract note (``kbdl-atp-safe-at-scale-v1``): the result payloads for
``KBDLFitnessModelAnalysis`` and ``KBDLModelReconstruction`` jobs gained
required fields -- a top-level ``model`` and the effective ``solver`` --
under that PRD. This client returns raw result dicts from
:meth:`KBDLServiceUtils.get_job_result`/:meth:`KBDLServiceUtils.submit_and_wait`
either way, so no code here needed to change; only this documented
contract description was stale.

Errors -- distinguishable, typed, and raised from :meth:`_raise_for_status`:

- 400 with a ``{"supported_versions": [...]}`` body (bad/missing
  ``schema_version``) -> :class:`KBDLUnsupportedSchemaVersionError`.
- 400 with a ``{"code": ..., "message": ...}`` body (per-job-type params
  validation) -> :class:`KBDLInvalidInputError`.
- any other 400 -> :class:`KBDLBadRequestError`.
- 401 (the auth service rejected the token) -> :class:`KBDLAuthenticationError`.
- 403 (the token is valid but the caller is not permitted to perform this
  operation) -> :class:`KBDLNotAuthorizedError`. Deliberately distinct
  from 401 -- a rejected token and a valid-but-unpermitted token are
  different failure modes, and conflating them would send an operator
  chasing fresh tokens forever for what is actually a missing permission.
- 503 (the upstream KBase auth service was unreachable/failing) ->
  :class:`KBDLUpstreamAuthUnavailableError`. Deliberately distinct from 401
  -- see ``kbdl_service.identity``: a token problem and an auth-service
  outage are different failure modes and must not be conflated.
- 404 (no such job/object visible to the caller) -> :class:`KBDLNotFoundError`.
- 409 (state conflict, e.g. result requested before completion, or a
  non-archive object queried for its file listing) -> :class:`KBDLConflictError`,
  which carries the parsed ``body`` and any ``tombstone`` in it. A 409 WITH A
  TOMBSTONE on a dataset-version POST means the posted manifest belongs to a
  RETIRED version -- an error, never a successful idempotent repeat.
- 410 (a dataset version that exists but has been RETIRED) ->
  :class:`KBDLGoneError`, carrying the whole 410 body (which is the same
  shape as the 200's). Deliberately distinct from 404: "withdrawn" and
  "never existed" are different answers, and only the first has a tombstone.
- 413 (upload exceeded the service's max object size) ->
  :class:`KBDLPayloadTooLargeError`.

Two convenience helpers handle the contract's asynchronous-by-construction
shape (every submit returns only a job id; the caller must poll for
completion):

- :meth:`KBDLServiceUtils.poll_until_terminal` -- polls ``check_job`` until
  the job's ``state`` is ``"completed"`` or ``"failed"``. ``sleep_fn`` and
  ``time_fn`` are injectable (mirroring ``kbdl_service.identity``'s own
  clock-injection pattern) so tests never really sleep.
- :meth:`KBDLServiceUtils.submit_and_wait` -- submits one of the eight
  job types and returns its result, raising :class:`KBDLJobFailedError` if
  the job ends in ``"failed"``.

Contract note: ``KBDLGenomeAnnotationParams`` was narrowed to take exactly
one of ``genome`` (a built-genome JSON) or ``genome_ref`` (an object ref),
plus ``tools``. The previous ``fasta``/``gff``/``genbank``/``features``/
``kbase_genome_id`` parameters are gone -- the service now rejects any
request naming them -- so :meth:`KBDLServiceUtils.submit_genome_annotation`
no longer accepts them either. Genome assembly now happens as its own
``KBDLBuildGenome`` job (:meth:`KBDLServiceUtils.submit_build_genome`),
whose result feeds ``genome``/``genome_ref`` into annotation.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import socket
import tempfile
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Union,
)
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ...core.shared_env_utils import SharedEnvUtils

if TYPE_CHECKING:
    from ..ai.embeddings.embedding_set import EmbeddingSet

__all__ = [
    "KBDLServiceUtils",
    "KBDLServiceUtilsImpl",
    "KBDLServiceError",
    "KBDLBadRequestError",
    "KBDLUnsupportedSchemaVersionError",
    "KBDLInvalidInputError",
    "KBDLAuthenticationError",
    "KBDLNotAuthorizedError",
    "KBDLUpstreamAuthUnavailableError",
    "KBDLNotFoundError",
    "KBDLConflictError",
    "KBDLPayloadTooLargeError",
    "KBDLJobFailedError",
    "KBDLObjectDigestError",
    "REFERENCE_OBJECT_ID_PREFIX",
    "OBJECT_TYPE_GENOME_ARCHIVE",
    "is_content_object",
]

#: Environment variable supplying the KBDL service endpoint (no default;
#: KBDL is reached directly over the ANL-internal network).
KBDL_SERVICE_URL_ENV_VAR = "KBDL_SERVICE_URL"

#: Default endpoint: the DEPLOYED KBDL service on poplar, reached **directly**
#: from any ANL-networked host (including BERDL JupyterHub pods) with **no SSH
#: tunnel**. Port 8791 matches the deployed service (its systemd drop-in
#: overrides the service ``KBDL_PORT`` default of 8790, which collides with
#: sessionctl). Set ``KBDL_SERVICE_URL`` to point elsewhere, e.g.
#: ``http://127.0.0.1:8791`` when deliberately working over a tunnel.
#:
#: This was ``None`` until 2026-10-01, on the reasoning that a *loopback*
#: default could only ever produce connection-refused against a dead address.
#: That reasoning was right about loopback and wrong about having no default:
#: requiring every caller to supply an endpoint meant the common path raised
#: ``ValueError``, and the first thing a reader reaches for on being told to set
#: ``KBDL_SERVICE_URL`` is the old tunnel address -- so "no default" actively
#: propagated the tunnel folklore it was meant to end. Defaulting to the real
#: deployed endpoint makes the zero-config path the correct one. Verified from
#: the kbhub pod 2026-10-01: ``poplar.cels.anl.gov:8791`` answers in ~20ms
#: (401 ``invalid_token`` unauthenticated, i.e. live and gating on the bearer
#: token) while ``127.0.0.1:8791`` is connection-refused. Matches
#: ``e5ab88e`` in the global_share deploy.
DEFAULT_BASE_URL = "http://poplar.cels.anl.gov:8791"

#: The job types accepted by ``POST /jobs`` (kbdl_service.schemas.envelope.JobType).
JOB_TYPE_GENOME_ANNOTATION = "KBDLGenomeAnnotation"
JOB_TYPE_MODEL_RECONSTRUCTION = "KBDLModelReconstruction"
JOB_TYPE_FITNESS_MODEL_ANALYSIS = "KBDLFitnessModelAnalysis"
JOB_TYPE_SKANI = "KBDLSKANI"
JOB_TYPE_CHECKM2 = "KBDLCheckM2"
JOB_TYPE_BUILD_GENOME = "KBDLBuildGenome"
JOB_TYPE_BUILD_SKANI_DB = "KBDLBuildSKANIDB"
JOB_TYPE_STORE_LOAD = "KBDLStoreLoad"
JOB_TYPE_UPLOAD_OBJECT = "KBDLUploadObject"
JOB_TYPE_HORIZYN = "KBDLHorizyn"
JOB_TYPE_COMPUTE_EMBEDDINGS = "KBDLComputeEmbeddings"
JOB_TYPE_HASH_GENOMES = "KBDLHashGenomes"

_EMBEDDINGS_INLINE_COUNT = 2_000
_EMBEDDINGS_INLINE_BYTES = 4_000_000
_JOB_REQUEST_BYTES = 8 * 1024**2
_OBJECT_UPLOAD_BYTES = 5 * 1024**3
_EMBEDDING_MEMBER_NAME = re.compile(r"manifest\.json|ids\.txt|[a-z0-9_]+\.npy")

#: The ``object_type`` KBDL gives an uploaded genome archive. The ONE spelling
#: shared by :meth:`KBDLServiceUtils.upload_object` (which accepts
#: ``transform`` only for this type) and any caller that filters
#: :meth:`KBDLServiceUtils.list_objects` down to the archives -- a second
#: spelling would silently select nothing while looking like it selected the
#: archives.
OBJECT_TYPE_GENOME_ARCHIVE = "GenomeArchive"

#: The only schema_version this client (and the v0 service) speaks.
SCHEMA_VERSION = "1"

#: Job states at which ``poll_until_terminal`` stops polling.
_TERMINAL_STATES = frozenset({"completed", "failed"})

#: How many CONSECUTIVE connection-level failures
#: :meth:`KBDLServiceUtils.poll_until_terminal` tolerates before giving up and
#: re-raising. Bounded rather than infinite so a service that is genuinely
#: unreachable still surfaces as an error; reset by any successful poll, so a
#: long job that hits an occasional keep-alive reset is unaffected. Five at the
#: default two-second interval is roughly ten seconds of grace, which covers a
#: connection reset and a worker restart without masking an outage.
_POLL_MAX_CONNECTION_ERRORS = 5

#: The most ``job_ids`` ``POST /jobs/status`` accepts in one body. The service
#: answers 400 for more than this (and for a malformed id), so
#: :meth:`KBDLServiceUtils.status_many` chunks rather than letting a bulk load
#: of 3,669 archives walk into a 400.
_STATUS_MANY_MAX_IDS = 1000


# ── Typed errors ──────────────────────────────────────────────────────────


class KBDLServiceError(Exception):
    """Base class for every typed error raised by :class:`KBDLServiceUtils`."""


class KBDLBadRequestError(KBDLServiceError):
    """HTTP 400 whose body did not match a known shape."""


class KBDLUnsupportedSchemaVersionError(KBDLServiceError):
    """HTTP 400: the envelope's ``schema_version`` was not accepted.

    Carries the service's ``supported_versions`` list from the error body.
    """

    def __init__(self, supported_versions: List[str]) -> None:
        self.supported_versions = list(supported_versions)
        super().__init__(
            f"unsupported schema_version; service supports: {self.supported_versions}"
        )


class KBDLInvalidInputError(KBDLServiceError):
    """HTTP 400: per-job-type ``params`` failed validation.

    Carries the ``code``/``message`` pair from the service's error body.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class KBDLAuthenticationError(KBDLServiceError):
    """HTTP 401: the KBase auth service rejected the token."""


class KBDLNotAuthorizedError(KBDLServiceError):
    """HTTP 403: the token is valid but the caller is not permitted to
    perform this operation.

    Deliberately a different type than :class:`KBDLAuthenticationError` --
    401 means the token itself was rejected, 403 means the token is valid
    but the caller lacks permission for the requested operation. Conflating
    the two would send an operator chasing fresh tokens forever for what is
    actually a missing permission.
    """


class KBDLUpstreamAuthUnavailableError(KBDLServiceError):
    """HTTP 503: the upstream KBase auth service could not be reached.

    Deliberately a different type than :class:`KBDLAuthenticationError` --
    a rejected token and an unreachable auth service are distinct failure
    modes (see ``kbdl_service.identity``).
    """


class KBDLNotFoundError(KBDLServiceError):
    """HTTP 404: no job/object with that id is visible to the caller."""


def _tombstone_in(value: Any) -> Optional[Any]:
    """The ``tombstone`` an error body carries, at any nesting depth, or None.

    A tombstone means A RETIRED DATASET VERSION, and on
    ``POST /datasets/{name}/versions`` it means the posted manifest object id
    is PERMANENTLY SPENT: it belonged to a version that has since been
    retired, so the retry that is normally correct against a 409 ("somebody
    else already published this; carry on") can never succeed here. It must
    therefore reach the caller as an error with the tombstone attached --
    read as "already published", a withdrawn snapshot would be reported live.

    Written here rather than imported from
    :mod:`kbutillib.domains.kbase.berdl.dataset_publish` (which has its own
    ``_tombstone_of``): this module is wire-contract-only and does not import
    the pod-side publisher, and the publisher deliberately does not import
    this client (see its :class:`KBDLPort`).
    """
    if isinstance(value, Mapping):
        if value.get("tombstone"):
            return value["tombstone"]
        for nested in ("detail", "error", "body", "version"):
            found = _tombstone_in(value.get(nested))
            if found is not None:
                return found
    return None


class KBDLConflictError(KBDLServiceError):
    """HTTP 409: a state conflict (e.g. result requested before completion).

    ``body`` is the parsed error body when there was one and ``tombstone``
    the tombstone it carried, if any (see :func:`_tombstone_in`): a 409 on
    ``POST /datasets/{name}/versions`` whose body carries a tombstone is a
    retired version and never a successful idempotent repeat.
    """

    def __init__(self, message: str, body: Any = None) -> None:
        self.status_code = 409
        self.body = body
        self.tombstone = _tombstone_in(body)
        super().__init__(message)


class KBDLGoneError(KBDLServiceError):
    """HTTP 410: the dataset version exists but has been RETIRED.

    Deliberately NOT a :class:`KBDLNotFoundError`: a 404 means "there is no
    such version" and a 410 means "there was, and it has been withdrawn" --
    the second is a fact about a version that WAS public, and a puller that
    conflated the two would report a withdrawn snapshot as never-existing and
    lose the tombstone that says who withdrew it and why.

    The 410 body is the SAME shape as the 200 (``{"version": ...,
    "manifest": ...}``), so it is kept whole in ``body`` rather than
    stringified; ``tombstone`` is the tombstone within it, if any.
    """

    def __init__(self, body: Any = None) -> None:
        self.status_code = 410
        self.body = body
        self.tombstone = _tombstone_in(body)
        super().__init__(
            f"the dataset version has been retired (HTTP 410): {body!r}"
        )


class KBDLPayloadTooLargeError(KBDLServiceError):
    """HTTP 413: the uploaded content exceeded the service's max object size."""


class KBDLJobFailedError(KBDLServiceError):
    """Raised by :meth:`KBDLServiceUtils.submit_and_wait` when a job's
    terminal state is ``"failed"``. Carries the job id and the status
    record's ``failure`` field (``{"code": ..., "message": ...}``)."""

    def __init__(self, job_id: str, failure: Optional[Dict[str, Any]]) -> None:
        self.job_id = job_id
        self.failure = failure
        super().__init__(f"job {job_id} failed: {failure}")


class KBDLObjectDigestError(KBDLServiceError):
    """A downloaded CONTENT object's sha256 is not its object id.

    KBDL content objects are CONTENT-ADDRESSED: the object id *is* the
    sha256 of the bytes, so the download carries its own proof and a
    mismatch is detectable without trusting the transport. This is that
    detection firing -- truncation, a proxy rewriting the body, or the wrong
    object served -- and the partially-written file has already been deleted
    when it is raised, so a mismatch can never leave a poisoned cache entry
    that a later run would reuse.

    NOT raised for a REFERENCE object (``ref:`` prefix; see
    :func:`is_content_object`), whose id is a hash of the resolved PATH and
    not of the bytes, so there is nothing to compare.
    """

    def __init__(self, object_id: str, digest: str) -> None:
        self.object_id = object_id
        self.digest = digest
        super().__init__(
            f"object {object_id!r} downloaded with sha256 {digest!r}: the "
            "bytes are not the object. A KBDL content object id IS the "
            "sha256 of its bytes, so this is truncation, a rewritten body "
            "or the wrong object -- the partial file has been deleted and "
            "nothing was cached."
        )


#: Prefix of a KBDL REFERENCE object id. A reference object's id is a hash of
#: the RESOLVED PATH it points at, not of any bytes (see
#: ``src/kbdl_service/object_store/references.py`` in
#: KBDLJobRunningPrototype), so the content-addressing proof that makes
#: :meth:`KBDLServiceUtils.download_object` self-verifying does not apply to
#: it. Checking it anyway would reject every reference object as corrupt.
REFERENCE_OBJECT_ID_PREFIX = "ref:"


def is_content_object(object_id: str) -> bool:
    """Whether ``object_id`` names a CONTENT object (so sha256 == id holds).

    ``True`` for a content-addressed object id, ``False`` for a reference
    object (:data:`REFERENCE_OBJECT_ID_PREFIX`). This is the one place the
    distinction is drawn, so a caller never has to know the prefix.
    """
    return not str(object_id).startswith(REFERENCE_OBJECT_ID_PREFIX)


#: Byte size of each chunk :meth:`KBDLServiceUtils.download_object` reads from
#: the response and feeds to the hasher. A CanonicalGenome with inlined contig
#: and feature sequences is tens of megabytes, which must never be held whole
#: in memory on a shared pod -- so the download streams and hashes in one
#: pass rather than reading ``response.content``.
DOWNLOAD_CHUNK_BYTES = 1024 * 1024


# ── Client ────────────────────────────────────────────────────────────────


class KBDLServiceUtils(SharedEnvUtils):
    """Client for the KBDL job-running service's HTTP contract.

    Speaks the documented JSON/multipart contract only -- see the module
    docstring for the endpoint list and error mapping. Never imports
    ``kbdl_service``.
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = 60.0,
        session: Optional[requests.Session] = None,
        arc: Optional[str] = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the KBDL service client.

        Args:
            base_url: The KBDL service endpoint (direct ANL-internal URL).
                If None, the ``KBDL_SERVICE_URL`` environment variable is
                used, then :data:`DEFAULT_BASE_URL` -- the deployed poplar
                endpoint. **No SSH tunnel is involved and none is needed**;
                the zero-config path already points at the live service.
            timeout: Per-request timeout in seconds.
            session: Optional pre-built ``requests.Session`` (or a
                stand-in with a compatible ``.request()``), so tests can
                inject a fake HTTP transport without making real network
                calls.
            arc: Optional KOROS arc (bare ``slug`` or ``project/slug``) that
                submitted jobs are stamped with. Absent, the arc is resolved
                from ``KOROS_ARC`` or the cwd; if none resolves, nothing is
                stamped.
            **kwargs: Additional arguments passed to ``SharedEnvUtils``
                (e.g. ``token="..."`` to set the KBase token directly).
        """
        super().__init__(**kwargs)
        self._arc = arc
        resolved = (
            base_url
            or os.environ.get(KBDL_SERVICE_URL_ENV_VAR)
            or DEFAULT_BASE_URL
        )
        if not resolved:  # pragma: no cover -- DEFAULT_BASE_URL is always set
            raise ValueError(
                "KBDL service endpoint is not configured: set KBDL_SERVICE_URL "
                "or pass base_url. KBDL is served at "
                "http://poplar.cels.anl.gov:8791 inside the ANL network; "
                "no tunnel is needed."
            )
        self.base_url = resolved.rstrip("/")
        self.timeout = timeout
        self._embedding_deadline: ContextVar[float | None] = ContextVar(
            "embedding_deadline", default=None
        )
        self.session = (
            session if session is not None else self._build_retrying_session()
        )

    @staticmethod
    def _build_retrying_session() -> requests.Session:
        """A ``requests.Session`` that retries CONNECTION-level failures.

        The KBDL API is uvicorn, whose ``--timeout-keep-alive`` defaults to 5
        seconds. A pooled keep-alive connection can therefore be closed by the
        server at the same moment this client reuses it, which surfaces as
        ``ConnectionResetError(104)`` on a request that was never served. That
        is not a service failure and must not be reported as one: on
        2026-10-01 it killed a wait over ten KBDLHorizyn jobs that all
        completed normally, while the API logged 200 OK throughout.

        **``POST`` is deliberately NOT retried.** ``urllib3``'s default
        ``allowed_methods`` covers only the idempotent verbs, and that is the
        behaviour wanted here rather than an accident: ``_submit`` is a POST,
        and a blind retry of a submission that did reach the server would
        create a SECOND job. Status codes are not retried either -- a 4xx/5xx
        is mapped to a typed exception by :meth:`_raise_for_status` and is
        meaningful, so swallowing and repeating it would hide it.
        """
        retry = Retry(
            total=5,
            connect=5,
            read=5,
            status=0,
            backoff_factor=0.5,
            allowed_methods=Retry.DEFAULT_ALLOWED_METHODS,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        built = requests.Session()
        built.mount("http://", adapter)
        built.mount("https://", adapter)
        return built

    # ── internal HTTP plumbing ──────────────────────────────────────────

    def _auth_headers(self) -> Dict[str, str]:
        token = self.get_token(namespace="kbase")
        if token:
            return {"Authorization": f"Bearer {token}"}
        return {}

    @contextmanager
    def _embedding_timeout(self, timeout: float | None):
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be finite and non-negative")
        deadline = None if timeout is None else time.monotonic() + timeout
        token = self._embedding_deadline.set(deadline)
        try:
            self._embedding_remaining()
            yield
        finally:
            self._embedding_deadline.reset(token)

    def _embedding_remaining(self) -> float | None:
        deadline = self._embedding_deadline.get()
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("KBDL compute embeddings timed out")
        return remaining

    def _embedding_sleep(self, interval: float) -> None:
        remaining = self._embedding_remaining()
        time.sleep(interval if remaining is None else min(interval, remaining))

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        """Send one request, failing over to another kbase token on a 401.

        A 401 means the auth layer rejected the request before anything was
        done, so resending -- even a ``POST`` -- cannot create a second job.
        That is why this retry is safe where :meth:`_build_retrying_session`
        deliberately does not retry ``POST``. It exists for KBUtilLib#94: a
        long-lived process holds a pod env token that has gone stale while
        ``~/.kbase/token`` is valid.
        """
        url = f"{self.base_url}{path}"
        extra_headers = kwargs.pop("headers", None) or {}
        # Multipart uploads carry file objects the first attempt consumes.
        rewind = [
            (part[1], part[1].tell())
            for part in (kwargs.get("files") or {}).values()
            if isinstance(part, tuple) and len(part) > 1
            and hasattr(part[1], "seek") and hasattr(part[1], "tell")
        ]
        while True:
            headers = {**self._auth_headers(), **extra_headers}
            self.log_debug(f"{method} {url}")
            remaining = self._embedding_remaining()
            request_timeout = self.timeout
            if remaining is not None:
                request_timeout = remaining if self.timeout is None else min(self.timeout, remaining)
            try:
                response = self.session.request(
                    method, url, timeout=request_timeout, headers=headers, **kwargs
                )
            except requests.exceptions.RequestException:
                self._embedding_remaining()
                raise
            try:
                self._embedding_remaining()
                self._raise_for_status(response)
            except KBDLAuthenticationError as exc:
                if kwargs.get("stream"):
                    response.close()
                rejected_source = self.get_token_source("kbase")
                if self.fail_over_token("kbase"):
                    for fileobj, position in rewind:
                        fileobj.seek(position)
                    continue
                raise KBDLAuthenticationError(
                    f"{exc} (kbase token source: {rejected_source or 'none'})"
                ) from None
            except BaseException:
                if kwargs.get("stream"):
                    response.close()
                raise
            return response

    @staticmethod
    def _gone_body(response: requests.Response) -> Any:
        """The WHOLE parsed body of a 410, or its text if it is not JSON.

        Unlike :meth:`_error_detail` this does not project ``detail`` out: a
        retired dataset version's 410 carries the same ``{"version": ...,
        "manifest": ...}`` object a 200 would, and that object IS the answer
        the caller needs (who retired it, when, and why).
        """
        try:
            return response.json()
        except ValueError:
            return response.text

    @staticmethod
    def _error_detail(response: requests.Response) -> Any:
        try:
            body = response.json()
        except ValueError:
            return response.text
        if isinstance(body, dict) and "detail" in body:
            return body["detail"]
        return body

    def _raise_for_status(self, response: requests.Response) -> None:
        if response.ok:
            return

        status = response.status_code
        detail = self._error_detail(response)

        if status == 400:
            if isinstance(detail, dict) and "supported_versions" in detail:
                raise KBDLUnsupportedSchemaVersionError(detail["supported_versions"])
            if isinstance(detail, dict) and "code" in detail:
                raise KBDLInvalidInputError(
                    detail.get("code", "invalid_input"), detail.get("message", "")
                )
            raise KBDLBadRequestError(str(detail))
        if status == 401:
            raise KBDLAuthenticationError(
                str(detail) if detail else "authentication rejected"
            )
        if status == 403:
            raise KBDLNotAuthorizedError(str(detail) if detail else "not authorized")
        if status == 404:
            raise KBDLNotFoundError(str(detail) if detail else "not found")
        if status == 409:
            # The BODY is carried through, not just its str(): a 409 on a
            # dataset-version POST may hold a tombstone, and the caller has
            # to be able to read it rather than regex a message.
            raise KBDLConflictError(
                str(detail) if detail else "conflict", body=detail
            )
        if status == 410:
            # The 410 body is the SAME shape as the 200, so the WHOLE parsed
            # body is kept (not ``_error_detail``'s ``detail`` projection) --
            # a puller needs the retired version's record and tombstone.
            raise KBDLGoneError(self._gone_body(response))
        if status == 413:
            raise KBDLPayloadTooLargeError(
                str(detail) if detail else "payload too large"
            )
        if status == 503:
            raise KBDLUpstreamAuthUnavailableError(
                str(detail) if detail else "upstream auth service unavailable"
            )

        # Anything else (e.g. an unexpected 5xx) -- let requests raise its
        # own HTTPError rather than inventing a typed wrapper for it.
        response.raise_for_status()

    def _submit(self, job_type: str, params: Dict[str, Any]) -> str:
        response = self._request(
            "POST", "/jobs", json=self._job_envelope(job_type, params)
        )
        job_id = response.json()["job_id"]
        self._stamp_submission(job_id, job_type)
        return job_id

    @staticmethod
    def _job_envelope(job_type: str, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "job_type": job_type, "params": params}

    def _stamp_submission(self, job_id: str, job_type: str) -> None:
        """Record the submitting arc for *job_id*; never raises.

        Writes nothing when no arc resolves. Any failure (import, no runs
        tree, locked DB) is logged and swallowed so ``_submit`` is unaffected.
        """
        try:
            from datetime import datetime, timezone

            from ...arc_context import resolve_current_arc
            from ...koros_arc_store.store import KorosArcStore

            resolved = resolve_current_arc(explicit=self._arc)
            if resolved is None:
                return
            project, arc_slug = resolved
            submitted_at = (
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
            )
            KorosArcStore().record_submission(
                job_id,
                job_type,
                project,
                arc_slug,
                submitted_at,
                socket.gethostname(),
            )
        except Exception as exc:  # noqa: BLE001 - stamping must never fail a submit
            logging.getLogger(__name__).warning(
                "kbdl submission stamp failed job_id=%s error=%r", job_id, exc
            )

    # ── job submission (one method per job type) ────────────────────────

    def submit_genome_annotation(
        self,
        tools: Any,
        genome: Optional[Any] = None,
        genome_ref: Optional[Any] = None,
        tax_id: Optional[Any] = None,
        bakta_db: Optional[Any] = None,
        kofam_profiles: Optional[Any] = None,
        kofam_profile_set: Optional[Any] = None,
    ) -> str:
        """Submit a ``KBDLGenomeAnnotation`` job. Returns the job id.

        See ``kbdl_service.schemas.genome_annotation.KBDLGenomeAnnotationParams``
        in the service repo for the accepted params shape: exactly one of
        ``genome`` (a built-genome JSON, typically the result of a
        ``KBDLBuildGenome`` job) or ``genome_ref`` (an object ref), plus
        ``tools``, with ``tax_id`` as an optional override.

        ``bakta_db``, ``kofam_profiles`` and ``kofam_profile_set`` are the
        tool inputs ``BAKTA`` and ``KOFAMSCAN`` need: ``bakta_db`` and
        ``kofam_profiles`` are object refs (``{"object_id": ...}``) to a
        registered ``BaktaDB``/``KofamProfiles`` object, ``kofam_profile_set``
        a bare profile-set name such as ``"2025-11-03"``. The service falls
        back to its deployment defaults (``KBDL_DEFAULT_BAKTA_DB`` et al.)
        for any left ``None``, and rejects the request at submit time if a
        requested tool still has no value after that. Supplying one without
        requesting its tool is accepted and ignored server-side. These were
        unreachable through this wrapper between the 2026-09-02 narrowing
        (which dropped ``**params``) and their reinstatement here, even
        though the service accepted them throughout.

        Deliberately has no catch-all ``**params``: the service narrowed
        this contract to drop ``fasta``/``gff``/``genbank``/``features``/
        ``kbase_genome_id`` entirely, and a request naming any of them is
        now rejected server-side, so this method removed them rather than
        continuing to pass them through. Passing any of those old names is
        a ``TypeError`` (unexpected keyword argument), not a silently
        forwarded param. Build the genome first with
        :meth:`submit_build_genome` if you only have raw sequence/
        annotation files.

        Raises:
            ValueError: If zero or both of ``genome``/``genome_ref`` are
                given. Raised before any request is sent.
        """
        provided = [
            name
            for name, val in (("genome", genome), ("genome_ref", genome_ref))
            if val is not None
        ]
        if len(provided) != 1:
            raise ValueError(
                "submit_genome_annotation requires exactly one of genome/genome_ref, "
                f"got: {provided or 'neither'}"
            )
        payload: Dict[str, Any] = {"tools": tools}
        if genome is not None:
            payload["genome"] = genome
        if genome_ref is not None:
            payload["genome_ref"] = genome_ref
        if tax_id is not None:
            payload["tax_id"] = tax_id
        if bakta_db is not None:
            payload["bakta_db"] = bakta_db
        if kofam_profiles is not None:
            payload["kofam_profiles"] = kofam_profiles
        if kofam_profile_set is not None:
            payload["kofam_profile_set"] = kofam_profile_set
        return self._submit(JOB_TYPE_GENOME_ANNOTATION, payload)

    def submit_build_genome(
        self,
        skani_db: Any,
        fasta: Optional[Any] = None,
        genbank: Optional[Any] = None,
        archive: Optional[Any] = None,
        gff: Optional[Any] = None,
        **params: Any,
    ) -> str:
        """Submit a ``KBDLBuildGenome`` job. Returns the job id.

        See ``kbdl_service.schemas.build_genome.KBDLBuildGenomeParams`` in
        the service repo for the accepted ``params`` shape: exactly one of
        ``fasta``/``genbank``/``archive`` as the genome source, an optional
        ``gff`` alongside ``fasta``, an optional ``fasta`` alongside
        ``genbank``, and a required ``skani_db``.

        Raises:
            ValueError: If ``skani_db`` is missing, if the genome source is
                ambiguous (zero, or two sources other than the documented
                ``genbank``+``fasta`` pairing), or if ``gff`` is given
                without ``fasta``. Raised before any request is sent.
        """
        if skani_db is None:
            raise ValueError("submit_build_genome requires skani_db")

        sources = {"fasta": fasta, "genbank": genbank, "archive": archive}
        provided = {name for name, val in sources.items() if val is not None}
        valid_combinations = ({"fasta"}, {"genbank"}, {"archive"}, {"genbank", "fasta"})
        if provided not in valid_combinations:
            raise ValueError(
                "submit_build_genome requires exactly one of fasta/genbank/archive "
                "(an optional fasta may accompany genbank), got: "
                f"{sorted(provided) or 'none'}"
            )
        if gff is not None and fasta is None:
            raise ValueError("submit_build_genome's gff is only valid alongside fasta")

        payload = dict(params)
        payload["skani_db"] = skani_db
        if fasta is not None:
            payload["fasta"] = fasta
        if genbank is not None:
            payload["genbank"] = genbank
        if archive is not None:
            payload["archive"] = archive
        if gff is not None:
            payload["gff"] = gff
        return self._submit(JOB_TYPE_BUILD_GENOME, payload)

    def submit_hash_genomes(self, archive_ids: Sequence[str]) -> str:
        """Submit a ``KBDLHashGenomes`` job over ``archive_ids``. Returns the job id.

        The job hashes every FASTA member of each named ``GenomeArchive``
        object IN PLACE, on poplar, read-only, with
        ``kbutillib.domains.identity.standardizers.genome_hash_from_fasta`` --
        so NO SEQUENCE CROSSES THE NETWORK. Its result is
        ``{"genomes": {<genome_key>: {"entity_hash",
        "standardizer_version", "archive_object_id", "entry_name",
        "n_contigs", "total_length", "longest_contig",
        "shortest_contig"}}, "errors": {<key>: {"code", "message"}}}``.

        See ``kbdl_service.schemas.hash_genomes.KBDLHashGenomesParams`` in the
        service repo for the params shape: ``archives``, a non-empty list of
        ``{"object_id": "<64-hex>"}``.

        Args:
            archive_ids: One or more ``GenomeArchive`` object ids.

        Raises:
            ValueError: ``archive_ids`` is empty, or any entry is not a
                non-empty string. Raised before any request is sent -- an
                empty ``archives`` list is rejected server-side too, and
                paying a round trip to be told so hides the caller's bug
                behind a transport error.
        """
        ids = list(archive_ids)
        if not ids:
            raise ValueError(
                "submit_hash_genomes requires at least one archive object id; "
                "KBDLHashGenomes takes a non-empty 'archives' list."
            )
        bad = [value for value in ids if not isinstance(value, str) or not value]
        if bad:
            raise ValueError(
                "submit_hash_genomes archive ids must be non-empty strings; "
                f"got {bad!r}."
            )
        return self._submit(
            JOB_TYPE_HASH_GENOMES,
            {"archives": [{"object_id": value} for value in ids]},
        )

    def submit_model_reconstruction(self, **params: Any) -> str:
        """Submit a ``KBDLModelReconstruction`` job. Returns the job id.

        See ``kbdl_service.schemas.model_reconstruction.KBDLModelReconstructionParams``
        (``mapping``, ``annotations``, ``tools``, ``gapfill_media``,
        ``fva_media``).
        """
        return self._submit(JOB_TYPE_MODEL_RECONSTRUCTION, params)

    def submit_fitness_model_analysis(self, **params: Any) -> str:
        """Submit a ``KBDLFitnessModelAnalysis`` job. Returns the job id.

        See ``kbdl_service.schemas.fitness_analysis.KBDLFitnessModelAnalysisParams``
        (``model``, ``fitness``, ``gene_reactions``).
        """
        return self._submit(JOB_TYPE_FITNESS_MODEL_ANALYSIS, params)

    def submit_skani(self, **params: Any) -> str:
        """Submit a ``KBDLSKANI`` job. Returns the job id.

        See ``kbdl_service.schemas.skani.KBDLSKANIParams`` (``skani_db``,
        exactly one of ``fasta``/``archive``, ``delete_archive_on_completion``).
        """
        return self._submit(JOB_TYPE_SKANI, params)

    def submit_horizyn(self, **params: Any) -> str:
        """Submit a ``KBDLHorizyn`` job. Returns the job id.

        See ``kbdl_service.schemas.horizyn.KBDLHorizynParams`` for the
        accepted ``params`` shape.
        """
        return self._submit(JOB_TYPE_HORIZYN, params)

    def compute_embeddings(
        self, sequences=None, *, models, modality=None, genome_ref=None,
        sequence_set_ref=None, layers=None, translation_table=11, max_residues=None,
        download_dir=None, timeout=None, poll_interval=None,
    ) -> EmbeddingSet:
        """DNA given to ESM2, ESM-C, ProtT5 or Horizyn-1 returns the embedding
        of its translated protein. Pass whole sets because every job pays a
        cold model load. The ``models`` argument is required and has no default.

        Supply exactly one of sequences, genome_ref and sequence_set_ref.
        Oversized inline sequences are uploaded privately before submission.
        One timeout covers upload, inference and the verified download.
        The result owns its temporary directory when download_dir is omitted.
        An explicit download_dir is the destination for the set's files and
        must be absent or empty.
        """
        with self._embedding_timeout(timeout):
            params = self._embedding_params(
                sequences, models, modality, genome_ref, sequence_set_ref, layers,
                translation_table, max_residues, poll_interval,
            )
            result = self.submit_and_wait(
                JOB_TYPE_COMPUTE_EMBEDDINGS, params,
                interval=2.0 if poll_interval is None else poll_interval,
                sleep_fn=self._embedding_sleep,
            )
            return self._download_embedding_set(result["embedding_set_id"], download_dir)

    def submit_compute_embeddings(
        self, sequences=None, *, models, modality=None, genome_ref=None,
        sequence_set_ref=None, layers=None, translation_table=11, max_residues=None,
        download_dir=None, timeout=None, poll_interval=None,
    ) -> str:
        """DNA given to ESM2, ESM-C, ProtT5 or Horizyn-1 returns the embedding
        of its translated protein. Pass whole sets because every job pays a
        cold model load. The ``models`` argument is required and has no default.

        Return the inference job id once submitted. An automatic upload must
        finish first. download_dir is only used by compute_embeddings.
        """
        with self._embedding_timeout(timeout):
            params = self._embedding_params(
                sequences, models, modality, genome_ref, sequence_set_ref, layers,
                translation_table, max_residues, poll_interval,
            )
            job_id = self._submit(JOB_TYPE_COMPUTE_EMBEDDINGS, params)
            self._embedding_remaining()
            return job_id

    def _embedding_params(
        self, sequences, models, modality, genome_ref, sequence_set_ref, layers,
        translation_table, max_residues, poll_interval,
    ) -> Dict[str, Any]:
        from ..ai.embeddings.sequences import validate_sequence_map

        sources = {
            key: value
            for key, value in (
                ("sequences", sequences), ("genome_ref", genome_ref),
                ("sequence_set_ref", sequence_set_ref),
            )
            if value is not None
        }
        if len(sources) != 1:
            raise ValueError("supply exactly one of sequences, genome_ref and sequence_set_ref")
        for key in ("genome_ref", "sequence_set_ref"):
            if key in sources and (not isinstance(sources[key], str) or not sources[key].strip()):
                raise ValueError(f"{key} must be a non-blank object id")
        if (modality is not None or sequence_set_ref is None) and modality not in ("protein", "dna"):
            raise ValueError("modality must be protein or dna")
        if isinstance(models, (str, bytes)):
            raise ValueError("models must be a non-empty list of model keys")
        models = list(models)
        if not models or any(
            not isinstance(key, str) or not re.fullmatch(r"[a-z0-9_]+", key)
            for key in models
        ):
            raise ValueError("models must be a non-empty list of model keys")
        if type(translation_table) is not int or translation_table not in (1, 11):
            raise ValueError("translation_table must be the integer 1 or 11")
        if max_residues is not None and (type(max_residues) is not int or max_residues < 1):
            raise ValueError("max_residues must be a positive integer")
        if poll_interval is not None and (not math.isfinite(poll_interval) or poll_interval < 0):
            raise ValueError("poll_interval must be finite and non-negative")

        params = {**sources, "models": list(dict.fromkeys(models)),
                  "translation_table": translation_table}
        if modality is not None:
            params["modality"] = modality
        if layers is not None:
            if any(
                key not in models or (type(value) is not int and value not in ("final", "penultimate"))
                for key, value in layers.items()
            ):
                raise ValueError("layers must select an int, final or penultimate for a requested model")
            params["layers"] = dict(layers)
        if max_residues is not None:
            params["max_residues"] = max_residues
        if sequences is None:
            return params

        validate_sequence_map(sequences)
        params["sequences"] = dict(sequences)
        # The service counts the compact UTF-8 map including keys and syntax.
        sequence_json = json.dumps(params["sequences"], ensure_ascii=False, separators=(",", ":"))
        sequence_bytes = sequence_json.encode("utf-8")
        if (
            len(sequences) > _EMBEDDINGS_INLINE_COUNT
            or len(sequence_bytes) > _EMBEDDINGS_INLINE_BYTES
            or len(requests.models.complexjson.dumps(
                self._job_envelope(JOB_TYPE_COMPUTE_EMBEDDINGS, params), allow_nan=False
            ).encode("utf-8")) > _JOB_REQUEST_BYTES
        ):
            del params["sequences"]
            params["sequence_set_ref"] = self._upload_embedding_sequences(
                sequence_bytes, modality, poll_interval
            )
        return params

    def _upload_embedding_sequences(self, sequences: bytes, modality: str, poll_interval) -> str:
        prefix = f'{{"schema_version":1,"modality":"{modality}","sequences":'.encode("utf-8")
        if len(prefix) + len(sequences) + 1 > _OBJECT_UPLOAD_BYTES:
            raise KBDLPayloadTooLargeError("SequenceSet exceeds the 5 GiB object limit")
        upload = self.upload_object(
            prefix + sequences + b"}", "SequenceSet", "Embedding sequences", "private",
            filename="sequences.json", transform="none",
        )
        job_id = upload.get("job_id")
        if job_id:
            status = self.poll_until_terminal(
                job_id, interval=2.0 if poll_interval is None else poll_interval,
                sleep_fn=self._embedding_sleep,
            )
            if status.get("state") == "failed":
                raise KBDLJobFailedError(job_id, status.get("failure"))
            object_id = upload.get("expected_object_id")
        else:
            object_id = upload.get("object_id")

        try:
            if not isinstance(object_id, str) or not object_id:
                raise ValueError("upload response did not contain an object id")
            metadata = self.get_object_metadata(quote(object_id, safe=""))
            if not isinstance(metadata, dict) or metadata.get("object_type") != "SequenceSet":
                raise ValueError("uploaded object is not a SequenceSet")
        except (KBDLServiceError, requests.exceptions.HTTPError, ValueError) as exc:
            raise KBDLJobFailedError(
                job_id or object_id or "SequenceSet upload",
                {"code": "unreadable_sequence_set", "message": str(exc)},
            ) from exc
        return object_id

    def _download_embedding_set(self, object_id: str, download_dir) -> EmbeddingSet:
        from ..ai.embeddings.embedding_set import EmbeddingSet

        owner = tempfile.TemporaryDirectory(prefix="kbdl-embeddings-") if download_dir is None else None
        try:
            dest = Path(owner.name) / "set" if owner is not None else Path(download_dir)
            if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
                raise FileExistsError(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            route = f"/objects/{quote(object_id, safe='')}/members"
            members = self._request("GET", route).json()
            if not isinstance(members, list):
                raise KBDLServiceError("Invalid EmbeddingSet member listing")

            with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".embedding-set-") as staging:
                staged = Path(staging) / "set"
                staged.mkdir(mode=0o700)
                for member in members:
                    self._download_embedding_member(route, member, staged)
                result = EmbeddingSet.open(staged)
                self._embedding_remaining()
                staged.rename(dest)
                result.path = dest
                result._temporary_directory = owner
            return result
        except BaseException:
            if owner is not None:
                owner.cleanup()
            raise

    def _download_embedding_member(self, route: str, member: Any, staged: Path) -> None:
        if not isinstance(member, dict):
            raise KBDLServiceError("Invalid EmbeddingSet member listing")
        name, size, sha256 = (member.get(key) for key in ("name", "size", "sha256"))
        if (
            not isinstance(name, str) or not _EMBEDDING_MEMBER_NAME.fullmatch(name)
            or type(size) is not int or size < 0
            or not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256)
        ):
            raise KBDLServiceError("Invalid EmbeddingSet member metadata")

        digest = hashlib.sha256()
        received = 0
        with (staged / name).open("xb") as handle:
            response = self._request("GET", f"{route}/{name}", stream=True)
            try:
                for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                    self._embedding_remaining()
                    received += len(chunk)
                    if received > size:
                        raise KBDLServiceError(f"EmbeddingSet member {name}: size mismatch")
                    digest.update(chunk)
                    handle.write(chunk)
                    self._embedding_remaining()
            except requests.exceptions.RequestException:
                self._embedding_remaining()
                raise
            finally:
                response.close()
        self._embedding_remaining()
        if received != size:
            raise KBDLServiceError(f"EmbeddingSet member {name}: size mismatch")
        if digest.hexdigest() != sha256:
            raise KBDLServiceError(f"EmbeddingSet member {name}: sha256 mismatch")

    def submit_checkm2(self, **params: Any) -> str:
        """Submit a ``KBDLCheckM2`` job. Returns the job id.

        See ``kbdl_service.schemas.checkm2.KBDLCheckM2Params`` (``checkm2_db``,
        exactly one of ``fasta``/``archive``, ``delete_archive_on_completion``).
        """
        return self._submit(JOB_TYPE_CHECKM2, params)

    def submit_store_load(self, source_job_ids: List[str]) -> str:
        """Submit a ``KBDLStoreLoad`` job. Returns the job id.

        See ``kbdl_service.schemas.store_load.KBDLStoreLoadParams`` in the
        service repo for the accepted ``params`` shape: a single
        ``source_job_ids`` list naming the completed jobs whose results
        should be loaded into the store.
        """
        return self._submit(JOB_TYPE_STORE_LOAD, {"source_job_ids": source_job_ids})

    def submit_build_skani_db(self, **params: Any) -> str:
        """Submit a ``KBDLBuildSKANIDB`` job. Returns the job id.

        See ``kbdl_service.schemas.build_skani_db.KBDLBuildSKANIDBParams``
        (``sources``, ``name``, ``visibility``).
        """
        return self._submit(JOB_TYPE_BUILD_SKANI_DB, params)

    # ── job lifecycle ────────────────────────────────────────────────────

    def list_jobs(self) -> List[Dict[str, Any]]:
        """List the caller's jobs (``job_id``, ``job_type``, ``state``,
        ``submitted_at`` only -- the full record is :meth:`check_job`)."""
        return self._request("GET", "/jobs").json()

    def check_job(self, job_id: str) -> Dict[str, Any]:
        """Return the full status record for ``job_id``.

        Raises :class:`KBDLNotFoundError` if the job does not exist or
        belongs to another caller (the service renders both cases as 404).
        """
        return self._request("GET", f"/jobs/{job_id}").json()

    def get_job_result(self, job_id: str) -> Dict[str, Any]:
        """Return the result JSON for a completed job.

        Raises :class:`KBDLConflictError` if the job has not reached
        ``"completed"`` yet, or :class:`KBDLNotFoundError` if it doesn't
        exist / isn't the caller's.
        """
        return self._request("GET", f"/jobs/{job_id}/result").json()

    def clear_job(self, job_id: str) -> None:
        """Clear a finished job's result and workdir (tombstone retained)."""
        self._request("DELETE", f"/jobs/{job_id}")

    def status_many(self, job_ids: Sequence[str]) -> Dict[str, Any]:
        """Return the status of many jobs in as few requests as possible.

        One ``GET /jobs/{id}`` per job does not survive a bulk load: the
        2026-10-11 incident submitted 3,669 archives from 96 concurrent
        uploaders, and confirming them one at a time is 3,669 round trips
        against a service whose SQLite ledger is already contended. This
        batches them through ``POST /jobs/status``.

        De-duplicates ``job_ids`` (preserving first-seen order) and chunks
        the result into requests of at most ``_STATUS_MANY_MAX_IDS`` ids,
        because the service answers 400 above that. The per-chunk responses
        are merged, so the caller sees one answer regardless of how many
        requests it took.

        Args:
            job_ids: The job ids to look up. May contain duplicates. An
                empty sequence makes NO request and returns empty results
                (the service rejects a zero-id body).

        Returns:
            ``{"jobs": {job_id: status, ...}, "unknown": [job_id, ...]}``.
            ``unknown`` holds ids the service would not resolve -- note
            that **another user's job and a nonexistent job are
            indistinguishable here**, exactly as ``GET /jobs/{id}`` renders
            both as 404. Each status dict carries ``job_type``, ``state``,
            ``submitted_at``, ``started_at``, ``finished_at``, ``failure``
            (``{"code", "message"}`` or None) and ``auto_retry_count``.

        Raises:
            KBDLBadRequestError: If the service rejects a chunk, e.g. for a
                malformed job id. The ids themselves are not validated
                here; the service owns that rule.
        """
        seen: set[str] = set()
        unique: List[str] = []
        for job_id in job_ids:
            if job_id not in seen:
                seen.add(job_id)
                unique.append(job_id)

        jobs: Dict[str, Any] = {}
        unknown: List[str] = []
        for start in range(0, len(unique), _STATUS_MANY_MAX_IDS):
            chunk = unique[start : start + _STATUS_MANY_MAX_IDS]
            body = self._request(
                "POST", "/jobs/status", json={"job_ids": chunk}
            ).json()
            jobs.update(body.get("jobs") or {})
            unknown.extend(body.get("unknown") or [])
        return {"jobs": jobs, "unknown": unknown}

    def poll_until_terminal(
        self,
        job_id: str,
        interval: float = 2.0,
        timeout: Optional[float] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> Dict[str, Any]:
        """Poll :meth:`check_job` until ``job_id``'s state is terminal.

        Terminal states are ``"completed"`` and ``"failed"`` -- this
        returns as soon as either is reached; it never raises on a
        ``"failed"`` outcome itself (that's :meth:`submit_and_wait`'s job).

        Args:
            job_id: The job to poll.
            interval: Seconds to wait between polls (passed to ``sleep_fn``).
            timeout: Optional overall wall-clock budget in seconds. Raises
                ``TimeoutError`` if exceeded before a terminal state.
            sleep_fn: Injectable sleep function (default ``time.sleep``).
                Tests should pass a no-op so polling loops don't really
                sleep.
            time_fn: Injectable monotonic clock (default
                ``time.monotonic``), used only for the ``timeout`` budget.

        Returns:
            The final status record (same shape as :meth:`check_job`).
        """
        start = time_fn()
        consecutive_connection_errors = 0
        while True:
            try:
                status = self.check_job(job_id)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as exc:
                # A LOST CONNECTION IS NOT A LOST JOB. The job runs on the
                # service, not here; an interrupted GET says nothing about it.
                # Reporting failure here is strictly worse than waiting --
                # the caller abandons work that is still progressing. See
                # `_build_retrying_session` for the uvicorn keep-alive race
                # that makes this reachable even against a healthy API.
                consecutive_connection_errors += 1
                if consecutive_connection_errors > _POLL_MAX_CONNECTION_ERRORS:
                    raise
                self.log_warning(
                    f"transient connection error polling job {job_id} "
                    f"({consecutive_connection_errors} of "
                    f"{_POLL_MAX_CONNECTION_ERRORS} tolerated): {exc}"
                )
            else:
                # Only a successful poll clears the streak: the bound is on
                # CONSECUTIVE failures, so a genuinely unreachable service
                # still surfaces instead of being retried forever, while an
                # occasional reset over a long job costs nothing.
                consecutive_connection_errors = 0
                if status.get("state") in _TERMINAL_STATES:
                    return status
            if timeout is not None and (time_fn() - start) >= timeout:
                raise TimeoutError(
                    f"job {job_id} did not reach a terminal state within {timeout}s"
                )
            sleep_fn(interval)

    def poll_jobs_until_terminal(
        self,
        job_ids: Sequence[str],
        interval: float = 5.0,
        timeout: Optional[float] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> Dict[str, Dict[str, Any]]:
        """Poll :meth:`status_many` until EVERY id in ``job_ids`` is terminal.

        THE CONFIRMATION STEP FOR A BULK LOAD. A ``POST /objects`` 202 means
        the upload was ACCEPTED FOR REGISTRATION, not that it was stored --
        the object exists only once its ``KBDLUploadObject`` job reaches
        ``"completed"``. Both silent losses this method exists to catch were
        a 202 that a client recorded as success:

        * 2026-10-11, 3,669 archives from 96 concurrent uploaders: the job
          failed ``internal_error`` / ``"database is locked"``. The object
          was never registered and the client reported success.
        * 2026-10-15, 2,374 groups: job ``56e5d409…`` failed ``worker_lost``
          because its lease was claimed and never renewed. Lease expiry is
          never retried, so nothing re-ran it.

        Each round polls ONLY the ids not yet terminal, so a load of a few
        thousand jobs collapses to one request per round as they finish
        rather than re-asking about every id every time.

        It does NOT raise merely because a job FAILED: the failed status is
        returned like any other and the caller decides (matching
        :meth:`poll_until_terminal`, and unlike :meth:`submit_and_wait`).
        That is deliberate -- a bulk load wants the whole picture, not an
        exception on the first of 3,669 failures.

        Connection errors are tolerated exactly as :meth:`poll_until_terminal`
        tolerates them: the same ``_POLL_MAX_CONNECTION_ERRORS`` bound on
        CONSECUTIVE failures, reset by any successful poll. A lost connection
        is not a lost job.

        Args:
            job_ids: The jobs to wait on. Duplicates are collapsed. An empty
                sequence returns ``{}`` without making a request.
            interval: Seconds between rounds (passed to ``sleep_fn``).
                Defaults to 5.0 rather than :meth:`poll_until_terminal`'s 2.0
                because a round here covers up to 1,000 jobs.
            timeout: Optional overall wall-clock budget in seconds.
            sleep_fn: Injectable sleep function (default ``time.sleep``).
            time_fn: Injectable monotonic clock (default ``time.monotonic``).

        Returns:
            ``{job_id: final status dict}`` for every id, including the ones
            that reached ``"failed"``.

        Raises:
            KBDLNotFoundError: If the service reports ANY id as unknown. The
                message lists those ids. An unknown id cannot resolve by
                waiting, and for a bulk load it most likely means the client
                is confirming ids it never successfully submitted -- which is
                the failure mode, not a detail to poll through.
            TimeoutError: If ``timeout`` elapses first. The message names how
                many ids were still pending.
        """
        seen: set[str] = set()
        pending: List[str] = []
        for job_id in job_ids:
            if job_id not in seen:
                seen.add(job_id)
                pending.append(job_id)
        total = len(pending)

        final: Dict[str, Dict[str, Any]] = {}
        start = time_fn()
        consecutive_connection_errors = 0
        while pending:
            try:
                batch = self.status_many(pending)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as exc:
                # Same reasoning as poll_until_terminal: the jobs run on the
                # service, and an interrupted POST says nothing about them.
                consecutive_connection_errors += 1
                if consecutive_connection_errors > _POLL_MAX_CONNECTION_ERRORS:
                    raise
                self.log_warning(
                    f"transient connection error polling {len(pending)} job(s) "
                    f"({consecutive_connection_errors} of "
                    f"{_POLL_MAX_CONNECTION_ERRORS} tolerated): {exc}"
                )
            else:
                consecutive_connection_errors = 0
                unknown = batch.get("unknown") or []
                if unknown:
                    raise KBDLNotFoundError(
                        f"KBDL reports {len(unknown)} job id(s) as unknown "
                        f"(nonexistent, or belonging to another caller -- the "
                        f"service does not distinguish the two): "
                        f"{', '.join(unknown)}"
                    )
                jobs = batch.get("jobs") or {}
                still_pending: List[str] = []
                for job_id in pending:
                    status = jobs.get(job_id)
                    # An id in neither `jobs` nor `unknown` should not happen
                    # under the server contract; it stays pending rather than
                    # being invented as terminal, and surfaces as a timeout.
                    if status is not None and status.get("state") in _TERMINAL_STATES:
                        final[job_id] = status
                    else:
                        still_pending.append(job_id)
                pending = still_pending
                if not pending:
                    return final
            if timeout is not None and (time_fn() - start) >= timeout:
                raise TimeoutError(
                    f"{len(pending)} of {total} job(s) did not reach a terminal "
                    f"state within {timeout}s"
                )
            sleep_fn(interval)
        return final

    def submit_and_wait(
        self,
        job_type: str,
        params: Dict[str, Any],
        interval: float = 2.0,
        timeout: Optional[float] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> Dict[str, Any]:
        """Submit ``job_type`` with ``params``, poll to completion, and
        return the result.

        Convenience wrapper around :meth:`_submit` + :meth:`poll_until_terminal`
        + :meth:`get_job_result`. Raises :class:`KBDLJobFailedError` if the
        job's terminal state is ``"failed"``.

        Args:
            job_type: One of ``KBDL_SERVICE_UTILS`` job-type constants
                (``JOB_TYPE_GENOME_ANNOTATION``, etc.) or the equivalent
                literal string.
            params: The job-type-specific params dict.
            interval: Seconds between polls.
            timeout: Optional overall wall-clock budget in seconds.
            sleep_fn: Injectable sleep function (see :meth:`poll_until_terminal`).
            time_fn: Injectable monotonic clock (see :meth:`poll_until_terminal`).

        Returns:
            The job's result JSON (same shape as :meth:`get_job_result`).
        """
        job_id = self._submit(job_type, params)
        status = self.poll_until_terminal(
            job_id,
            interval=interval,
            timeout=timeout,
            sleep_fn=sleep_fn,
            time_fn=time_fn,
        )
        if status.get("state") == "failed":
            raise KBDLJobFailedError(job_id, status.get("failure"))
        return self.get_job_result(job_id)

    # ── object store ─────────────────────────────────────────────────────

    def upload_object(
        self,
        file: Union[str, Path, bytes, bytearray, Any],
        object_type: str,
        name: str,
        visibility: str,
        filename: Optional[str] = None,
        transform: str = "none",
    ) -> Dict[str, Any]:
        """Upload an object via the multipart ``POST /objects`` endpoint.

        This is also how a ``KBDLUploadObject`` job gets submitted -- there
        is no separate JSON-only submission path for it, since its params
        alone carry no bytes.

        A 202 MEANS ACCEPTED FOR REGISTRATION, NOT STORED. The object does
        not exist until its ``KBDLUploadObject`` job reaches ``"completed"``;
        a 202 only says the service took the bytes and queued the work.
        Treating the 202 as success is how two bulk loads lost uploads
        silently: on 2026-10-11 (3,669 archives, 96 concurrent uploaders) the
        jobs failed ``internal_error`` / ``"database is locked"``, and on
        2026-10-15 (2,374 groups) one failed ``worker_lost`` after its lease
        expired unrenewed. In both cases the client recorded success and
        nothing was registered.

        **Confirmation is therefore the caller's job, and for a bulk load it
        is not optional**: pass the returned job ids to
        :meth:`poll_jobs_until_terminal` (or :meth:`poll_until_terminal` for
        a single upload) and check each final state. A ``"failed"`` status is
        returned rather than raised, so the caller can retry or report it --
        ``KBDLUploadObject`` is idempotent (``transform="none"`` is
        content-addressed and ``ObjectStore.put`` dedups on ``object_id``;
        the transforms are byte-deterministic), so a retry is safe.

        With ``transform="none"`` the 202 body also carries
        ``expected_object_id``: the sha256 hex digest of the uploaded bytes,
        i.e. the ``object_id`` the content WILL have once the job completes.
        It lets a caller record the mapping before the job finishes and
        verify afterwards that it got the object it uploaded. It is absent
        for ``transform != "none"``, where the stored bytes are not the
        uploaded bytes and so the id cannot be known up front.

        Object types fall into two groups, and this method only ever
        creates the first kind:

        - **Caller-uploadable via this method**: ``"SKANIDB"``,
          ``"ModelMapping"``, ``"Media"``, ``"GenomeArchive"``, ``"SequenceSet"``.
        - **Operator-registered on the host, with no HTTP upload route by
          design**: ``"BaktaDB"``, ``"KofamProfiles"``, ``"CheckM2DB"``.
          These appear in :meth:`list_objects`/:meth:`get_object_metadata`
          like any other object, but the service deliberately exposes no
          way to upload one -- they are large, operator-curated reference
          databases seeded on the host, not caller content. Calling this
          method with ``object_type="CheckM2DB"`` (or ``"BaktaDB"``/
          ``"KofamProfiles"``) is a category error; there is no route that
          accepts it.

        Args:
            file: A path (``str``/``Path``), raw ``bytes``/``bytearray``,
                or an open binary file-like object to upload.
            object_type: One of the caller-uploadable object types listed
                above.
            name: Display name for the object.
            visibility: ``"public"`` or ``"private"``.
            filename: Optional filename to send in the multipart part;
                defaults to ``name``.
            transform: Server-side post-processing to apply to the upload,
                default ``"none"``. Two surprising, already-implemented
                server behaviours to know before passing anything else:

                - ``transform != "none"`` is valid ONLY when
                  ``object_type == "GenomeArchive"``; any other
                  ``object_type`` combined with a non-``"none"`` transform
                  is rejected with HTTP 400.
                - ``transform != "none"`` disables the pre-hash dedup
                  short-circuit, so such an upload ALWAYS returns
                  ``{"job_id": ...}`` (202) and never ``{"object_id": ...}``
                  (201), even if identical content was uploaded before.

                The default ``transform="none"`` is sent explicitly for
                ``SequenceSet`` and omitted for other object types.

        Returns:
            With ``transform="none"``: ``{"job_id": ..., "expected_object_id":
            ...}`` for newly-hashed content (HTTP 202), or
            ``{"object_id": ...}`` if the content already hashes to an object
            the caller can already see (HTTP 201) -- the upload is discarded
            server-side in that case and no new job is queued. With
            ``transform != "none"``: always ``{"job_id": ...}`` (HTTP 202),
            with NO ``expected_object_id``; the 201/dedup path never applies.
            Only the 201 form means the object exists now; see the
            accepted-not-stored paragraph above.
        """
        opened: Optional[Any] = None
        if hasattr(file, "read"):
            fileobj = file
        elif isinstance(file, (bytes, bytearray)):
            fileobj = io.BytesIO(file)
        else:
            opened = open(file, "rb")
            fileobj = opened

        try:
            files = {"file": (filename or name, fileobj)}
            data = {"object_type": object_type, "name": name, "visibility": visibility}
            if transform != "none" or object_type == "SequenceSet":
                data["transform"] = transform
            response = self._request("POST", "/objects", files=files, data=data)
            return response.json()
        finally:
            if opened is not None:
                opened.close()

    def list_objects(self) -> List[Dict[str, Any]]:
        """List the caller's objects."""
        return self._request("GET", "/objects").json()

    def get_object_metadata(self, object_id: str) -> Dict[str, Any]:
        """Return metadata for a single object.

        Raises :class:`KBDLNotFoundError` if it doesn't exist / isn't
        visible to the caller.
        """
        return self._request("GET", f"/objects/{object_id}").json()

    def download_object(
        self, object_id: str, dest_path: "str | Path"
    ) -> Path:
        """Download an object's BYTES to ``dest_path``, verifying the digest.

        Streams ``GET /objects/{object_id}/content`` to a temp file BESIDE
        ``dest_path``, hashing as it goes, and only then moves it into place
        with :func:`os.replace`. The order is the whole point:

        - THE CHECK PRECEDES THE RENAME. A content object id is the sha256 of
          its bytes, so a completed download carries its own proof. Verifying
          after the rename would mean a truncated body had already become the
          cache entry a later run reuses, and a run that reuses a poisoned
          cache produces wrong entity hashes with nothing to show why.
        - THE RENAME IS ATOMIC. A reader either sees no file or sees the whole
          verified one; it can never see a partial. The temp file is created
          in ``dest_path``'s own directory so the replace stays within one
          filesystem (a cross-device ``os.replace`` raises).
        - A MISMATCH DELETES THE TEMP FILE and raises
          :class:`KBDLObjectDigestError`, so nothing is cached and the next
          attempt starts clean.

        THE DIGEST IS CHECKED FOR CONTENT OBJECTS ONLY. A REFERENCE object's
        id (``ref:...``) is a hash of the resolved path, not of the bytes, so
        there is nothing for the bytes to equal; such an object is downloaded
        and placed with no digest comparison (see :func:`is_content_object`).
        CanonicalGenome objects are content objects and ARE checked.

        Args:
            object_id: The KBDL object id. For a content object this is also
                the expected sha256 of the downloaded bytes.
            dest_path: Where to place the verified file. Parent directories
                are created.

        Returns:
            ``Path(dest_path)`` -- the verified file.

        Raises:
            KBDLNotFoundError: No such object, or not visible to the caller.
            KBDLObjectDigestError: A content object's sha256 is not its id.
                The temp file has been deleted; nothing is left behind.
        """
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{os.getpid()}.part")
        digest = hashlib.sha256()
        try:
            response = self._request(
                "GET", f"/objects/{object_id}/content", stream=True
            )
            with tmp.open("wb") as handle:
                for chunk in response.iter_content(
                    chunk_size=DOWNLOAD_CHUNK_BYTES
                ):
                    if not chunk:
                        continue
                    digest.update(chunk)
                    handle.write(chunk)
            if is_content_object(object_id):
                actual = digest.hexdigest()
                if actual != str(object_id):
                    raise KBDLObjectDigestError(str(object_id), actual)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, dest)
        return dest

    def list_archive_files(self, object_id: str) -> List[Dict[str, Any]]:
        """List the entries inside an archive-type object.

        Raises :class:`KBDLConflictError` if ``object_id`` is not an
        archive-type object.
        """
        return self._request("GET", f"/objects/{object_id}/files").json()

    def delete_object(self, object_id: str) -> None:
        """Delete an object (owner-only; idempotent if already absent)."""
        self._request("DELETE", f"/objects/{object_id}")

    # ── The dataset mirror (PRD kbdl-dataset-mirror-v1) ─────────────────
    #
    # Seven methods over the ``/datasets`` routes KBDL serves versioned,
    # full-snapshot parquet copies of BERDL lakehouse tables from. Every one
    # of them needs a valid KBase token; the four POSTs additionally need the
    # caller on the service's ``KBDL_DATASET_PUBLISHERS`` list and answer 403
    # (:class:`KBDLNotAuthorizedError`) otherwise -- which is a MISSING
    # PERMISSION and not a stale token, hence the separate type.
    #
    # REGISTRATION (:meth:`publish_dataset_version`) IS THE ONLY STEP THAT
    # MAKES ANYTHING PUBLIC. The files and the manifest are uploaded as
    # private objects first (see
    # :class:`kbutillib.domains.kbase.berdl.dataset_publish.DatasetPublisher`),
    # so an aborted publish discloses nothing.
    #
    # Together these four -- ``upload_object``, ``poll_jobs_until_terminal``,
    # ``get_dataset_version``, ``publish_dataset_version`` -- are exactly the
    # ``KBDLPort`` protocol that publisher is written against, so a real
    # client satisfies it structurally with no import either way.

    def list_datasets(self) -> List[Dict[str, Any]]:
        """``GET /datasets`` -- every dataset with its latest version.

        Returns:
            One record per dataset: ``{name, source, latest_version,
            latest_published_at, version_count}``. A dataset with no
            registered version still appears, with nulls.
        """
        return self._request("GET", "/datasets").json()

    def get_dataset_version(
        self, name: str, version: str = "latest"
    ) -> Dict[str, Any]:
        """One registered version AND its manifest.

        ``GET /datasets/{name}/latest`` for ``version="latest"`` (the
        default), otherwise ``GET /datasets/{name}/versions/{version}``.

        Args:
            name: The dataset name, ``"<namespace>.<table>"``.
            version: A version number, or ``"latest"``.

        Returns:
            ``{"version": <record>, "manifest": <manifest>}``.

        Raises:
            KBDLGoneError: The version EXISTS BUT IS RETIRED (410). The body
                is the same shape as a 200's and is carried on the exception,
                so a caller can report the tombstone rather than guess.
            KBDLNotFoundError: No such dataset, or no such version (404) --
                including a dataset that has never had one.
        """
        target = "latest" if version is None else str(version)
        path = (
            f"/datasets/{name}/latest"
            if target == "latest"
            else f"/datasets/{name}/versions/{target}"
        )
        return self._request("GET", path).json()

    def list_dataset_versions(self, name: str) -> List[Dict[str, Any]]:
        """``GET /datasets/{name}/versions`` -- every version, NEWEST FIRST.

        RETIRED VERSIONS ARE INCLUDED (that is the point: retirement is a
        metadata state and the history must stay visible), and no manifests
        are returned -- fetch one with :meth:`get_dataset_version`.
        """
        return self._request("GET", f"/datasets/{name}/versions").json()

    def publish_dataset_version(
        self, name: str, manifest_object_id: str
    ) -> Dict[str, Any]:
        """``POST /datasets/{name}/versions`` -- REGISTER a new version.

        This is the step that makes the already-uploaded private files and
        manifest public; nothing before it discloses anything.

        A 201 registers a new version and a 200 is the IDEMPOTENT REPEAT of
        an already-PUBLISHED one -- both return the record and both are
        success, which is what makes a re-run of an interrupted publish safe.

        Args:
            name: The dataset name.
            manifest_object_id: The sha256 of the manifest object's bytes,
                which is also its KBDL object id.

        Returns:
            The version record.

        Raises:
            KBDLConflictError: A 409. **When its ``tombstone`` is set the
                manifest belongs to a RETIRED version**, i.e. this manifest
                object id is permanently spent and no retry can ever
                succeed. That case is DELIBERATELY an error and never a
                success: read as an idempotent repeat, a withdrawn snapshot
                would be reported to the operator as live.
            KBDLNotAuthorizedError: The caller is not a dataset publisher.
        """
        return self._request(
            "POST",
            f"/datasets/{name}/versions",
            json={"manifest_object_id": manifest_object_id},
        ).json()

    def retire_dataset_version(
        self, name: str, version: str, reason: str
    ) -> Dict[str, Any]:
        """``POST /datasets/{name}/versions/{version}/retire`` -- withdraw it.

        METADATA ONLY: this deletes NOTHING. The version stops being served
        (its reads answer 410) and its objects become reclaimable, but the
        bytes go only when :meth:`reclaim_dataset` is run without
        ``dry_run``. Separating the two is what makes a mistaken retirement
        recoverable.

        Args:
            name: The dataset name.
            version: The version to retire.
            reason: Why -- recorded on the record as ``retire_reason``.

        Returns:
            The updated version record. Retiring an ALREADY-RETIRED version
            is a 200 no-op, not an error.

        Raises:
            KBDLConflictError: A 409 -- the version is the LATEST (retiring
                it would leave partners with nothing current) or it is HELD
                (a hold exists precisely to block this).
        """
        return self._request(
            "POST",
            f"/datasets/{name}/versions/{version}/retire",
            json={"reason": reason},
        ).json()

    def hold_dataset_version(
        self, name: str, version: str, reason: Optional[str]
    ) -> Dict[str, Any]:
        """``POST /datasets/{name}/versions/{version}/hold`` -- hold/release.

        ONE ROUTE, TWO DIRECTIONS, DISTINGUISHED BY THE BODY:

        * ``reason="<text>"`` sends ``{"reason": "<text>"}`` and HOLDS the
          version -- retirement and reclamation then refuse it.
        * ``reason=None`` sends ``{"reason": null}`` and RELEASES the hold.

        ``reason=None`` is therefore NOT "no reason supplied, leave the body
        out": the explicit JSON null IS the release instruction, so the key
        is always sent.

        Returns:
            The updated version record (``hold_reason`` set, or null).
        """
        return self._request(
            "POST",
            f"/datasets/{name}/versions/{version}/hold",
            json={"reason": reason},
        ).json()

    def reclaim_dataset(
        self,
        name: str,
        dry_run: bool = True,
        assume_retired: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """``POST /datasets/{name}/reclaim`` -- delete retired versions' objects.

        ``dry_run`` DEFAULTS TO TRUE because the alternative is an
        irreversible delete of partner-facing bytes on a bare call.

        Args:
            name: The dataset name.
            dry_run: When true nothing is deleted and the report is an
                ESTIMATE of what would be -- the service does not take the
                locks a real run takes, so a version that becomes busy in
                between still ends up in ``kept_busy`` on the real run.
            assume_retired: Versions to COUNT AS RETIRED for the estimate,
                for previewing a retire-then-reclaim before retiring
                anything. **Only valid with ``dry_run``** -- the service
                answers 400 otherwise, and this method refuses it locally
                (:class:`KBDLBadRequestError`, no request made) rather than
                spend a round trip to be told so.

        Returns:
            ``{deleted: [object_id], kept_foreign: [object_id], kept_busy:
            [{object_id, reason}], bytes_freed: int}``. ``kept_foreign`` is
            objects a version references but does not own -- never deleted.
        """
        payload: Dict[str, Any] = {"dry_run": bool(dry_run)}
        if assume_retired is not None:
            if not dry_run:
                raise KBDLBadRequestError(
                    "assume_retired is only valid with dry_run=True: it asks "
                    "for an ESTIMATE that treats those versions as retired, "
                    "which is meaningless for a run that actually deletes. "
                    "No request was made. Retire them first, then call "
                    "reclaim_dataset(dry_run=False) with no assume_retired."
                )
            payload["assume_retired"] = [str(v) for v in assume_retired]
        return self._request(
            "POST", f"/datasets/{name}/reclaim", json=payload
        ).json()


# ── Composition-based implementation ─────────────────────────────────────


class KBDLServiceUtilsImpl:
    """Composition-based version of KBDLServiceUtils.

    Holds ``env: SharedEnvUtils`` instead of inheriting. Delegates all
    method calls to an internal legacy instance.
    """

    def __init__(self, env, **kwargs):
        self._env = env
        # Build kwargs to pass through to legacy constructor
        _kwargs = {
            "config_file": False,
            "token_file": None,
            "kbase_token_file": None,
        }
        # Copy token if env has one
        try:
            _kwargs["token"] = env.get_token("kbase")
        except Exception:
            pass
        _kwargs.update(kwargs)
        self._delegate_kwargs = _kwargs
        # Delegate construction is deferred: KBDLServiceUtils now requires an
        # endpoint (via base_url or KBDL_SERVICE_URL) and raises if none is
        # configured. Building it lazily means merely registering / holding this
        # wrapper (e.g. the toolkit's lazy ``kbdl_service`` property) does not
        # force endpoint resolution -- the clear ValueError surfaces on first
        # real use instead of at wrapper-construction time.
        self._delegate_instance: Optional[KBDLServiceUtils] = None

    @property
    def _delegate(self) -> "KBDLServiceUtils":
        if self._delegate_instance is None:
            self._delegate_instance = KBDLServiceUtils(**self._delegate_kwargs)
        return self._delegate_instance

    @property
    def env(self):
        return self._env

    def __getattr__(self, name):
        # Delegate all attribute access to the legacy instance
        return getattr(self._delegate, name)
