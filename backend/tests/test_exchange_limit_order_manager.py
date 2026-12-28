"""Tests for exchange limit order manager."""

from typing import cast

import ccxt.async_support as ccxt
import pytest
from service.dca.limit_orders import DcaLimitOrderManager as ExchangeLimitOrderManager
from service.orders.exchange.capabilities import (
    ExchangePostSubmissionFailure,
    ExchangeSubmissionIndeterminate,
)
from service.orders.exchange.contexts import LimitSellPlacementContext
from service.orders.exchange.orders import (
    ExchangeLimitOrderManager as BaseLimitOrderManager,
)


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

    def amount_to_precision(self, _symbol: str, amount: float) -> str:
        return f"{amount:.3f}"

    def price_to_precision(self, _symbol: str, price: float) -> str:
        return f"{price:.2f}"

    async def create_order(
        self,
        _symbol: str,
        _ordertype: str,
        _side: str,
        _amount: str,
        _price: str,
        _params: dict[str, object],
    ) -> dict[str, object]:
        self.create_order_calls += 1
        return {"id": "limit-1"}


class _WholeUnitExchange(_DummyExchange):
    def amount_to_precision(self, symbol: str, _amount: float) -> str:
        raise ccxt.InvalidOrder(
            f"binance amount of {symbol} must be greater than minimum amount precision of 1"
        )


class _MissingIdExchange(_DummyExchange):
    def __init__(self, result: dict[str, object]) -> None:
        super().__init__()
        self.result = result

    async def create_order(
        self,
        _symbol: str,
        _ordertype: str,
        _side: str,
        _amount: str,
        _price: str,
        _params: dict[str, object],
    ) -> dict[str, object]:
        self.create_order_calls += 1
        return dict(self.result)


@pytest.mark.asyncio
async def test_create_spot_limit_sell_initializes_exchange_before_lookup() -> None:
    holder: dict[str, _DummyExchange | None] = {"exchange": None}
    manager = ExchangeLimitOrderManager(
        _DummyLogger(),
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
        return "ETH/USDT", 1.25

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "2500.0"

    async def fake_handle_limit_sell_fill(
        sell_order: dict[str, object],
        resolved_symbol: str,
        _config: dict[str, object],
        _original_order: dict[str, object],
    ) -> dict[str, object] | None:
        return {
            "type": "sold_check",
            "symbol": resolved_symbol,
            "id": sell_order["id"],
        }

    status = await manager.create_spot_limit_sell(
        order={"symbol": "ETH/USDT", "total_amount": 1.25, "current_price": 2500.0},
        config={},
        context=LimitSellPlacementContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                False,
                None,
                0.0,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            handle_limit_sell_fill=fake_handle_limit_sell_fill,
        ),
    )

    assert status == {"type": "sold_check", "symbol": "ETH/USDT", "id": "limit-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exchange_result",
    [
        {},
        {"status": "open", "clientOrderId": "mw-limit-pending"},
    ],
)
async def test_accepted_limit_sell_without_id_stays_pending(
    exchange_result: dict[str, object],
) -> None:
    exchange = _MissingIdExchange(exchange_result)
    manager = ExchangeLimitOrderManager(
        _DummyLogger(),
        get_exchange=lambda: exchange,
    )

    async def fake_ensure_exchange(_config: dict[str, object]) -> None:
        return None

    async def fake_ensure_markets_loaded() -> None:
        return None

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    async def fake_resolve_sell_amount(
        symbol: str,
        requested_amount: float,
    ) -> tuple[str, float]:
        return symbol, requested_amount

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "2500.0"

    async def unexpected_fill(
        _sell_order: dict[str, object],
        _resolved_symbol: str,
        _config: dict[str, object],
        _original_order: dict[str, object],
    ) -> None:
        raise AssertionError("missing-id placement must not enter fill handling")

    context = LimitSellPlacementContext(
        ensure_exchange=fake_ensure_exchange,
        ensure_markets_loaded=fake_ensure_markets_loaded,
        resolve_symbol=fake_resolve_symbol,
        resolve_sell_amount=fake_resolve_sell_amount,
        get_price_for_symbol=fake_get_price_for_symbol,
        is_notional_below_minimum=lambda *_args: (False, None, 2500.0),
        handle_limit_sell_fill=unexpected_fill,
    )

    with pytest.raises(ExchangePostSubmissionFailure) as raised:
        await manager.create_spot_limit_sell(
            order={
                "operation_id": "limit-sell-pending",
                "client_order_id": "mw-limit-pending",
                "symbol": "ETH/USDT",
                "total_amount": 1.0,
                "limit_price": 2500.0,
            },
            config={},
            context=context,
        )

    assert raised.value.operation_id == "limit-sell-pending"
    assert raised.value.order["client_order_id"] == "mw-limit-pending"
    assert exchange.create_order_calls == 1


