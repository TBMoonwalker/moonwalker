"""Tests for exchange buy manager."""

from typing import cast

import ccxt.async_support as ccxt
import pytest
from service.dca.exchange import DcaExchange
from service.orders.exchange.capabilities import (
    ExchangePostSubmissionFailure,
    ExchangeSubmissionIndeterminate,
)
from service.orders.exchange.contexts import BuyFinalizationContext
from service.orders.exchange.orders import ExchangeBuyManager


class _DummyLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass

    def error(self, *_args, **_kwargs) -> None:
        pass

    def debug(self, *_args, **_kwargs) -> None:
        pass


class _DummyExchange:
    def __init__(self) -> None:
        self.create_order_calls = 0
        self.fetch_trading_fee_calls = 0
        self.cancel_order_calls = 0
        self.last_create_order: dict[str, object] | None = None
        self.next_filled: float | str | None = None
        self.next_status = "closed"
        self.omit_filled = False

    async def create_order(
        self,
        symbol: str,
        ordertype: str,
        side: str,
        amount: str,
        price: str,
        _params: dict[str, object],
    ) -> dict[str, object]:
        self.create_order_calls += 1
        self.last_create_order = {
            "symbol": symbol,
            "ordertype": ordertype,
            "side": side,
            "amount": amount,
            "price": price,
            "params": _params,
        }
        result: dict[str, object] = {
            "id": "buy-1",
            "symbol": symbol,
            "type": ordertype,
            "side": side,
            "amount": amount,
            "price": price,
            "status": self.next_status,
        }
        if not self.omit_filled:
            result["filled"] = (
                float(amount) if self.next_filled is None else self.next_filled
            )
        return result

    def price_to_precision(self, _symbol: str, price: float) -> str:
        return f"{price:.5f}"

    async def cancel_order(self, _order_id: str, _symbol: str) -> None:
        self.cancel_order_calls += 1

    async def fetch_trading_fee(self, symbol: str) -> dict[str, object]:
        self.fetch_trading_fee_calls += 1
        return {"symbol": symbol, "taker": 0.001}


@pytest.mark.asyncio
async def test_execute_market_buy_places_order() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    order = await manager.execute_market_buy(
        {
            "symbol": "BTC/USDT",
            "ordertype": "market",
            "side": "buy",
            "amount": "0.01",
            "price": "100000.0",
        }
    )

    assert order is not None
    assert order["id"] == "buy-1"
    assert exchange.create_order_calls == 1


@pytest.mark.asyncio
async def test_capped_recovery_buy_uses_ioc_limit_order() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    order = await manager.execute_market_buy(
        {
            "symbol": "CVC/USDC",
            "ordertype": "market",
            "side": "buy",
            "amount": "286",
            "price": "0.01955",
            "maximum_buy_price": 0.019598,
        }
    )

    assert order is not None
    assert order["ordertype"] == "limit"
    assert exchange.last_create_order is not None
    assert exchange.last_create_order["ordertype"] == "limit"
    assert exchange.last_create_order["price"] == "0.01960"
    assert exchange.last_create_order["params"] == {"timeInForce": "IOC"}


@pytest.mark.asyncio
async def test_unfilled_capped_recovery_buy_is_not_finalized() -> None:
    exchange = _DummyExchange()
    exchange.next_filled = 0.0
    exchange.next_status = "open"
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    order = await manager.execute_market_buy(
        {
            "symbol": "CVC/USDC",
            "ordertype": "market",
            "side": "buy",
            "amount": "286",
            "price": "0.01955",
            "maximum_buy_price": 0.019598,
        }
    )

    assert order is None
    assert exchange.cancel_order_calls == 1


@pytest.mark.asyncio
async def test_unfilled_capped_buy_cancel_failure_stays_pending() -> None:
    exchange = _DummyExchange()
    exchange.next_filled = 0.0
    exchange.next_status = "open"

    async def fail_cancel(_order_id: str, _symbol: str) -> None:
        exchange.cancel_order_calls += 1
        raise ccxt.InvalidOrder("cancel outcome unresolved")

    exchange.cancel_order = fail_cancel  # type: ignore[method-assign]
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    with pytest.raises(ExchangePostSubmissionFailure) as raised:
        await manager.execute_market_buy(
            {
                "operation_id": "buy-capped-pending",
                "client_order_id": "mw-buy-capped-pending",
                "symbol": "CVC/USDC",
                "ordertype": "market",
                "side": "buy",
                "amount": "286",
                "price": "0.01955",
                "maximum_buy_price": 0.019598,
            }
        )

    assert raised.value.order["id"] == "buy-1"
    assert raised.value.operation_id == "buy-capped-pending"
    assert exchange.cancel_order_calls == 1


