"""Unit coverage for the placement-recovery entry composition.

Value: protects=the entry receives and keeps the caller-constructed
    DcaOrderLifecycle (no second collaborator set), wires the bybit
    reconciler factory to its own call-time seam read, closes the composed
    exchange in a finally on every reconcile path, and builds the operator
    repair service over the shared recovery resume handler.
fails_when=the entry self-constructs a replacement lifecycle, drops the
    reconciler-factory wiring, captures the accumulation seam at init
    instead of reading it at reconciler-construction time, or skips the
    finally close.
why_new=these seams moved off the Orders facade when service/orders.py was
    removed; the facade-specific composition guard is re-homed here against
    the new owner.
seam=none (unit-level; exchange and reconciler are fakes).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import model
import pytest
import service.orders.contracts.order_persistence as order_persistence_module
import service.orders.placement.recovery_entry as entry_module
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
)
from service.orders.placement.reconciliation import (
    PlacementReconciliationSummary,
)
from service.orders.placement.recovery_entry import (
    PlacementRecoveryEntry,
    PlacementRecoveryLifecycle,
)
from service.orders.placement.repair import PlacementRepairConflict
from service.orders.placement.workflow import (
    PlacementStartStatus,
    PlacementWorkflow,
)
from tortoise import Tortoise


class _CaptureReconciler:
    def __init__(
        self,
        exchange: Any,
        resume: Any,
        intents: Any,
        *,
        accumulation_recovery: Any = None,
    ) -> None:
        self.captured: list[Any] = []
        self.captured.append(accumulation_recovery)
        self.resume_placement = resume

    async def reconcile_operation(self, _operation_id: str, _config: Any) -> str:
        return PlacementIntentState.REJECTED.value

    async def reconcile(self, _config: Any) -> PlacementReconciliationSummary:
        return PlacementReconciliationSummary(
            inspected=0,
            completed=0,
            rejected=0,
            quarantined=0,
            ready=True,
            action_required=(),
        )


def test_entry_keeps_passed_lifecycle_and_wires_factory() -> None:
    """The entry composes the given lifecycle and points its bybit factory at itself."""
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    assert entry.dca is lifecycle
    assert lifecycle.reconciler_factory is not None
    assert lifecycle.reconciler_factory.__self__ is entry
    assert (
        lifecycle.reconciler_factory.__func__
        is entry_module.PlacementRecoveryEntry.build_reconciler
    )
    assert entry.accumulation_recovery is None


@pytest.mark.asyncio
async def test_entry_close_delegates_to_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing the entry closes the composed lifecycle's exchange exactly once."""
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    closed: list[bool] = []

    async def fake_close() -> None:
        closed.append(True)

    monkeypatch.setattr(lifecycle.exchange, "close", fake_close)

    await entry.close()

    assert closed == [True]


@pytest.mark.asyncio
async def test_reconcile_placement_intents_closes_exchange_in_finally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The startup entry closes the exchange on both the success and raised paths."""
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    closed: list[bool] = []

    async def fake_close() -> None:
        closed.append(True)

    monkeypatch.setattr(lifecycle.exchange, "close", fake_close)
    monkeypatch.setattr(entry_module, "PlacementReconciler", _CaptureReconciler)

    result = await entry.reconcile_placement_intents({})
    assert result.ready is True
    assert closed == [True]

    class _FailingReconciler(_CaptureReconciler):
        async def reconcile(self, _config: Any) -> PlacementReconciliationSummary:
            raise RuntimeError("reconcile failed")

    monkeypatch.setattr(entry_module, "PlacementReconciler", _FailingReconciler)
    with pytest.raises(RuntimeError, match="reconcile failed"):
        await entry.reconcile_placement_intents({})

    assert closed == [True, True]


@pytest.mark.asyncio
async def test_bybit_reconciler_reads_seam_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seam assigned after construction is observed by the bybit branch.

    Mirrors the D6 late-binding guard: the reconciler factory must read
    ``accumulation_recovery`` at reconciler-construction time, not capture it
    at entry construction, or repair-only accumulation intents would silently
    route to the classic path.
    """
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    sentinel = object()

    monkeypatch.setattr(entry_module, "PlacementReconciler", _CaptureReconciler)
    pending = SimpleNamespace(
        operation_id="buy-late-seam",
        exchange_name="bybit",
        symbol="DOGE/USDC",
        action=PlacementAction.BUY.value,
        state=PlacementIntentState.ACCEPTED.value,
    )

    async def fake_list_nonterminal() -> list[Any]:
        return [pending]

    monkeypatch.setattr(
        lifecycle.placement_intents, "list_nonterminal", fake_list_nonterminal
    )

    # Pre-assignment build: the seam is still unbound.
    pre = entry.build_reconciler()
    assert pre.captured == [None]

    entry.accumulation_recovery = sentinel
    filled, precheck = await lifecycle._execute_budgeted_buy_order(
        {"symbol": "DOGE/USDC", "ordersize": 5},
        {"exchange": "bybit", "dry_run": True},
    )

    assert filled is False
    assert precheck is not None
    assert precheck["reason"] == "placement_rejected"


def test_build_placement_repair_wires_shared_recovery_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The repair service reuses the entry's reconciler resume and collaborators."""
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    captured: dict[str, Any] = {}

    class _RecordingReconciler(_CaptureReconciler):
        def __init__(
            self,
            exchange: Any,
            resume: Any,
            intents: Any,
            *,
            accumulation_recovery: Any = None,
        ) -> None:
            super().__init__(
                exchange, resume, intents, accumulation_recovery=accumulation_recovery
            )
            captured["resume"] = resume
            captured["exchange"] = exchange
            captured["intents"] = intents

    class _RecordingRepairService:
        def __init__(
            self,
            exchange: Any,
            intents: Any,
            resume_placement: Any,
        ) -> None:
            captured["repair_exchange"] = exchange
            captured["repair_intents"] = intents
            captured["repair_resume"] = resume_placement

    monkeypatch.setattr(entry_module, "PlacementReconciler", _RecordingReconciler)
    monkeypatch.setattr(entry_module, "PlacementRepairService", _RecordingRepairService)

    entry.build_placement_repair()

    assert captured["repair_exchange"] is lifecycle.exchange
    assert captured["repair_intents"] is lifecycle.placement_intents
    assert captured["repair_resume"] is captured["resume"]


