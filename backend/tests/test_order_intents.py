from typing import Any

import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.contracts.flow import (
    build_manual_buy_order_intent,
    build_manual_sell_order_intent,
)


def test_build_manual_sell_order_intent_returns_expected_payload() -> None:
    order = build_manual_sell_order_intent(
        {
            "symbol": "BTC/USDT",
            "direction": "long",
            "total_cost": 25000.0,
            "current_price": 26000.0,
        },
        actual_pnl=4.0,
    )

    assert order == {
        "symbol": "BTC/USDT",
        "direction": "long",
        "side": "sell",
        "type_sell": "order_sell",
        "actual_pnl": 4.0,
        "total_cost": 25000.0,
        "current_price": 26000.0,
        "sell_reason": "manual_sell",
    }


def test_build_manual_buy_order_intent_counts_existing_safety_orders() -> None:
    order = build_manual_buy_order_intent(
        "ETH/USDT",
        50.0,
        {
            "direction": "long",
            "bot": "asap_ETH/USDT",
            "safetyorders": [{}, {}],
        },
        actual_pnl=-7.25,
    )

    assert order == {
        "ordersize": 50.0,
        "symbol": "ETH/USDT",
        "direction": "long",
        "botname": "asap_ETH/USDT",
        "baseorder": False,
        "safetyorder": True,
        "order_count": 3,
        "ordertype": "market",
        "so_percentage": -7.25,
        "side": "buy",
    }


def test_build_manual_buy_order_intent_without_safetyorders_starts_at_first() -> None:
    """Value: protects=build_manual_buy_order_intent's ``or []``
    fallback for a missing/None safetyorders list, so the first
    safety order is numbered 1; fails_when=a missing key raises
    KeyError or the fallback counts None as an order;
    why_new=prior direct and integration cases both supplied a
    non-empty safetyorders list; seam=none; no_claim=non-dict
    safetyorders entries (len() only)."""
    for trades in (
        {"direction": "long", "bot": "asap_ETH/USDT"},
        {"direction": "long", "bot": "asap_ETH/USDT", "safetyorders": None},
        {"direction": "long", "bot": "asap_ETH/USDT", "safetyorders": []},
    ):
        order = build_manual_buy_order_intent("ETH/USDT", 50.0, trades, -7.25)
        assert order["order_count"] == 1
        assert order["safetyorder"] is True


@pytest.mark.asyncio
async def test_receive_sell_signal_returns_false_when_trade_context_missing(
    monkeypatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    dispatched: list[dict[str, Any]] = []

    async def fake_get_trades_for_orders(_symbol: str) -> None:
        return None

    async def unexpected_sell_dispatch(
        order: dict[str, Any], config: dict[str, Any]
    ) -> bool:
        del config
        dispatched.append(order)
        raise AssertionError("Missing trade must not reach exchange/persistence")

    monkeypatch.setattr(
        lifecycle.trades,
        "get_trades_for_orders",
        fake_get_trades_for_orders,
    )
    monkeypatch.setattr(
        lifecycle,
        "receive_sell_order",
        unexpected_sell_dispatch,
    )

    result = await lifecycle.receive_sell_signal("btc-usdt", {})

    assert result is False
    assert dispatched == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_receive_buy_signal_builds_and_dispatches_manual_buy_order(
    monkeypatch,
) -> None:
    lifecycle = DcaOrderLifecycle()
    dispatched: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def fake_get_trades_for_orders(_symbol: str) -> dict[str, Any]:
        return {
            "symbol": "ETH/USDT",
            "direction": "long",
            "bot": "asap_ETH/USDT",
            "current_price": 900.0,
            "total_cost": 1000.0,
            "fee": 0.0,
            "total_amount": 1.0,
            "safetyorders": [{"price": 950.0}],
        }

    async def fake_receive_buy_order(
        order: dict[str, Any], config: dict[str, Any]
    ) -> bool:
        dispatched.append((order, config))
        return True

    monkeypatch.setattr(
        lifecycle.trades,
        "get_trades_for_orders",
        fake_get_trades_for_orders,
    )
    monkeypatch.setattr(lifecycle, "receive_buy_order", fake_receive_buy_order)

    result = await lifecycle.receive_buy_signal("eth-usdt", 25.0, {"dry_run": True})

    assert result is True
    assert dispatched == [
        (
            {
                "ordersize": 25.0,
                "symbol": "ETH/USDT",
                "direction": "long",
                "botname": "asap_ETH/USDT",
                "baseorder": False,
                "safetyorder": True,
                "order_count": 2,
                "ordertype": "market",
                "so_percentage": -10.0,
                "side": "buy",
            },
            {"dry_run": True},
        )
    ]


@pytest.mark.asyncio
async def test_receive_buy_signal_returns_failed_dispatch_result(monkeypatch) -> None:
    lifecycle = DcaOrderLifecycle()

    async def fake_get_trades_for_orders(_symbol: str) -> dict[str, Any]:
        return {
            "symbol": "ETH/USDT",
            "direction": "long",
            "bot": "asap_ETH/USDT",
            "current_price": 900.0,
            "total_cost": 1000.0,
            "fee": 0.0,
            "total_amount": 1.0,
            "safetyorders": [{"price": 950.0}],
        }

    async def fake_receive_buy_order(
        _order: dict[str, Any], _config: dict[str, Any]
    ) -> bool:
        return False

    monkeypatch.setattr(
        lifecycle.trades,
        "get_trades_for_orders",
        fake_get_trades_for_orders,
    )
    monkeypatch.setattr(lifecycle, "receive_buy_order", fake_receive_buy_order)

    result = await lifecycle.receive_buy_signal("eth-usdt", 25.0, {"dry_run": True})

    assert result is False


@pytest.mark.asyncio
async def test_receive_sell_signal_reports_failed_execution(monkeypatch) -> None:
    lifecycle = DcaOrderLifecycle()

    async def fake_get_trades_for_orders(_symbol: str) -> dict[str, Any]:
        return {
            "symbol": "ETH/USDT",
            "direction": "long",
            "current_price": 900.0,
            "total_cost": 1000.0,
            "fee": 0.0,
            "total_amount": 1.0,
        }

    async def fake_receive_sell_order(
        _order: dict[str, Any],
        _config: dict[str, Any],
    ) -> bool:
        return False

    monkeypatch.setattr(
        lifecycle.trades,
        "get_trades_for_orders",
        fake_get_trades_for_orders,
    )
    monkeypatch.setattr(lifecycle, "receive_sell_order", fake_receive_sell_order)

    result = await lifecycle.receive_sell_signal("eth-usdt", {"dry_run": True})

    assert result is False
