import os

import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from tortoise import Tortoise


@pytest.mark.asyncio
async def test_receive_sell_order_archives_unsellable_remainder(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=11.98,
        fee=0.001,
        precision=3,
        amount=5.13,
        amount_fee=0.0,
        price=2.335282651,
        symbol="LPT/USDC",
        orderid="oid1",
        bot="asap_LPT/USDC",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
    )
    await model.OpenTrades.create(
        symbol="LPT/USDC",
        so_count=0,
        amount=5.13,
        cost=11.98,
        current_price=2.274,
        avg_price=2.335282651,
        open_date="1773580000000",
    )

    lifecycle = DcaOrderLifecycle()
    notified_events: list[tuple[str, dict]] = []

    async def fake_create_spot_sell(_order, _config):
        return {
            "type": "partial_sell",
            "symbol": "LPT/USDC",
            "partial_filled_amount": 5.12,
            "partial_proceeds": 11.64288,
            "remaining_amount": 0.01,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 10.0,
            "unsellable_estimated_notional": 0.02274,
        }

    async def fake_close() -> None:
        return None

    async def fake_notify(event_type: str, payload: dict, _config: dict) -> None:
        notified_events.append((event_type, payload))

    monkeypatch.setattr(lifecycle.exchange, "create_spot_sell", fake_create_spot_sell)
    monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
    monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fake_notify)

    await lifecycle.receive_sell_order(
        {
            "symbol": "LPT/USDC",
            "direction": "long",
            "side": "sell",
            "type_sell": "order_sell",
            "actual_pnl": -2.84,
            "total_cost": 11.98,
            "current_price": 2.274,
        },
        {"tp": 1.0, "monitoring_enabled": True},
    )

    assert await model.OpenTrades.all().count() == 0
    assert await model.Trades.all().count() == 0

    closed_trade = await model.ClosedTrades.all().first()
    assert closed_trade is not None
    assert closed_trade.symbol == "LPT/USDC"
    assert closed_trade.amount == pytest.approx(5.12)
    assert closed_trade.cost == pytest.approx(11.95664717)

    unsellable_trade = await model.UnsellableTrades.all().first()
    assert unsellable_trade is not None
    assert unsellable_trade.symbol == "LPT/USDC"
    assert unsellable_trade.amount == pytest.approx(0.01)
    assert unsellable_trade.cost == pytest.approx(0.02335283)
    assert unsellable_trade.current_price == pytest.approx(2.274)
    assert unsellable_trade.unsellable_reason == "minimum_notional"
    assert unsellable_trade.unsellable_min_notional == pytest.approx(10.0)
    assert unsellable_trade.unsellable_estimated_notional == pytest.approx(0.02274)

    assert len(notified_events) == 1
    assert notified_events[0][0] == "trade.unsellable_notional"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_tp_prearm_minimum_notional_archives_once_and_restart_is_noop(
    tmp_path, monkeypatch
) -> None:
    """TP arming archives a zero-fill minimum-notional remainder exactly once.

    The rejected intent stays terminal; after a restart a fresh lifecycle
    must not submit the sell again or archive a second remainder.
    """
    import model

    db_path = tmp_path / "tp-min-notional-archive.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=3.185,
        fee=0.001,
        precision=3,
        amount=490.0,
        amount_fee=0.0,
        price=0.0065,
        symbol="MINN/USDC",
        orderid="oid-min-notional-arm",
        bot="asap_MINN/USDC",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id="deal-unsellable-arm",
    )
    await model.OpenTrades.create(
        symbol="MINN/USDC",
        deal_id="deal-unsellable-arm",
        so_count=0,
        amount=490.0,
        cost=3.185,
        current_price=0.0065,
        avg_price=0.0065,
        open_date="1773580000000",
    )

    submit_calls = 0

    async def minimum_notional_limit_sell(order, _config):
        nonlocal submit_calls
        submit_calls += 1
        return {
            "requires_market_fallback": True,
            "fallback_reason": "minimum_notional",
            "symbol": order["symbol"],
            "remaining_amount": order["total_amount"],
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "unsellable_min_notional": 5.0,
            "unsellable_estimated_notional": 3.185,
        }

    async def fake_close() -> None:
        return None

    notified: list[str] = []

    async def fake_notify(event_type: str, _payload: dict, _config: dict) -> None:
        notified.append(event_type)

    try:
        lifecycle = DcaOrderLifecycle()
        monkeypatch.setattr(
            lifecycle.exchange, "place_spot_limit_sell", minimum_notional_limit_sell
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fake_notify)

        armed = await lifecycle.arm_tp_limit_order(
            {
                "symbol": "MINN/USDC",
                "total_amount": 490.0,
                "limit_price": 0.0065,
                "sell_reason": "take_profit_prearm",
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        assert submit_calls == 1
        intents = await model.PlacementIntent.all()
        assert len(intents) == 1
        assert intents[0].state == "rejected"
        assert intents[0].reason_code == "minimum_notional"
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].deal_id == "deal-unsellable-arm"
        assert archived[0].amount == pytest.approx(490.0)
        assert archived[0].unsellable_reason == "minimum_notional"
        assert await model.Trades.all().count() == 0
        assert await model.OpenTrades.all().count() == 0
        assert notified == ["trade.unsellable_notional"]
    finally:
        await Tortoise.close_connections()

    # Restart: fresh lifecycle on the same database. A stale re-arm only
    # re-checks the minimum (the stub still places no order) and the
    # archive refuses to run again with no open trade left, so the
    # remainder is neither re-sold nor re-archived.
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    try:
        lifecycle = DcaOrderLifecycle()
        monkeypatch.setattr(
            lifecycle.exchange, "place_spot_limit_sell", minimum_notional_limit_sell
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fake_notify)

        armed = await lifecycle.arm_tp_limit_order(
            {
                "symbol": "MINN/USDC",
                "total_amount": 490.0,
                "limit_price": 0.0065,
                "sell_reason": "take_profit_prearm",
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        assert submit_calls == 2
        assert await model.PlacementIntent.all().count() == 2
        assert await model.UnsellableTrades.all().count() == 1
        assert await model.Trades.all().count() == 0
        assert await model.OpenTrades.all().count() == 0
        assert notified == ["trade.unsellable_notional"]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_tp_prearm_capped_free_balance_does_not_archive_whole_position(
    tmp_path, monkeypatch
) -> None:
    """A free-balance-capped remainder is not the whole position.

    The exchange caps the attempted sell at the free balance (2 of 100
    units). Archiving that fraction must not delete the open trade; the
    archive refuses and the trade stays for retry once funds unlock.
    """
    import model

    db_path = tmp_path / "tp-capped-balance.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=100.0,
        fee=0.0,
        precision=3,
        amount=100.0,
        amount_fee=0.0,
        price=1.0,
        symbol="CAP/USDC",
        orderid="oid-cap",
        bot="asap_CAP/USDC",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id="deal-cap",
    )
    await model.OpenTrades.create(
        symbol="CAP/USDC",
        deal_id="deal-cap",
        so_count=0,
        amount=100.0,
        cost=100.0,
        current_price=1.0,
        avg_price=1.0,
        open_date="1773580000000",
    )

    async def capped_limit_sell(order, _config):
        return {
            "requires_market_fallback": True,
            "fallback_reason": "minimum_notional",
            "symbol": order["symbol"],
            "remaining_amount": 2.0,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    async def fake_close() -> None:
        return None

    try:
        lifecycle = DcaOrderLifecycle()
        monkeypatch.setattr(
            lifecycle.exchange, "place_spot_limit_sell", capped_limit_sell
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", _noop)

        armed = await lifecycle.arm_tp_limit_order(
            {
                "symbol": "CAP/USDC",
                "total_amount": 100.0,
                "limit_price": 1.0,
                "sell_reason": "take_profit_prearm",
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        assert await model.OpenTrades.filter(symbol="CAP/USDC").count() == 1
        assert await model.Trades.filter(symbol="CAP/USDC").count() == 1
        assert await model.UnsellableTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_tp_prearm_archival_accounts_prior_partial_sale(
    tmp_path, monkeypatch
) -> None:
    """A zero-fill re-arm archives only the remainder, priced after prior sale."""
    import model

    db_path = tmp_path / "tp-prior-partial.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.Trades.create(
        timestamp="1773580000000",
        ordersize=100.0,
        fee=0.0,
        precision=3,
        amount=10.0,
        amount_fee=0.0,
        price=10.0,
        symbol="PRIOR/USDC",
        orderid="oid-prior",
        bot="asap_PRIOR/USDC",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id="deal-prior",
    )
    await model.OpenTrades.create(
        symbol="PRIOR/USDC",
        deal_id="deal-prior",
        so_count=0,
        amount=10.0,
        cost=100.0,
        current_price=10.0,
        avg_price=10.0,
        open_date="1773580000000",
        sold_amount=9.0,
        sold_proceeds=90.0,
    )

    async def minimum_notional_limit_sell(order, _config):
        return {
            "requires_market_fallback": True,
            "fallback_reason": "minimum_notional",
            "symbol": order["symbol"],
            "remaining_amount": 1.0,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "unsellable_min_notional": 15.0,
            "unsellable_estimated_notional": 10.0,
        }

    async def fake_close() -> None:
        return None

    async def fake_notify(_event_type, _payload, _config):
        return None

    try:
        lifecycle = DcaOrderLifecycle()
        monkeypatch.setattr(
            lifecycle.exchange, "place_spot_limit_sell", minimum_notional_limit_sell
        )
        monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fake_notify)

        armed = await lifecycle.arm_tp_limit_order(
            {
                "symbol": "PRIOR/USDC",
                "total_amount": 1.0,
                "limit_price": 10.0,
                "sell_reason": "take_profit_prearm",
            },
            {"exchange": "binance", "dry_run": True},
        )

        assert armed is False
        archived = await model.UnsellableTrades.all()
        assert len(archived) == 1
        assert archived[0].amount == pytest.approx(1.0)
        assert archived[0].cost == pytest.approx(10.0)
        closed = await model.ClosedTrades.all()
        assert len(closed) == 1
        assert closed[0].amount == pytest.approx(9.0)
        assert closed[0].cost == pytest.approx(90.0)
        assert await model.OpenTrades.all().count() == 0
    finally:
        await Tortoise.close_connections()
