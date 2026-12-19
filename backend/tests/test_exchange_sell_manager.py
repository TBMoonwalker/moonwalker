"""Tests for exchange sell manager."""

import pytest
from service.dca.sell_execution import DcaSellManager as ExchangeSellManager
from service.orders.exchange.contexts import (
    MarketSellExecutionContext,
    SellRoutingContext,
)


class _DummyLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def error(self, *_args, **_kwargs) -> None:
        pass


class _DummyExchange:
    def __init__(self) -> None:
        self.market_sell_calls = 0

    def amount_to_precision(self, _symbol: str, amount: float) -> str:
        return f"{amount:.3f}"

    async def create_market_sell_order(
        self,
        _symbol: str,
        _amount: float,
        _params: dict[str, object],
    ) -> dict[str, object]:
        self.market_sell_calls += 1
        return {"id": "sell-1", "symbol": _symbol}


async def _pass_through_exit_timeout_guard(
    _order: dict[str, object],
    _config: dict[str, object],
    _fallback_reason: str,
) -> bool:
    return True


@pytest.mark.asyncio
async def test_create_spot_market_sell_initializes_exchange_before_lookup() -> None:
    holder: dict[str, _DummyExchange | None] = {"exchange": None}
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: holder["exchange"],
    )

    async def fake_ensure_exchange(_config: dict[str, object]) -> None:
        holder["exchange"] = _DummyExchange()

    async def fake_ensure_markets_loaded() -> None:
        return None

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    async def fake_resolve_sell_amount(
        _symbol: str,
        _requested_amount: float,
    ) -> tuple[str, float]:
        return "GMX/USDC", 1.0

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "10.0"

    async def fake_log_remaining_sell_dust(_symbol: str) -> None:
        return None

    async def fake_build_sell_order_status(
        order: dict[str, object],
    ) -> dict[str, object] | None:
        return {"type": "sold_check", "id": order.get("id")}

    status = await manager.create_spot_market_sell(
        order={
            "symbol": "GMX/USDC",
            "total_amount": 1.0,
            "total_cost": 7.29,
            "actual_pnl": 0.0,
        },
        config={},
        context=MarketSellExecutionContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            reduce_amount_by_step=lambda _symbol, amount, _steps: amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                False,
                None,
                0.0,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            log_remaining_sell_dust=fake_log_remaining_sell_dust,
            build_sell_order_status=fake_build_sell_order_status,
        ),
    )

    assert status == {"type": "sold_check", "id": "sell-1"}


@pytest.mark.asyncio
async def test_create_spot_sell_returns_partial_when_fallback_disabled() -> None:
    exchange = _DummyExchange()
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_limit_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object]:
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "symbol": "ERA/USDC",
            "remaining_amount": 100.0,
            "partial_filled_amount": 40.0,
            "partial_avg_price": 0.1515,
        }

    async def fake_market_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object] | None:
        raise AssertionError("market fallback should not run")

    async def fake_market_fallback(
        order: dict[str, object],
        config: dict[str, object],
        _limit_status: dict[str, object],
    ) -> dict[str, object] | None:
        return await fake_market_sell(order, config)

    async def fake_guard(_order: dict[str, object], _config: dict[str, object]) -> bool:
        return True

    result = await manager.create_spot_sell(
        order={"symbol": "ERA/USDC"},
        config={"sell_order_type": "limit", "limit_sell_fallback_to_market": False},
        context=SellRoutingContext(
            create_spot_limit_sell=fake_limit_sell,
            create_spot_market_sell=fake_market_sell,
            create_spot_market_fallback=fake_market_fallback,
            can_fallback_to_market_sell=fake_guard,
            can_fallback_after_exit_timeout=_pass_through_exit_timeout_guard,
        ),
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["partial_filled_amount"] == 40.0


@pytest.mark.asyncio
async def test_create_spot_sell_preserves_tp_floor_after_limit_timeout() -> None:
    exchange = _DummyExchange()
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_limit_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object]:
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "ZK/USDC",
            "remaining_amount": 1272.4,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    async def fake_market_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object] | None:
        raise AssertionError("TP-protected fallback must not become a market sell")

    async def fake_market_fallback(
        order: dict[str, object],
        config: dict[str, object],
        _limit_status: dict[str, object],
    ) -> dict[str, object] | None:
        return await fake_market_sell(order, config)

    async def fake_guard(_order: dict[str, object], _config: dict[str, object]) -> bool:
        raise AssertionError("a live-price check cannot guarantee a market fill floor")

    result = await manager.create_spot_sell(
        order={
            "symbol": "ZK/USDC",
            "fallback_min_price": 0.0095338243,
        },
        config={
            "sell_order_type": "limit",
            "limit_sell_fallback_to_market": True,
            "limit_sell_fallback_tp_guard": True,
        },
        context=SellRoutingContext(
            create_spot_limit_sell=fake_limit_sell,
            create_spot_market_sell=fake_market_sell,
            create_spot_market_fallback=fake_market_fallback,
            can_fallback_to_market_sell=fake_guard,
            can_fallback_after_exit_timeout=_pass_through_exit_timeout_guard,
        ),
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["symbol"] == "ZK/USDC"
    assert result["remaining_amount"] == pytest.approx(1272.4)
    assert exchange.market_sell_calls == 0


@pytest.mark.asyncio
async def test_create_spot_sell_live_price_floor_fallback_sells_when_guard_passes() -> (
    None
):
    """Opt-in live-price fallback market-sells while the floor still holds."""
    exchange = _DummyExchange()
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_limit_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object]:
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "ZK/USDC",
            "remaining_amount": 1272.4,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    async def fake_market_fallback(
        _order: dict[str, object],
        _config: dict[str, object],
        _limit_status: dict[str, object],
    ) -> dict[str, object] | None:
        exchange.market_sell_calls += 1
        return {
            "type": "sold_check",
            "symbol": "ZK/USDC",
            "total_amount": 1272.4,
            "price": 0.0096,
        }

    async def fake_guard(_order: dict[str, object], _config: dict[str, object]) -> bool:
        return True

    result = await manager.create_spot_sell(
        order={
            "symbol": "ZK/USDC",
            "fallback_min_price": 0.0095338243,
            "total_cost": 11.0,
        },
        config={
            "sell_order_type": "limit",
            "limit_sell_fallback_to_market": True,
            "limit_sell_fallback_tp_guard": True,
            "tp_floor_live_price_fallback": True,
        },
        context=SellRoutingContext(
            create_spot_limit_sell=fake_limit_sell,
            create_spot_market_sell=fake_market_fallback,
            create_spot_market_fallback=fake_market_fallback,
            can_fallback_to_market_sell=fake_guard,
            can_fallback_after_exit_timeout=_pass_through_exit_timeout_guard,
        ),
    )

    assert result is not None
    assert result["type"] == "sold_check"
    assert exchange.market_sell_calls == 1


