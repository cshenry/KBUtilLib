"""A ``models/<id>``-namespaced listing seats the bare configured name.

Background, measured on h100 2026-12-07: Google's OpenAI-compatibility layer
lists ids NAMESPACED -- ``{"id": "models/gemini-4-carbon"}`` -- while
``/chat/completions`` accepts (and bills) the bare ``gemini-4-carbon``, which
is therefore the only spelling a seat can configure.  Reading the namespaced
form literally made readiness the exact inverse of the call: every Gemini seat
reported ``unavailable`` while live calls to all six models succeeded.

Same failure shape as the ARGO display-vs-``internal_id`` case this module
already guards: the gateway advertises a spelling that is not the one it
accepts.  The normalisation belongs in the probe's name COLLECTION, not in
``served_name_matches`` -- that function's strictness is load-bearing (it must
never let ``claude-opus-4-5`` seat ``claude-opus-4-5-1``), and the tests at the
bottom pin that it stayed strict.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from kbutillib.domains.ai.council.servable import (
    probe_endpoint,
    seat_state,
    served_name_matches,
)


class _Seat:
    seat_name = "proposer_1"
    endpoint = "gemini-paid"
    endpoint_kind = "openai"
    verified = True
    canonical_model = "google/gemini-4-carbon"

    def __init__(self, model: str = "gemini-4-carbon") -> None:
        self.model = model


class _GoogleListing:
    """An ``openai`` api type whose /models answers the way Google's does."""

    kind = "openai"
    base_url = "https://generativelanguage.googleapis.com/v1beta/openai"

    def __init__(self, ids: List[str]) -> None:
        self._ids = list(ids)

    async def models(self) -> List[Dict[str, Any]]:
        return [{"id": i, "object": "model"} for i in self._ids]

    async def complete(self, request: Any) -> Any:  # pragma: no cover
        raise AssertionError("readiness must not call the model")

    def effective_params(self, request: Any) -> Dict[str, Any]:  # pragma: no cover
        return {}


def _state(api: Any, model: str = "gemini-4-carbon") -> Dict[str, Any]:
    probe = asyncio.run(probe_endpoint("gemini-paid", "openai", api))
    return seat_state("proposer", _Seat(model), probe)


# The six ids measured live on 2026-12-07, as Google namespaces them.
GOOGLE_IDS = [
    "models/gemini-4-carbon",
    "models/gemini-4-neon",
    "models/gemini-3.1-pro-preview",
    "models/gemini-4-hydrogen",
    "models/gemini-3.8-flash",
    "models/gemini-3.5-flash-lite",
]


def test_the_probe_collects_both_the_namespaced_and_the_bare_spelling() -> None:
    probe = asyncio.run(probe_endpoint("gemini-paid", "openai", _GoogleListing(GOOGLE_IDS)))
    assert "models/gemini-4-carbon" in probe["models"]
    assert "gemini-4-carbon" in probe["models"]


def test_every_measured_gemini_seat_is_ready_from_a_namespaced_listing() -> None:
    api = _GoogleListing(GOOGLE_IDS)
    for namespaced in GOOGLE_IDS:
        bare = namespaced.split("/", 1)[1]
        assert _state(api, bare)["state"] == "ready", bare


def test_a_model_absent_from_the_listing_is_still_unavailable() -> None:
    # The fix must not turn the readiness test into a rubber stamp.
    assert _state(_GoogleListing(GOOGLE_IDS), "gemini-9-unobtanium")["state"] == "unavailable"


def test_the_namespace_is_stripped_only_for_the_models_prefix() -> None:
    # 'tunedModels/x' is a DIFFERENT Google resource collection and must not
    # be read as seating the bare name.
    probe = asyncio.run(
        probe_endpoint("gemini-paid", "openai", _GoogleListing(["tunedModels/gemini-4-carbon"]))
    )
    assert "tunedModels/gemini-4-carbon" in probe["models"]
    assert "gemini-4-carbon" not in probe["models"]


def test_served_name_matches_stayed_strict() -> None:
    # The normalisation is in the collection, NOT here: this function must
    # still refuse a bare-vs-namespaced pair and any prefix match.
    assert served_name_matches("gemini-4-carbon", ["models/gemini-4-carbon"]) is False
    assert served_name_matches("claude-opus-4-5", ["claude-opus-4-5-1"]) is False
    assert served_name_matches("gemini-4", ["gemini-4-carbon"]) is False