@pytest.mark.asyncio
async def test_malformed_capped_buy_fill_stays_pending() -> None:
    exchange = _DummyExchange()
    exchange.next_filled = "not-a-number"
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    with pytest.raises(ExchangePostSubmissionFailure) as raised:
        await manager.execute_market_buy(
            {
                "operation_id": "buy-malformed-fill",
                "client_order_id": "mw-buy-malformed-fill",
                "symbol": "CVC/USDC",
                "ordertype": "market",
                "side": "buy",
                "amount": "286",
                "price": "0.01955",
                "maximum_buy_price": 0.019598,
            }
        )

    assert raised.value.order["id"] == "buy-1"
    assert raised.value.operation_id == "buy-malformed-fill"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("omit_filled", "filled", "status"),
    [
        (True, None, "canceled"),
        (False, 0.0, "closed"),
        (False, -1.0, "canceled"),
        (False, float("nan"), "canceled"),
    ],
)
async def test_invalid_fill_capped_buy_stays_pending(
    omit_filled: bool,
    filled: float | None,
    status: str,
) -> None:
    exchange = _DummyExchange()
    exchange.omit_filled = omit_filled
    exchange.next_filled = filled
    exchange.next_status = status
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    with pytest.raises(ExchangePostSubmissionFailure) as raised:
        await manager.execute_market_buy(
            {
                "operation_id": "buy-ambiguous-fill",
                "client_order_id": "mw-buy-ambiguous-fill",
                "symbol": "CVC/USDC",
                "ordertype": "market",
                "side": "buy",
                "amount": "286",
                "price": "0.01955",
                "maximum_buy_price": 0.019598,
            }
        )

    assert raised.value.order["id"] == "buy-1"
    assert raised.value.operation_id == "buy-ambiguous-fill"


@pytest.mark.asyncio
async def test_finalize_market_buy_applies_demo_fee_and_base_fee_deduction() -> None:
    exchange = _DummyExchange()
    manager = DcaExchange()
    manager.exchange = exchange

    async def fake_parse_order_status(
        _order: dict[str, object],
    ) -> dict[str, object]:
        return {
            "symbol": "BTC/USDT",
            "amount": 2.0,
            "base_fee": 0.1,
        }

    async def fake_get_precision_for_symbol(_symbol: str) -> int:
        return 6

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    result = await manager.finalize_market_buy(
        order={"symbol": "BTC/USDT", "id": "buy-1"},
        config={"dry_run": True, "fee_deduction": False},
        context=BuyFinalizationContext(
            parse_order_status=fake_parse_order_status,
            get_precision_for_symbol=fake_get_precision_for_symbol,
            resolve_symbol=fake_resolve_symbol,
            get_demo_taker_fee_for_symbol=lambda _symbol: 0.0025,
        ),
    )

    assert result is not None
    assert result["precision"] == 6
    assert result["fees"] == 0.0025
    assert result["amount_fee"] == 0.1
    assert result["amount"] == pytest.approx(1.9)


@pytest.mark.asyncio
async def test_finalize_market_buy_uses_live_fee_when_not_dry_run() -> None:
    exchange = _DummyExchange()
    manager = DcaExchange()
    manager.exchange = exchange

    async def fake_parse_order_status(
        _order: dict[str, object],
    ) -> dict[str, object]:
        return {
            "symbol": "ETH/USDT",
            "amount": 3.0,
            "base_fee": 0.25,
        }

    async def fake_get_precision_for_symbol(_symbol: str) -> int:
        return 4

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    result = await manager.finalize_market_buy(
        order={"symbol": "ETH/USDT", "id": "buy-2"},
        config={"dry_run": False, "fee_deduction": True},
        context=BuyFinalizationContext(
            parse_order_status=fake_parse_order_status,
            get_precision_for_symbol=fake_get_precision_for_symbol,
            resolve_symbol=fake_resolve_symbol,
            get_demo_taker_fee_for_symbol=lambda _symbol: 0.0,
        ),
    )

    assert result is not None
    assert result["precision"] == 4
    assert result["fees"] == 0.001
    assert result["amount_fee"] == 0.0
    assert result["amount"] == 3.0
    assert exchange.fetch_trading_fee_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_journaled_buy_logs_submission_without_raw_payload_or_resubmission(
    caplog, failure
):
    import logging
    from unittest.mock import AsyncMock

    exchange = _DummyExchange()
    logger = logging.getLogger("test.journaled_buy")
    caplog.set_level(logging.INFO, logger=logger.name)
    secret = "test-secret-must-not-appear"
    exchange.create_order = AsyncMock(
        side_effect=ccxt.RequestTimeout(secret) if failure else None,
        return_value={"id": "buy-1", "info": {"secret": secret}},
    )
    manager = ExchangeBuyManager(logger, get_exchange=lambda: exchange)
    params = {"clientOrderId": "mw-test", "timeInForce": "IOC", "secret": secret}
    if failure:
        with pytest.raises(ccxt.RequestTimeout):
            await manager.submit_buy_once(
                symbol="BTC/USDC",
                order_type="limit",
                amount="1",
                price="60",
                params=params,
            )
    else:
        await manager.submit_buy_once(
            symbol="BTC/USDC", order_type="limit", amount="1", price="60", params=params
        )
    assert exchange.create_order.await_count == 1
    assert "Submitting journaled buy" in caplog.text
    assert "BTC/USDC" in caplog.text and "mw-test" in caplog.text
    assert ("requires reconciliation" in caplog.text) == failure
    assert ("request returned" in caplog.text) == (not failure)
    assert secret not in caplog.text