@pytest.mark.asyncio
async def test_create_spot_limit_sell_returns_market_fallback_when_below_notional() -> (
    None
):
    exchange = _DummyExchange()
    manager = ExchangeLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)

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
        return "BTC/USDT", 0.01

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "100000.0"

    async def fake_handle_limit_sell_fill(
        _sell_order: dict[str, object],
        _resolved_symbol: str,
        _config: dict[str, object],
        _original_order: dict[str, object],
    ) -> dict[str, object] | None:
        raise AssertionError("fill handling should not run")

    status = await manager.create_spot_limit_sell(
        order={"symbol": "BTC/USDT", "total_amount": 0.01},
        config={},
        context=LimitSellPlacementContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                True,
                10.0,
                5.0,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            handle_limit_sell_fill=fake_handle_limit_sell_fill,
        ),
    )

    assert status == {
        "requires_market_fallback": True,
        "limit_cancel_confirmed": True,
        "fallback_reason": "minimum_notional",
        "symbol": "BTC/USDT",
        "remaining_amount": 0.01,
        "partial_filled_amount": 0.0,
        "partial_avg_price": 0.0,
        "unsellable_min_notional": 10.0,
        "unsellable_estimated_notional": 5.0,
    }
    assert exchange.create_order_calls == 0


@pytest.mark.asyncio
async def test_create_spot_limit_sell_marks_precision_dust_unsellable() -> None:
    exchange = _WholeUnitExchange()
    manager = ExchangeLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)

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
        return "GUN/USDC", 0.5

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        raise AssertionError("precision dust should short-circuit before price lookup")

    async def fake_handle_limit_sell_fill(
        _sell_order: dict[str, object],
        _resolved_symbol: str,
        _config: dict[str, object],
        _original_order: dict[str, object],
    ) -> dict[str, object] | None:
        raise AssertionError("fill handling should not run for precision dust")

    status = await manager.create_spot_limit_sell(
        order={"symbol": "GUN/USDC", "total_amount": 0.5, "current_price": 0.2},
        config={},
        context=LimitSellPlacementContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                False,
                None,
                0.0,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            handle_limit_sell_fill=fake_handle_limit_sell_fill,
        ),
    )

    assert status == {
        "type": "partial_sell",
        "symbol": "GUN/USDC",
        "partial_filled_amount": 0.0,
        "partial_avg_price": 0.0,
        "partial_proceeds": 0.0,
        "remaining_amount": 0.5,
        "unsellable": True,
        "unsellable_reason": "amount_precision",
        "unsellable_min_notional": None,
        "unsellable_estimated_notional": pytest.approx(0.1),
    }
    assert exchange.create_order_calls == 0


