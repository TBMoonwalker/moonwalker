from typing import Any

import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.order_intents import (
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
        "manual_order": True,
    }


def test_build_manual_buy_order_intent_limit_carries_price_and_type() -> None:
    order = build_manual_buy_order_intent(
        "ETH/USDT",
        50.0,
        {
            "direction": "long",
            "bot": "asap_ETH/USDT",
            "safetyorders": [],
        },
        actual_pnl=0.0,
        order_type="limit",
        limit_price=2100.5,
    )

    assert order["ordertype"] == "limit"
    assert order["limit_price"] == 2100.5
    assert order["manual_order"] is True
    assert order["safetyorder"] is True
    assert order["order_count"] == 1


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
                "manual_order": True,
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