class _BehaviorExchange(_DummyExchange):
    def __init__(self) -> None:
        super().__init__()
        self.result_override: object = None
        self.create_error: Exception | None = None
        self.cancel_error: Exception | None = None

    async def create_order(
        self,
        symbol: str,
        ordertype: str,
        side: str,
        amount: str,
        price: str,
        _params: dict[str, object],
    ) -> dict[str, object]:
        if self.create_error is not None:
            raise self.create_error
        if self.result_override is not None:
            # Deliberately non-dict fixtures exercise the manager's
            # non-object result handling; the runtime value is untyped.
            return cast("dict[str, object]", self.result_override)
        return await super().create_order(
            symbol, ordertype, side, amount, price, _params
        )

    async def cancel_order(self, order_id: str, symbol: str) -> None:
        if self.cancel_error is not None:
            raise self.cancel_error
        await super().cancel_order(order_id, symbol)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "none",
        "non_dict",
        "exchange_error",
        "network_error",
        "base_error",
        "value_error",
        "unfilled_indefinite",
        "cancel_network",
    ],
)
async def test_execute_market_buy_unavailable_and_submission_failures(
    case: str,
) -> None:
    """Value: protects=the base ``ExchangeBuyManager`` error mapping in the
    consolidated ``orders`` module (unavailable client, non-object result,
    exchange/network/base errors, and unfilled capped buys); fails_when=a
    consolidation move drops a None guard, re-raises a retryable error
    instead of returning None, or loses the indeterminate classification
    for network failures; why_new=direct base-class failure paths were
    only exercised through subclasses or happy paths; seam=fake exchange
    returning/raising per case; no_claim=exchange network behavior.
    """
    market_order: dict[str, object] = {
        "symbol": "BTC/USDT",
        "ordertype": "market",
        "side": "buy",
        "amount": "0.01",
        "price": "100000.0",
    }
    capped_order: dict[str, object] = {
        **market_order,
        "symbol": "CVC/USDC",
        "amount": "286",
        "price": "0.01955",
        "maximum_buy_price": 0.019598,
    }

    if case == "none":
        manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: None)
        assert await manager.execute_market_buy(market_order) is None
        with pytest.raises(RuntimeError, match="unavailable"):
            await manager.submit_buy_once(
                symbol="BTC/USDT",
                order_type="market",
                amount="0.01",
                price="100000.0",
                params={},
            )
        return

    exchange = _BehaviorExchange()
    manager = ExchangeBuyManager(_DummyLogger(), get_exchange=lambda: exchange)

    if case == "non_dict":
        exchange.result_override = ["not-a-dict"]
        with pytest.raises(ExchangePostSubmissionFailure) as raised:
            await manager.execute_market_buy(market_order)
        assert raised.value.action == "buy"
    elif case == "exchange_error":
        exchange.create_error = ccxt.ExchangeError("exchange rejected")
        assert await manager.execute_market_buy(market_order) is None
    elif case == "network_error":
        exchange.create_error = ccxt.NetworkError("network down")
        with pytest.raises(ExchangeSubmissionIndeterminate) as raised:
            await manager.execute_market_buy(market_order)
        assert raised.value.action == "buy"
    elif case == "base_error":
        exchange.create_error = ccxt.BaseError("generic ccxt failure")
        assert await manager.execute_market_buy(market_order) is None
    elif case == "value_error":
        exchange.create_error = ValueError("bad amount")
        assert await manager.execute_market_buy(market_order) is None
    elif case == "unfilled_indefinite":
        exchange.next_filled = 0.0
        exchange.next_status = "partial"
        with pytest.raises(ExchangePostSubmissionFailure) as raised:
            await manager.execute_market_buy(capped_order)
        assert raised.value.action == "buy"
    elif case == "cancel_network":
        exchange.next_filled = 0.0
        exchange.next_status = "open"
        exchange.cancel_error = ccxt.NetworkError("cancel network down")
        with pytest.raises(ExchangeSubmissionIndeterminate) as raised:
            await manager.execute_market_buy(capped_order)
        assert raised.value.action == "cancel_unfilled_buy"