@pytest.mark.asyncio
async def test_create_spot_limit_sell_threads_exchange_lot_step(monkeypatch) -> None:
    # Value: protects=all three unsellable/market-fallback exits of
    # create_spot_limit_sell carry the exact exchange lot step (not
    # historical precision) so the inventory guard can round-check the
    # remainder; fails_when=lot_step is dropped at any exit and a
    # balance-capped report is accepted as whole-unit rounding;
    # why_new=lot-step threading at the limit-order exits untested;
    # seam=none (fake exchange with a market() precision)
    class _LotStepExchange(_DummyExchange):
        def market(self, _symbol: str) -> dict[str, object]:
            return {"precision": {"amount": 0.05}}

    async def fake_ensure_exchange(_config: dict[str, object]) -> None:
        return None

    async def fake_ensure_markets_loaded() -> None:
        return None

    async def fake_resolve_symbol(symbol: str) -> str:
        return symbol

    async def fake_handle_limit_sell_fill(
        *_args: object,
    ) -> dict[str, object] | None:
        raise AssertionError("fill handling should not run")

    def _context(**overrides: object) -> LimitSellPlacementContext:
        defaults: dict[str, object] = {
            "ensure_exchange": fake_ensure_exchange,
            "ensure_markets_loaded": fake_ensure_markets_loaded,
            "resolve_symbol": fake_resolve_symbol,
            "resolve_sell_amount": lambda _s, _a: _resolve_amount(_s, _a),
            "is_notional_below_minimum": lambda _s, _a, _p: (False, None, 0.0),
            "get_price_for_symbol": lambda _s: _price(_s),
            "handle_limit_sell_fill": fake_handle_limit_sell_fill,
        }
        defaults.update(overrides)
        return LimitSellPlacementContext(
            **defaults
        )  # diff-guard-ok: test fake placement context; suppression intentional  # type: ignore[arg-type]

    async def _resolve_amount(_symbol: str, _requested: float) -> tuple[str, float]:
        return "BTC/USDT", 0.03

    async def _price(_symbol: str) -> str:
        return "100.0"

    exchange = _LotStepExchange()
    manager = ExchangeLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)

    # Below minimum notional -> market fallback carries the step.
    below = await manager.create_spot_limit_sell(
        order={"symbol": "BTC/USDT", "total_amount": 0.03},
        config={},
        context=_context(is_notional_below_minimum=lambda _s, _a, _p: (True, 5.0, 3.0)),
    )
    assert below is not None
    assert below["lot_step"] == pytest.approx(0.05)
    assert below["fallback_reason"] == "minimum_notional"

    # Placement failure -> market fallback carries the step.
    async def _no_fill(**_kwargs: object) -> dict[str, object] | None:
        return None

    monkeypatch.setattr(manager, "execute_limit_sell", _no_fill)
    failed = await manager.create_spot_limit_sell(
        order={"symbol": "BTC/USDT", "total_amount": 0.03, "limit_price": 100.0},
        config={},
        context=_context(),
    )
    assert failed is not None
    assert failed["lot_step"] == pytest.approx(0.05)
    assert failed["fallback_reason"] == "limit_order_placement_failed"

    # Precision dust -> partial status carries the step.
    dust_exchange = _WholeUnitExchange()
    dust_exchange.market = (
        exchange.market
    )  # diff-guard-ok: test fake exchange market; suppression intentional  # type: ignore[method-assign]

    async def _dust_amount(_symbol: str, _requested: float) -> tuple[str, float]:
        return "GUN/USDC", 0.5

    dust_manager = ExchangeLimitOrderManager(
        _DummyLogger(), get_exchange=lambda: dust_exchange
    )
    dust_status = await dust_manager.create_spot_limit_sell(
        order={"symbol": "GUN/USDC", "total_amount": 0.5, "current_price": 0.2},
        config={},
        context=_context(
            resolve_sell_amount=_dust_amount,
            get_price_for_symbol=lambda _s: _raise_price(),
        ),
    )
    assert dust_status is not None
    assert dust_status["lot_step"] == pytest.approx(0.05)
    assert dust_status["unsellable_reason"] == "amount_precision"


async def _raise_price() -> str:
    raise AssertionError("precision dust should short-circuit before price lookup")


@pytest.mark.asyncio
async def test_create_spot_limit_sell_places_order_and_delegates_fill_handling() -> (
    None
):
    exchange = _DummyExchange()
    manager = ExchangeLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)
    handled: dict[str, object] = {}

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
        return "ETH/USDT", 1.25

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        return "2500.0"

    async def fake_handle_limit_sell_fill(
        sell_order: dict[str, object],
        resolved_symbol: str,
        _config: dict[str, object],
        _original_order: dict[str, object],
    ) -> dict[str, object] | None:
        handled["sell_order"] = sell_order
        handled["resolved_symbol"] = resolved_symbol
        return {"type": "sold_check", "symbol": resolved_symbol}

    status = await manager.create_spot_limit_sell(
        order={"symbol": "ETH/USDT", "total_amount": 1.25, "current_price": 2500.0},
        config={},
        context=LimitSellPlacementContext(
            ensure_exchange=fake_ensure_exchange,
            ensure_markets_loaded=fake_ensure_markets_loaded,
            resolve_symbol=fake_resolve_symbol,
            resolve_sell_amount=fake_resolve_sell_amount,
            is_notional_below_minimum=lambda _symbol, _amount, _price: (
                False,
                None,
                0.0,
            ),
            get_price_for_symbol=fake_get_price_for_symbol,
            handle_limit_sell_fill=fake_handle_limit_sell_fill,
        ),
    )

    assert status == {"type": "sold_check", "symbol": "ETH/USDT"}
    assert exchange.create_order_calls == 1
    assert handled["resolved_symbol"] == "ETH/USDT"
    assert handled["sell_order"] == {
        "symbol": "ETH/USDT",
        "total_amount": 1.25,
        "current_price": 2500.0,
        "id": "limit-1",
    }


@pytest.mark.asyncio
async def test_resolve_limit_sell_price_prefers_explicit_limit_price() -> None:
    exchange = _DummyExchange()
    manager = ExchangeLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)

    async def fake_get_price_for_symbol(_symbol: str) -> str:
        raise AssertionError("explicit limit price should avoid live ticker lookup")

    price = await manager.resolve_limit_sell_price(
        order={
            "symbol": "ETH/USDT",
            "limit_price": 2490.0,
            "current_price": 2500.0,
        },
        resolved_symbol="ETH/USDT",
        get_price_for_symbol=fake_get_price_for_symbol,
    )

    assert price == "2490.00"


