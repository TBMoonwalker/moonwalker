"""Branch coverage for the manual-order lifecycle guards and recovery paths.

These tests protect the committed failure-mode behaviors of the DCA
manual-order increment: gate rejections before any exchange effect,
single-slot enforcement, compensation on unpersisted arms, terminal-fill
booking through the original placement intent, and the cancel state
machine (dedup, pending, not-confirmed, already-resolved).
"""

from __future__ import annotations

from typing import Any

import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.exchange_capabilities import ExchangeSubmissionIndeterminate
from service.lifecycle_snapshot import LifecycleSnapshotIdentity
from service.placement_intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
)
from service.placement_workflow import PlacementStart, PlacementStartStatus
from test_manual_orders import (
    _FakeManualExchange,
    _FakeManualTrades,
    _lifecycle,
)
from tortoise import Tortoise


class _BlockedDelisting:
    async def evaluate_buy(self, _symbol: str, _config: dict[str, Any]) -> Any:
        class _Decision:
            allowed = False
            reason_code = "delisted"
            message = "delisted"
            source = "test"
            delist_at = None

        return _Decision()


class _FakeReconciler:
    def __init__(self, outcome: str = "completed") -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    async def reconcile_operation(
        self, operation_id: str, _config: dict[str, Any]
    ) -> str:
        self.calls.append(operation_id)
        return self.outcome