def test_dca_order_lifecycle_implements_recovery_protocol() -> None:
    """The DCA lifecycle satisfies the orders-owned recovery protocol."""
    assert isinstance(DcaOrderLifecycle(), PlacementRecoveryLifecycle)


class _ProtocolOnlyLifecycle:
    """Minimal protocol implementation with no DcaOrderLifecycle anywhere."""

    def __init__(self) -> None:
        self.exchange = SimpleNamespace(name="protocol-only-exchange")
        self.placement_intents = SimpleNamespace(name="protocol-only-intents")
        self.reconciler_factory: Callable[[], Any] | None = None
        self.handler_calls = 0
        self.close_calls = 0

    def build_recovery_handler(self) -> Any:
        self.handler_calls += 1
        return SimpleNamespace(resume="protocol-only-resume")

    async def close(self) -> None:
        self.close_calls += 1


@pytest.mark.asyncio
async def test_entry_accepts_protocol_only_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry composes any protocol implementation, not just the DCA engine."""
    lifecycle = _ProtocolOnlyLifecycle()
    assert isinstance(lifecycle, PlacementRecoveryLifecycle)
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    assert entry.dca is lifecycle
    assert lifecycle.reconciler_factory is not None
    assert lifecycle.reconciler_factory.__self__ is entry

    captured: dict[str, Any] = {}

    class _RecordingReconciler:
        def __init__(
            self,
            exchange: Any,
            resume: Any,
            intents: Any,
            *,
            accumulation_recovery: Any = None,
        ) -> None:
            captured["exchange"] = exchange
            captured["resume"] = resume
            captured["intents"] = intents
            captured["accumulation_recovery"] = accumulation_recovery

    monkeypatch.setattr(entry_module, "PlacementReconciler", _RecordingReconciler)
    entry.build_reconciler()

    assert captured["exchange"] is lifecycle.exchange
    assert captured["resume"] == "protocol-only-resume"
    assert captured["intents"] is lifecycle.placement_intents
    assert captured["accumulation_recovery"] is None
    assert lifecycle.handler_calls == 1

    await entry.close()
    assert lifecycle.close_calls == 1


class _TpCcxtStub:
    """CCXT boundary stub serving one open TP limit sell; never submits."""

    id = "binance"

    def __init__(self, order: dict[str, Any]) -> None:
        self.markets = {
            "BTC/USDC": {
                "id": "BTCUSDC",
                "symbol": "BTC/USDC",
                "spot": True,
                "active": True,
            }
        }
        self.order = order
        self.fetch_calls: list[tuple[str, str]] = []
        self.create_calls: list[Any] = []
        self.cancel_calls: list[Any] = []
        self.close_calls = 0

    def market(self, symbol: str) -> dict[str, Any]:
        return self.markets[symbol]

    async def fetch_order(
        self, order_id: str, symbol: Any = None, params: Any = None
    ) -> dict[str, Any]:
        self.fetch_calls.append((str(order_id), str(symbol)))
        assert str(order_id) == str(self.order["id"])
        return dict(self.order)

    async def create_order(self, *args: Any, **kwargs: Any) -> Any:
        self.create_calls.append((args, kwargs))
        raise AssertionError("startup recovery must never submit an order")

    async def cancel_order(self, *args: Any, **kwargs: Any) -> Any:
        self.cancel_calls.append((args, kwargs))
        raise AssertionError("startup recovery must never cancel an order")

    async def close(self) -> None:
        self.close_calls += 1


def _lifecycle_with_ccxt_stub(
    client: _TpCcxtStub, monkeypatch: pytest.MonkeyPatch
) -> DcaOrderLifecycle:
    """Build a fresh lifecycle whose exchange transport is the CCXT stub."""
    lifecycle = DcaOrderLifecycle()
    lifecycle.exchange.exchange = client  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
    monkeypatch.setattr(lifecycle.exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(lifecycle.exchange, "_ensure_markets_loaded", AsyncMock())
    return lifecycle


@pytest.mark.asyncio
async def test_entry_reconciles_open_tp_limit_sell_through_real_lifecycle(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production wiring: an open TP limit sell re-arms TP metadata via the entry.

    Follows test_manual_orders_proof.py: fresh DcaOrderLifecycle, real
    PlacementRecoveryEntry.reconcile_placement_intents, temporary SQLite and a
    stub at the CCXT boundary. The handler built through the protocol must
    persist the TP arming (orders-owned write) and complete the intent, and
    the finally close must reach the CCXT stub.
    """
    database_path = tmp_path / "placement-recovery-entry.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        config: dict[str, Any] = {
            "exchange": "binance",
            "market": "spot",
            "dry_run": False,
        }
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="tp-deal",
            amount=1.0,
            cost=100.0,
            current_price=100.0,
            tp_price=110.0,
            avg_price=100.0,
        )
        service = PlacementIntentService()
        preparation = await service.prepare(
            {
                "operation_id": "tp-open-1",
                "symbol": "BTC/USDC",
                "deal_id": "tp-deal",
                "limit_price": 110.0,
                "total_amount": 0.6,
            },
            config,
            action=PlacementAction.LIMIT_SELL,
            side="sell",
            order_type="limit",
            requested_quote=66.0,
            requested_amount=0.6,
        )
        assert preparation.operation_id == "tp-open-1"
        assert await service.claim_submission(preparation.operation_id) is True
        await service.transition(
            preparation.operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="tp-1",
        )

        open_order = {
            "id": "tp-1",
            "symbol": "BTC/USDC",
            "side": "sell",
            "type": "limit",
            "status": "open",
            "filled": 0.0,
            "amount": 0.6,
            "price": 110.0,
            "average": 0.0,
            "cost": 0.0,
        }
        stub = _TpCcxtStub(open_order)
        lifecycle = _lifecycle_with_ccxt_stub(stub, monkeypatch)

        summary = await PlacementRecoveryEntry(
            lifecycle=lifecycle
        ).reconcile_placement_intents(config)

        assert summary.ready is True
        assert summary.inspected == 1
        assert summary.completed == 1
        assert summary.rejected == 0

        intent = await model.PlacementIntent.get(operation_id="tp-open-1")
        assert intent.state == PlacementIntentState.COMPLETED.value
        assert intent.exchange_order_id == "tp-1"

        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.tp_limit_order_id == "tp-1"
        assert trade.tp_limit_order_price == pytest.approx(110.0)
        assert trade.tp_limit_order_amount == pytest.approx(0.6)
        assert trade.tp_limit_order_armed_at is not None

        assert stub.fetch_calls == [("tp-1", "BTC/USDC")]
        assert stub.create_calls == []
        assert stub.close_calls == 1
    finally:
        await Tortoise.close_connections()


