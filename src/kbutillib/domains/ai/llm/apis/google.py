"""Google's Gemini API: the OpenAI-compatible chat path, plus Batch Mode.

:class:`GoogleBackend` is an :class:`~.http.OpenAICompatibleBackend` -- the
chat path is inherited unchanged, because Google really does serve
``POST {base_url}/chat/completions`` and ``GET {base_url}/models`` at
``https://generativelanguage.googleapis.com/v1beta/openai`` and an endpoint
declared ``kind: openai`` against that URL has been working for months.  What
this class adds is the DEFERRED path: the three optional api-type members
(:data:`~..protocol.DEFERRED_MEMBERS`) over Google's Batch Mode, which bills
at exactly half the interactive rate.

THREE AUTH/PATH FACTS, ALL MEASURED ON h100 2026-12-07/08, none of them
guessable from the other:

1. The chat path and the batch path use DIFFERENT CREDENTIAL HEADERS.
   ``{base_url}/chat/completions`` and the batch *create* and *list* calls
   take ``Authorization: Bearer <key>``.  The Files API and the per-batch GET
   take ``x-goog-api-key: <key>`` and answer **401** to a bearer.  This is
   not a preference: it is two different services behind one hostname.
2. The compat layer has NO Files endpoint -- ``GET /v1beta/openai/files`` is
   **404** -- and no per-file content route (``/files/<id>/content`` is 404
   too).  Upload and download go through the NATIVE API at
   ``/upload/v1beta/files`` and ``/v1beta/files/<id>:download?alt=media``.
3. The compat layer's PER-BATCH GET is **400 INVALID_ARGUMENT**, for a handle
   it issued itself and lists happily.  Polling therefore goes to the native
   ``GET /v1beta/batches/<id>``, which is 200 and is also the only place that
   reports a usable row count (see below).  Polling by LIST-and-filter was
   rejected: it is O(every batch on the account) and paginated, so a busy
   account's older batches would push a caller's own handle off the page.

WHY A SEPARATE ``kind`` RATHER THAN A FLAG ON ``openai``.  Every fact above
is Google's, not OpenAI's, and ``OpenAICompatibleBackend`` is the backend a
local vLLM port is reached through.  Teaching it a second credential header,
a native URL family and a JSONL result dialect would put Google's quirks in
the path of every self-hosted model on poplar, for no gain -- and
``supports_deferred`` is a CLASS attribute, so a vLLM endpoint would start
claiming a capability it does not have.  An endpoint moves to the deferred
path by changing ``kind: openai`` to ``kind: google``; nothing else about it
changes, and its chat behaviour is byte-identical because this class
overrides none of that path.

THE RESULT DIALECT IS NOT OPENAI'S, AND THIS IS THE TRAP THE WHOLE FILE
EXISTS FOR.  A batch created through the OPENAI-COMPATIBLE endpoint returns
results in a HALF-TRANSLATED shape -- the envelope is OpenAI's
(``object: chat.completion``, ``choices[0].message.content``) but the
bookkeeping fields are Google's protobuf camelCase::

    {"custom_id": "...", "response": {"status_code": 200, "body": {
        "choices": [{"message": {...}, "finishReason": "stop"}],
        "usage": {"promptTokens": 8, "completionTokens": 1, "totalTokens": 9}}}}

:func:`read_chat_envelope` reads ``finish_reason`` and
``usage.prompt_tokens``/``completion_tokens``.  Handed the above it returns
``finish_reason=None`` and ``usage={"prompt_tokens": None,
"completion_tokens": None}`` -- and that second value is far worse than no
usage at all.  ``usage`` is not ``None``, so it reads as MEASURED; every
count inside it is ``None``, so ``_token_total`` is 0.  A budgeted endpoint
would record a batch of real spend as free, and the ``finishReason`` miss
would let a reply truncated at the token ceiling settle as a VOTE.  Both are
silent.  :func:`normalise_batch_body` translates the camelCase spellings
BEFORE the shared reader sees them, which is why the translation is a
module-level function with its own test rather than a line inside a method.

Everything here honours the never-raise rule of :mod:`..protocol`: a deferred
submission can represent a 24-hour wait and a charge the provider has already
taken, so an exception escaping into a caller's claim loop is even less
acceptable than on the single-call path.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import httpx

from ..halt_causes import NETWORK_ERROR, with_halt_cause
from ..types import (
    AuthError,
    CallTimeout,
    DeferredItem,
    DeferredResults,
    DeferredState,
    DeferredSubmission,
    InvalidOutput,
    LLMError,
    LLMResult,
    TransportError,
    as_llm_request,
)
from .http import OpenAICompatibleBackend
from .http_common import (
    BODY_EXCERPT_CHARS,
    normalise_base_url,
    read_chat_envelope,
    redact,
    scan_json_objects,
    strip_think,
)

logger = logging.getLogger(__name__)

__all__ = [
    "GOOGLE_BASE_URL",
    "GOOGLE_BATCH_ENDPOINTS",
    "GOOGLE_DEFERRED_STATES",
    "GoogleBackend",
    "batch_jsonl_body",
    "native_base_url",
    "normalise_batch_body",
    "read_batch_line",
]

#: Google's OpenAI-compatibility base URL -- the one the chat path uses.
GOOGLE_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

#: The two endpoints Batch Mode accepts, read off the API's own refusal of an
#: empty create.  Only the first is ever used here; the second is recorded so
#: a later embeddings seat does not have to re-derive it.
GOOGLE_BATCH_ENDPOINTS = ("/v1/chat/completions", "/v1/embeddings")

#: Google's ``GenerateContentBatch.state`` values mapped onto
#: :data:`~..types.DEFERRED_STATES`.
#:
#: ``CANCELLED`` and ``EXPIRED`` map to ``failed`` and not to ``pending``.
#: Both are FINISHED states that will never produce a results file, so
#: reporting them as pending would poll a dead batch until something else
#: timed it out -- which is the "parked for ever" failure the caller's
#: terminal-state rule exists to prevent.
GOOGLE_DEFERRED_STATES: Dict[str, str] = {
    "BATCH_STATE_PENDING": "pending",
    "BATCH_STATE_RUNNING": "pending",
    "BATCH_STATE_SUCCEEDED": "ready",
    "BATCH_STATE_FAILED": "failed",
    "BATCH_STATE_CANCELLED": "failed",
    "BATCH_STATE_EXPIRED": "failed",
}

#: ``{Google's camelCase: the OpenAI snake_case the shared reader wants}``.
#: See the module docstring for why reading the wrong one is worse than
#: reading nothing.
_CAMEL_TO_SNAKE = {
    "finishReason": "finish_reason",
    "promptTokens": "prompt_tokens",
    "completionTokens": "completion_tokens",
    "totalTokens": "total_tokens",
}


def native_base_url(base_url: str) -> str:
    """The NATIVE API base for a compat *base_url*.

    ``.../v1beta/openai`` -> ``.../v1beta``.  Derived rather than configured
    so an endpoint cannot be left with a compat URL and a native URL that
    disagree -- two base URLs on one endpoint is two things to keep in step
    and one of them would eventually be wrong.  A *base_url* that is not a
    compat URL is returned unchanged, so a user who points this kind at a
    native base directly still gets a usable native base.
    """
    url = normalise_base_url(base_url)
    suffix = "/openai"
    return url[: -len(suffix)] if url.endswith(suffix) else url


def normalise_batch_body(body: Any) -> Any:
    """Return *body* with Google's camelCase bookkeeping keys renamed.

    Recursive over mappings and lists, renaming only the four keys of
    :data:`_CAMEL_TO_SNAKE` and touching nothing else -- in particular not
    ``custom_id``, not ``status_code`` and not any field of the model's own
    answer, which is free-form JSON the council parses itself and where a
    blanket camelCase-to-snake_case rewrite would corrupt a legitimate
    ``{"roleId": ...}`` answer key.

    An existing snake_case key WINS: if a body somehow carries both
    spellings, the already-correct one is not overwritten by the translation.
    Google could start emitting the OpenAI spelling at any time, and a
    translation that clobbered it would turn a provider FIX into a
    regression here.
    """
    if isinstance(body, list):
        return [normalise_batch_body(entry) for entry in body]
    if not isinstance(body, Mapping):
        return body
    out: Dict[str, Any] = {}
    for key, value in body.items():
        out[str(key)] = normalise_batch_body(value)
    for camel, snake in _CAMEL_TO_SNAKE.items():
        if camel in out and snake not in out:
            out[snake] = out.pop(camel)
        else:
            out.pop(camel, None)
    return out


def batch_jsonl_body(
    items: Sequence[DeferredItem],
    *,
    params: Mapping[str, Mapping[str, Any]],
    url: str = GOOGLE_BATCH_ENDPOINTS[0],
) -> bytes:
    """Render *items* as the JSONL file Batch Mode takes as input.

    One line per item: ``{"custom_id", "method", "url", "body"}``, where
    ``body`` is an ordinary chat-completions request.

    *params* is ``{custom_id: generation parameters}`` -- what the backend
    would send INTERACTIVELY for that same request, which is where
    ``max_output_tokens`` becomes ``max_tokens``
    (``http_common.HttpBackend._params``).  It is passed IN rather than
    computed here because that translation must have exactly one definition:
    a batch body spelling the token ceiling differently from the interactive
    body would be a different question asked of the same model, and the
    answers would not be comparable with the interactive ones already in the
    store.
    """
    lines: List[str] = []
    for item in items:
        req = item.request
        body: Dict[str, Any] = {
            "model": req.model,
            "messages": [
                {"role": "system", "content": req.system},
                {"role": "user", "content": req.user},
            ],
        }
        body.update(dict(params.get(item.custom_id) or {}))
        lines.append(
            json.dumps(
                {
                    "custom_id": item.custom_id,
                    "method": "POST",
                    "url": url,
                    "body": body,
                },
                sort_keys=True,
            )
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def read_batch_line(line: Any, backend_name: str = "google") -> Tuple[Optional[str], LLMResult]:
    """Read one line of a results file as ``(custom_id, LLMResult)``.

    Mirrors ``HttpBackend._complete``'s reading of an interactive reply, in
    the same order and with the same verdicts -- a per-row HTTP status, then
    a missing content, then a truncation, then a reply with no JSON object --
    so a deferred answer and an interactive one from the same model settle
    identically.  Rewriting those checks differently here would be a second
    definition of "a usable answer".

    A ``custom_id`` of ``None`` means the line itself was unreadable, which
    the caller cannot attribute to any call.
    """
    started = time.monotonic()
    if not isinstance(line, Mapping):
        return None, _failed_result(
            InvalidOutput(f"{backend_name}: a results line was not a JSON object").to_error(),
            started,
        )
    custom_id = line.get("custom_id")
    cid = str(custom_id) if isinstance(custom_id, str) and custom_id else None

    response = line.get("response")
    if not isinstance(response, Mapping):
        # A row the provider failed outright carries ``error`` instead.
        detail = redact(json.dumps(line.get("error"))[:BODY_EXCERPT_CHARS]) if line.get("error") else "no response object"
        return cid, _failed_result(
            InvalidOutput(f"{backend_name}: batch row produced no response ({detail})").to_error(),
            started,
        )

    status = response.get("status_code")
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = 0
    body = normalise_batch_body(response.get("body"))

    if status_code and not 200 <= status_code < 300:
        error = _row_status_error(status_code, body, backend_name)
        return cid, _failed_result(error, started)

    reply = read_chat_envelope(body)
    if reply.content is None:
        if reply.finish_reason == "length":
            return cid, _failed_result(
                InvalidOutput(
                    f"{backend_name}: batch row truncated at the token ceiling with "
                    "no content (reasoning budget exhausted); a cut-off answer is "
                    "not a vote"
                ).to_error(),
                started,
                reply=reply,
                truncated=True,
            )
        return cid, _failed_result(
            InvalidOutput(
                f"{backend_name}: batch row carried no choices[0].message.content"
            ).to_error(),
            started,
            reply=reply,
        )
    if reply.finish_reason == "length":
        return cid, _failed_result(
            InvalidOutput(
                f"{backend_name}: batch row truncated at the token ceiling; "
                "a cut-off answer is not a vote"
            ).to_error(),
            started,
            reply=reply,
            text=reply.content,
            truncated=True,
        )

    scan = scan_json_objects(strip_think(reply.content))
    if scan.obj is None:
        return cid, _failed_result(
            InvalidOutput(
                f"{backend_name}: batch row contained no single JSON object: "
                f"{reply.content[:BODY_EXCERPT_CHARS]!r}"
            ).to_error(),
            started,
            reply=reply,
            text=reply.content,
        )
    return cid, LLMResult(
        ok=True,
        text=reply.content,
        parsed=scan.obj,
        resolved_model=reply.resolved_model,
        usage=reply.usage,
        elapsed_s=0.0,
        finish_reason=reply.finish_reason,
        truncated=False,
        schema_enforced=False,
    )


def _row_status_error(status: int, body: Any, backend_name: str) -> LLMError:
    """The typed error for a per-ROW non-2xx inside a results file.

    Deliberately NOT ``HttpBackend._status_error``: that one classifies the
    health of the ENDPOINT, and a 429 or a 401 reported against ONE row of a
    finished batch says nothing about it -- the batch was accepted, ran and
    came back.  Halting or retrying the endpoint on a single row's status
    would punish every other seat for one row's refusal, so every row-level
    failure is reported as ``invalid_output``: terminal for this call, inert
    for the endpoint.
    """
    excerpt = redact(json.dumps(body)[:BODY_EXCERPT_CHARS]) if body is not None else ""
    return InvalidOutput(
        f"{backend_name}: batch row returned HTTP {status}: {excerpt!r}"
    ).to_error()


def _failed_result(
    error: LLMError,
    started: float,
    reply: Any = None,
    text: Optional[str] = None,
    truncated: bool = False,
) -> LLMResult:
    """One row's ``ok=False`` result, keeping whatever was learned."""
    return LLMResult(
        ok=False,
        text=text,
        parsed=None,
        resolved_model=getattr(reply, "resolved_model", None),
        usage=getattr(reply, "usage", None),
        elapsed_s=time.monotonic() - started,
        finish_reason=getattr(reply, "finish_reason", None),
        truncated=truncated,
        schema_enforced=False,
        error=error,
    )