def _limit_order(symbol: str = "ETH/USDC") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "ordersize": 160.0,
        "limit_price": 80.0,
        "ordertype": "limit",
        "safetyorder": True,
        "baseorder": False,
        "manual_order": True,
        "side": "buy",
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_requires_an_open_trade() -> None:
    class _NoTrades(_FakeManualTrades):
        async def get_open_trades_by_symbol(self, symbol: str) -> list[dict[str, Any]]:
            return []

    lifecycle, exchange = _lifecycle(_NoTrades())  # type: ignore[arg-type]

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_honors_the_mission_pause_gate() -> None:
    class _PausedTrades(_FakeManualTrades):
        async def get_trades_for_orders(self, symbol: str) -> dict[str, Any]:
            return {
                **(await super().get_trades_for_orders(symbol)),
                "automation_paused": True,
            }

    lifecycle, exchange = _lifecycle(_PausedTrades())  # type: ignore[arg-type]

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_passes_the_delisting_gate() -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)
    lifecycle.delisting_protection = _BlockedDelisting()  # type: ignore[assignment]

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_aborts_when_the_tp_cancel_fails(monkeypatch) -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    async def _tp_cancel_fails(_symbol: str, _config: dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(lifecycle, "_cancel_tp_limit_order_locked", _tp_cancel_fails)

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_refuses_when_capital_budget_refuses(
    monkeypatch,
) -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    class _RefusedCheck:
        ok = False

        def to_precheck_result(self) -> dict[str, Any]:
            return {"reason": "capital_budget"}

    async def _refuse_lease(_order: dict[str, Any], _config: dict[str, Any]):
        from service.capital_budget import CapitalBudgetLease

        return CapitalBudgetLease(lifecycle.capital_budget, None), _RefusedCheck()

    monkeypatch.setattr(lifecycle.capital_budget, "acquire_order_lease", _refuse_lease)

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_surfaces_indeterminate_submission(monkeypatch) -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    async def _indeterminate(_order: dict[str, Any], _config: dict[str, Any]):
        raise ExchangeSubmissionIndeterminate(
            action="limit_buy", symbol="ETH/USDC", client_order_id=None
        )

    exchange.place_spot_limit_buy = _indeterminate  # type: ignore[method-assign]

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert trades.set_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_rejects_a_proven_rejection() -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    async def _rejected(_order: dict[str, Any], _config: dict[str, Any]):
        return None

    exchange.place_spot_limit_buy = _rejected  # type: ignore[method-assign]

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert trades.set_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_compensates_when_the_slot_cannot_persist() -> None:
    class _UnpersistableTrades(_FakeManualTrades):
        async def set_manual_limit_order(
            self,
            symbol: str,
            *,
            order_id: str,
            price: float,
            amount: float,
        ) -> bool:
            return False

    lifecycle, exchange = _lifecycle(_UnpersistableTrades())  # type: ignore[arg-type]

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.cancellations == [("ETH/USDC", "manual-limit-1")]


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_arm_reports_blocked_placement(monkeypatch) -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    class _BlockedWorkflow:
        intents = lifecycle.placement_intents

        async def begin(self, *_args: Any, **_kwargs: Any) -> PlacementStart:
            return PlacementStart(
                status=PlacementStartStatus.BLOCKED,
                operation_id="blocked-op",
                client_order_id=None,
                state="scope_unverified",
            )

    monkeypatch.setattr(lifecycle, "placement_workflow", _BlockedWorkflow())

    armed = await lifecycle.receive_manual_limit_order(_limit_order(), {})

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_tp_arm_is_skipped_while_a_manual_limit_is_armed() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)

    armed = await lifecycle.arm_tp_limit_order(
        {"symbol": "ETH/USDC", "total_amount": 2.0, "limit_price": 110.0},
        {},
    )

    assert armed is False
    assert exchange.placed_limit_buys == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_cancel_reports_when_nothing_is_armed() -> None:
    trades = _FakeManualTrades()
    lifecycle, _exchange = _lifecycle(trades)

    result = await lifecycle.cancel_manual_limit_order("ETH/USDC", {})

    assert result.status.value == "rejected"
    assert result.reason_code == "manual_limit_not_armed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_cancel_resolves_an_already_filled_order() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)
    exchange.fetch_status = {
        "id": "manual-limit-1",
        "status": "closed",
        "filled": 2.0,
        "amount": 2.0,
    }

    result = await lifecycle.cancel_manual_limit_order("ETH/USDC", {})

    assert result.status.value == "applied"
    assert result.reason_code == "manual_limit_already_resolved"
    assert exchange.cancellations == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_cancel_reports_indeterminate_when_unconfirmed() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, _exchange = _lifecycle(trades)

    class _UnclearingExchange(_FakeManualExchange):
        async def cancel_spot_order(
            self, symbol: str, order_id: str, _config: dict[str, Any]
        ) -> dict[str, Any] | None:
            self.cancellations.append((symbol, order_id))
            return None

    lifecycle.exchange = _UnclearingExchange()  # type: ignore[assignment]

    result = await lifecycle.cancel_manual_limit_order("ETH/USDC", {})

    assert result.status.value == "indeterminate"
    assert result.reason_code == "cancel_not_confirmed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_cancel_reports_pending_when_not_claimed(
    monkeypatch,
) -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, _exchange = _lifecycle(trades)

    class _PendingWorkflow:
        intents = lifecycle.placement_intents

        async def begin(self, *_args: Any, **_kwargs: Any) -> PlacementStart:
            return PlacementStart(
                status=PlacementStartStatus.BLOCKED,
                operation_id="pending-op",
                client_order_id=None,
                state="accepted",
            )

    monkeypatch.setattr(lifecycle, "placement_workflow", _PendingWorkflow())

    result = await lifecycle.cancel_manual_limit_order("ETH/USDC", {})

    assert result.status.value == "indeterminate"
    assert result.reason_code == "cancel_pending"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_cancel_rejects_a_stale_snapshot() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, _exchange = _lifecycle(trades)
    trade = await trades.get_trades_for_orders("ETH/USDC")
    stale = LifecycleSnapshotIdentity.from_trade({**trade, "execution_count": 99}, {})

    result = await lifecycle.cancel_manual_limit_order(
        "ETH/USDC", {}, expected_snapshot=stale
    )

    assert result.status.value == "stale"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_status_reports_derived_state() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, _exchange = _lifecycle(trades)

    status = await lifecycle.manual_limit_status("ETH/USDC", {"dry_run": True})

    assert status["armed"] is True
    assert status["environment"] == "demo"
    assert status["order_id"] == "manual-limit-1"
    assert status["price"] == 80.0
    assert status["amount"] == 2.0

    trades.armed = False
    trades.slot = None
    clear_status = await lifecycle.manual_limit_status("ETH/USDC", {})
    assert clear_status["armed"] is False
    assert clear_status["environment"] == "demo"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_reconcile_keeps_open_orders_armed() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)
    exchange.fetch_status = {
        "id": "manual-limit-1",
        "status": "open",
        "filled": 0.5,
        "amount": 2.0,
    }

    reconciled = await lifecycle.reconcile_manual_limit_order(
        await trades.get_trades_for_orders("ETH/USDC"), {}
    )

    assert reconciled is False
    assert trades.clear_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_manual_limit_reconcile_keeps_the_slot_when_booking_fails(
    tmp_path,
) -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)
    exchange.fetch_status = {
        "id": "manual-limit-1",
        "status": "closed",
        "filled": 2.0,
        "amount": 2.0,
    }

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'manual-branch.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        intents = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": True}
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
        await intents.transition(operation_id, PlacementIntentState.SUBMITTING)
        await intents.transition(
            operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="manual-limit-1",
            result={"id": "manual-limit-1", "status": "open"},
        )
        lifecycle.placement_intents = intents
        lifecycle.routing.placement_intents = intents
        lifecycle.reconciler_factory = lambda: _FakeReconciler(  # type: ignore[assignment]
            "quarantined"
        )

        reconciled = await lifecycle.reconcile_manual_limit_order(
            await trades.get_trades_for_orders("ETH/USDC"), config
        )

        assert reconciled is False
        assert trades.clear_calls == []
        stored = await intents.get(operation_id)
        assert stored is not None
        assert str(stored.state) == PlacementIntentState.FILLED.value
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_find_manual_limit_intent_distinguishes_resting_states(
    tmp_path,
) -> None:
    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'manual-find.sqlite'}",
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
        )
        operation_id = str(prepared.operation_id)

        trades = _FakeManualTrades(armed=True)
        lifecycle = DcaOrderLifecycle(trades=trades)  # type: ignore[arg-type]
        lifecycle.placement_intents = intents
        lifecycle.placement_workflow.intents = intents

        submitting = await lifecycle._find_manual_limit_intent("ETH/USDC")
        assert submitting is not None
        assert str(submitting.operation_id) == operation_id

        resting = await lifecycle._find_manual_limit_intent(
            "ETH/USDC", resting_only=True
        )
        assert resting is None

        await intents.transition(operation_id, PlacementIntentState.SUBMITTING)
        await intents.transition(
            operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="manual-limit-1",
        )
        resting = await lifecycle._find_manual_limit_intent(
            "ETH/USDC", resting_only=True
        )
        assert resting is not None
        assert str(resting.operation_id) == operation_id

        other = await lifecycle._find_manual_limit_intent("SOL/USDC")
        assert other is None
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_resolve_manual_limit_terminal_books_and_rejects(
    tmp_path,
) -> None:
    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'manual-resolve.sqlite'}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        intents = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": True}

        async def _create_accepted(operation_id: str) -> str:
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
                    "operation_id": operation_id,
                },
                config,
                action=PlacementAction.LIMIT_BUY,
                side="buy",
                order_type="limit",
                requested_quote=160.0,
                reserved_quote=160.0,
            )
            resolved = str(prepared.operation_id)
            await intents.transition(resolved, PlacementIntentState.SUBMITTING)
            await intents.transition(
                resolved,
                PlacementIntentState.ACCEPTED,
                exchange_order_id="manual-limit-1",
            )
            return resolved

        trades = _FakeManualTrades(armed=True)
        lifecycle = DcaOrderLifecycle(trades=trades)  # type: ignore[arg-type]
        lifecycle.placement_intents = intents
        lifecycle.placement_workflow.intents = intents
        reconciler = _FakeReconciler("completed")
        lifecycle.reconciler_factory = lambda: reconciler  # type: ignore[assignment]

        await _create_accepted("manual_buy-resolve-1")
        resolved = await lifecycle._resolve_manual_limit_terminal(
            "ETH/USDC",
            config,
            {"id": "manual-limit-1", "status": "closed", "filled": 2.0, "amount": 2.0},
        )
        assert resolved is True
        assert trades.clear_calls == ["ETH/USDC"]
        assert reconciler.calls
        stored = await intents.get("manual_buy-resolve-1")
        assert stored is not None
        assert (
            str(stored.state) == PlacementIntentState.COMPLETED.value
            or str(stored.state) == PlacementIntentState.FILLED.value
        )
        # Retire the first intent so the conflict check allows a new one.
        await intents.transition("manual_buy-resolve-1", PlacementIntentState.PERSISTED)
        await intents.transition("manual_buy-resolve-1", PlacementIntentState.COMPLETED)

        # A zero-fill cancel releases the reservation without booking.
        trades.armed = True
        trades.slot = {"order_id": "manual-limit-1", "price": 80.0, "amount": 2.0}
        await _create_accepted("manual_buy-resolve-2")
        resolved = await lifecycle._resolve_manual_limit_terminal(
            "ETH/USDC",
            config,
            {
                "id": "manual-limit-1",
                "status": "canceled",
                "filled": 0.0,
                "amount": 2.0,
            },
        )
        assert resolved is True
        stored = await intents.get("manual_buy-resolve-2")
        assert stored is not None
        assert str(stored.state) == PlacementIntentState.REJECTED.value
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_engine_cancel_helper_treats_unarmed_deals_as_clear() -> None:
    trades = _FakeManualTrades()
    lifecycle, exchange = _lifecycle(trades)

    assert await lifecycle._cancel_manual_limit_for_sell("ETH/USDC", {}) is True
    assert exchange.cancellations == []

    class _NoRowTrades(_FakeManualTrades):
        async def get_open_trades_by_symbol(self, symbol: str) -> list[dict[str, Any]]:
            return []

    lifecycle.trades = _NoRowTrades()  # type: ignore[assignment]
    assert await lifecycle._cancel_manual_limit_for_sell("ETH/USDC", {}) is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_buy_signal_result_rejects_an_invalid_order_type() -> None:
    trades = _FakeManualTrades()
    lifecycle, _exchange = _lifecycle(trades)

    result = await lifecycle.receive_buy_signal_result(
        "ETH/USDC", 100.0, {}, order_type="ioc"
    )

    assert result.status.value == "rejected"
    assert result.reason_code == "invalid_manual_order"


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_reconcile_manual_limit_ignores_a_missing_exchange_order() -> None:
    trades = _FakeManualTrades(armed=True)
    lifecycle, _exchange = _lifecycle(trades)

    reconciled = await lifecycle.reconcile_manual_limit_order(
        await trades.get_trades_for_orders("ETH/USDC"), {}
    )

    assert reconciled is False
    assert trades.clear_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_locked_stop_is_refused_while_a_manual_limit_is_armed() -> None:
    # Race proof: the entry rejection in receive_stop_signal_result is not
    # atomic with the close. A manual limit armed after the entry check but
    # before the mutation lock must make the locked stop refuse, so closing
    # can never delete the open-trade row that owns the armed slot and
    # orphan the resting order (no fill may land after close).
    trades = _FakeManualTrades(armed=True)
    lifecycle, exchange = _lifecycle(trades)

    stopped = await lifecycle.receive_stop_signal("ETH/USDC", {})

    assert stopped is False
    assert exchange.cancellations == []
    assert trades.clear_calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_stop_reports_typed_rejection_when_the_lock_guard_refuses(
    monkeypatch,
) -> None:
    # Result-mapping proof: when the under-lock guard refuses a stop that
    # raced with arming, the operator result must carry the typed
    # manual_limit_armed rejection (unblock action), not a generic refusal.
    trades = _FakeManualTrades()
    lifecycle, _exchange = _lifecycle(trades)

    async def _racing_stop(*_args: Any, **_kwargs: Any) -> bool:
        # The concurrent arm lands after the entry check, before the lock;
        # the under-lock guard then refuses the close.
        await trades.set_manual_limit_order(
            "ETH/USDC", order_id="manual-limit-1", price=80.0, amount=2.0
        )
        return False

    monkeypatch.setattr(lifecycle, "receive_stop_signal", _racing_stop)

    result = await lifecycle.receive_stop_signal_result("ETH/USDC", {})

    assert result.status.value == "rejected"
    assert result.reason_code == "manual_limit_armed"