class _BehaviorLimitExchange(_DummyExchange):
    def __init__(self) -> None:
        super().__init__()
        self.result_override: object = None
        self.create_error: Exception | None = None

    async def create_order(
        self,
        _symbol: str,
        _ordertype: str,
        _side: str,
        _amount: str,
        _price: str,
        _params: dict[str, object],
    ) -> dict[str, object]:
        if self.create_error is not None:
            raise self.create_error
        if self.result_override is not None:
            # Deliberately non-dict fixtures exercise the manager's
            # non-object result handling; the runtime value is untyped.
            return cast("dict[str, object]", self.result_override)
        return {"id": "limit-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "none",
        "non_dict",
        "no_id",
        "exchange_error",
        "network_error",
        "base_error",
        "value_error",
    ],
)
async def test_execute_limit_sell_direct_error_mapping(case: str) -> None:
    """Value: protects=direct base ``ExchangeLimitOrderManager.execute_limit_sell``
    in the consolidated ``orders`` module (unavailable client, missing-id
    evidence, and exchange/network/base error mapping); fails_when=a move
    drops a None guard, merges missing-id evidence incorrectly, or loses
    the indeterminate classification for network failures; why_new=the
    method was only reached through ``DcaLimitOrderManager`` placement
    with a missing-id fake; seam=fake exchange; no_claim=network behavior.
    """
    order: dict[str, object] = {
        "symbol": "ETH/USDT",
        "client_order_id": "mw-limit-x",
        "operation_id": "op-limit-x",
    }
    if case == "none":
        manager = BaseLimitOrderManager(_DummyLogger(), get_exchange=lambda: None)
        assert (
            await manager.execute_limit_sell(
                resolved_symbol="ETH/USDT",
                amount="1.0",
                limit_price="2500.00",
                order=order,
            )
            is None
        )
        return

    exchange = _BehaviorLimitExchange()
    manager = BaseLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)

    if case == "non_dict":
        exchange.result_override = ["not-a-dict"]
    elif case == "no_id":
        exchange.result_override = {"status": "open"}
    elif case == "exchange_error":
        exchange.create_error = ccxt.ExchangeError("exchange rejected")
    elif case == "network_error":
        exchange.create_error = ccxt.NetworkError("network down")
    elif case == "base_error":
        exchange.create_error = ccxt.BaseError("generic ccxt failure")
    elif case == "value_error":
        exchange.create_error = ValueError("bad price")

    if case in {"non_dict", "no_id"}:
        with pytest.raises(ExchangePostSubmissionFailure) as raised:
            await manager.execute_limit_sell(
                resolved_symbol="ETH/USDT",
                amount="1.0",
                limit_price="2500.00",
                order=order,
            )
        assert raised.value.action == "limit_sell"
        assert raised.value.order["symbol"] == "ETH/USDT"
    elif case == "network_error":
        with pytest.raises(ExchangeSubmissionIndeterminate) as raised:
            await manager.execute_limit_sell(
                resolved_symbol="ETH/USDT",
                amount="1.0",
                limit_price="2500.00",
                order=order,
            )
        assert raised.value.action == "limit_sell"
    else:
        assert (
            await manager.execute_limit_sell(
                resolved_symbol="ETH/USDT",
                amount="1.0",
                limit_price="2500.00",
                order=order,
            )
            is None
        )


@pytest.mark.asyncio
async def test_resolve_limit_sell_price_current_price_and_live_fallback() -> None:
    """Value: protects=direct base ``resolve_limit_sell_price`` fallbacks
    in the consolidated ``orders`` module (current_price, then live
    ticker, plus the unavailable-client error); fails_when=a move drops
    the current_price branch or the live-ticker fetch; why_new=only the
    explicit-limit-price branch was tested directly; seam=fake exchange
    and price callback; no_claim=live ticker source.
    """
    exchange = _DummyExchange()
    manager = BaseLimitOrderManager(_DummyLogger(), get_exchange=lambda: exchange)

    async def unexpected_price(_symbol: str) -> str:
        raise AssertionError("current_price should avoid live ticker lookup")

    assert (
        await manager.resolve_limit_sell_price(
            order={"symbol": "ETH/USDT", "current_price": 2500.0},
            resolved_symbol="ETH/USDT",
            get_price_for_symbol=unexpected_price,
        )
        == "2500.00"
    )

    async def live_price(_symbol: str) -> str:
        return "123.456"

    assert (
        await manager.resolve_limit_sell_price(
            order={"symbol": "ETH/USDT"},
            resolved_symbol="ETH/USDT",
            get_price_for_symbol=live_price,
        )
        == "123.46"
    )

    unavailable = BaseLimitOrderManager(_DummyLogger(), get_exchange=lambda: None)
    with pytest.raises(ValueError, match="not available"):
        await unavailable.resolve_limit_sell_price(
            order={"symbol": "ETH/USDT", "limit_price": 1.0},
            resolved_symbol="ETH/USDT",
            get_price_for_symbol=live_price,
        )
