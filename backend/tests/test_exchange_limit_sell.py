"""Tests for limit sell helper utilities."""

from typing import cast

import pytest
from service.dca.limit_sell import (
    build_market_fallback_status,
    build_partial_status_from_fallback,
    get_limit_sell_timeout_seconds,
)
from service.orders.exchange.evidence_types import MarketFallbackStatus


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
