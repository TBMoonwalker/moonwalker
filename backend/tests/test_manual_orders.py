"""Manual-order lifecycle proofs (design: manual orders in both modes).

Covers the committed behaviors of the DCA manual-order increment:
ledger marking (D2), the three-state badge (D7), the shared deny gate
(R3-1), the single armed-slot rule, the operator sell/stop block,
the confirmed cancel path (AM-2), the startup-gate exclusion (D4),
and same-operation-ID retry deduplication (AM-4).
"""

from __future__ import annotations

from typing import Any

import model
import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.manual_orders import (
    ENVIRONMENT_DEMO,
    ENVIRONMENT_LIVE,
    ENVIRONMENT_SANDBOX,
    ManualOrderRequestError,
    evaluate_manual_order_deny_gate,
    parse_manual_order_type,
    resolve_environment_badge,
    validate_manual_order_request,
)
from service.order_persistence import _resolve_buy_execution_role
from service.placement_intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
)
from tortoise import Tortoise


class _FakeManualExchange:
    def __init__(self) -> None:
        self.placed_limit_buys: list[dict[str, Any]] = []
        self.cancellations: list[tuple[str, str]] = []
        self.closed = False
        self.fetch_status: dict[str, Any] | None = None
        self.cancel_status: dict[str, Any] | None = {
            "id": "manual-limit-1",
            "status": "canceled",
            "filled": 0.0,
            "amount": 2.0,
        }

    async def place_spot_limit_buy(
        self,
        order: dict[str, Any],
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        self.placed_limit_buys.append(order)
        return {
            "id": "manual-limit-1",
            "symbol": order["symbol"],
            "price": order.get("limit_price"),
            "amount": 2.0,
            "status": "open",
            "filled": 0.0,
        }

    async def fetch_spot_order(
        self,
        _symbol: str,
        _order_id: str,
        _config: dict[str, Any],
    ) -> dict[str, Any] | None:
        return dict(self.fetch_status) if self.fetch_status else None

    async def cancel_spot_order(
        self,
        symbol: str,
        order_id: str,
        _config: dict[str, Any],
    ) -> dict[str, Any] | None:
        self.cancellations.append((symbol, order_id))
        return dict(self.cancel_status) if self.cancel_status else None

    def get_last_buy_precheck_result(self) -> dict[str, Any] | None:
        return None

    async def close(self) -> None:
        self.closed = True


class _AllowedDelisting:
    async def evaluate_buy(self, _symbol: str, _config: dict[str, Any]) -> Any:
        class _Decision:
            allowed = True
            reason_code = None
            message = None
            source = None
            delist_at = None

        return _Decision()


class _FakeManualTrades:
    def __init__(self, *, armed: bool = False) -> None:
        self.armed = armed
        self.slot: dict[str, Any] | None = None
        if armed:
            self.slot = {"order_id": "manual-limit-1", "price": 80.0, "amount": 2.0}
        self.set_calls: list[dict[str, Any]] = []
        self.clear_calls: list[str] = []

    async def set_manual_limit_order(
        self,
        symbol: str,
        *,
        order_id: str,
        price: float,
        amount: float,
    ) -> bool:
        self.set_calls.append(
            {"symbol": symbol, "order_id": order_id, "price": price, "amount": amount}
        )
        self.armed = True
        self.slot = {"order_id": order_id, "price": price, "amount": amount}
        return True

    async def clear_manual_limit_order(self, symbol: str) -> bool:
        self.clear_calls.append(symbol)
        self.armed = False
        self.slot = None
        return True

    async def get_open_trades_by_symbol(self, symbol: str) -> list[dict[str, Any]]:
        if not self.armed:
            return [{"symbol": symbol}]
        return [
            {
                "symbol": symbol,
                "manual_limit_order_id": (self.slot or {}).get("order_id"),
                "manual_limit_order_price": (self.slot or {}).get("price"),
                "manual_limit_order_amount": (self.slot or {}).get("amount"),
            }
        ]

    async def get_trades_for_orders(self, symbol: str) -> dict[str, Any]:
        row = {
            "symbol": symbol,
            "direction": "long",
            "bot": "test",
            "current_price": 100.0,
            "total_cost": 200.0,
            "fee": 0.0,
            "total_amount": 2.0,
            "sellable_amount": 2.0,
            "safetyorders": [],
            "safetyorders_count": 0,
        }
        if self.armed:
            row["manual_limit_order_id"] = (self.slot or {}).get("order_id")
            row["manual_limit_order_price"] = (self.slot or {}).get("price")
            row["manual_limit_order_amount"] = (self.slot or {}).get("amount")
        return row

    async def invalidate_trade_caches(self) -> None:
        return None


def _lifecycle(
    trades: _FakeManualTrades,
) -> tuple[DcaOrderLifecycle, _FakeManualExchange]:
    exchange = _FakeManualExchange()
    lifecycle = DcaOrderLifecycle(trades=trades)  # type: ignore[arg-type]
    lifecycle.exchange = exchange  # type: ignore[assignment]
    lifecycle.delisting_protection = _AllowedDelisting()  # type: ignore[assignment]
    return lifecycle, exchange


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_rests_and_persists_the_single_slot() -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    result = await lifecycle.receive_buy_signal_result(
        "ETH/USDC",
        160.0,
        {},
        order_type="limit",
        limit_price=80.0,
    )

    assert exchange.placed_limit_buys, "the resting-limit primitive must be called"
    assert exchange.placed_limit_buys[0]["limit_price"] == 80.0
    assert trades.set_calls == [
        {
            "symbol": "ETH/USDC",
            "order_id": "manual-limit-1",
            "price": 80.0,
            "amount": 2.0,
        }
    ]
    # The armed outcome is not terminal: no filled receipt is claimed.
    assert result.status.value in {"applied", "indeterminate"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_second_manual_limit_is_rejected_while_one_is_armed() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)

    result = await lifecycle.receive_buy_signal_result(
        "ETH/USDC",
        160.0,
        {},
        order_type="limit",
        limit_price=80.0,
    )

    assert result.status.value == "rejected"
    assert result.reason_code == "manual_limit_armed"
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_operator_sell_and_stop_are_blocked_while_armed() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, _exchange = _lifecycle(trades)

    sell = await lifecycle.receive_sell_signal_result("ETH/USDC", {})
    assert sell.status.value == "rejected"
    assert sell.reason_code == "manual_limit_armed"

    stop = await lifecycle.receive_stop_signal_result("ETH/USDC", {})
    assert stop.status.value == "rejected"
    assert stop.reason_code == "manual_limit_armed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_confirmed_cancel_releases_the_reservation_and_clears_the_slot() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)

    result = await lifecycle.cancel_manual_limit_order("ETH/USDC", {})

    assert result.status.value == "applied"
    assert result.reason_code == "manual_limit_canceled"
    assert exchange.cancellations == [("ETH/USDC", "manual-limit-1")]
    assert trades.clear_calls == ["ETH/USDC"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_engine_cancel_failure_aborts_before_any_sell() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)
    exchange.cancel_status = None

    canceled = await lifecycle._cancel_manual_limit_for_sell("ETH/USDC", {})

    assert canceled is False
    assert exchange.cancellations == [("ETH/USDC", "manual-limit-1")]
    assert trades.clear_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_reconcile_books_a_terminal_fill_and_clears_the_slot() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)
    exchange.fetch_status = {
        "id": "manual-limit-1",
        "status": "closed",
        "filled": 2.0,
        "amount": 2.0,
    }

    reconciled = await lifecycle.reconcile_manual_limit_order(
        await trades.get_trades_for_orders("ETH/USDC"),
        {},
    )

    assert reconciled is True
    assert trades.clear_calls == ["ETH/USDC"]