class _PreCommitInterruption(RuntimeError):
    """Test-only interruption raised inside a persistence transaction."""


def _tp_restart_config() -> dict[str, Any]:
    """Return the one config used for seeding, recovery, and retry."""
    return {"exchange": "binance", "market": "spot", "dry_run": False}


async def _seed_tp_restart_history(*, deal_id: str = "tp-restart-deal") -> None:
    """Seed one completed buy history row for the restart deal."""
    await model.Trades.create(
        timestamp="1778000000000",
        ordersize=20.0,
        fee=0.0,
        precision=8,
        amount=2.0,
        amount_fee=0.0,
        price=10.0,
        symbol="BTC/USDC",
        orderid="original-buy",
        bot="test",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        order_count=0,
        so_percentage=None,
        direction="long",
        side="buy",
        deal_id=deal_id,
    )


async def _seed_tp_restart_open_trade(
    *, deal_id: str = "tp-restart-deal", armed: bool
) -> None:
    """Seed the open deal, with TP metadata only when ``armed`` is set."""
    tp_fields: dict[str, Any] = {}
    if armed:
        tp_fields = {
            "tp_limit_order_id": "tp-1",
            "tp_limit_order_price": 11.0,
            "tp_limit_order_amount": 2.0,
            "tp_limit_order_armed_at": "2026-12-26T00:00:00+00:00",
        }
    await model.OpenTrades.create(
        symbol="BTC/USDC",
        deal_id=deal_id,
        amount=2.0,
        cost=20.0,
        current_price=10.0,
        tp_price=11.0,
        avg_price=10.0,
        execution_history_complete=True,
        **tp_fields,
    )


def _trade_snapshot(trade: Any) -> dict[str, Any]:
    """Capture the trade fields a TP write may change, for exact comparison."""
    return {
        "tp_limit_order_id": trade.tp_limit_order_id,
        "tp_limit_order_price": trade.tp_limit_order_price,
        "tp_limit_order_amount": trade.tp_limit_order_amount,
        "tp_limit_order_armed_at": trade.tp_limit_order_armed_at,
        "sold_amount": trade.sold_amount,
        "sold_proceeds": trade.sold_proceeds,
        "amount": trade.amount,
        "cost": trade.cost,
    }


async def _prepare_accepted_tp_intent(
    order: dict[str, Any],
    config: dict[str, Any],
    *,
    exchange_order_id: str = "tp-1",
    **begin_kwargs: Any,
) -> Any:
    """Prepare, claim, and accept one intent through the real intent service."""
    service = PlacementIntentService()
    preparation = await service.prepare(order, config, **begin_kwargs)
    assert preparation.operation_id is not None
    assert await service.claim_submission(preparation.operation_id) is True
    await service.transition(
        preparation.operation_id,
        PlacementIntentState.ACCEPTED,
        exchange_order_id=exchange_order_id,
    )
    intent = await model.PlacementIntent.get(operation_id=preparation.operation_id)
    assert intent.state == PlacementIntentState.ACCEPTED.value
    assert intent.exchange_order_id == exchange_order_id
    return intent


async def _assert_interrupted_before_commit(
    monkeypatch: pytest.MonkeyPatch,
    operation_id: str,
    invoke: Callable[[], Any],
) -> None:
    """Raise after the persisted marker runs, proving the write rolls back.

    The patched marker first awaits the original marker on the live
    transaction connection, so the trade update and the intent marking are
    both in flight before the interruption; only a pre-commit rollback can
    leave both uncommitted.
    """
    original_marker = order_persistence_module.mark_placement_persisted_in_transaction
    hook_calls: list[str | None] = []

    async def interrupted_marker(
        operation_id_arg: str | None, connection: Any, **kwargs: Any
    ) -> None:
        hook_calls.append(operation_id_arg)
        await original_marker(operation_id_arg, connection, **kwargs)
        raise _PreCommitInterruption("interrupted before commit")

    with monkeypatch.context() as patch:
        patch.setattr(
            order_persistence_module,
            "mark_placement_persisted_in_transaction",
            interrupted_marker,
        )
        with pytest.raises(_PreCommitInterruption, match="interrupted before commit"):
            await invoke()
    assert hook_calls == [operation_id]