class GoogleBackend(OpenAICompatibleBackend):
    """Gemini seats: the compat chat path, plus Batch Mode behind it.

    The chat path is :class:`~.http.OpenAICompatibleBackend`'s, inherited and
    not overridden, so an endpoint moved from ``kind: openai`` to
    ``kind: google`` asks the model exactly the same question in exactly the
    same body.  One behaviour IS inherited that deserves naming because it
    is wrong for this provider and harmless in practice: a 404 whose body
    names the model reads as ``model_unavailable`` ("vLLM has not loaded
    it"), which for Google means "no such model".  It parks instead of
    failing, so the call waits rather than being lost -- the conservative
    direction, and changing it would need a measurement of what Google
    actually answers for an unknown model, which this has not made.
    """

    kind = "google"
    default_base_url = GOOGLE_BASE_URL

    #: Google's compat surface exposes no search tool; same as every other
    #: HTTP backend here.
    supports_web_search = False

    #: Batch Mode exists, and all three of
    #: :data:`~..protocol.DEFERRED_MEMBERS` are implemented below.  Both
    #: halves are required by ``protocol.supports_deferred``.
    supports_deferred = True

    # -- the native surface ------------------------------------------------

    @property
    def native_base_url(self) -> str:
        """The native API base, derived from the compat one."""
        return native_base_url(self.base_url)

    @property
    def upload_base_url(self) -> str:
        """Where a file upload POSTs: ``.../upload/v1beta``.

        Google serves uploads on a SEPARATE path prefix from everything else
        -- ``/upload/v1beta/files`` creates, ``/v1beta/files`` lists and
        downloads -- so this is not a suffix on the native base but a
        rewrite of it.  Derived from :attr:`native_base_url` so one
        configured URL drives all three.
        """
        native = self.native_base_url
        marker = "/v1beta"
        if marker in native:
            head, _, tail = native.rpartition(marker)
            return f"{head}/upload{marker}{tail}"
        return native

    def _native_headers(self) -> Tuple[Dict[str, str], Optional[LLMError]]:
        """``x-goog-api-key`` headers for the Files and per-batch routes.

        A SECOND header scheme, not a second credential: the same key, under
        the name the native service accepts.  Built per call and never
        stored, exactly as :meth:`~.http_common.HttpBackend._headers` is.
        """
        bearer, auth_error = self._bearer()
        if auth_error is not None:
            return {}, auth_error
        if not bearer or bearer == "EMPTY":
            # ``OpenAICompatibleBackend._bearer`` answers "EMPTY" when no key
            # is configured, because vLLM wants the header present and
            # ignores it.  Google does not: an unkeyed request is a 401 on
            # every route, so this is reported as the auth failure it is
            # rather than sent and discovered.
            return {}, AuthError(
                f"{self.name}: Google's API needs a key and none is configured "
                "(set the endpoint's api_key_env); no request was sent."
            ).to_error()
        return {"x-goog-api-key": bearer}, None

    # -- deferred: submit --------------------------------------------------

    async def submit_deferred(self, items: Sequence[Any]) -> DeferredSubmission:
        """Upload *items* as a JSONL file and create a batch over it.

        Two requests, in this order and with DIFFERENT auth headers (see the
        module docstring): the file upload is native
        (``x-goog-api-key``), the batch create is compat
        (``Authorization: Bearer``).

        Never raises.  An empty *items* is refused locally and costs nothing
        -- Google answers an empty create with a message about supported
        endpoints, which is a confusing way to learn that the caller had
        nothing to send.
        """
        try:
            return await self._submit_deferred(list(items))
        except Exception as exc:  # noqa: BLE001 - an api type never raises
            return DeferredSubmission(ok=False, error=self._unexpected(exc, "submit"))

    async def _submit_deferred(self, items: List[Any]) -> DeferredSubmission:
        typed = [
            entry if isinstance(entry, DeferredItem) else DeferredItem(**dict(entry))
            for entry in items
        ]
        if not typed:
            return DeferredSubmission(
                ok=False,
                error=InvalidOutput(
                    f"{self.name}: a deferred submission needs at least one item"
                ).to_error(),
            )
        seen: Dict[str, int] = {}
        for item in typed:
            seen[item.custom_id] = seen.get(item.custom_id, 0) + 1
        duplicates = sorted(cid for cid, n in seen.items() if n > 1)
        if duplicates:
            # Refused LOCALLY, before a single byte is uploaded.  The results
            # file is keyed by custom_id, so two rows sharing one would make
            # one of the two answers unattributable -- and the caller would
            # have paid for both.
            return DeferredSubmission(
                ok=False,
                error=InvalidOutput(
                    f"{self.name}: duplicate custom_id in one deferred submission "
                    f"({', '.join(duplicates)}); results are keyed by custom_id, so "
                    "one of the answers could not be attributed"
                ).to_error(),
            )

        params = {
            item.custom_id: self._deferred_params(item.request) for item in typed
        }
        payload = batch_jsonl_body(typed, params=params)

        native, auth_error = self._native_headers()
        if auth_error is not None:
            return DeferredSubmission(ok=False, error=auth_error)

        upload = await self._request(
            "POST",
            f"{self.upload_base_url}/files",
            params={"uploadType": "media"},
            content=payload,
            headers={**native, "Content-Type": "application/jsonl"},
        )
        if isinstance(upload, LLMError):
            return DeferredSubmission(ok=False, error=upload)
        if upload.status_code >= 400:
            return DeferredSubmission(
                ok=False, error=self._status_error(upload, None)
            )
        file_name = _dig(_json_or_none(upload), "file", "name")
        if not isinstance(file_name, str) or not file_name:
            return DeferredSubmission(
                ok=False,
                error=InvalidOutput(
                    f"{self.name}: file upload returned no file.name: "
                    f"{redact(upload.text[:BODY_EXCERPT_CHARS])!r}"
                ).to_error(),
            )

        create = await self._request(
            "POST",
            f"{self.base_url}/batches",
            json={
                "input_file_id": file_name,
                "endpoint": GOOGLE_BATCH_ENDPOINTS[0],
                "completion_window": "24h",
            },
            headers=self._headers(self._bearer()[0]),
        )
        if isinstance(create, LLMError):
            return DeferredSubmission(ok=False, error=create)
        if create.status_code >= 400:
            return DeferredSubmission(
                ok=False, error=self._status_error(create, None)
            )
        payload_json = _json_or_none(create)
        handle = _dig(payload_json, "id")
        if not isinstance(handle, str) or not handle:
            return DeferredSubmission(
                ok=False,
                error=InvalidOutput(
                    f"{self.name}: batch create returned no id: "
                    f"{redact(create.text[:BODY_EXCERPT_CHARS])!r}"
                ).to_error(),
            )
        accepted = _int_or_none(_dig(payload_json, "request_counts", "total"))
        logger.info(
            "google backend %s: submitted %d deferred item(s) as %s",
            self.name,
            len(typed),
            handle,
        )
        return DeferredSubmission(ok=True, handle=handle, accepted=accepted)

    def _deferred_params(self, request: Any) -> Dict[str, Any]:
        """The generation parameters one deferred row carries.

        ``_params`` is the INTERACTIVE mapping, reused on purpose: it is
        where ``max_output_tokens`` becomes ``max_tokens``
        (``http_common.HttpBackend._params``), and a batch body that spelled
        the ceiling differently would be a different question.  ``extra_body``
        is merged the same way the interactive body merges it.
        """
        req = as_llm_request(request)
        params = dict(self._params(req))
        params.update(self._extra_body(req))
        return params

    # -- deferred: poll ----------------------------------------------------

    async def poll_deferred(self, handle: str) -> DeferredState:
        """Where has *handle* got to?  Never raises.

        Asks the NATIVE per-batch route, because the compat one answers 400
        for a handle it issued itself (module docstring, fact 3).
        """
        try:
            return await self._poll_deferred(str(handle))
        except Exception as exc:  # noqa: BLE001 - an api type never raises
            return DeferredState(ok=False, error=self._unexpected(exc, "poll"))

    async def _poll_deferred(self, handle: str) -> DeferredState:
        native, auth_error = self._native_headers()
        if auth_error is not None:
            return DeferredState(ok=False, error=auth_error)
        response = await self._request(
            "GET", f"{self.native_base_url}/{_handle_path(handle)}", headers=native
        )
        if isinstance(response, LLMError):
            return DeferredState(ok=False, error=response)
        if response.status_code >= 400:
            return DeferredState(ok=False, error=self._status_error(response, None))
        body = _json_or_none(response)
        raw = _dig(body, "metadata", "state")
        state = GOOGLE_DEFERRED_STATES.get(str(raw))
        if state is None:
            # An UNKNOWN state is reported as a failed POLL (ok=False,
            # state='pending'), not as a failed BATCH.  A provider adding a
            # state name must not make a caller abandon work that is still
            # running; the honest answer is "I could not read this", which
            # keeps the caller polling and leaves the decision to its own
            # deadline.
            return DeferredState(
                ok=False,
                state="pending",
                detail=f"unrecognised state {raw!r}",
                error=InvalidOutput(
                    f"{self.name}: batch {handle} reported state {raw!r}, which this "
                    f"build does not know (known: {sorted(GOOGLE_DEFERRED_STATES)})"
                ).to_error(),
            )
        stats = _dig(body, "metadata", "batchStats") or {}
        detail = str(raw)
        if isinstance(stats, Mapping) and stats:
            detail = f"{raw} {json.dumps(dict(stats), sort_keys=True)}"
        return DeferredState(ok=True, state=state, detail=detail)

    # -- deferred: fetch ---------------------------------------------------

    async def fetch_deferred(self, handle: str) -> DeferredResults:
        """Download and read *handle*'s results file.  Never raises."""
        try:
            return await self._fetch_deferred(str(handle))
        except Exception as exc:  # noqa: BLE001 - an api type never raises
            return DeferredResults(ok=False, error=self._unexpected(exc, "fetch"))

    async def _fetch_deferred(self, handle: str) -> DeferredResults:
        native, auth_error = self._native_headers()
        if auth_error is not None:
            return DeferredResults(ok=False, error=auth_error)
        meta = await self._request(
            "GET", f"{self.native_base_url}/{_handle_path(handle)}", headers=native
        )
        if isinstance(meta, LLMError):
            return DeferredResults(ok=False, error=meta)
        if meta.status_code >= 400:
            return DeferredResults(ok=False, error=self._status_error(meta, None))
        body = _json_or_none(meta)
        results_file = _dig(body, "response", "responsesFile") or _dig(
            body, "metadata", "output", "responsesFile"
        )
        if not isinstance(results_file, str) or not results_file:
            return DeferredResults(
                ok=False,
                error=InvalidOutput(
                    f"{self.name}: batch {handle} named no responsesFile; state is "
                    f"{_dig(body, 'metadata', 'state')!r}"
                ).to_error(),
            )

        short = results_file.split("/")[-1]
        download = await self._request(
            "GET",
            f"{self.native_base_url}/files/{short}:download",
            params={"alt": "media"},
            headers=native,
        )
        if isinstance(download, LLMError):
            return DeferredResults(ok=False, error=download)
        if download.status_code >= 400:
            return DeferredResults(
                ok=False, error=self._status_error(download, None)
            )

        results: Dict[str, LLMResult] = {}
        unattributable = 0
        for raw_line in download.text.splitlines():
            text = raw_line.strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                unattributable += 1
                continue
            custom_id, result = read_batch_line(parsed, self.name)
            if custom_id is None:
                unattributable += 1
                continue
            results[custom_id] = result
        if unattributable:
            # Logged, not failed.  The rows that DID parse are real answers
            # the caller has paid for, and refusing the whole file over one
            # bad line would throw them away; a caller whose custom_id is
            # simply absent settles it as a missing answer, which is the
            # behaviour its own terminal rule already defines.
            logger.warning(
                "google backend %s: %d unreadable line(s) in the results of %s",
                self.name,
                unattributable,
                handle,
            )
        return DeferredResults(ok=True, results=results)

    # -- shared plumbing ---------------------------------------------------

    async def _request(self, method: str, url: str, **kwargs: Any) -> Any:
        """One HTTP request, returning the response or a typed ``LLMError``.

        The transport taxonomy is the single-call path's, reused rather than
        re-stated so a timeout against the Files API is the same kind of
        failure as a timeout against chat-completions.
        """
        try:
            return await self.client.request(
                method, url, timeout=self.timeout, **kwargs
            )
        except httpx.TimeoutException as exc:
            return with_halt_cause(
                CallTimeout(
                    f"{self.name}: no reply from {url} within {self.timeout}s "
                    f"({type(exc).__name__})"
                ).to_error(),
                NETWORK_ERROR,
            )
        except httpx.HTTPError as exc:
            return with_halt_cause(
                TransportError(
                    f"{self.name}: {type(exc).__name__}: {redact(str(exc))}"
                ).to_error(),
                NETWORK_ERROR,
            )

    def _unexpected(self, exc: BaseException, what: str) -> LLMError:
        """Convert an unforeseen exception into the never-raise contract."""
        logger.warning(
            "google backend %s: unexpected failure in deferred %s: %s",
            self.name,
            what,
            redact(f"{type(exc).__name__}: {exc}"),
        )
        return TransportError(
            f"{self.name}: deferred {what} failed unexpectedly: "
            f"{redact(f'{type(exc).__name__}: {exc}')}"
        ).to_error()


def _handle_path(handle: str) -> str:
    """The native path segment for an opaque *handle*.

    Google's create returns ``batches/<id>`` and the native GET lives at
    ``/v1beta/batches/<id>``, so the handle already IS the path.  Normalised
    rather than concatenated blindly: a handle that arrives bare (from a
    hand-written config, or a provider that stops prefixing) still resolves,
    and one that arrives prefixed is not doubled into ``batches/batches/<id>``.
    """
    text = str(handle).strip().strip("/")
    return text if text.startswith("batches/") else f"batches/{text}"


def _json_or_none(response: Any) -> Any:
    try:
        return response.json()
    except Exception:  # noqa: BLE001 - a body that is not JSON is no signal
        return None


def _dig(payload: Any, *keys: str) -> Any:
    """Walk nested mappings, returning ``None`` at the first missing key."""
    cursor = payload
    for key in keys:
        if not isinstance(cursor, Mapping):
            return None
        cursor = cursor.get(key)
    return cursor


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
