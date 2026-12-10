"""Declaring an endpoint DEFERRED, and quoting one at the batch rate.

Two halves of the same operator-facing promise: the config says which
endpoint defers, and the quote says what that costs.  The tests that matter
most here are the REFUSALS -- a deferred endpoint quoted at the interactive
rate is overstated by exactly 2x on Google, and one quoted at a halved
interactive rate is a number this project invented.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

import pytest

pytest.importorskip("sqlalchemy", reason="quote.py needs the 'council' extra")

from kbutillib.domains.ai.council.config import (
    DEFAULT_DEFERRED_DEADLINE_S,
    DEFAULT_DEFERRED_POLL_INTERVAL_S,
    ConfigError,
    load_council_config,
)
from kbutillib.domains.ai.council.quote import (
    BATCH_RATE_PREFIX,
    DEFERRED_RATE_MULTIPLE,
    QuoteLine,
    _price_gateways,
    _resolve_rate,
)

GOOGLE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
ACCT = "gemini-paid"
MODEL = "google/gemini-4-hydrogen"


def raw_config(**endpoint: Any) -> Dict[str, Any]:
    base = {
        "kind": "google",
        "base_url": GOOGLE_URL,
        "api_key_env": "KBU_GEMINI_API_KEY_PAID",
        "billing": "api",
        "account": ACCT,
        "billing_wallet": ACCT,
    }
    base.update(endpoint)
    return {"endpoints": {"gem": base}, "models": {}, "profiles": {}}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestDeclaringDeferred:
    def test_an_endpoint_is_not_deferred_by_default(self) -> None:
        """Opt-in.  A default of True would silently change the latency of
        every existing endpoint."""
        cfg = load_council_config(raw_config())
        assert cfg.endpoints["gem"].deferred is False

    def test_deferred_true_loads_on_a_kind_that_can_defer(self) -> None:
        cfg = load_council_config(raw_config(deferred=True))
        endpoint = cfg.endpoints["gem"]
        assert endpoint.deferred is True
        assert endpoint.deferred_poll_interval_s is None
        assert endpoint.deferred_deadline_s is None

    def test_deferred_true_is_refused_on_a_kind_that_cannot_defer(self) -> None:
        """AT LOAD, before a token is spent.  The alternative is discovering it
        in the submit path with N calls already claimed."""
        raw = raw_config()
        raw["endpoints"]["gem"]["kind"] = "openai"
        raw["endpoints"]["gem"]["deferred"] = True
        with pytest.raises(ConfigError) as exc:
            load_council_config(raw)
        assert "cannot defer" in str(exc.value)
        assert "openai" in str(exc.value)

    def test_the_refusal_names_what_the_api_type_is_missing(self) -> None:
        """"Cannot defer" without saying what is absent is not actionable for
        somebody writing a plug-in."""
        raw = raw_config()
        raw["endpoints"]["gem"]["kind"] = "argo"
        raw["endpoints"]["gem"]["deferred"] = True
        with pytest.raises(ConfigError) as exc:
            load_council_config(raw)
        message = str(exc.value)
        assert "submit_deferred" in message
        assert "poll_deferred" in message
        assert "fetch_deferred" in message

    def test_a_non_deferred_endpoint_of_a_non_deferring_kind_still_loads(self) -> None:
        """The control: the refusal must be about ``deferred: true`` and not
        about the kind."""
        raw = raw_config()
        raw["endpoints"]["gem"]["kind"] = "openai"
        assert load_council_config(raw).endpoints["gem"].deferred is False

    def test_the_timing_fields_are_kept(self) -> None:
        cfg = load_council_config(
            raw_config(
                deferred=True, deferred_poll_interval_s=30, deferred_deadline_s=7200
            )
        )
        endpoint = cfg.endpoints["gem"]
        assert endpoint.deferred_poll_interval_s == 30
        assert endpoint.deferred_deadline_s == 7200

    def test_the_keys_are_in_the_allowed_set_and_not_silently_dropped(self) -> None:
        """``_warn_unknown`` DROPS an unknown key with only a log line -- the
        ``store_id`` scar.  A field added to the model but not to
        ``_ENDPOINT_KEYS`` would vanish and the endpoint would never defer,
        with nothing to see but a warning nobody reads."""
        cfg = load_council_config(raw_config(deferred=True, deferred_poll_interval_s=42))
        assert cfg.endpoints["gem"].deferred is True
        assert cfg.endpoints["gem"].deferred_poll_interval_s == 42

    @pytest.mark.parametrize("field", ["deferred_poll_interval_s", "deferred_deadline_s"])
    @pytest.mark.parametrize("value", [0, -1, -0.5])
    def test_a_non_positive_timing_is_refused(self, field: str, value: Any) -> None:
        with pytest.raises(ConfigError, match="positive number of seconds"):
            load_council_config(raw_config(deferred=True, **{field: value}))

    def test_a_timing_field_without_deferred_true_is_refused(self) -> None:
        """REFUSED, NOT IGNORED.  Somebody who writes a poll interval believes
        this endpoint batches; the symptom of being wrong is a full-price
        bill, which nothing in a run would show them."""
        with pytest.raises(ConfigError) as exc:
            load_council_config(raw_config(deferred_poll_interval_s=30))
        assert "interactive rate" in str(exc.value)

    def test_a_poll_interval_at_or_above_the_deadline_is_refused(self) -> None:
        """The batch would be given up on at or before its first poll, so no
        answer could ever be collected."""
        with pytest.raises(ConfigError, match="deadline"):
            load_council_config(
                raw_config(
                    deferred=True,
                    deferred_poll_interval_s=100,
                    deferred_deadline_s=100,
                )
            )

    def test_the_defaults_sit_either_side_of_google_s_own_window(self) -> None:
        """Google's ``completion_window`` is 24h and an uploaded input file
        expires at 48h (both measured on h100, 2026-12-07).  A deadline under
        24h abandons batches the provider may still finish; one over 48h polls
        a batch whose input no longer exists."""
        assert 24 * 3600 < DEFAULT_DEFERRED_DEADLINE_S < 48 * 3600
        assert 0 < DEFAULT_DEFERRED_POLL_INTERVAL_S < DEFAULT_DEFERRED_DEADLINE_S

    def test_deferred_is_not_batch_size(self) -> None:
        """The vocabulary separation, asserted rather than only documented.

        ``QueueConfig.batch_size`` means N items in ONE synchronous
        invocation and is restricted to the CLI kinds; a deferred endpoint
        sends N separate requests.  Nothing about declaring one deferred may
        touch the other.
        """
        from kbutillib.domains.ai.council.config import _BATCHABLE_KINDS
        from kbutillib.domains.ai.council.types import CLI_KINDS

        assert _BATCHABLE_KINDS == CLI_KINDS
        assert "google" not in _BATCHABLE_KINDS
        cfg = load_council_config(raw_config(deferred=True))
        assert not hasattr(cfg.endpoints["gem"], "batch_size")


class TestTheGoogleKindIsSeatable:
    """A kind the config accepts but a SEAT cannot carry is unusable.

    THIS IS A MEASURED GAP, not a hypothetical.  ``google`` was registered as
    an api type and accepted by ``EndpointConfig`` while
    ``SeatSpec.endpoint_kind`` was still a ``Literal`` over the older kinds,
    so the whole deferred path worked and every unit test passed -- and the
    first LIVE run died at roster construction with a pydantic
    ``literal_error``.  Config-level acceptance proves nothing about whether a
    council can actually be seated on the kind.
    """

    def test_the_literal_and_the_tuple_agree(self) -> None:
        """The drift that caused it: two hand-maintained lists of one set."""
        import typing

        from kbutillib.domains.ai.council.types import ENDPOINT_KINDS, SeatSpec

        literal = SeatSpec.model_fields["endpoint_kind"].annotation
        assert set(typing.get_args(literal)) == set(ENDPOINT_KINDS)

    def test_google_is_in_both(self) -> None:
        from kbutillib.domains.ai.council.types import ENDPOINT_KINDS

        assert "google" in ENDPOINT_KINDS

    def test_a_seat_on_a_google_endpoint_constructs(self) -> None:
        from kbutillib.domains.ai.council.types import SeatSpec

        seat = SeatSpec(
            seat_name="p1",
            endpoint="gem",
            endpoint_kind="google",
            model="gemini-3.5-flash-lite",
            canonical_model=MODEL,
        )
        assert seat.endpoint_kind == "google"

    def test_a_full_roster_of_google_seats_constructs(self) -> None:
        """The actual failure site: ``Roster`` validates every seat.

        Four DISTINCT models, because ``Roster`` also enforces independence
        (a model may not audit its own vote) -- which is a second, separate
        thing a live run discovers about seating a new kind.
        """
        from kbutillib.domains.ai.council.types import Roster, SeatSpec

        def seat(name: str, model: str) -> SeatSpec:
            return SeatSpec(
                seat_name=name,
                endpoint="gem",
                endpoint_kind="google",
                model=model,
                canonical_model=f"google/{model}",
            )

        roster = Roster(
            proposers=[
                seat("p1", "gemini-3.5-flash-lite"),
                seat("p2", "gemini-3.8-flash"),
            ],
            critic=seat("critic", "gemini-4-hydrogen"),
            meta=seat("meta", "gemini-4-neon"),
        )
        assert len(roster.proposers) == 2
        assert roster.critic.endpoint_kind == "google"


# ---------------------------------------------------------------------------
# Rates
# ---------------------------------------------------------------------------


def rate(inp: float, out: float, prov: str = "measured 2026-12-06") -> Dict[str, Any]:
    return {
        "input_per_mtok": inp,
        "output_per_mtok": out,
        "provenance": prov,
        "currency": "USD",
        "is_floor": False,
    }


def rate_config(rates: Mapping[str, Any], deferred: bool = True) -> Any:
    raw = raw_config(deferred=deferred)
    raw["rates"] = dict(rates)
    return load_council_config(raw)


def line(
    deferred: bool,
    inp: float = 1_000_000,
    out: float = 100_000,
    model: str = MODEL,
) -> QuoteLine:
    return QuoteLine(
        line="p1",
        role="proposer",
        basis="exact",
        basis_reason="test",
        calls_total=1,
        calls_reused=0,
        calls_paid=1,
        input_tokens_point=inp,
        output_tokens_point=out,
        output_tokens_upper=out,
        gateway=ACCT,
        endpoint="gem",
        canonical_model=model,
        deferred=deferred,
    )


def gw(gateways: List[Mapping[str, Any]]) -> Mapping[str, Any]:
    return next(g for g in gateways if g["gateway"] == ACCT)


def loaded_rates(rates: Mapping[str, Any]) -> Dict[str, Any]:
    """``{key: RateConfig}`` as ``_resolve_rate`` really receives it.

    Built by the LOADER rather than hand-rolled, so these tests also pin that
    a prefixed key survives ``_warn_unknown`` and the ``rates`` section's own
    validation -- which it must, the prefix being part of the key and not a
    new field.
    """
    return dict(rate_config(rates).rates)


class TestRateResolution:
    INTERACTIVE = {f"{ACCT}/{MODEL}": rate(1.5, 7.5)}
    BATCH = {f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}": rate(0.75, 3.75)}

    def test_an_interactive_line_resolves_the_unprefixed_key(self) -> None:
        key, found = _resolve_rate(
            loaded_rates(self.INTERACTIVE), ACCT, MODEL, deferred=False
        )
        assert key == f"{ACCT}/{MODEL}"
        assert found.input_per_mtok == 1.5

    def test_a_deferred_line_resolves_the_prefixed_key(self) -> None:
        key, found = _resolve_rate(
            loaded_rates(self.BATCH), ACCT, MODEL, deferred=True
        )
        assert key == f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}"
        assert found.input_per_mtok == 0.75

    def test_a_deferred_line_derives_half_the_interactive_rate(self) -> None:
        """REVISED BY CHRIS, 2026-12-09: "Yes, half of interactive."

        This test previously asserted the opposite -- that a deferred line
        with only an interactive rate is refused outright -- on the grounds
        that halving asserts a provider's discount structure from shipped
        code.  Chris weighed that against reporting ``unpriced`` (which drops
        a gateway's tokens out of the headline, its own way of being wrong
        about money) and chose derivation.  The original reasoning is
        preserved in :data:`DEFERRED_RATE_MULTIPLE`'s comment.

        What has NOT changed, and is the half this test still guards: a
        deferred line is never quoted at the FULL interactive rate, which
        would overstate it by exactly 2x.
        """
        key, found = _resolve_rate(
            loaded_rates(self.INTERACTIVE), ACCT, MODEL, deferred=True
        )
        assert found is not None
        interactive = loaded_rates(self.INTERACTIVE)[f"{ACCT}/{MODEL}"]
        assert found.input_per_mtok == pytest.approx(
            interactive.input_per_mtok * DEFERRED_RATE_MULTIPLE
        )
        assert found.input_per_mtok != interactive.input_per_mtok
        assert "derived" in str(key)
        assert "DERIVED, not measured" in found.provenance

    def test_an_interactive_line_does_not_pick_up_a_batch_rate_either(self) -> None:
        """The other direction: an interactive run must not be quoted at half
        price because a batch rate happens to be configured."""
        key, found = _resolve_rate(
            loaded_rates(self.BATCH), ACCT, MODEL, deferred=False
        )
        assert key is None
        assert found is None

    def test_the_bare_gateway_key_also_takes_the_prefix(self) -> None:
        rates = loaded_rates({f"{BATCH_RATE_PREFIX}{ACCT}": rate(0.75, 3.75)})
        key, found = _resolve_rate(rates, ACCT, MODEL, deferred=True)
        assert key == f"{BATCH_RATE_PREFIX}{ACCT}"
        assert found is not None

    def test_the_composite_key_still_wins_over_the_bare_one(self) -> None:
        rates = loaded_rates({
            f"{BATCH_RATE_PREFIX}{ACCT}": rate(9, 9),
            f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}": rate(0.75, 3.75),
        })
        key, _ = _resolve_rate(rates, ACCT, MODEL, deferred=True)
        assert key == f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}"


class TestPricing:
    def test_a_deferred_run_is_priced_at_the_batch_rate(self) -> None:
        cfg = rate_config({f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}": rate(0.75, 3.75)})
        gateways, warnings = _price_gateways(cfg, [line(deferred=True)])
        entry = gw(gateways)
        assert entry["priced"] is True
        assert entry["dollars_point"] == pytest.approx(
            round(1_000_000 * 0.75 / 1e6 + 100_000 * 3.75 / 1e6, 2)
        )
        assert warnings == []

    def test_the_same_tokens_cost_twice_as_much_interactively(self) -> None:
        """THE ASSERTION THAT MAKES THE FEATURE MEASURABLE: the deferred
        figure is half.  A test checking only "it is priced" would pass with
        the two rates swapped."""
        rates = {
            f"{ACCT}/{MODEL}": rate(1.5, 7.5),
            f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}": rate(0.75, 3.75),
        }
        cfg = rate_config(rates)
        # Compared on the UNROUNDED per-model figures: the gateway total is
        # rounded once, so 1.125 -> 1.12 and twice that is not 2.25.  The
        # relationship being asserted is about the RATES, not about rounding.
        interactive = gw(_price_gateways(cfg, [line(deferred=False)])[0])["by_model"][0]
        deferred = gw(_price_gateways(cfg, [line(deferred=True)])[0])["by_model"][0]
        assert interactive["dollars_point"] == pytest.approx(
            deferred["dollars_point"] * 2
        )

    def test_a_deferred_line_with_only_an_interactive_rate_is_priced_at_half(
        self,
    ) -> None:
        """REVISED 2026-12-09 (see TestRateResolution): derived, not unpriced.

        1M input at 1.5/Mtok + 100k output at 7.5/Mtok is $2.25 interactive,
        so a derived deferred line is $1.125.  Asserting the DOLLARS and not
        just ``priced is True`` is deliberate: it is what distinguishes
        derivation from the bug of quoting the interactive rate unchanged.
        """
        cfg = rate_config({f"{ACCT}/{MODEL}": rate(1.5, 7.5)})
        gateways, warnings = _price_gateways(cfg, [line(deferred=True)])
        entry = gw(gateways)
        assert entry["priced"] is True
        assert not [w for w in warnings if "unpriced" in w]

        # Compared against the INTERACTIVE quote of the same line rather than
        # a literal, so the assertion survives the quote's own dollar
        # rounding (1.125 reports as 1.12) and still pins the ratio.
        interactive, _ = _price_gateways(cfg, [line(deferred=False)])
        full = gw(interactive)["dollars_point"]
        assert full == pytest.approx(2.25)
        assert entry["dollars_point"] == pytest.approx(
            round(full * DEFERRED_RATE_MULTIPLE, 2)
        )
        assert entry["dollars_point"] < full, (
            "a deferred line quoted at the full interactive rate is the 2x "
            "overstatement this whole parameter exists to prevent"
        )

    def test_the_unpriced_message_names_the_prefixed_key_to_add(self) -> None:
        """Nobody would guess the prefix, and guessing wrong means adding an
        interactive rate and quoting a deferred run at twice its cost."""
        cfg = rate_config({})
        gateways, _ = _price_gateways(cfg, [line(deferred=True)])
        reason = gw(gateways)["unpriced_reason"]
        assert f"{BATCH_RATE_PREFIX}{ACCT}" in reason
        assert "DEFERRED" in reason

    def test_deferred_and_interactive_tokens_on_one_gateway_do_not_collide(
        self,
    ) -> None:
        """THE SILENT WRONG ANSWER THE BUCKET KEY PREVENTS.

        Two endpoints on one account can differ in whether they defer.  With
        a bucket keyed on the model alone, both lines' tokens would land in
        one bucket and be priced at whichever rate was resolved -- every
        token at half price, or every token at full price, with both halves
        looking perfectly ordinary.
        """
        rates = {
            f"{ACCT}/{MODEL}": rate(1.5, 7.5),
            f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}": rate(0.75, 3.75),
        }
        cfg = rate_config(rates)
        gateways, _ = _price_gateways(
            cfg, [line(deferred=False), line(deferred=True)]
        )
        entry = gw(gateways)
        assert entry["priced"] is True
        rows = {bool(row["deferred"]): row for row in entry["by_model"]}
        assert set(rows) == {False, True}
        assert rows[False]["rate_key"] == f"{ACCT}/{MODEL}"
        assert rows[True]["rate_key"] == f"{BATCH_RATE_PREFIX}{ACCT}/{MODEL}"
        assert rows[False]["dollars_point"] == pytest.approx(
            rows[True]["dollars_point"] * 2
        )
        # and the gateway total is their sum, not either one doubled
        assert entry["dollars_point"] == round(
            rows[False]["dollars_point"] + rows[True]["dollars_point"], 2
        )

    def test_a_partially_priced_gateway_names_the_deferred_model(self) -> None:
        """Still reachable after derivation -- but it now takes a model with
        NO rate of either kind.

        Before derivation, an interactive rate was enough to leave the
        deferred line unpriced; now it is enough to price it.  So the
        partially-priced path is exercised with a SECOND model the config has
        never heard of, which is also the realistic case: an operator adds a
        new model and forgets its rate.
        """
        other = "google/gemini-9-unpriced"
        cfg = rate_config({f"{ACCT}/{MODEL}": rate(1.5, 7.5)})
        gateways, _ = _price_gateways(
            cfg, [line(deferred=False), line(deferred=True, model=other)]
        )
        entry = gw(gateways)
        assert entry["priced"] is False
        assert entry["partially_priced"] is True
        assert entry["unpriced_models"] == [f"{other} (deferred)"]
        assert entry["dollars_known_subtotal"] is not None

    def test_the_line_reads_its_flag_from_the_endpoint_config(self) -> None:
        """The quote must not be able to claim a discount the worker will not
        take: both read ``EndpointConfig.deferred``, the operator's own
        declaration."""
        from kbutillib.domains.ai.council.quote import _endpoint_cfg

        cfg = rate_config({}, deferred=True)

        class Seat:
            endpoint = "gem"
            endpoint_kind = "google"

        assert bool(_endpoint_cfg(cfg, Seat()).get("deferred")) is True
        assert bool(
            _endpoint_cfg(rate_config({}, deferred=False), Seat()).get("deferred")
        ) is False

    def test_an_ordinary_line_defaults_to_interactive(self) -> None:
        """Every QuoteLine that existed before this field keeps its meaning."""
        plain = QuoteLine(
            line="p",
            role="proposer",
            basis="exact",
            basis_reason="t",
            calls_total=1,
            calls_reused=0,
            calls_paid=1,
            input_tokens_point=1,
            output_tokens_point=1,
            output_tokens_upper=1,
        )
        assert plain.deferred is False