@pytest.mark.asyncio
async def test_create_spot_sell_live_price_floor_fallback_keeps_open_when_guard_fails() -> (
    None
):
    """Opt-in live-price fallback still keeps the position open below the floor."""
    exchange = _DummyExchange()
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_limit_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object]:
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "limit_order_timeout",
            "symbol": "ZK/USDC",
            "remaining_amount": 1272.4,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
        }

    async def fake_market_fallback(
        _order: dict[str, object],
        _config: dict[str, object],
        _limit_status: dict[str, object],
    ) -> dict[str, object] | None:
        raise AssertionError("guarded fallback must not market-sell below the floor")

    async def fake_guard(_order: dict[str, object], _config: dict[str, object]) -> bool:
        return False

    result = await manager.create_spot_sell(
        order={
            "symbol": "ZK/USDC",
            "fallback_min_price": 0.0095338243,
        },
        config={
            "sell_order_type": "limit",
            "limit_sell_fallback_to_market": True,
            "limit_sell_fallback_tp_guard": True,
            "tp_floor_live_price_fallback": True,
        },
        context=SellRoutingContext(
            create_spot_limit_sell=fake_limit_sell,
            create_spot_market_sell=fake_market_fallback,
            create_spot_market_fallback=fake_market_fallback,
            can_fallback_to_market_sell=fake_guard,
            can_fallback_after_exit_timeout=_pass_through_exit_timeout_guard,
        ),
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["symbol"] == "ZK/USDC"
    assert result["remaining_amount"] == pytest.approx(1272.4)
    assert exchange.market_sell_calls == 0


@pytest.mark.asyncio
async def test_create_spot_sell_marks_below_minimum_limit_remainder_unsellable() -> (
    None
):
    """Archive dust instead of retrying when a TP guard blocks market fallback."""
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: _DummyExchange(),
    )

    async def fake_limit_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object]:
        return {
            "requires_market_fallback": True,
            "limit_cancel_confirmed": True,
            "fallback_reason": "minimum_notional",
            "symbol": "PYTH/USDC",
            "remaining_amount": 40.6,
            "partial_filled_amount": 0.0,
            "partial_avg_price": 0.0,
            "unsellable_min_notional": 5.0,
            "unsellable_estimated_notional": 2.11329,
        }

    async def should_not_sell(
        _order: dict[str, object], _config: dict[str, object]
    ) -> dict[str, object] | None:
        raise AssertionError("dust must not be retried as a market sell")

    result = await manager.create_spot_sell(
        order={"symbol": "PYTH/USDC", "fallback_min_price": 0.0521830509},
        config={"sell_order_type": "limit"},
        context=SellRoutingContext(
            create_spot_limit_sell=fake_limit_sell,
            create_spot_market_sell=should_not_sell,
            create_spot_market_fallback=should_not_sell,
            can_fallback_to_market_sell=should_not_sell,
            can_fallback_after_exit_timeout=_pass_through_exit_timeout_guard,
        ),
    )

    assert result == {
        "type": "partial_sell",
        "symbol": "PYTH/USDC",
        "partial_filled_amount": 0.0,
        "partial_avg_price": 0.0,
        "partial_proceeds": 0.0,
        "remaining_amount": 40.6,
        "unsellable": True,
        "unsellable_reason": "minimum_notional",
        "unsellable_min_notional": 5.0,
        "unsellable_estimated_notional": 2.11329,
    }


