"""The OPTIONAL deferred api-type capability, and what it refuses.

Every test here would pass vacuously if ``supports_deferred`` simply returned
``True``, so each is written against a DIFFERENT half-implemented api type --
flag without methods, methods without flag, neither -- and the point is which
of them are refused.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from kbutillib.domains.ai import llm
from kbutillib.domains.ai.llm import protocol
from kbutillib.domains.ai.llm.types import (
    DEFERRED_STATES,
    DeferredItem,
    DeferredResults,
    DeferredState,
    DeferredSubmission,
    LLMRequest,
    LLMResult,
)


class _Minimal:
    """A valid api type with nothing optional at all -- the pre-existing shape."""

    kind = "minimal"

    def __init__(self, config: Any = None) -> None:
        self.config = dict(config or {})

    async def complete(self, request: Any) -> LLMResult:  # pragma: no cover
        return LLMResult(ok=True)

    def effective_params(self, request: Any) -> Dict[str, Any]:
        return {}


class _FlagOnly(_Minimal):
    """Claims it can defer and implements none of it."""

    supports_deferred = True


class _MethodsOnly(_Minimal):
    """Implements all three and has not declared itself ready."""

    async def submit_deferred(self, items: Any) -> DeferredSubmission:  # pragma: no cover
        return DeferredSubmission(ok=True, handle="h")

    async def poll_deferred(self, handle: str) -> DeferredState:  # pragma: no cover
        return DeferredState(ok=True, state="ready")

    async def fetch_deferred(self, handle: str) -> DeferredResults:  # pragma: no cover
        return DeferredResults(ok=True)


class _Partial(_MethodsOnly):
    """Flag raised, one method missing."""

    supports_deferred = True
    fetch_deferred = None  # type: ignore[assignment]


class _Full(_MethodsOnly):
    supports_deferred = True


class TestOptionality:
    """The precedent: an api type written before any of this still registers."""

    def test_required_members_did_not_grow(self) -> None:
        """The whole optionality argument rests on this tuple being unchanged.

        Catches: somebody adding a deferred method to ``REQUIRED_MEMBERS``,
        which would make every third-party api type stop registering.
        """
        assert protocol.REQUIRED_MEMBERS == ("complete", "effective_params")

    def test_a_minimal_api_type_still_registers_and_isinstance_passes(self) -> None:
        llm.register_api_type("t_minimal", _Minimal, replace=True)
        api = llm.get_api("t_minimal", {})
        assert isinstance(api, protocol.ApiType)
        assert llm.supports_deferred("t_minimal", {}) is False

    def test_deferred_members_are_not_on_the_protocol_class(self) -> None:
        """``runtime_checkable`` checks member EXISTENCE, so a deferred method
        declared on ``ApiType`` would fail every existing api type's
        ``isinstance``.  Asserted directly rather than inferred from the test
        above, which would also pass if the members existed but were optional
        in some other way."""
        for name in protocol.DEFERRED_MEMBERS:
            assert not hasattr(protocol.ApiType, name), name
        assert not hasattr(protocol.ApiType, "supports_deferred")


class TestSupportsDeferred:
    """Both halves are required.  Each case fails under a one-sided rule."""

    def test_flag_without_methods_is_refused(self) -> None:
        """Catches a rule that trusts the flag: ``_FlagOnly`` would be routed
        work it cannot take, discovered only after the calls were claimed."""
        llm.register_api_type("t_flag", _FlagOnly, replace=True)
        assert llm.supports_deferred("t_flag", {}) is False
        assert llm.missing_deferred_members(llm.get_api("t_flag", {})) == list(
            protocol.DEFERRED_MEMBERS
        )

    def test_methods_without_flag_is_refused(self) -> None:
        """Catches a rule that trusts the methods: an api type carrying them
        for another purpose, or half written, would be chosen behind its own
        back."""
        llm.register_api_type("t_methods", _MethodsOnly, replace=True)
        assert llm.supports_deferred("t_methods", {}) is False
        assert llm.missing_deferred_members(llm.get_api("t_methods", {})) == []

    def test_flag_with_one_method_missing_is_refused_and_named(self) -> None:
        llm.register_api_type("t_partial", _Partial, replace=True)
        assert llm.supports_deferred("t_partial", {}) is False
        assert llm.missing_deferred_members(llm.get_api("t_partial", {})) == [
            "fetch_deferred"
        ]

    def test_flag_with_every_method_is_accepted(self) -> None:
        llm.register_api_type("t_full", _Full, replace=True)
        assert llm.supports_deferred("t_full", {}) is True

    def test_the_shipped_api_types_report_truthfully(self) -> None:
        """``google`` can defer and nothing else shipped here can.

        Would fail if ``supports_deferred`` were hard-coded either way, and
        would fail if the flag were set on ``OpenAICompatibleBackend`` -- which
        would hand every self-hosted vLLM endpoint a capability it has not got.
        """
        assert llm.supports_deferred("google") is True
        for kind in ("alcf", "anthropic", "argo", "openai", "claude_cli", "codex_cli"):
            assert llm.supports_deferred(kind) is False, kind

    def test_an_unregistered_kind_raises_like_every_other_verb(self) -> None:
        with pytest.raises(KeyError):
            llm.supports_deferred("no-such-kind")


class TestRecords:
    def test_deferred_states_are_closed_and_exclude_partial(self) -> None:
        assert DEFERRED_STATES == ("pending", "ready", "failed")

    def test_a_failed_poll_keeps_pending_rather_than_claiming_failure(self) -> None:
        """The default matters: a poll that could not be made must not read as
        a batch that failed, because the provider has already been paid."""
        state = DeferredState(ok=False)
        assert state.state == "pending"

    def test_accepted_none_is_distinct_from_zero(self) -> None:
        assert DeferredSubmission(ok=True, handle="h").accepted is None
        assert DeferredSubmission(ok=True, handle="h", accepted=0).accepted == 0

    def test_a_deferred_item_carries_a_custom_id_separate_from_trace_id(self) -> None:
        """``trace_id`` is documented as never leaving the process, so the
        correlation key that IS sent has to be its own field."""
        item = DeferredItem(
            custom_id="call-1", request=LLMRequest(model="m", trace_id="local-only")
        )
        assert item.custom_id == "call-1"
        assert item.request.trace_id == "local-only"
