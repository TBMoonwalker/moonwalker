"""Tests for exchange helper utilities."""

import pytest
from service.orders.exchange.helpers import (
    aggregate_matched_trades,
    exchange_amount_lot_step,
    extract_free_amount,
    is_matching_order_id,
    precision_step_for_amount,
    safe_float,
)


def test_is_matching_order_id_handles_mixed_types() -> None:
    assert is_matching_order_id(12345, "12345") is True
    assert is_matching_order_id("12345", "12345") is True
    assert is_matching_order_id(None, "12345") is False
    assert is_matching_order_id("other", "12345") is False


def test_aggregate_matched_trades_combines_partial_fills() -> None:
    matched_orders = [
        {
            "id": "fill-1",
            "amount": 1.5,
            "cost": 150.0,
            "timestamp": 1000,
            "price": 100.0,
            "order": "abc",
            "symbol": "BTC/USDT",
            "side": "buy",
            "fee": {"cost": 0.01, "currency": "BTC"},
        },
        {
            "id": "fill-2",
            "amount": 0.5,
            "cost": 55.0,
            "timestamp": 2000,
            "price": 110.0,
            "order": "abc",
            "symbol": "BTC/USDT",
            "side": "buy",
            "fee": {"cost": 1.0, "currency": "USDT"},
        },
    ]

    aggregated = aggregate_matched_trades(matched_orders, "BTC/USDT")

    assert aggregated["amount"] == 2.0
    assert aggregated["cost"] == 205.0
    assert aggregated["fee"] == 1.01
    assert aggregated["base_fee"] == 0.01
    assert aggregated["price"] == 102.5
    assert aggregated["timestamp"] == 2000
    assert aggregated["order"] == "abc"


def test_precision_step_for_amount_ignores_trailing_zeroes() -> None:
    assert precision_step_for_amount("12") == 1.0
    assert precision_step_for_amount("12.3400") == 0.01
    assert precision_step_for_amount("12.0000") == 1.0


class _FakeExchange:
    def __init__(self, raw) -> None:
        self._raw = raw

    def market(self, symbol: str):
        return {"precision": {"amount": self._raw}}


def test_exchange_amount_lot_step_accepts_decimal_places_and_steps() -> None:
    assert exchange_amount_lot_step(_FakeExchange(4), "BTC/USDT") == pytest.approx(
        0.0001
    )
    assert exchange_amount_lot_step(_FakeExchange(0), "BTC/USDT") == pytest.approx(1.0)
    assert exchange_amount_lot_step(_FakeExchange(0.001), "BTC/USDT") == pytest.approx(
        0.001
    )
    assert exchange_amount_lot_step(_FakeExchange(1.0), "BTC/USDT") == pytest.approx(
        1.0
    )
    assert exchange_amount_lot_step(_FakeExchange(0.05), "BTC/USDT") == pytest.approx(
        0.05
    )


def test_exchange_amount_lot_step_honours_precision_mode() -> None:
    tick = _FakeExchange(1)
    tick.precisionMode = 4  # CCXT TICK_SIZE
    assert exchange_amount_lot_step(tick, "BTC/USDT") == pytest.approx(1.0)
    tick = _FakeExchange(10)
    tick.precisionMode = 4
    assert exchange_amount_lot_step(tick, "BTC/USDT") == pytest.approx(10.0)
    tick = _FakeExchange(0.05)
    tick.precisionMode = "TICK_SIZE"
    assert exchange_amount_lot_step(tick, "BTC/USDT") == pytest.approx(0.05)
    significant = _FakeExchange(4)
    significant.precisionMode = 3
    assert exchange_amount_lot_step(significant, "BTC/USDT") is None


def test_exchange_amount_lot_step_accepts_steps_above_one() -> None:
    assert exchange_amount_lot_step(_FakeExchange(2.0), "BTC/USDT") == pytest.approx(
        2.0
    )
    assert exchange_amount_lot_step(_FakeExchange(10.0), "BTC/USDT") == pytest.approx(
        10.0
    )


# Value: protects=precisionMode carried in exchange.options (not the
# precisionMode attribute) is honoured; fails_when=options mode is
# ignored and an integer TICK_SIZE is read as decimal places;
# why_new=options-carried mode untested; seam=none (fake exchange)
def test_exchange_amount_lot_step_honours_options_precision_mode() -> None:
    tick = _FakeExchange(1)
    tick.options = {
        "precisionMode": "TICK_SIZE"
    }  # diff-guard-ok: test fake exchange options; suppression intentional  # type: ignore[attr-defined]
    assert exchange_amount_lot_step(tick, "BTC/USDT") == pytest.approx(1.0)
    significant = _FakeExchange(4)
    significant.options = {
        "precisionMode": 3
    }  # diff-guard-ok: test fake exchange options; suppression intentional  # type: ignore[attr-defined]
    assert exchange_amount_lot_step(significant, "BTC/USDT") is None
    decimal_places = _FakeExchange(4)
    decimal_places.options = {
        "precisionMode": 2
    }  # diff-guard-ok: test fake exchange options; suppression intentional  # type: ignore[attr-defined]
    assert exchange_amount_lot_step(decimal_places, "BTC/USDT") == pytest.approx(0.0001)


def test_exchange_amount_lot_step_rejects_unusable_values() -> None:
    assert exchange_amount_lot_step(_FakeExchange(-1), "BTC/USDT") is None
    assert exchange_amount_lot_step(_FakeExchange(0.0), "BTC/USDT") is None
    assert exchange_amount_lot_step(_FakeExchange(13), "BTC/USDT") is None
    assert exchange_amount_lot_step(_FakeExchange("x"), "BTC/USDT") is None
    assert exchange_amount_lot_step(_FakeExchange(True), "BTC/USDT") is None


def test_safe_float_returns_none_for_invalid_values() -> None:
    assert safe_float("12.5") == 12.5
    assert safe_float(None) is None
    assert safe_float("invalid") is None


def test_extract_free_amount_supports_nested_and_flat_balance_shapes() -> None:
    nested_balance = {"BTC": {"free": "0.5"}}
    flat_balance = {"free": {"USDT": "125.25"}}

    assert extract_free_amount(nested_balance, "BTC") == 0.5
    assert extract_free_amount(flat_balance, "USDT") == 125.25
    assert extract_free_amount({}, "ETH") is None