@pytest.mark.asyncio
async def test_create_spot_market_sell_skips_below_notional() -> None:
    exchange = _DummyExchange()
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_ensure_exchange(_config: dict[str, object]) -> None:
        return None

    async def fake_ensure_markets_loaded() -> None:
        return None

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    async def fake_resolve_sell_amount(
        _symbol: str,
        _requested_amount: float,
    ) -> tuple[str, float]:
        return "GMX/USDC", 0.679

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "7.13"

    async def fake_log_remaining_sell_dust(_symbol: str) -> None:
        return None

    async def fake_build_sell_order_status(
        _order: dict[str, object],
    ) -> dict[str, object] | None:
        return {"type": "sold_check"}

    result = await manager.create_spot_market_sell(
        order={
            "symbol": "GMX/USDC",
            "total_amount": 1.70338025,
            "total_cost": 7.29,
            "actual_pnl": 0.0,
        },
        config={},
        context=MarketSellExecutionContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            reduce_amount_by_step=lambda _symbol, amount, _steps: amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                True,
                5.0,
                4.84,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            log_remaining_sell_dust=fake_log_remaining_sell_dust,
            build_sell_order_status=fake_build_sell_order_status,
        ),
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["symbol"] == "GMX/USDC"
    assert result["remaining_amount"] == pytest.approx(0.679)
    assert exchange.market_sell_calls == 0


@pytest.mark.asyncio
async def test_create_spot_market_sell_skips_below_fallback_min_price() -> None:
    exchange = _DummyExchange()
    manager = ExchangeSellManager(
        logger=_DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_ensure_exchange(_config: dict[str, object]) -> None:
        return None

    async def fake_ensure_markets_loaded() -> None:
        return None

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    async def fake_resolve_sell_amount(
        _symbol: str,
        _requested_amount: float,
    ) -> tuple[str, float]:
        return "XPL/USDC", 101.9

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "0.106"

    async def fake_log_remaining_sell_dust(_symbol: str) -> None:
        return None

    async def fake_build_sell_order_status(
        _order: dict[str, object],
    ) -> dict[str, object] | None:
        return {"type": "sold_check"}

    result = await manager.create_spot_market_sell(
        order={
            "symbol": "XPL/USDC",
            "total_amount": 101.9,
            "total_cost": 11.99,
            "actual_pnl": 6.0,
            "current_price": 0.106,
            "fallback_min_price": 0.11,
        },
        config={},
        context=MarketSellExecutionContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            reduce_amount_by_step=lambda _symbol, amount, _steps: amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                False,
                None,
                0.0,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            log_remaining_sell_dust=fake_log_remaining_sell_dust,
            build_sell_order_status=fake_build_sell_order_status,
        ),
    )

    assert result is not None
    assert result["type"] == "partial_sell"
    assert result["symbol"] == "XPL/USDC"
    assert result["remaining_amount"] == pytest.approx(101.9)
    assert exchange.market_sell_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_sell_transport_logs_only_safe_fields_without_retry(caplog, failure):
    import logging
    from unittest.mock import AsyncMock

    import ccxt.async_support as ccxt

    secret = "test-secret-exchange-payload-sentinel"
    client = AsyncMock()
    if failure:
        client.create_market_sell_order.side_effect = ccxt.RequestTimeout(secret)
    else:
        client.create_market_sell_order.return_value = {
            "id": "sell-ack",
            "info": {"secret": secret},
        }
    logger = logging.getLogger("safe-sell-test")
    caplog.set_level(logging.INFO, logger="safe-sell-test")
    manager = ExchangeSellManager(logger, lambda: client)
    if failure:
        with pytest.raises(ccxt.RequestTimeout):
            await manager.submit_market_sell_once(
                symbol="BTC/USDC",
                amount="1",
                params={"clientOrderId": "client-sell", "private": secret},
            )
    else:
        await manager.submit_market_sell_once(
            symbol="BTC/USDC",
            amount="1",
            params={"clientOrderId": "client-sell", "private": secret},
        )
    client.create_market_sell_order.assert_awaited_once()
    assert "client-sell" in caplog.text
    assert ("requires reconciliation" in caplog.text) == failure
    assert ("request returned" in caplog.text) == (not failure)
    assert secret not in caplog.text