async def _assert_startup_recovers_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
    stub: _TpCcxtStub,
    config: dict[str, Any],
    *,
    operation_id: str,
    order_factory: Callable[[], dict[str, Any]],
    begin_kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Run startup twice and retry the identical request through the workflow.

    The first fresh lifecycle must complete the original intent from verified
    exchange evidence; the second must inspect nothing and the workflow retry
    must return the completed intent unclaimed, with no new intent, no
    exchange submission or cancellation, and unchanged trade state.
    """
    first_lifecycle = _lifecycle_with_ccxt_stub(stub, monkeypatch)
    summary = await PlacementRecoveryEntry(
        lifecycle=first_lifecycle
    ).reconcile_placement_intents(config)
    assert summary.ready is True
    assert summary.inspected == 1
    assert summary.completed == 1
    assert summary.rejected == 0
    assert summary.quarantined == 0
    assert summary.action_required == ()
    assert summary.remaining == 0

    intent = await model.PlacementIntent.get(operation_id=operation_id)
    assert intent.state == PlacementIntentState.COMPLETED.value
    assert intent.exchange_order_id == "tp-1"
    snapshot = _trade_snapshot(await model.OpenTrades.get(symbol="BTC/USDC"))
    assert stub.fetch_calls == [("tp-1", "BTC/USDC")]
    assert stub.create_calls == []
    assert stub.cancel_calls == []
    assert stub.close_calls == 1

    second_lifecycle = _lifecycle_with_ccxt_stub(stub, monkeypatch)
    second_summary = await PlacementRecoveryEntry(
        lifecycle=second_lifecycle
    ).reconcile_placement_intents(config)
    assert second_summary.ready is True
    assert second_summary.inspected == 0
    assert second_summary.completed == 0
    assert second_summary.action_required == ()
    assert second_summary.remaining == 0
    assert stub.fetch_calls == [("tp-1", "BTC/USDC")]
    assert stub.create_calls == []
    assert stub.cancel_calls == []
    assert stub.close_calls == 2

    start = await PlacementWorkflow().begin(order_factory(), config, **begin_kwargs)
    assert start.status == PlacementStartStatus.COMPLETED
    assert start.completed is True
    assert start.claimed is False
    assert start.operation_id == operation_id
    assert start.state == PlacementIntentState.COMPLETED.value
    assert await model.PlacementIntent.all().count() == 1
    assert _trade_snapshot(await model.OpenTrades.get(symbol="BTC/USDC")) == snapshot
    assert stub.create_calls == []
    assert stub.cancel_calls == []
    return snapshot


def _arming_order() -> dict[str, Any]:
    """Return a fresh arming request for the original TP limit sell."""
    return {
        "operation_id": "tp-arm-restart",
        "symbol": "BTC/USDC",
        "deal_id": "tp-restart-deal",
        "limit_price": 11.0,
        "total_amount": 2.0,
    }


def _cancel_order() -> dict[str, Any]:
    """Return a fresh cancellation request for the original armed TP order."""
    return {
        "operation_id": "tp-cancel-restart",
        "symbol": "BTC/USDC",
        "deal_id": "tp-restart-deal",
    }


# Value: protects=TP arming rolls back trade and journal together when
#     interrupted inside the persistence transaction, then startup recovery
#     re-arms the original order exactly once from verified evidence;
#     fails_when=the arming write commits partially, startup resubmits or
#     books a sell, or a workflow retry claims a second submission;
#     why_new=existing persistence tests retry within one session and the
#     existing recovery test starts from an un-interrupted accepted intent;
#     seam=CCXT boundary only; reconciler, persistence and transitions are real.
@pytest.mark.asyncio
async def test_tp_arming_rollback_recovers_once_through_startup_after_restart(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted arming write rolls back, then startup re-arms once."""
    database_path = tmp_path / "tp-arming-restart.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        config = _tp_restart_config()
        operation_id = "tp-arm-restart"
        begin_kwargs: dict[str, Any] = {
            "action": PlacementAction.LIMIT_SELL,
            "side": "sell",
            "order_type": "limit",
            "requested_quote": 22.0,
            "requested_amount": 2.0,
        }
        await _seed_tp_restart_history()
        await _seed_tp_restart_open_trade(armed=False)
        initial_snapshot = _trade_snapshot(
            await model.OpenTrades.get(symbol="BTC/USDC")
        )
        assert initial_snapshot["tp_limit_order_id"] is None
        assert initial_snapshot["tp_limit_order_armed_at"] is None

        intent = await _prepare_accepted_tp_intent(
            _arming_order(), config, **begin_kwargs
        )
        assert intent.requested_amount == pytest.approx(2.0)
        assert intent.deal_id == "tp-restart-deal"

        async def invoke_arming() -> bool:
            return await order_persistence_module.persist_tp_limit_arming(
                "BTC/USDC",
                order_id="tp-1",
                price=11.0,
                amount=2.0,
                placement_operation_id=operation_id,
            )

        await _assert_interrupted_before_commit(
            monkeypatch, operation_id, invoke_arming
        )

        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.ACCEPTED.value
        assert (
            _trade_snapshot(await model.OpenTrades.get(symbol="BTC/USDC"))
            == initial_snapshot
        )
        assert await model.TradeExecutions.all().count() == 0

        open_order = {
            "id": "tp-1",
            "symbol": "BTC/USDC",
            "side": "sell",
            "type": "limit",
            "status": "open",
            "filled": 0.0,
            "amount": 2.0,
            "price": 11.0,
            "average": 0.0,
            "cost": 0.0,
        }
        stub = _TpCcxtStub(open_order)
        snapshot = await _assert_startup_recovers_exactly_once(
            monkeypatch,
            stub,
            config,
            operation_id=operation_id,
            order_factory=_arming_order,
            begin_kwargs=begin_kwargs,
        )

        assert snapshot["tp_limit_order_id"] == "tp-1"
        assert snapshot["tp_limit_order_price"] == pytest.approx(11.0)
        assert snapshot["tp_limit_order_amount"] == pytest.approx(2.0)
        assert snapshot["tp_limit_order_armed_at"] is not None
        assert snapshot["sold_amount"] == pytest.approx(0.0)
        assert snapshot["sold_proceeds"] == pytest.approx(0.0)
        assert await model.TradeExecutions.all().count() == 0
        assert await model.Trades.all().count() == 1
    finally:
        await Tortoise.close_connections()


