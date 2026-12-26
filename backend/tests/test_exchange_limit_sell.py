"""Tests for limit sell helper utilities."""

from typing import cast

import pytest
from service.dca.limit_sell import (
    build_market_fallback_status,
    build_partial_status_from_fallback,
    get_limit_sell_timeout_seconds,
)
from service.dca.sell_status import (
    build_partial_sell_status,
    combine_partial_sell_statuses,
)
from service.orders.exchange.evidence_types import MarketFallbackStatus


def test_build_partial_status_from_fallback_preserves_reference_price() -> None:
    partial = build_partial_status_from_fallback(
        cast(
            MarketFallbackStatus,
            {
                "type": "partial_sell",
                "symbol": "BTC/USDT",
                "partial_filled_amount": 0.2,
                "partial_avg_price": 99.5,
                "partial_proceeds": 19.9,
                "remaining_amount": 0.1,
                "unsellable": True,
                "unsellable_reason": "minimum_notional",
                "unsellable_min_notional": 10.0,
                "unsellable_estimated_notional": 9.95,
                "_unsellable_reference_price": 100.0,
            },
        ),
        default_symbol="BTC/USDT",
    )
    assert partial["_unsellable_reference_price"] == 100.0


def test_combine_zero_fill_market_leg_derives_reference_from_estimated() -> None:
    combined = combine_partial_sell_statuses(
        symbol="BTC/USDT",
        first_partial_amount=0.9,
        first_partial_price=101.0,
        second_status={
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "remaining_amount": 0.1,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 10.0,
            "unsellable_estimated_notional": 9.9,
        },
    )
    assert combined["_unsellable_reference_price"] == pytest.approx(99.0)


def test_get_limit_sell_timeout_seconds_validates_values() -> None:
    assert get_limit_sell_timeout_seconds({"limit_sell_timeout_sec": 15}) == 15
    assert get_limit_sell_timeout_seconds({"limit_sell_timeout_sec": 0}) == 1
    assert get_limit_sell_timeout_seconds({"limit_sell_timeout_sec": "invalid"}) == 60


def test_build_market_fallback_status_shapes_result() -> None:
    status = build_market_fallback_status(
        symbol="BTC/USDT",
        remaining_amount=0.75,
        partial_filled_amount=0.25,
        partial_avg_price=110.0,
    )

    assert status == {
        "requires_market_fallback": True,
        "limit_cancel_confirmed": True,
        "fallback_reason": "limit_order_timeout",
        "symbol": "BTC/USDT",
        "remaining_amount": 0.75,
        "partial_filled_amount": 0.25,
        "partial_avg_price": 110.0,
    }


def test_build_partial_status_from_fallback_uses_default_symbol() -> None:
    partial = build_partial_status_from_fallback(
        {
            "remaining_amount": 0.5,
            "partial_filled_amount": 1.25,
            "partial_avg_price": 101.0,
        },
        default_symbol="ETH/USDT",
    )

    assert partial["symbol"] == "ETH/USDT"
    assert partial["partial_filled_amount"] == 1.25
    assert partial["partial_avg_price"] == 101.0
    assert partial["remaining_amount"] == 0.5


# Value: protects=build_partial_status_from_fallback carries minimum-notional
# context to the unsellable archive, converting numeric strings and preserving
# explicit None / missing keys as None; fails_when=the fields are dropped or
# None/missing is coerced to 0.0; why_new=previously untested propagation;
# seam=none; no_claim=pure unit test, no DB
def test_build_partial_status_from_fallback_propagates_min_notional() -> None:
    # The numeric-string min notional is the deliberately malformed input
    # under test; cast past the TypedDict so mypy accepts it.
    partial = build_partial_status_from_fallback(
        cast(
            "MarketFallbackStatus",
            {
                "symbol": "XPL/USDC",
                "remaining_amount": 1.0,
                "partial_filled_amount": 0.0,
                "partial_avg_price": 0.0,
                "unsellable_min_notional": "5.0",
                "unsellable_estimated_notional": 2.5,
            },
        ),
        default_symbol="ETH/USDT",
    )

    assert partial["unsellable_min_notional"] == pytest.approx(5.0)
    assert partial["unsellable_estimated_notional"] == pytest.approx(2.5)

    explicit_none = build_partial_status_from_fallback(
        {
            "remaining_amount": 0.5,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "unsellable_min_notional": None,
            "unsellable_estimated_notional": None,
        },
        default_symbol="ETH/USDT",
    )
    assert explicit_none["unsellable_min_notional"] is None
    assert explicit_none["unsellable_estimated_notional"] is None

    missing = build_partial_status_from_fallback(
        {
            "remaining_amount": 0.5,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        },
        default_symbol="ETH/USDT",
    )
    assert missing["unsellable_min_notional"] is None
    assert missing["unsellable_estimated_notional"] is None