def test_ledger_role_marks_real_manual_orders_apart_from_strategy_sos() -> None:
    assert (
        _resolve_buy_execution_role(
            {
                "baseorder": False,
                "safetyorder": True,
                "manual_order": True,
            }
        )
        == "manual_order"
    )
    assert (
        _resolve_buy_execution_role(
            {
                "baseorder": False,
                "safetyorder": True,
                "orderid": "manual-add-1",
            }
        )
        == "manual_buy"
    )
    assert (
        _resolve_buy_execution_role({"baseorder": False, "safetyorder": True})
        == "safety_order"
    )


def test_environment_badge_maps_dry_run_to_demo_not_read_only() -> None:
    assert resolve_environment_badge({"dry_run": True}) == ENVIRONMENT_DEMO
    assert resolve_environment_badge({"dry_run": False, "sandbox": True}) == (
        ENVIRONMENT_SANDBOX
    )
    assert resolve_environment_badge({"dry_run": False}) == ENVIRONMENT_LIVE


def test_manual_order_deny_gate_blocks_denied_symbols() -> None:
    blocked, reason = evaluate_manual_order_deny_gate(
        symbol="ETH/USDC",
        config={"pair_denylist": "ETH,SCAM"},
    )
    assert blocked is True
    assert reason == "pair_denied"

    allowed, _ = evaluate_manual_order_deny_gate(
        symbol="BTC/USDC",
        config={"pair_denylist": "ETH"},
    )
    assert allowed is False