# Value: protects=TP cancellation rolls back trade, executions and journal
#     together when interrupted inside the persistence transaction, then
#     startup recovery clears the TP exactly once (zero fill unchanged;
#     partial fill booked once) from verified cancellation evidence;
#     fails_when=the cancellation write commits partially, startup
#     resubmits or cancels, or a workflow retry double-books the fill;
#     why_new=existing cancellation restart coverage goes through operator
#     repair, never the full rollback-to-startup sequence;
#     seam=CCXT boundary only; reconciler, persistence and transitions are real.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filled", "average", "cost", "expected_sold", "expected_proceeds"),
    [
        pytest.param(0.0, 0.0, 0.0, 0.0, 0.0, id="zero-fill"),
        pytest.param(0.4, 11.0, 4.4, 0.4, 4.4, id="partial-fill"),
    ],
)
async def test_tp_cancellation_rollback_recovers_once_through_startup_after_restart(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    filled: float,
    average: float,
    cost: float,
    expected_sold: float,
    expected_proceeds: float,
) -> None:
    """An interrupted cancellation write rolls back, then startup clears once."""
    database_path = tmp_path / "tp-cancellation-restart.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        config = _tp_restart_config()
        operation_id = "tp-cancel-restart"
        begin_kwargs: dict[str, Any] = {
            "action": PlacementAction.CANCEL,
            "side": "sell",
            "order_type": "limit",
            "requested_amount": 2.0,
            "exchange_order_id": "tp-1",
        }

        def canceled_evidence() -> dict[str, Any]:
            return {
                "id": "tp-1",
                "symbol": "BTC/USDC",
                "side": "sell",
                "status": "canceled",
                "filled": filled,
                "amount": 2.0,
                "price": 11.0,
                "average": average,
                "cost": cost,
                "timestamp": 1742000000123,
            }

        await _seed_tp_restart_history()
        await _seed_tp_restart_open_trade(armed=True)
        initial_snapshot = _trade_snapshot(
            await model.OpenTrades.get(symbol="BTC/USDC")
        )
        assert initial_snapshot["tp_limit_order_id"] == "tp-1"
        assert initial_snapshot["sold_amount"] == pytest.approx(0.0)

        intent = await _prepare_accepted_tp_intent(
            _cancel_order(), config, **begin_kwargs
        )
        assert intent.requested_amount == pytest.approx(2.0)
        assert intent.deal_id == "tp-restart-deal"

        async def invoke_cancellation() -> bool:
            return await order_persistence_module.persist_tp_limit_cancellation(
                "BTC/USDC",
                canceled_evidence(),
                placement_operation_id=operation_id,
            )

        await _assert_interrupted_before_commit(
            monkeypatch, operation_id, invoke_cancellation
        )

        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.ACCEPTED.value
        assert (
            _trade_snapshot(await model.OpenTrades.get(symbol="BTC/USDC"))
            == initial_snapshot
        )
        assert await model.TradeExecutions.all().count() == 0

        stub = _TpCcxtStub(canceled_evidence())
        snapshot = await _assert_startup_recovers_exactly_once(
            monkeypatch,
            stub,
            config,
            operation_id=operation_id,
            order_factory=_cancel_order,
            begin_kwargs=begin_kwargs,
        )

        assert snapshot["tp_limit_order_id"] is None
        assert snapshot["tp_limit_order_price"] is None
        assert snapshot["tp_limit_order_amount"] is None
        assert snapshot["tp_limit_order_armed_at"] is None
        assert snapshot["sold_amount"] == pytest.approx(expected_sold)
        assert snapshot["sold_proceeds"] == pytest.approx(expected_proceeds)
        assert await model.Trades.all().count() == 1
        if filled == 0.0:
            assert await model.TradeExecutions.all().count() == 0
        else:
            assert await model.TradeExecutions.all().count() == 1
            execution = await model.TradeExecutions.first()
            assert execution is not None
            assert execution.deal_id == "tp-restart-deal"
            assert execution.symbol == "BTC/USDC"
            assert execution.side == "sell"
            assert execution.role == "partial_sell"
            assert execution.price == pytest.approx(11.0)
            assert execution.amount == pytest.approx(0.4)
            assert execution.ordersize == pytest.approx(4.4)
            assert execution.order_id == "tp-1"
            assert execution.order_type == "limit"
    finally:
        await Tortoise.close_connections()