# Value: protects=combine_partial_sell_statuses forwards the market
# fallback's exchange precision so the inventory guard uses the lot
# step, not historical decimal places; fails_when=precision is dropped
# and a capped remainder is accepted as whole-unit rounding;
# why_new=combined limit+market fallback path untested; seam=none;
# no_claim=pure unit test, no DB
def test_combine_partial_sell_statuses_forwards_precision() -> None:
    second = build_partial_sell_status(
        symbol="BTC/USDT",
        partial_amount=0.6,
        partial_avg_price=100.0,
        remaining_amount=1.0,
        unsellable=True,
        unsellable_reason="minimum_notional",
        lot_step=0.1,
    )
    second["_placement_operation_id"] = (
        "child-op"  # diff-guard-ok: test fixture stamps placement ids the TypedDict omits; suppression intentional  # type: ignore[typeddict-unknown-key]
    )
    second["_placement_source_operation_id"] = (
        "parent-op"  # diff-guard-ok: test fixture stamps placement ids the TypedDict omits; suppression intentional  # type: ignore[typeddict-unknown-key]
    )
    combined = combine_partial_sell_statuses(
        symbol="BTC/USDT",
        first_partial_amount=0.4,
        first_partial_price=100.0,
        second_status=second,
    )

    assert combined["lot_step"] == pytest.approx(0.1)
    assert combined["_placement_operation_id"] == "child-op"
    assert combined["_placement_source_operation_id"] == "parent-op"

    # A zero-fill market leg keeps only the parent identity: the
    # unsubmitted child must not be recorded as executed.
    zero_fill = build_partial_sell_status(
        symbol="BTC/USDT",
        partial_amount=0.0,
        partial_avg_price=0.0,
        remaining_amount=0.1,
        unsellable=True,
        unsellable_reason="minimum_notional",
        lot_step=0.1,
    )
    zero_fill["_placement_operation_id"] = (
        "child-op"  # diff-guard-ok: test fixture stamps placement ids the TypedDict omits; suppression intentional  # type: ignore[typeddict-unknown-key]
    )
    zero_fill["_placement_source_operation_id"] = (
        "parent-op"  # diff-guard-ok: test fixture stamps placement ids the TypedDict omits; suppression intentional  # type: ignore[typeddict-unknown-key]
    )
    combined_zero = combine_partial_sell_statuses(
        symbol="BTC/USDT",
        first_partial_amount=0.9,
        first_partial_price=100.0,
        second_status=zero_fill,
    )
    assert "_placement_operation_id" not in combined_zero
    assert combined_zero["_placement_source_operation_id"] == "parent-op"
    assert combined["partial_filled_amount"] == pytest.approx(1.0)
    assert combined["remaining_amount"] == pytest.approx(1.0)
    assert combined["unsellable"] is True


# Value: protects=fallback conversion treats only literal True as
# unsellable (stored string "false" is truthy), forwards lot_step,
# and drops boolean reference/min-notional evidence; fails_when=
# string "false" archives a sellable position or bool min-notional
# coerces to 1.0; why_new=string/bool guards untested; seam=none
def test_build_partial_status_from_fallback_rejects_string_unsellable_and_forwards_lot_step() -> (
    None
):
    partial = build_partial_status_from_fallback(
        cast(
            "MarketFallbackStatus",
            {
                "symbol": "BTC/USDT",
                "remaining_amount": 0.5,
                "partial_filled_amount": 0.0,
                "partial_avg_price": 0.0,
                "unsellable": "false",
                "lot_step": 0.05,
                "_unsellable_reference_price": True,
            },
        ),
        default_symbol="BTC/USDT",
    )
    assert partial["unsellable"] is False
    assert partial.get("lot_step") == pytest.approx(0.05)
    assert "_unsellable_reference_price" not in partial

    fallback = build_market_fallback_status(
        symbol="BTC/USDT",
        remaining_amount=0.5,
        partial_filled_amount=0.0,
        partial_avg_price=0.0,
        minimum_notional=True,  # diff-guard-ok: boolean evidence rejected by design; suppression intentional  # type: ignore[arg-type]
        estimated_notional=2.5,
        lot_step=True,  # diff-guard-ok: boolean evidence rejected by design; suppression intentional  # type: ignore[arg-type]
    )
    assert "unsellable_min_notional" not in fallback
    assert "lot_step" not in fallback
    assert fallback["unsellable_estimated_notional"] == pytest.approx(2.5)