def test_shared_manual_order_validation() -> None:
    assert parse_manual_order_type(None) == "market"
    assert parse_manual_order_type("LIMIT") == "limit"
    with pytest.raises(ManualOrderRequestError):
        parse_manual_order_type("ioc")

    quote, price = validate_manual_order_request(
        ordersize=160.0, order_type="limit", limit_price=80.0
    )
    assert (quote, price) == (160.0, 80.0)
    with pytest.raises(ManualOrderRequestError):
        validate_manual_order_request(ordersize=0, order_type="market")
    with pytest.raises(ManualOrderRequestError):
        validate_manual_order_request(
            ordersize=160.0, order_type="limit", limit_price=None
        )


@pytest.mark.asyncio
async def test_monitored_manual_limit_does_not_halt_the_startup_gate(
    tmp_path,
    monkeypatch,
) -> None:
    """D4: a reconcilable resting manual limit keeps the instance trading."""
    from service.exchange_capabilities import (
        ExchangeOrderLookupResult,
        ExchangeOrderLookupStatus,
    )
    from service.lifecycle_routing import LifecycleRoute, LifecycleRoutingDecision
    from service.placement_reconciliation import PlacementReconciler

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'manual-orders.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        config = {"exchange": "binance", "dry_run": True}
        intents = PlacementIntentService()
        prepared = await intents.prepare(
            {
                "symbol": "ETH/USDC",
                "side": "buy",
                "ordertype": "limit",
                "ordersize": 160.0,
                "limit_price": 80.0,
                "safetyorder": True,
                "baseorder": False,
                "manual_order": True,
            },
            config,
            action=PlacementAction.LIMIT_BUY,
            side="buy",
            order_type="limit",
            requested_quote=160.0,
            reserved_quote=160.0,
        )
        operation_id = str(prepared.operation_id)
        await intents.transition(
            operation_id,
            PlacementIntentState.SUBMITTING,
        )
        await intents.transition(
            operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="manual-limit-1",
            result={"id": "manual-limit-1", "status": "open"},
        )

        class _LookupExchange:
            async def lookup_spot_order(
                self,
                _symbol: str,
                _config: dict[str, Any],
                *,
                exchange_order_id: str | None = None,
                client_order_id: str | None = None,
            ) -> ExchangeOrderLookupResult:
                return ExchangeOrderLookupResult(
                    status=ExchangeOrderLookupStatus.FOUND,
                    order={
                        "id": exchange_order_id,
                        "symbol": "ETH/USDC",
                        "side": "buy",
                        "status": "open",
                        "filled": 0.0,
                        "amount": 2.0,
                    },
                    error_message=None,
                )

            async def close(self) -> None:
                return None

        async def _classic_route(_symbol: str) -> Any:
            return LifecycleRoutingDecision(LifecycleRoute.CLASSIC_DCA, "classic_dca")

        monkeypatch.setattr(
            "service.placement_reconciliation.load_lifecycle_route",
            _classic_route,
        )
        reconciler = PlacementReconciler(
            _LookupExchange(),  # type: ignore[arg-type]
            resume_placement=None,  # type: ignore[arg-type]
            intents=intents,
        )

        summary = await reconciler.reconcile(config)

        assert summary.ready is True
        stored = await intents.get(operation_id)
        assert stored is not None
        assert str(stored.state) == PlacementIntentState.ACCEPTED.value
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_same_operation_id_retry_never_duplicates_a_manual_buy(
    tmp_path,
    monkeypatch,
) -> None:
    """AM-4: a retry with the same operation ID returns the prior result."""
    from service.lifecycle_routing import LifecycleRoute, LifecycleRoutingDecision
    from service.order_mutation_result import OrderMutationStatus

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'manual-orders-retry.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        await model.OpenTrades.create(symbol="ETH/USDC", deal_id="deal-manual-1")
        await model.Trades.create(
            timestamp="1778000000000",
            ordersize=100,
            fee=0,
            precision=8,
            amount=1,
            amount_fee=0,
            price=100,
            symbol="ETH/USDC",
            orderid="buy",
            bot="test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            direction="long",
            side="buy",
        )

        config = {"exchange": "binance", "dry_run": True}
        intents = PlacementIntentService()
        operation_id = "manual_buy-retry-proof-1"
        prepared = await intents.prepare(
            {
                "symbol": "ETH/USDC",
                "side": "buy",
                "ordertype": "market",
                "ordersize": 100.0,
                "safetyorder": True,
                "baseorder": False,
                "manual_order": True,
                "so_percentage": 0.0,
                "operation_id": operation_id,
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=100.0,
        )
        assert str(prepared.operation_id) == operation_id
        await intents.transition(operation_id, PlacementIntentState.SUBMITTING)
        await intents.transition(
            operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="exchange-buy-1",
            result={"id": "exchange-buy-1", "status": "closed", "filled": 1.0},
        )

        trades = _FakeManualTrades()
        lifecycle = DcaOrderLifecycle(trades=trades)  # type: ignore[arg-type]
        lifecycle.exchange = _FakeManualExchange()  # type: ignore[assignment]
        lifecycle.delisting_protection = _AllowedDelisting()  # type: ignore[assignment]
        lifecycle.placement_intents = intents
        lifecycle.routing.placement_intents = intents

        async def _classic_route(_symbol: str) -> Any:
            return LifecycleRoutingDecision(LifecycleRoute.CLASSIC_DCA, "classic_dca")

        monkeypatch.setattr(
            "service.order_routing.load_lifecycle_route", _classic_route
        )

        dispatched: list[dict[str, Any]] = []

        async def _no_dispatch(order: dict[str, Any], _config: dict[str, Any]) -> bool:
            dispatched.append(order)
            return True

        monkeypatch.setattr(lifecycle, "receive_buy_order", _no_dispatch)

        result = await lifecycle.receive_buy_signal_result(
            "eth-usdc",
            100.0,
            config,
            operation_id=operation_id,
        )

        assert result.status is OrderMutationStatus.INDETERMINATE
        assert result.exchange_order_id == "exchange-buy-1"
        assert dispatched == [], "a retry must never resubmit the exchange order"
    finally:
        await Tortoise.close_connections()