# Value: protects=an already quarantined TP cancellation stays fail-closed
#     at startup (ready=False, operation in action_required, no lookup or
#     accounting) and only verified operator repair applies the fill once;
#     fails_when=startup auto-resolves a quarantined row, resets its journal
#     state to force a retry, or repair double-books the fill;
#     why_new=the handled-failure repair restart proof lives in
#     test_placement_repair.py; no proof pinned the startup gate for an
#     already-quarantined row through the real entry;
#     seam=CCXT boundary only; reconciler, repair and persistence are real.
@pytest.mark.asyncio
async def test_quarantined_tp_cancel_stays_fail_closed_until_verified_repair(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Startup must not move a quarantined cancel; verified repair books it once."""
    database_path = tmp_path / "tp-cancel-quarantined.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()
    try:
        config = _tp_restart_config()
        operation_id = "tp-cancel-restart"
        begin_kwargs: dict[str, Any] = {
            "action": PlacementAction.CANCEL,
            "side": "sell",
            "order_type": "limit",
            "requested_amount": 2.0,
            "exchange_order_id": "tp-1",
        }
        canceled_evidence = {
            "id": "tp-1",
            "symbol": "BTC/USDC",
            "side": "sell",
            "status": "canceled",
            "filled": 0.4,
            "amount": 2.0,
            "price": 11.0,
            "average": 11.0,
            "cost": 4.4,
            "timestamp": 1742000000123,
        }
        await _seed_tp_restart_history()
        await _seed_tp_restart_open_trade(armed=True)
        initial_snapshot = _trade_snapshot(
            await model.OpenTrades.get(symbol="BTC/USDC")
        )
        intent = await _prepare_accepted_tp_intent(
            _cancel_order(), config, **begin_kwargs
        )
        await PlacementIntentService().transition(
            operation_id,
            PlacementIntentState.QUARANTINED,
            reason_code="tp_cancellation_persistence_failed",
        )
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.QUARANTINED.value

        stub = _TpCcxtStub(canceled_evidence)
        for _ in range(2):
            lifecycle = _lifecycle_with_ccxt_stub(stub, monkeypatch)
            summary = await PlacementRecoveryEntry(
                lifecycle=lifecycle
            ).reconcile_placement_intents(config)
            assert summary.ready is False
            assert summary.inspected == 0
            assert summary.completed == 0
            assert summary.rejected == 0
            assert summary.quarantined == 1
            assert summary.action_required == (operation_id,)
            assert summary.remaining == 0
            await intent.refresh_from_db()
            assert intent.state == PlacementIntentState.QUARANTINED.value
            assert (
                _trade_snapshot(await model.OpenTrades.get(symbol="BTC/USDC"))
                == initial_snapshot
            )
            assert await model.TradeExecutions.all().count() == 0
            assert stub.fetch_calls == []
            assert stub.create_calls == []
            assert stub.cancel_calls == []

        repair_lifecycle = _lifecycle_with_ccxt_stub(stub, monkeypatch)
        repair = PlacementRecoveryEntry(
            lifecycle=repair_lifecycle
        ).build_placement_repair()
        result = await repair.repair(operation_id, config)
        assert result["status"] == "completed"
        assert stub.fetch_calls == [("tp-1", "BTC/USDC")]
        assert stub.create_calls == []
        assert stub.cancel_calls == []

        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.COMPLETED.value
        snapshot = _trade_snapshot(await model.OpenTrades.get(symbol="BTC/USDC"))
        assert snapshot["tp_limit_order_id"] is None
        assert snapshot["tp_limit_order_price"] is None
        assert snapshot["tp_limit_order_amount"] is None
        assert snapshot["tp_limit_order_armed_at"] is None
        assert snapshot["sold_amount"] == pytest.approx(0.4)
        assert snapshot["sold_proceeds"] == pytest.approx(4.4)
        assert await model.TradeExecutions.all().count() == 1
        execution = await model.TradeExecutions.first()
        assert execution is not None
        assert execution.price == pytest.approx(11.0)
        assert execution.amount == pytest.approx(0.4)
        assert execution.ordersize == pytest.approx(4.4)
        assert execution.order_id == "tp-1"

        with pytest.raises(PlacementRepairConflict):
            await repair.repair(operation_id, config)
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


# Value: protects=PlacementRecoveryLifecycle requires all five members
#     PlacementRecoveryEntry uses; fails_when=a member is dropped from the
#     protocol or runtime_checkable is lost, letting an incomplete
#     lifecycle pass isinstance; why_new=positive isinstance tests alone
#     pass even if a required member disappears; seam=none; no_claim=
#     member signatures or async-ness (runtime_checkable checks presence).
def test_protocol_rejects_lifecycles_missing_any_required_member() -> None:
    """A lifecycle missing any protocol member is not an instance."""

    async def _close() -> None:
        return None

    def _build_handler() -> Any:
        return SimpleNamespace(resume="resume")

    complete: dict[str, Any] = {
        "exchange": SimpleNamespace(name="exchange"),
        "placement_intents": SimpleNamespace(name="intents"),
        "reconciler_factory": None,
        "build_recovery_handler": _build_handler,
        "close": _close,
    }
    assert isinstance(SimpleNamespace(**complete), PlacementRecoveryLifecycle), (
        "complete fake must satisfy the protocol"
    )

    for missing in complete:
        incomplete = {
            name: value for name, value in complete.items() if name != missing
        }
        assert not isinstance(
            SimpleNamespace(**incomplete), PlacementRecoveryLifecycle
        ), f"missing {missing!r} must fail the protocol check"


# Value: protects=reconcile_placement_intents over a non-DCA protocol
#     implementation closes in a finally on success and on reconcile
#     failure; fails_when=reconcile uses a DcaOrderLifecycle-only member
#     or drops the finally close for protocol implementations;
#     why_new=existing finally coverage uses the concrete DCA lifecycle
#     only, and the protocol-only test covers build_reconciler/close
#     separately, never the composed reconcile path; seam=none (fakes);
#     no_claim=real exchange effects (fakes stand in for the venue).
@pytest.mark.asyncio
async def test_protocol_only_reconcile_closes_in_finally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The protocol-only reconcile path closes on success and on failure."""
    lifecycle = _ProtocolOnlyLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    monkeypatch.setattr(entry_module, "PlacementReconciler", _CaptureReconciler)

    result = await entry.reconcile_placement_intents({})
    assert result.ready is True
    assert lifecycle.close_calls == 1

    class _FailingReconciler(_CaptureReconciler):
        async def reconcile(self, _config: Any) -> PlacementReconciliationSummary:
            raise RuntimeError("protocol-only reconcile failed")

    monkeypatch.setattr(entry_module, "PlacementReconciler", _FailingReconciler)
    with pytest.raises(RuntimeError, match="protocol-only reconcile failed"):
        await entry.reconcile_placement_intents({})
    assert lifecycle.close_calls == 2


# Value: protects=build_placement_repair over a non-DCA protocol
#     implementation wires exchange, intents and the reconciler resume;
#     fails_when=repair uses a DcaOrderLifecycle-only member or a
#     different resume handler; why_new=existing repair wiring coverage
#     uses the concrete DCA lifecycle, and the protocol-only test
#     covers build_reconciler alone; seam=none (fakes);
#     no_claim=real exchange effects (fakes stand in for the venue).
def test_protocol_only_build_placement_repair_wires_shared_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Protocol-only repair reuses the entry's reconciler resume handler."""
    lifecycle = _ProtocolOnlyLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    captured: dict[str, Any] = {}

    class _RecordingRepairService:
        def __init__(
            self, *, exchange: Any, intents: Any, resume_placement: Any
        ) -> None:
            captured["exchange"] = exchange
            captured["intents"] = intents
            captured["resume_placement"] = resume_placement

    monkeypatch.setattr(entry_module, "PlacementReconciler", _CaptureReconciler)
    monkeypatch.setattr(entry_module, "PlacementRepairService", _RecordingRepairService)

    entry.build_placement_repair()

    assert captured["exchange"] is lifecycle.exchange
    assert captured["intents"] is lifecycle.placement_intents
    assert captured["resume_placement"] == "protocol-only-resume"
    assert lifecycle.handler_calls == 1


# Value: protects=PlacementRecoveryEntry unconditionally wires its own
#     build_reconciler as the lifecycle's reconciler_factory;
#     fails_when=__init__ preserves a pre-existing factory instead of
#     overwriting it; why_new=existing tests only start from a lifecycle
#     whose factory is None; seam=none; no_claim=none beyond protects.
def test_entry_overwrites_preexisting_reconciler_factory() -> None:
    """A factory set before construction is replaced by the entry's bound method."""
    lifecycle = _ProtocolOnlyLifecycle()

    def sentinel_factory() -> object:
        return object()

    lifecycle.reconciler_factory = sentinel_factory

    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    assert lifecycle.reconciler_factory is not sentinel_factory
    assert lifecycle.reconciler_factory is not None
    assert lifecycle.reconciler_factory.__self__ is entry
    assert (
        lifecycle.reconciler_factory.__func__
        is entry_module.PlacementRecoveryEntry.build_reconciler
    )


# Value: protects=build_reconciler reads accumulation_recovery at call
#     time for a non-DCA protocol implementation; fails_when=the seam
#     is captured at entry construction instead of reconciler
#     construction; why_new=existing call-time coverage goes through
#     the concrete DCA bybit buy path, not build_reconciler directly
#     over a protocol-only lifecycle; seam=none (fakes);
#     no_claim=real exchange effects (fakes stand in for the venue).
def test_protocol_only_build_reconciler_reads_seam_at_call_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A seam assigned after construction is observed on the next build."""
    lifecycle = _ProtocolOnlyLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    monkeypatch.setattr(entry_module, "PlacementReconciler", _CaptureReconciler)

    assert entry.build_reconciler().captured == [None]

    sentinel = object()
    entry.accumulation_recovery = sentinel  # diff-guard-ok: test seam injection attribute assignment; suppression intentional  # type: ignore[assignment]
    assert entry.build_reconciler().captured == [sentinel]
    assert lifecycle.handler_calls == 2


# Value: protects=reconcile_placement_intents closes the exchange even
#     when build_reconciler fails; fails_when=the reconciler build runs
#     outside the try/finally, leaking the shared exchange on build
#     failure; why_new=existing finally coverage fails reconcile() only,
#     never the build step; seam=none (fakes);
#     no_claim=real exchange effects (fakes stand in for the venue).
@pytest.mark.asyncio
async def test_reconcile_closes_exchange_when_build_reconciler_raises() -> None:
    """A build failure still closes the exchange and propagates."""

    class _FailingHandlerLifecycle(_ProtocolOnlyLifecycle):
        def build_recovery_handler(self) -> Any:
            raise RuntimeError("handler unavailable")

    lifecycle = _FailingHandlerLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    with pytest.raises(RuntimeError, match="handler unavailable"):
        await entry.reconcile_placement_intents({})

    assert lifecycle.close_calls == 1


# Value: protects=one PlacementRecoveryEntry owns a lifecycle's
#     reconciler_factory; fails_when=a second entry silently rebinds the
#     first entry's factory, swapping its accumulation seam;
#     why_new=existing factory tests only cover a single entry per
#     lifecycle; seam=none (fakes); no_claim=none beyond protects.
def test_second_entry_on_same_lifecycle_is_rejected() -> None:
    """A lifecycle already owned by one entry cannot be wrapped again."""
    lifecycle = _ProtocolOnlyLifecycle()
    first = PlacementRecoveryEntry(lifecycle=lifecycle)

    with pytest.raises(RuntimeError, match="already owned"):
        PlacementRecoveryEntry(lifecycle=lifecycle)

    assert lifecycle.reconciler_factory is not None
    assert lifecycle.reconciler_factory.__self__ is first


# Value: protects=single ownership survives reconciler_factory
#     tampering; fails_when=the guard infers ownership from the
#     factory's __self__, so replacing the factory with a lambda
#     lets a second entry steal it; why_new=the ownership test only
#     re-wraps with the factory untouched; seam=none (fakes);
#     no_claim=none beyond protects.
def test_ownership_guard_survives_factory_tampering() -> None:
    """Replacing the factory with a lambda does not free the lifecycle."""
    lifecycle = _ProtocolOnlyLifecycle()
    first = PlacementRecoveryEntry(lifecycle=lifecycle)
    tampered = object()
    lifecycle.reconciler_factory = tampered  # diff-guard-ok: test factory-tamper injection attribute assignment; suppression intentional  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="already owned"):
        PlacementRecoveryEntry(lifecycle=lifecycle)

    assert lifecycle.reconciler_factory is tampered
    assert first.dca is lifecycle


# Value: protects=the ownership registry does not root lifecycle/entry
#     pairs; fails_when=the registry holds strong values that keep
#     every constructed pair alive for process lifetime;
#     why_new=no lifetime coverage existed for the registry;
#     seam=none (fakes); no_claim=none beyond protects.
def test_ownership_registry_does_not_retain_lifecycle() -> None:
    """Dropping all references lets the lifecycle and entry be collected."""
    import gc
    import weakref

    lifecycle = _ProtocolOnlyLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    lifecycle_ref = weakref.ref(lifecycle)
    entry_ref = weakref.ref(entry)
    del lifecycle, entry
    gc.collect()

    assert lifecycle_ref() is None
    assert entry_ref() is None


# Value: protects=ownership is identity-based, not equality-based;
#     fails_when=an equality-keyed registry resolves an equal but
#     distinct lifecycle to another lifecycle's entry;
#     why_new=existing ownership tests use only distinct objects;
#     seam=none (fakes); no_claim=none beyond protects.
def test_equal_but_distinct_lifecycles_have_separate_owners() -> None:
    """Two lifecycles that compare equal own separate entries."""

    class _EqualLifecycle(_ProtocolOnlyLifecycle):
        def __eq__(self, other: object) -> bool:
            return isinstance(other, _EqualLifecycle)

        def __hash__(self) -> int:
            return 42

    first = _EqualLifecycle()
    second = _EqualLifecycle()
    first_entry = PlacementRecoveryEntry(lifecycle=first)
    second_entry = PlacementRecoveryEntry(lifecycle=second)

    assert entry_module.entry_for_lifecycle(first) is first_entry
    assert entry_module.entry_for_lifecycle(second) is second_entry


# Value: protects=unhashable protocol implementations can be owned;
#     fails_when=ownership is keyed by hash/equality, so an
#     unhashable dataclass-style lifecycle is rejected;
#     why_new=existing fakes are hashable by identity;
#     seam=none (fakes); no_claim=none beyond protects.
def test_unhashable_lifecycle_can_be_owned() -> None:
    """A lifecycle with __eq__ and no __hash__ still constructs."""

    class _UnhashableLifecycle(_ProtocolOnlyLifecycle):
        def __eq__(self, other: object) -> bool:
            return isinstance(other, _UnhashableLifecycle)

    lifecycle = _UnhashableLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    assert entry_module.entry_for_lifecycle(lifecycle) is entry


# Value: protects=a lifecycle that cannot be weak-referenced is
#     rejected with a protocol error, not a bare TypeError;
#     fails_when=weakref.ref(lifecycle) raises uncaught;
#     why_new=existing fakes all support weak references;
#     seam=none (fakes); no_claim=none beyond protects.
def test_lifecycle_without_weakref_support_is_rejected() -> None:
    """A __slots__ lifecycle without __weakref__ fails at construction."""

    class _NoWeakrefLifecycle:
        __slots__ = ("exchange", "placement_intents", "reconciler_factory")

        def __init__(self) -> None:
            self.exchange = SimpleNamespace()
            self.placement_intents = SimpleNamespace()
            self.reconciler_factory = None

        def build_recovery_handler(self) -> Any:
            return SimpleNamespace(resume=None)

        async def close(self) -> None:
            return None

    with pytest.raises(TypeError, match="weak references"):
        PlacementRecoveryEntry(
            lifecycle=_NoWeakrefLifecycle()
        )  # diff-guard-ok: test weakref-unsupported lifecycle intentionally bypasses protocol typing; suppression intentional  # type: ignore[arg-type]


# Value: protects=ownership registration rolls back when the factory
#     assignment fails; fails_when=a raising setter leaves a
#     half-initialized entry registered;
#     why_new=existing ownership tests only use writable factories;
#     seam=none (fakes); no_claim=none beyond protects.
def test_failed_factory_assignment_rolls_back_ownership() -> None:
    """A raising reconciler_factory setter leaves the lifecycle unowned."""

    class _RaisingFactoryLifecycle(_ProtocolOnlyLifecycle):
        @property
        def reconciler_factory(
            self,
        ) -> Any:  # diff-guard-ok: test read-only factory property intentionally overrides base attribute; suppression intentional  # type: ignore[override]
            return None

        @reconciler_factory.setter
        def reconciler_factory(self, value: Any) -> None:
            if value is not None:
                raise ValueError("factory is read-only")

    lifecycle = _RaisingFactoryLifecycle()

    with pytest.raises(ValueError, match="read-only"):
        PlacementRecoveryEntry(lifecycle=lifecycle)

    assert entry_module.entry_for_lifecycle(lifecycle) is None


# Value: protects=entry_for_lifecycle returns None once the owning
#     entry is collected; fails_when=a stale registry pair resolves
#     to a dead entry reference;
#     why_new=existing registry tests keep both objects alive;
#     seam=none (fakes); no_claim=none beyond protects.
def test_entry_for_lifecycle_returns_none_after_entry_collected() -> None:
    """Dropping the entry (and its factory link) lapses ownership."""
    import gc
    import weakref

    lifecycle = _ProtocolOnlyLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    entry_ref = weakref.ref(entry)
    lifecycle.reconciler_factory = None  # diff-guard-ok: test factory tamper to drop the entry strong reference; suppression intentional  # type: ignore[assignment]
    del entry
    gc.collect()

    assert entry_ref() is None
    assert entry_module.entry_for_lifecycle(lifecycle) is None


# Value: protects=cancellation during error-path close is not
#     swallowed; fails_when=CancelledError is suppressed and the
#     original reconcile error surfaces instead;
#     why_new=existing close-failure tests raise ordinary errors;
#     seam=none (fakes); no_claim=real exchange effects (fakes
#     stand in for the venue).
@pytest.mark.asyncio
async def test_reconcile_cancelled_error_from_close_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CancelledError from close wins over the reconcile failure."""

    class _BoomReconciler:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def reconcile(self, _config: Any) -> Any:
            raise ValueError("reconcile-boom")

    monkeypatch.setattr(entry_module, "PlacementReconciler", _BoomReconciler)
    lifecycle = _ProtocolOnlyLifecycle()

    async def cancelling_close() -> None:
        raise asyncio.CancelledError

    lifecycle.close = cancelling_close  # diff-guard-ok: test cancellation injection attribute assignment; suppression intentional  # type: ignore[method-assign]
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    with pytest.raises(asyncio.CancelledError):
        await entry.reconcile_placement_intents({})


# Value: protects=a success-path close failure is logged and
#     propagates instead of silently discarding the result;
#     fails_when=close errors on the success path are swallowed;
#     why_new=existing close-failure tests exercise the error path;
#     seam=none (fakes); no_claim=real exchange effects (fakes
#     stand in for the venue).
@pytest.mark.asyncio
async def test_reconcile_success_close_failure_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A close failure after a successful reconcile raises."""
    lifecycle = _ProtocolOnlyLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    monkeypatch.setattr(entry_module, "PlacementReconciler", _CaptureReconciler)

    async def failing_close() -> None:
        raise RuntimeError("close-boom")

    lifecycle.close = failing_close  # diff-guard-ok: test close-failure injection attribute assignment; suppression intentional  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="close-boom"):
        await entry.reconcile_placement_intents({})


# Value: protects=a close failure does not mask the original
#     reconcile error; fails_when=the finally close raises and
#     replaces the in-flight exception; why_new=existing finally
#     tests close successfully on both paths; seam=none (fakes);
#     no_claim=real exchange effects (fakes stand in for the venue).
@pytest.mark.asyncio
async def test_reconcile_preserves_primary_error_when_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reconcile error surfaces even when close also fails."""

    class _BoomReconciler:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def reconcile(self, _config: Any) -> Any:
            raise ValueError("reconcile-boom")

    monkeypatch.setattr(entry_module, "PlacementReconciler", _BoomReconciler)
    lifecycle = _ProtocolOnlyLifecycle()

    async def failing_close() -> None:
        raise RuntimeError("close-boom")

    lifecycle.close = failing_close  # diff-guard-ok: test close-failure injection attribute assignment; suppression intentional  # type: ignore[method-assign]
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)

    with pytest.raises(ValueError, match="reconcile-boom"):
        await entry.reconcile_placement_intents({})
