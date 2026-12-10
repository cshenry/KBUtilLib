"""The structural interface one way of reaching models must satisfy.

An *API type* is anything with the right shape: ARGO, an OpenAI-compatible
server, a headless CLI, a test fake, or a plug-in declared by another
distribution through the ``kbutillib.llm_api_types`` entry-point group.  The
wrapper never imports a concrete class, which is what lets a plug-in be added
without touching this package.

Two members are REQUIRED and the registry refuses anything missing either:

* :meth:`ApiType.complete` -- run one call, and never raise for a call
  failure.
* :meth:`ApiType.effective_params` -- what generation parameters the provider
  will actually apply.  Required because callers content-address their calls
  on it: ARGO forces ``temperature: 1`` on some models whatever was asked
  for, and a cache keyed on the REQUESTED parameters would hand one answer to
  two materially different questions.

Four more are OPTIONAL and are therefore not part of the runtime-checkable
protocol -- a fake with no CLI to interrogate is still a valid API type:

* ``async preflight() -> dict`` -- "would this endpoint even work, and how
  would it bill?", answered offline and for free.  An API type without one is
  reported ``{"state": "ready"}``.
* ``async models() -> list[dict]`` -- free enumeration.  ``[]`` means "cannot
  enumerate", which is not an error.
* ``async aclose() -> None`` -- release any client or process resources.
* ``supports_web_search: bool`` -- a CLASS ATTRIBUTE, not a method:
  "can this API type run a call with live web search?"  **Default False**,
  read through ``getattr(api, "supports_web_search", False)`` by
  :func:`kbutillib.domains.ai.llm.supports_web_search`, so a third-party API
  type written before this attribute existed still registers, still passes
  ``isinstance(api, ApiType)``, and simply reports ``False``.

  It is deliberately NOT in :data:`REQUIRED_MEMBERS` and deliberately NOT a
  member of :class:`ApiType` below.  Adding it to either would make every
  pre-existing third-party type fail -- registration refuses anything
  missing a required member, and ``runtime_checkable`` checks that a data
  member EXISTS -- and "I cannot search the web" is a safe default to assume
  about a plug-in, not a defect to refuse it for.

  The opt-in on the other side is ``LLMRequest.params["web_search"] = True``
  (:data:`~.types.WEB_SEARCH_PARAM`).  An API type that reports ``False``
  must refuse such a request with ``ok=False`` and
  ``kind="invalid_output"`` WITHOUT calling the provider, rather than
  silently answering from training data: a caller that asked for the live
  web and was quietly served a guess has no way to tell.

DEFERRED EXECUTION is a fifth optional capability, and it is optional for
exactly the reasons ``supports_web_search`` above is -- the same precedent,
followed deliberately rather than re-argued:

* ``supports_deferred: bool`` -- a CLASS ATTRIBUTE.  **Default False.**
* ``async submit_deferred(items) -> DeferredSubmission`` -- hand the provider
  a list of :class:`~.types.DeferredItem` and get back an opaque handle.
* ``async poll_deferred(handle) -> DeferredState`` -- has it finished?
* ``async fetch_deferred(handle) -> DeferredResults`` -- the answers, keyed
  by the ``custom_id`` the caller submitted.

None of the four is in :data:`REQUIRED_MEMBERS` and none is a member of
:class:`ApiType`.  Putting them in either would break every api type that
exists today and every third-party one: registration refuses anything
missing a required member, and ``runtime_checkable`` checks that a data
member EXISTS, so four of the five shipped api types -- and any plug-in
written before this paragraph -- would stop registering.  "I cannot defer"
is a safe default to assume about a plug-in, not a defect to refuse it for.

:func:`supports_deferred` is the predicate, and it requires the flag AND all
three methods.  A flag with no methods is a LIE that would be discovered
only at submit time, with a claimed call in hand; a set of methods with no
flag is an api type that has not declared itself ready and must not be
chosen behind its own back.  Both are reported ``False``, so neither can be
routed to.

``runtime_checkable`` only checks that members EXIST -- it does not check
signatures -- so an ``isinstance`` pass is a sanity check, not a contract
proof.
"""

from __future__ import annotations

from typing import Any, Dict, List, Protocol, runtime_checkable

from .types import LLMRequest, LLMResult

__all__ = [
    "DEFERRED_MEMBERS",
    "REQUIRED_MEMBERS",
    "ApiType",
    "missing_deferred_members",
    "missing_members",
    "supports_deferred",
]

#: The members :func:`kbutillib.domains.ai.llm.register_api_type` insists a
#: factory's product carries.  Named here rather than spelled twice so the
#: registry's refusal message and this protocol cannot drift apart.
REQUIRED_MEMBERS = ("complete", "effective_params")

#: The three methods a DEFERRED api type must supply, all optional (see the
#: module docstring).  Named here so the config loader's refusal message and
#: :func:`supports_deferred` cannot drift apart -- the loader's whole value is
#: that it names what is missing before a token is spent.
DEFERRED_MEMBERS = ("submit_deferred", "poll_deferred", "fetch_deferred")


@runtime_checkable
class ApiType(Protocol):
    """One way of reaching models.

    The hard rule is in :meth:`complete`: an API type MUST NOT raise for a
    call failure.  A caller running N models per item would otherwise lose
    the whole item to one bad model, so every failure comes back as an
    :class:`~.types.LLMResult` with ``ok=False`` and ``error`` set.
    """

    kind: str

    async def complete(self, request: LLMRequest) -> LLMResult:
        """Run one invocation.

        Must not raise for a call failure -- returns ``ok=False`` with
        ``error`` set instead.
        """
        ...

    def effective_params(self, request: LLMRequest) -> Dict[str, Any]:
        """The generation parameters this API type would really send.

        Deterministic, and generation-only: no header, no credential, no
        proxy, nothing about how the request is routed.  Those belong to the
        caller's own route accounting.
        """
        ...


def missing_members(api: Any) -> List[str]:
    """Return the :data:`REQUIRED_MEMBERS` *api* does not supply, callably."""
    return [name for name in REQUIRED_MEMBERS if not callable(getattr(api, name, None))]


def missing_deferred_members(api: Any) -> List[str]:
    """Return the :data:`DEFERRED_MEMBERS` *api* does not supply, callably.

    ``[]`` does NOT mean the api type supports deferred execution -- it must
    also raise its own ``supports_deferred`` flag.  Use
    :func:`supports_deferred` to decide; use this to say WHAT is missing.
    """
    return [name for name in DEFERRED_MEMBERS if not callable(getattr(api, name, None))]


def supports_deferred(api: Any) -> bool:
    """May *api* be given a deferred submission?

    True only when the class attribute ``supports_deferred`` is truthy AND
    every one of :data:`DEFERRED_MEMBERS` is callable.  Both halves are
    load-bearing and the asymmetry is the point:

    * a flag with no methods would be discovered at submit time, with a
      claimed call in hand and a provider-side charge one step away;
    * methods with no flag is an api type that has not declared itself
      ready -- half-written, or carrying them for another purpose -- and
      routing to it behind its own back is not a decision this function gets
      to make.

    Read through ``getattr(..., False)``, so an api type written before any
    of this existed reports ``False`` and still registers.
    """
    if not bool(getattr(api, "supports_deferred", False)):
        return False
    return not missing_deferred_members(api)
