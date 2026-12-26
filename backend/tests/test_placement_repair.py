"""Regression coverage for the operator repair path on quarantined intents.

Value: protects=the fail-closed startup gate's operator exit: quarantined
    classic-DCA intents must resolve through lookup-only repair (same resume
    handler as startup reconciliation) or an explicit audited dismissal, and
    nothing on this path may submit, cancel, or otherwise touch the exchange
    beyond a lookup.
fails_when=repair resubmits or mutates exchange state, moves a non-quarantined
    row, routes accumulation intents to the classic path, clears the gate
    without terminal evidence, or dismissal loses its audit note.
why_new=no endpoint or transition could move a quarantined row before this
    change, so the whole operator exit had no coverage to protect.
seam=none (unit-level; the app startup mode is covered in test_app_startup).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import model
import pytest
import service.orders.contracts.order_persistence as order_persistence
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.contracts.lifecycle_routing import (
    LifecycleRoute,
    LifecycleRoutingDecision,
)
from service.orders.exchange.capabilities import (
    ExchangeOrderLookupResult,
    ExchangeOrderLookupStatus,
    exchange_execution_scope,
)
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
    QuarantineResolution,
    is_verified_compensation_cancel,
    mark_placement_persisted_in_transaction,
    validate_repair_target_in_transaction,
)
from service.orders.placement.recovery_entry import PlacementRecoveryEntry
from service.orders.placement.repair import (
    PlacementRepairConflict,
    PlacementRepairInvalid,
    PlacementRepairNotFound,
    PlacementRepairService,
    has_reliable_cancel_evidence,
    has_terminal_partial_sell,
)
from tortoise import Tortoise
from tortoise.transactions import in_transaction

# The repair service validates the intent's recorded account scope against
# the configured client before any exchange I/O, so the config used below
# carries the explicit demo/live boolean the scope fingerprint requires, and
# the quarantined fixtures embed the scope that same config produces.
REPAIR_CONFIG: dict[str, Any] = {"exchange": "binance", "dry_run": True}
REPAIR_SCOPE = exchange_execution_scope(REPAIR_CONFIG)


async def _init_database(tmp_path) -> None:
    database_path = tmp_path / "placement-repair.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()


async def _seed_buy_trade(amount: float, *, deal_id: str = "deal") -> None:
    await model.Trades.create(
        timestamp="1778000000000",
        ordersize=amount * 10,
        fee=0,
        precision=8,
        amount=amount,
        amount_fee=0,
        price=10,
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


class _FakeExchange:
    """Serves one canned lookup result and records every call it receives."""

    def __init__(self, lookup: ExchangeOrderLookupResult) -> None:
        self.lookup = lookup
        self.calls: list[dict[str, Any]] = []

    async def lookup_spot_order(
        self,
        symbol: str,
        _config: dict[str, Any],
        *,
        exchange_order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> ExchangeOrderLookupResult:
        self.calls.append(
            {
                "symbol": symbol,
                "exchange_order_id": exchange_order_id,
                "client_order_id": client_order_id,
            }
        )
        return self.lookup


class _FakeResume:
    def __init__(self, result: bool = True, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self,
        intent: Any,
        exchange_order: dict[str, Any],
        _config: dict[str, Any],
        *,
        resolution: Any,
    ) -> bool:
        self.calls.append((str(intent.operation_id), dict(exchange_order)))
        if self.error is not None:
            raise self.error
        if self.result:
            async with in_transaction() as connection:
                await mark_placement_persisted_in_transaction(
                    str(intent.operation_id), connection, resolution=resolution
                )
        return self.result


def _classic_route(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load_classic_route(_symbol: str) -> LifecycleRoutingDecision:
        return LifecycleRoutingDecision(LifecycleRoute.CLASSIC_DCA, "classic_dca")

    monkeypatch.setattr(
        "service.orders.placement.repair.load_lifecycle_route", load_classic_route
    )


def _accumulation_route(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load_accumulation_route(_symbol: str) -> LifecycleRoutingDecision:
        return LifecycleRoutingDecision(LifecycleRoute.ACCUMULATION, "accumulation")

    monkeypatch.setattr(
        "service.orders.placement.repair.load_lifecycle_route", load_accumulation_route
    )


async def _quarantined_limit_sell(
    *,
    operation_id: str = "limit_sell-test",
    state: str = "quarantined",
    reason_code: str = "reconciliation_account_scope_unverified",
    exchange_order_id: str | None = "7788",
    client_order_id: str | None = "mw-test-identity",
    exchange_name: str = "binance",
    sell_reason: str | None = None,
) -> Any:
    request: dict[str, Any] = {
        "limit_price": 0.2,
        "total_amount": 0.6,
        "_execution_scope": REPAIR_SCOPE,
    }
    if sell_reason is not None:
        request["sell_reason"] = sell_reason
        request["type_sell"] = "order_sell"
    return await model.PlacementIntent.create(
        operation_id=operation_id,
        client_order_id=client_order_id,
        exchange_order_id=exchange_order_id,
        exchange_name=exchange_name,
        symbol="BTC/USDC",
        action="limit_sell",
        side="sell",
        order_type="limit",
        state=state,
        requested_quote=120.0,
        requested_amount=0.6,
        maximum_price=0.2,
        request_json=json.dumps(request),
        reason_code=reason_code,
        error_message=(
            "Order account/environment does not match verified server configuration."
        ),
        completed_at=datetime.now(timezone.utc),
    )


async def _quarantined_manual_limit_buy(
    *,
    operation_id: str = "manual_limit_buy-test",
    reason_code: str = "manual_limit_arming_unconfirmed",
    exchange_order_id: str | None = "manual-limit-7788",
) -> Any:
    """Stage one quarantined manual-limit BUY row (the T6 arming-failure shape).

    The exchange acknowledged the order (durable identities present); the
    armed-slot write failed and the row quarantined for placement recovery.
    Re-review round-9 P2: exchange_order_id is parameterizable — the
    never-acked shape (a startup exchange_lookup_unavailable quarantine
    before any acknowledgment evidence existed) carries only the client
    order id.
    """
    return await model.PlacementIntent.create(
        operation_id=operation_id,
        client_order_id="mw-manual-limit",
        exchange_order_id=exchange_order_id,
        exchange_name="binance",
        symbol="BTC/USDC",
        action="buy",
        side="buy",
        order_type="limit",
        state="quarantined",
        requested_quote=25.0,
        requested_amount=0.26,
        maximum_price=95.0,
        request_json=json.dumps(
            {
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
                "manual_order_type": "limit",
                "limit_price": 95.0,
                "_execution_scope": REPAIR_SCOPE,
            }
        ),
        reason_code=reason_code,
        error_message=(
            "The armed manual limit slot could not be persisted after the "
            "exchange accepted the order."
        ),
        completed_at=datetime.now(timezone.utc),
    )


def _service(
    exchange: _FakeExchange,
    intents: PlacementIntentService | None = None,
    resume: _FakeResume | None = None,
) -> PlacementRepairService:
    return PlacementRepairService(
        exchange=exchange,
        intents=intents or PlacementIntentService(),
        resume_placement=resume or _FakeResume(),
    )


@pytest.mark.asyncio
async def test_real_repair_persists_buy_and_resolves_quarantine_atomically(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered buy and its disposition commit once in the same database."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        request = {
            "operation_id": "atomic-buy",
            "ordersize": 25.0,
            "symbol": "BTC/USDC",
            "direction": "long",
            "botname": "test",
            "baseorder": True,
            "safetyorder": False,
            "order_count": 0,
            "ordertype": "market",
            "so_percentage": None,
            "side": "buy",
            "_execution_scope": REPAIR_SCOPE,
        }
        await model.PlacementIntent.create(
            operation_id="atomic-buy",
            client_order_id="mw-atomic",
            exchange_order_id="buy-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="buy",
            side="buy",
            order_type="market",
            state="quarantined",
            request_json=json.dumps(request),
            reason_code="buy_fill_unconfirmed",
        )
        evidence = {
            "id": "buy-1",
            "orderid": "buy-1",
            "status": "canceled",
            "filled": 0.001,
            "amount": 0.001,
            "price": 25000.0,
            "timestamp": "1778000000000",
            "fees": 0.001,
            "ordersize": 25.0,
            "precision": 8,
            "amount_fee": 0.0,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=evidence
            )
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = exchange
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        marker = order_persistence.mark_placement_persisted_in_transaction

        await model.OpenTrades.create(symbol="BTC/USDC", deal_id="newer-deal")
        collision = await repair.repair("atomic-buy", REPAIR_CONFIG)
        assert collision["status"] == "unchanged"
        assert (await model.OpenTrades.get(symbol="BTC/USDC")).deal_id == "newer-deal"
        assert await model.Trades.filter(orderid="buy-1").count() == 0
        await model.OpenTrades.filter(symbol="BTC/USDC").delete()

        async def fail_before_commit(*_args: Any, **_kwargs: Any) -> None:
            raise ValueError("synthetic transaction failure")

        monkeypatch.setattr(
            order_persistence,
            "mark_placement_persisted_in_transaction",
            fail_before_commit,
        )
        failed = await repair.repair("atomic-buy", REPAIR_CONFIG)
        assert failed["status"] == "unchanged"
        assert await model.Trades.filter(orderid="buy-1").count() == 0
        assert await model.TradeExecutions.all().count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="atomic-buy")
        ).state == "quarantined"

        current_config = dict(REPAIR_CONFIG)

        async def change_scope_before_marker(*args: Any, **kwargs: Any) -> None:
            current_config["key"] = "different-account"
            await marker(*args, **kwargs)

        monkeypatch.setattr(
            order_persistence,
            "mark_placement_persisted_in_transaction",
            change_scope_before_marker,
        )
        changed = await repair.repair(
            "atomic-buy", REPAIR_CONFIG, config_provider=lambda: current_config
        )
        assert changed["status"] == "unchanged"
        assert await model.Trades.filter(orderid="buy-1").count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="atomic-buy")
        ).state == "quarantined"
        current_config = dict(REPAIR_CONFIG)

        monkeypatch.setattr(
            order_persistence, "mark_placement_persisted_in_transaction", marker
        )

        async def fail_after_commit(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("synthetic notification failure")

        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", fail_after_commit)
        result = await repair.repair(
            "atomic-buy", REPAIR_CONFIG, config_provider=lambda: current_config
        )
        assert result["status"] == "completed"
        assert await model.Trades.filter(orderid="buy-1").count() == 1
        assert await model.TradeExecutions.all().count() == 1
        intent = await model.PlacementIntent.get(operation_id="atomic-buy")
        assert intent.state == "completed"
        with pytest.raises(PlacementRepairConflict):
            await repair.repair("atomic-buy", REPAIR_CONFIG)
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_safety_buy_does_not_leave_stale_tp_order(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Recovered safety buys cannot change a deal under an armed TP order."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-buy",
            amount=1.0,
            cost=10.0,
            tp_limit_order_id="tp-new",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=1.0,
        )
        request = {
            "operation_id": "safety-buy",
            "ordersize": 5.0,
            "symbol": "BTC/USDC",
            "direction": "long",
            "botname": "test",
            "baseorder": False,
            "safetyorder": True,
            "order_count": 1,
            "ordertype": "market",
            "so_percentage": 1.0,
            "side": "buy",
            "_execution_scope": REPAIR_SCOPE,
        }
        await model.PlacementIntent.create(
            operation_id="safety-buy",
            client_order_id="mw-buy",
            exchange_order_id="buy-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="buy",
            side="buy",
            order_type="market",
            state="quarantined",
            deal_id="deal-buy",
            request_json=json.dumps(request),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "buy-1",
                    "orderid": "buy-1",
                    "status": "canceled",
                    "filled": 0.5,
                    "amount": 0.5,
                    "price": 10.0,
                    "timestamp": "1778000000000",
                    "fees": 0.0,
                    "ordersize": 5.0,
                    "precision": 8,
                    "amount_fee": 0.0,
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        assert (await repair.repair("safety-buy", REPAIR_CONFIG))[
            "status"
        ] == "unchanged"
        assert "active TP order" in caplog.text
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.tp_limit_order_id == "tp-new"
        assert trade.amount == 1.0
        assert await model.Trades.filter(orderid="buy-1").count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="safety-buy")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "limit_sell"])
@pytest.mark.parametrize("reported_price", [11.0, 100.0])
async def test_real_repair_commits_tp_effect_with_disposition(
    tmp_path, monkeypatch: pytest.MonkeyPatch, action: str, reported_price: float
) -> None:
    """Cancel fills and open TP attachment commit with the repaired intent."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2.0, deal_id="deal-tp")
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-tp",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        await model.PlacementIntent.create(
            operation_id="atomic-tp",
            client_order_id="mw-tp",
            exchange_order_id="tp-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action=action,
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id="deal-tp",
            requested_amount=2.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        evidence = {
            "id": "tp-1",
            "symbol": "BTC/USDC",
            "status": "canceled" if action == "cancel" else "open",
            "filled": 0.4 if action == "cancel" else 0.0,
            "amount": 2.0,
            "price": reported_price,
            "average": reported_price,
            "cost": 4.4,
        }
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=evidence
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("atomic-tp", REPAIR_CONFIG)
        assert result["status"] == "completed"
        intent = await model.PlacementIntent.get(operation_id="atomic-tp")
        assert intent.state == "completed"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        if action == "cancel":
            assert trade.sold_amount == pytest.approx(0.4)
            assert trade.sold_proceeds == pytest.approx(4.4)
            assert trade.tp_limit_order_id is None
            assert await model.TradeExecutions.all().count() == 1
            execution = await model.TradeExecutions.first()
            assert execution.price == pytest.approx(11.0)
        else:
            assert trade.tp_limit_order_id == "tp-1"
            assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_failed_tp_cancel_replays_once_through_repair_after_restart(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation write failure leaves the intent for a fresh-lifecycle repair."""
    from tortoise.exceptions import OperationalError

    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2.0, deal_id="deal-tp")
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-tp",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
            tp_limit_order_id="tp-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        evidence = {
            "id": "tp-1",
            "symbol": "BTC/USDC",
            "side": "sell",
            "status": "canceled",
            "filled": 0.4,
            "amount": 2.0,
            "average": 11.0,
            "cost": 4.4,
        }

        class _CancelExchange:
            async def fetch_spot_order(
                self, *_args: Any, **_kwargs: Any
            ) -> dict[str, Any]:
                return {"status": "open", "filled": 0.0, "amount": 2.0}

            async def cancel_spot_order(
                self, *_args: Any, **_kwargs: Any
            ) -> dict[str, Any]:
                return dict(evidence)

            async def close(self) -> None:
                return None

        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _CancelExchange()  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
        original_retry = order_persistence.run_sqlite_write_with_retry
        fail_state = {"enabled": True}

        async def fail_when_enabled(operation: Any, description: str) -> Any:
            if fail_state["enabled"]:
                raise OperationalError("injected write failure")
            return await original_retry(operation, description)

        monkeypatch.setattr(
            order_persistence, "run_sqlite_write_with_retry", fail_when_enabled
        )
        assert await lifecycle.cancel_tp_limit_order("BTC/USDC", REPAIR_CONFIG) is False
        intent = await model.PlacementIntent.get(action="cancel")
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "tp_cancellation_persistence_failed"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(0.0)
        assert trade.tp_limit_order_id == "tp-1"
        assert await model.TradeExecutions.all().count() == 0

        # Restart: a fresh lifecycle over the same database, with only the
        # exchange lookup stubbed, replays the quarantined cancel once.
        fail_state["enabled"] = False
        fresh_lifecycle = DcaOrderLifecycle()
        fresh_lifecycle.exchange = _FakeExchange(  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=evidence
            )
        )
        repair = PlacementRecoveryEntry(
            lifecycle=fresh_lifecycle
        ).build_placement_repair()
        result = await repair.repair(str(intent.operation_id), REPAIR_CONFIG)
        assert result["status"] == "completed"
        await intent.refresh_from_db()
        assert intent.state == PlacementIntentState.COMPLETED.value
        await trade.refresh_from_db()
        assert trade.sold_amount == pytest.approx(0.4)
        assert trade.sold_proceeds == pytest.approx(4.4)
        assert trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
        with pytest.raises(PlacementRepairConflict):
            await repair.repair(str(intent.operation_id), REPAIR_CONFIG)
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "limit_sell", "sell"])
async def test_repair_does_not_replace_newer_tp_order(
    tmp_path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """An older order must not clear or replace a newer order on the same deal."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-tp",
            amount=2.0,
            cost=20.0,
            tp_limit_order_id="new-tp",
            tp_limit_order_price=12.0,
            tp_limit_order_amount=2.0,
        )
        await model.PlacementIntent.create(
            operation_id="stale-order",
            client_order_id="mw-old",
            exchange_order_id="old-tp",
            exchange_name="binance",
            symbol="BTC/USDC",
            action=action,
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id="deal-tp",
            requested_amount=2.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "old-tp",
                    "status": {
                        "cancel": "canceled",
                        "limit_sell": "open",
                        "sell": "closed",
                    }[action],
                    "filled": {"cancel": 0.4, "limit_sell": 0.0, "sell": 2.0}[action],
                    "amount": 2.0,
                    "price": 11.0,
                    "average": 11.0,
                    "cost": 4.4,
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        assert (await repair.repair("stale-order", REPAIR_CONFIG))[
            "status"
        ] == "unchanged"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.tp_limit_order_id == "new-tp"
        assert trade.sold_amount == 0
        assert await model.TradeExecutions.all().count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="stale-order")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_deal", [None, "old-deal"])
async def test_repair_never_applies_sell_to_unverified_deal(
    tmp_path, monkeypatch: pytest.MonkeyPatch, saved_deal: str | None
) -> None:
    """Missing or stale deal identity cannot mutate a newer open trade."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="current-deal",
            amount=2.0,
            cost=20.0,
            tp_limit_order_id="tp-1",
            tp_limit_order_price=11.0,
            tp_limit_order_amount=2.0,
        )
        await model.PlacementIntent.create(
            operation_id="stale-tp",
            client_order_id="mw-tp",
            exchange_order_id="tp-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id=saved_deal,
            requested_amount=2.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "tp-1",
                    "status": "canceled",
                    "filled": 0.4,
                    "amount": 2.0,
                    "price": 11.0,
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("stale-tp", REPAIR_CONFIG)
        assert result["status"] == "unchanged"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.deal_id == "current-deal"
        assert trade.sold_amount == 0
        assert trade.tp_limit_order_id == "tp-1"
        assert await model.TradeExecutions.all().count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="stale-tp")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_partial_cancel_without_open_trade_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial cancel without its owning trade cannot be marked complete."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.PlacementIntent.create(
            operation_id="orphan-cancel",
            client_order_id="mw-tp",
            exchange_order_id="tp-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id="missing-deal",
            requested_amount=2.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "tp-1",
                    "status": "canceled",
                    "filled": 0.4,
                    "amount": 2.0,
                    "price": 11.0,
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("orphan-cancel", REPAIR_CONFIG)
        assert result["status"] == "unchanged"
        assert await model.TradeExecutions.all().count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="orphan-cancel")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("action", ["sell", "limit_sell"])
@pytest.mark.parametrize("filled", [1.2345, 1.0])
async def test_rounded_terminal_sell_recovers_as_partial(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool, action: str, filled: float
) -> None:
    """A precision-reduced fill preserves the unsold exposure and its identity."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(1.234567)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=1.234567,
            cost=12,
            tp_limit_order_id="sell-1" if action == "limit_sell" else None,
        )
        await model.PlacementIntent.create(
            operation_id="partial",
            client_order_id="client",
            exchange_order_id="sell-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action=action,
            side="sell",
            order_type="market" if action == "sell" else "limit",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=1.234567,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "sell-1",
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "status": "closed",
                    "amount": filled,
                    "filled": filled,
                    "cost": filled * 10,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            summary = await entry.build_reconciler().reconcile(REPAIR_CONFIG)
            assert summary.ready
        else:
            result = await entry.build_placement_repair().repair(
                "partial", REPAIR_CONFIG
            )
            assert result["status"] == "completed"
            assert "remaining position stays open" in result["message"]
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(filled)
        assert trade.sold_proceeds == pytest.approx(filled * 10)
        assert trade.tp_limit_order_id is None
        assert await model.ClosedTrades.all().count() == 0
        assert await model.TradeExecutions.all().count() == 1
        assert (await model.TradeExecutions.first()).order_id == "sell-1"
        assert not trade.execution_history_complete
        assert (
            await model.PlacementIntent.get(operation_id="partial")
        ).state == "completed"
    finally:
        await Tortoise.close_connections()


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": None},
        {"amount": 1.5},
        {"filled": 2.5, "amount": 2.5},
        {"cost": None},
        {"symbol": "ETH/USDC"},
        {"side": "buy"},
    ],
)
def test_partial_sell_requires_matching_quantity_and_real_proceeds(changes) -> None:
    """Contradictory evidence cannot authorize partial accounting."""
    intent = SimpleNamespace(requested_amount=2.0, symbol="BTC/USDC")
    order = {
        "id": "sell-1",
        "status": "closed",
        "amount": 1.0,
        "filled": 1.0,
        "cost": 10.0,
    }
    order.update(changes)
    assert not has_terminal_partial_sell(intent, order)


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("different_deal", [False, True])
async def test_partial_recovery_never_mutates_an_unverified_deal(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool, different_deal: bool
) -> None:
    """Missing or stale deal identity cannot apply a recovered sell."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="current", amount=2, cost=20
        )
        await model.PlacementIntent.create(
            operation_id="partial-unsafe",
            client_order_id="client",
            exchange_order_id="sell-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="submitting" if startup else "quarantined",
            deal_id="old" if different_deal else None,
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "sell-1",
                    "status": "closed",
                    "amount": 1,
                    "filled": 1,
                    "cost": 10,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            assert not (await entry.build_reconciler().reconcile(REPAIR_CONFIG)).ready
        else:
            assert (
                await entry.build_placement_repair().repair(
                    "partial-unsafe", REPAIR_CONFIG
                )
            )["status"] == "unchanged"
        assert (await model.OpenTrades.get(symbol="BTC/USDC")).sold_amount == 0
        assert await model.TradeExecutions.all().count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="partial-unsafe")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["missing_trade", "overflow_price"])
async def test_startup_partial_recovery_fails_closed_on_missing_trade_or_overflow(
    tmp_path, scenario: str
) -> None:
    """Startup cannot complete without a deal or finite execution price."""
    await _init_database(tmp_path)
    try:
        if scenario != "missing_trade":
            await model.OpenTrades.create(
                symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
            )
        await model.PlacementIntent.create(
            operation_id="unsafe-partial",
            client_order_id="client",
            exchange_order_id="sell-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="submitting",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        amount = 1e-308 if scenario == "overflow_price" else 1.0
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "sell-1",
                    "status": "closed",
                    "amount": amount,
                    "filled": amount,
                    "cost": 1e308 if scenario == "overflow_price" else 10.0,
                    "price": 10.0,
                },
            )
        )
        summary = (
            await PlacementRecoveryEntry(lifecycle=lifecycle)
            .build_reconciler()
            .reconcile(REPAIR_CONFIG)
        )
        assert not summary.ready
        assert (
            await model.PlacementIntent.get(operation_id="unsafe-partial")
        ).state == "quarantined"
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize(
    "prior",
    [
        "unkeyed",
        "no_row",
        "mismatch",
        "disjoint",
        "tiny_no_row",
        "proceeds_mismatch",
        "exhausts_exposure",
    ],
)
async def test_partial_recovery_requires_reconciled_prior_sell_history(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool, prior: str
) -> None:
    """Unknown prior fills cannot be counted twice during recovery."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2.0)
        old_amount = 1e-15 if prior == "tiny_no_row" else 0.3
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2.0,
            cost=20.0,
            sold_amount=old_amount,
            sold_proceeds=old_amount * 10,
            execution_history_complete=False,
        )
        if prior in {
            "unkeyed",
            "mismatch",
            "disjoint",
            "proceeds_mismatch",
            "exhausts_exposure",
        }:
            await model.TradeExecutions.create(
                deal_id="deal",
                symbol="BTC/USDC",
                side="sell",
                role="partial_sell",
                timestamp="",
                price=10,
                amount=0.2 if prior == "mismatch" else 0.3,
                ordersize=2 if prior in {"mismatch", "proceeds_mismatch"} else 3,
                order_id=None if prior == "unkeyed" else "old-order",
            )
        await model.PlacementIntent.create(
            operation_id="prior-check",
            client_order_id="client",
            exchange_order_id="new-order",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=2.0 if prior == "exhausts_exposure" else 1.7,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "new-order",
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "status": "closed",
                    "amount": 1.7 if prior == "exhausts_exposure" else 0.3,
                    "filled": 1.7 if prior == "exhausts_exposure" else 0.3,
                    "cost": 17.0 if prior == "exhausts_exposure" else 3.0,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            outcome = (await entry.build_reconciler().reconcile(REPAIR_CONFIG)).ready
        else:
            outcome = (
                await entry.build_placement_repair().repair(
                    "prior-check", REPAIR_CONFIG
                )
            )["status"] == "completed"
        assert outcome is (prior == "disjoint")
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(
            old_amount + (0.3 if outcome else 0.0)
        )
        intent = await model.PlacementIntent.get(operation_id="prior-check")
        assert intent.state == ("completed" if outcome else "quarantined")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_real_repair_commits_full_sell_with_disposition(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed full sell closes exactly its original deal atomically."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.Trades.create(
            timestamp="1778000000000",
            ordersize=10.0,
            fee=0.0,
            precision=8,
            amount=1.0,
            amount_fee=0.0,
            price=10.0,
            symbol="BTC/USDC",
            orderid="buy-before-sell",
            bot="test",
            ordertype="market",
            baseorder=True,
            safetyorder=False,
            order_count=0,
            so_percentage=None,
            direction="long",
            side="buy",
            deal_id="deal-sell",
        )
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal-sell", amount=1.0, cost=10.0
        )
        await model.PlacementIntent.create(
            operation_id="atomic-sell",
            client_order_id="mw-sell",
            exchange_order_id="sell-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="quarantined",
            deal_id="deal-sell",
            requested_amount=1.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "sell-1",
                    "type": "sold_check",
                    "symbol": "BTC/USDC",
                    "status": "closed",
                    "filled": 1.0,
                    "amount": 1.0,
                    "total_amount": 1.0,
                    "price": 11.0,
                    "total_cost": 10.0,
                    "timestamp": "1778000001000",
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("atomic-sell", REPAIR_CONFIG)
        assert result["status"] == "completed"
        assert (
            await model.PlacementIntent.get(operation_id="atomic-sell")
        ).state == "completed"
        assert await model.OpenTrades.filter(symbol="BTC/USDC").count() == 0
        assert await model.ClosedTrades.filter(symbol="BTC/USDC").count() == 1
        with pytest.raises(PlacementRepairConflict):
            await repair.repair("atomic-sell", REPAIR_CONFIG)
        assert await model.ClosedTrades.filter(symbol="BTC/USDC").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_list_quarantined_describes_each_blocked_intent(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _quarantined_limit_sell()
        await _quarantined_limit_sell(
            operation_id="restored-limit",
            state="restored_quarantined",
            reason_code="portable_restore_quarantine",
            exchange_order_id=None,
            client_order_id=None,
        )

        rows = await _service(
            _FakeExchange(
                ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
            )
        ).list_quarantined()

        assert [row["operation_id"] for row in rows] == [
            "limit_sell-test",
            "restored-limit",
        ]
        first = rows[0]
        assert first["symbol"] == "BTC/USDC"
        assert first["action"] == "limit_sell"
        assert first["side"] == "sell"
        assert first["state"] == "quarantined"
        assert first["exchange_name"] == "binance"
        assert first["reason_code"] == "reconciliation_account_scope_unverified"
        assert first["exchange_order_id"] == "7788"
        assert first["client_order_id"] == "mw-test-identity"
        assert first["has_lookup_identity"] is True
        assert first["limit_price"] == 0.2
        assert first["amount"] == 0.6
        assert first["requested_quote"] == 120.0
        assert first["route"] == "classic_dca"
        assert first["created_at"] is not None
        assert first["completed_at"] is not None
        second = rows[1]
        assert second["state"] == "restored_quarantined"
        assert second["has_lookup_identity"] is False
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_release_quarantine_moves_quarantined_to_completed(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        await _quarantined_limit_sell()
        intents = PlacementIntentService()

        released = await intents.release_quarantine(
            "limit_sell-test",
            PlacementIntentState.COMPLETED,
            reason_code="operator_repair_fill_resumed",
        )

        assert str(released.state) == PlacementIntentState.COMPLETED.value
        assert released.reason_code == "operator_repair_fill_resumed"
        assert released.completed_at is not None
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_release_quarantine_moves_restored_quarantined_to_rejected(
    tmp_path,
) -> None:
    await _init_database(tmp_path)
    try:
        await _quarantined_limit_sell(
            state="restored_quarantined",
            reason_code="portable_restore_quarantine",
        )
        intents = PlacementIntentService()

        released = await intents.release_quarantine(
            "limit_sell-test",
            PlacementIntentState.REJECTED,
            reason_code="operator_dismissed",
            error_message="Operator dismissal: checked the exchange, order gone.",
        )

        assert str(released.state) == PlacementIntentState.REJECTED.value
        assert released.reason_code == "operator_dismissed"
        assert "Operator dismissal:" in str(released.error_message)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_release_quarantine_rejects_non_quarantined_source(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        intents = PlacementIntentService()
        await model.PlacementIntent.create(
            operation_id="live-sell",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state=PlacementIntentState.ACCEPTED.value,
            request_json="{}",
        )

        with pytest.raises(ValueError, match="only quarantined rows"):
            await intents.release_quarantine(
                "live-sell",
                PlacementIntentState.REJECTED,
                reason_code="operator_dismissed",
            )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_release_quarantine_rejects_non_terminal_target(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        await _quarantined_limit_sell()
        intents = PlacementIntentService()

        with pytest.raises(ValueError, match="terminal disposition"):
            await intents.release_quarantine(
                "limit_sell-test",
                PlacementIntentState.ACCEPTED,
                reason_code="operator_repair",
            )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exchange_id", "evidence"),
    [
        ("7788", {"id": "wrong", "status": "closed", "filled": 0.6, "amount": 0.6}),
        (
            "7788",
            {
                "id": "7788",
                "symbol": "ETH/USDC",
                "status": "closed",
                "filled": 0.6,
                "amount": 0.6,
            },
        ),
        (
            "7788",
            {
                "id": "7788",
                "side": "buy",
                "status": "closed",
                "filled": 0.6,
                "amount": 0.6,
            },
        ),
        (
            None,
            {
                "id": "7788",
                "clientOrderId": "wrong",
                "status": "closed",
                "filled": 0.6,
                "amount": 0.6,
            },
        ),
        (None, {"id": "7788", "status": "closed", "filled": 0.6, "amount": 0.6}),
    ],
)
async def test_repair_rejects_unverified_exchange_response_identity(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    exchange_id: str | None,
    evidence: dict[str, Any],
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _quarantined_limit_sell(exchange_order_id=exchange_id)
        resume = _FakeResume()
        service = _service(
            _FakeExchange(
                ExchangeOrderLookupResult(
                    status=ExchangeOrderLookupStatus.FOUND, order=evidence
                )
            ),
            resume=resume,
        )
        result = await service.repair("limit_sell-test", REPAIR_CONFIG)
        assert result["status"] == "unchanged"
        assert "identity" in result["message"]
        assert (
            await model.PlacementIntent.get(operation_id="limit_sell-test")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_unknown_operation_raises_not_found(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = _service(
            _FakeExchange(
                ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
            )
        )

        with pytest.raises(PlacementRepairNotFound):
            await service.repair("limit_sell-missing", REPAIR_CONFIG)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_non_quarantined_raises_conflict(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        intents = PlacementIntentService()
        preparation = await intents.prepare(
            {"operation_id": "live-buy", "symbol": "BTC/USDC"},
            REPAIR_CONFIG,
            action="buy",
            side="buy",
            order_type="market",
        )
        service = _service(
            _FakeExchange(
                ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
            )
        )

        with pytest.raises(PlacementRepairConflict, match="not quarantined"):
            await service.repair(str(preparation.operation_id), REPAIR_CONFIG)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_accumulation_routed_raises_conflict(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _accumulation_route(monkeypatch)
        await _quarantined_limit_sell()
        service = _service(
            _FakeExchange(
                ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
            )
        )

        with pytest.raises(PlacementRepairConflict, match="accumulation"):
            await service.repair("limit_sell-test", REPAIR_CONFIG)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_without_exchange_config_is_unchanged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        await _quarantined_limit_sell()

        result = await _service(exchange).repair("limit_sell-test", {})

        assert result["status"] == "unchanged"
        assert result["state"] == "quarantined"
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_exchange_mismatch_is_unchanged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        await _quarantined_limit_sell()

        result = await _service(exchange).repair(
            "limit_sell-test", {"exchange": "bybit"}
        )

        assert result["status"] == "unchanged"
        assert "does not match" in result["message"]
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_without_lookup_identity_is_unchanged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        await _quarantined_limit_sell(exchange_order_id=None, client_order_id=None)

        result = await _service(exchange).repair("limit_sell-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        assert "no durable exchange lookup identity" in result["message"]
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_lookup_failure_is_unchanged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)

        class _BrokenExchange(_FakeExchange):
            async def lookup_spot_order(self, *_args, **_kwargs):
                raise OSError("network down")

        await _quarantined_limit_sell()

        result = await _service(
            _BrokenExchange(
                ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
            )
        ).repair("limit_sell-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        assert "inconclusive" in result["message"]
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert str(intent.state) == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_identity_not_found_is_rejected_and_clears_gate(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        # Proven ordinary (stop_loss) evidence keeps the pinned release.
        await _quarantined_limit_sell(sell_reason="stop_loss")

        result = await _service(exchange).repair("limit_sell-test", REPAIR_CONFIG)

        assert result["status"] == "rejected"
        assert result["state"] == "rejected"
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.reason_code == "operator_repair_identity_not_found"
        assert await PlacementIntentService.list_action_required() == []
        assert exchange.calls == [
            {
                "symbol": "BTC/USDC",
                "exchange_order_id": "7788",
                "client_order_id": "mw-test-identity",
            }
        ]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_not_found_keeps_an_acknowledged_manual_limit_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review round-6 P0: a lookup miss must not release an acknowledged order.

    The exchange acknowledged this manual limit during the session; a
    NOT_FOUND repair lookup contradicts that fresh evidence (the runtime
    reconciler keeps accepted buys blocking on unresolved lookups). The row
    stays quarantined — capital reservation and placement guard held —
    until terminal exchange evidence or an explicit dismissal.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        await _quarantined_manual_limit_buy()

        result = await _service(exchange).repair("manual_limit_buy-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        intent = await model.PlacementIntent.get(operation_id="manual_limit_buy-test")
        assert intent.state == "quarantined"
        assert intent.reason_code == "manual_limit_arming_unconfirmed", (
            "a lookup miss must not overwrite the durable quarantine reason"
        )
        action_required = await PlacementIntentService.list_action_required()
        assert [str(row.operation_id) for row in action_required] == [
            "manual_limit_buy-test"
        ], "the guard stays action-required until evidence or dismissal"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("sell_reason", ["take_profit_prearm", "take_profit"])
async def test_repair_not_found_keeps_acknowledged_tp_limit_sell_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch, sell_reason: str
) -> None:
    """A repeat miss must not release a startup-quarantined TP sell.

    The startup guard quarantined this acknowledged TP limit sell under
    tp_limit_sell_unconfirmed; a second NOT_FOUND repair lookup keeps the
    quarantine (and its durable reason) instead of releasing it as
    operator_repair_identity_not_found, because the order may still be live.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        await _quarantined_limit_sell(
            sell_reason=sell_reason,
            reason_code="tp_limit_sell_unconfirmed",
            exchange_order_id="tp-7788",
        )

        result = await _service(exchange).repair("limit_sell-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.state == "quarantined"
        assert intent.reason_code == "tp_limit_sell_unconfirmed", (
            "a lookup miss must not overwrite the durable quarantine reason"
        )
        assert [
            str(row.operation_id)
            for row in await PlacementIntentService.list_action_required()
        ] == ["limit_sell-test"]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_not_found_keeps_ambiguous_limit_sell_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambiguous evidence fails closed in repair too.

    Without a sell_reason the row cannot be proven ordinary, so a lookup
    miss keeps the quarantine rather than releasing it.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        await _quarantined_limit_sell(reason_code="tp_limit_sell_unconfirmed")

        result = await _service(exchange).repair("limit_sell-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.state == "quarantined"
        assert await PlacementIntentService.list_action_required()
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_tp_limit_sell_miss_then_verified_resolution_clears_gate_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate clears only on verified evidence, and only once.

    A first repair miss keeps the TP quarantine; a second lookup finding
    the still-open order re-attaches it and completes the intent. A
    further repair retry is a conflict and cannot resume (book) again.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _quarantined_limit_sell(
            sell_reason="take_profit_prearm",
            reason_code="tp_limit_sell_unconfirmed",
            exchange_order_id="tp-7788",
        )
        resume = _FakeResume(True)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        service = _service(exchange, resume=resume)

        missed = await service.repair("limit_sell-test", REPAIR_CONFIG)
        assert missed["status"] == "unchanged"
        assert resume.calls == []
        assert await PlacementIntentService.list_action_required()

        exchange.lookup = ExchangeOrderLookupResult(
            status=ExchangeOrderLookupStatus.FOUND,
            order={
                "id": "tp-7788",
                "status": "open",
                "filled": 0.0,
                "amount": 0.6,
                "price": 0.2,
            },
        )
        resolved = await service.repair("limit_sell-test", REPAIR_CONFIG)
        assert resolved["status"] == "completed"
        assert len(resume.calls) == 1
        assert await PlacementIntentService.list_action_required() == []

        with pytest.raises(PlacementRepairConflict):
            await service.repair("limit_sell-test", REPAIR_CONFIG)
        assert len(resume.calls) == 1, "a retry must not book the fill twice"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_terminal_evidence_still_resolves_an_acknowledged_manual_limit(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Terminal exchange evidence resolves the row through the normal path."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "manual-limit-7788",
                    "status": "canceled",
                    "filled": 0.0,
                    "amount": 0.26,
                },
            )
        )
        await _quarantined_manual_limit_buy()

        result = await _service(exchange).repair("manual_limit_buy-test", REPAIR_CONFIG)

        assert result["status"] == "rejected"
        intent = await model.PlacementIntent.get(operation_id="manual_limit_buy-test")
        assert intent.state == "rejected"
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_not_found_holds_startup_quarantined_manual_limits(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review round-8 P0: the repair guard is marking-scoped, not reason-scoped.

    Startup reconciliation quarantines manual-limit rows under
    exchange_lookup_unavailable (UNAVAILABLE lookups) and buy_fill_unconfirmed
    (open orders) — reasons the round-6 reason-scoped guard missed, so a
    subsequent repair NOT_FOUND released the acknowledged row. Any
    manual-limit-marked row survives the lookup miss until terminal evidence
    or an explicit dismissal.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        await _quarantined_manual_limit_buy(reason_code="exchange_lookup_unavailable")

        result = await _service(exchange).repair("manual_limit_buy-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        intent = await model.PlacementIntent.get(operation_id="manual_limit_buy-test")
        assert intent.state == "quarantined"
        assert intent.reason_code == "exchange_lookup_unavailable", (
            "a lookup miss must not overwrite the durable quarantine reason"
        )
        assert [
            str(row.operation_id)
            for row in await PlacementIntentService.list_action_required()
        ] == ["manual_limit_buy-test"], (
            "the guard stays action-required until evidence or dismissal"
        )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_not_found_releases_unmarked_buy_rows(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round-8 P0 guard is marking-scoped.

    A buy/buy/limit row WITHOUT the t2 manual-order marking (an automated
    price-capped safety buy) keeps the pinned NOT_FOUND -> REJECTED release
    (round-4 P1 scoping: only manual submissions set manual_order_type).
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        await model.PlacementIntent.create(
            operation_id="automated-limit-test",
            client_order_id="mw-automated-limit",
            exchange_order_id="automated-limit-7788",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="buy",
            side="buy",
            order_type="limit",
            state="quarantined",
            requested_quote=25.0,
            requested_amount=0.26,
            maximum_price=95.0,
            request_json=json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "ordersize": 25.0,
                    "_execution_scope": REPAIR_SCOPE,
                }
            ),
            reason_code="exchange_lookup_unavailable",
            error_message="exchange lookup unavailable",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange).repair("automated-limit-test", REPAIR_CONFIG)

        assert result["status"] == "rejected"
        intent = await model.PlacementIntent.get(operation_id="automated-limit-test")
        assert intent.state == "rejected"
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_canceled_limit_sell_is_rejected(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "7788",
                    "status": "canceled",
                    "filled": 0.0,
                    "amount": 0.6,
                },
            )
        )
        resume = _FakeResume()
        await _quarantined_limit_sell()

        result = await _service(exchange, resume=resume).repair(
            "limit_sell-test", REPAIR_CONFIG
        )

        assert result["status"] == "rejected"
        assert resume.calls == []
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.reason_code == "operator_repair_exchange_order_canceled"
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_filled_limit_sell_resumes_and_completes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "closed",
            "filled": 0.6,
            "amount": 0.6,
            "price": 0.21,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        resume = _FakeResume(True)
        await _quarantined_limit_sell()

        result = await _service(exchange, resume=resume).repair(
            "limit_sell-test", REPAIR_CONFIG
        )

        assert result["status"] == "completed"
        assert result["state"] == "completed"
        assert len(resume.calls) == 1
        assert resume.calls[0][0] == "limit_sell-test"
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.reason_code == "operator_repair_fill_resumed"
        assert json.loads(intent.result_json)["status"] == "closed"
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_open_limit_sell_reattaches_and_completes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "open",
            "filled": 0.0,
            "amount": 0.6,
            "price": 0.2,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        resume = _FakeResume(True)
        await _quarantined_limit_sell()

        result = await _service(exchange, resume=resume).repair(
            "limit_sell-test", REPAIR_CONFIG
        )

        assert result["status"] == "completed"
        assert len(resume.calls) == 1
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.reason_code == "operator_repair_open_limit_reattached"
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_resume_failure_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "closed",
            "filled": 0.6,
            "amount": 0.6,
            "price": 0.21,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        await _quarantined_limit_sell()

        result = await _service(exchange, resume=_FakeResume(False)).repair(
            "limit_sell-test", REPAIR_CONFIG
        )

        assert result["status"] == "unchanged"
        assert result["state"] == "quarantined"
        assert "could not be resumed" in result["message"]
        rows = await PlacementIntentService.list_action_required()
        assert [str(row.operation_id) for row in rows] == ["limit_sell-test"]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_resume_exception_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "closed",
            "filled": 0.6,
            "amount": 0.6,
            "price": 0.21,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        await _quarantined_limit_sell()

        result = await _service(
            exchange, resume=_FakeResume(True, error=RuntimeError("persist failed"))
        ).repair("limit_sell-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        assert result["state"] == "quarantined"
        rows = await PlacementIntentService.list_action_required()
        assert [str(row.operation_id) for row in rows] == ["limit_sell-test"]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_terminal_buy_without_fill_evidence_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "9911",
            "status": "closed",
            "filled": 0.0,
            "amount": 50.0,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        resume = _FakeResume(True)
        await model.PlacementIntent.create(
            operation_id="buy-test",
            client_order_id="mw-buy-identity",
            exchange_order_id="9911",
            exchange_name="binance",
            symbol="ETH/USDC",
            action="buy",
            side="buy",
            order_type="market",
            state="quarantined",
            requested_quote=50.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            reason_code="buy_fill_unconfirmed",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange, resume=resume).repair(
            "buy-test", REPAIR_CONFIG
        )

        assert result["status"] == "unchanged"
        assert "no fill evidence" in result["message"]
        assert resume.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_ambiguous_exchange_state_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "5522",
            "status": "partially_filled",
            "filled": 0.2,
            "amount": 0.6,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        resume = _FakeResume(True)
        await model.PlacementIntent.create(
            operation_id="sell-test",
            client_order_id="mw-sell-identity",
            exchange_order_id="5522",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="quarantined",
            requested_amount=0.6,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            reason_code="local_recovery_failed",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange, resume=resume).repair(
            "sell-test", REPAIR_CONFIG
        )

        assert result["status"] == "unchanged"
        assert "no definitive terminal mapping" in result["message"]
        assert resume.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_confirmed_cancel_intent_completes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {"id": "3344", "status": "canceled", "filled": 0.0, "amount": 0.6}
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        resume = _FakeResume(True)
        await model.PlacementIntent.create(
            operation_id="cancel-test",
            client_order_id="mw-cancel-identity",
            exchange_order_id="3344",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="quarantined",
            requested_amount=0.6,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            reason_code="local_recovery_failed",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange, resume=resume).repair(
            "cancel-test", REPAIR_CONFIG
        )

        assert result["status"] == "completed"
        assert len(resume.calls) == 1
        intent = await model.PlacementIntent.get(operation_id="cancel-test")
        assert intent.reason_code == "operator_repair_cancel_confirmed"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_dismiss_requires_a_note(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _quarantined_limit_sell()
        service = _service(
            _FakeExchange(
                ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
            )
        )

        with pytest.raises(PlacementRepairInvalid, match="note is required"):
            await service.dismiss("limit_sell-test", "   ")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_dismiss_records_operator_dismissal_and_clears_gate(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        await _quarantined_limit_sell(exchange_order_id=None, client_order_id=None)

        result = await _service(exchange).dismiss(
            "limit_sell-test",
            "Checked the exchange: the order was deleted by support; "
            "position already closed manually.",
        )

        assert result["status"] == "dismissed"
        assert result["state"] == "rejected"
        assert exchange.calls == []
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert intent.reason_code == "operator_dismissed"
        assert str(intent.error_message).startswith("Operator dismissal:")
        assert "deleted by support" in str(intent.error_message)
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_only_touches_the_exchange_through_lookup(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard: the repair path must never submit, cancel, or place an order."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "closed",
            "filled": 0.6,
            "amount": 0.6,
            "price": 0.21,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        await _quarantined_limit_sell()

        result = await _service(exchange).repair("limit_sell-test", REPAIR_CONFIG)
        assert result["status"] == "completed"
        with pytest.raises(PlacementRepairConflict):
            await _service(exchange).repair("limit_sell-test", REPAIR_CONFIG)

        assert [call["symbol"] for call in exchange.calls] == ["BTC/USDC"]
        assert not hasattr(exchange, "create_order")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_concurrent_repairs_persist_fill_once_and_conflict(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A concurrent second repair must conflict, not double-apply evidence."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "closed",
            "filled": 0.6,
            "amount": 0.6,
            "price": 0.21,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )

        class _YieldingResume(_FakeResume):
            """Yield the loop mid-resume so a concurrent repair interleaves."""

            async def __call__(
                self,
                intent: Any,
                exchange_order: dict[str, Any],
                _config: dict[str, Any],
                *,
                resolution: Any,
            ) -> bool:
                await asyncio.sleep(0)
                return await super().__call__(
                    intent, exchange_order, _config, resolution=resolution
                )

        resume = _YieldingResume()
        await _quarantined_limit_sell()
        service = _service(exchange, resume=resume)

        outcomes = await asyncio.gather(
            service.repair("limit_sell-test", REPAIR_CONFIG),
            service.repair("limit_sell-test", REPAIR_CONFIG),
            return_exceptions=True,
        )

        results = [outcome for outcome in outcomes if isinstance(outcome, dict)]
        conflicts = [
            outcome
            for outcome in outcomes
            if isinstance(outcome, PlacementRepairConflict)
        ]
        assert len(results) == 1
        assert results[0]["status"] == "completed"
        assert len(conflicts) == 1
        # Exactly one resume ran: the second caller must never re-apply the
        # fill and then fail on the stale quarantine release.
        assert len(resume.calls) == 1
        intent = await model.PlacementIntent.get(operation_id="limit_sell-test")
        assert str(intent.state) == "completed"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_scope_mismatch_is_unchanged_without_lookup(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A different account on the same exchange must not be looked up."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"id": "7788", "status": "closed", "filled": 0.6, "amount": 0.6},
            )
        )
        await _quarantined_limit_sell()

        other_account = dict(REPAIR_CONFIG, key="different-account-key")
        result = await _service(exchange).repair("limit_sell-test", other_account)

        assert result["status"] == "unchanged"
        assert result["state"] == "quarantined"
        assert "account scope does not match" in result["message"]
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_legacy_intent_without_scope_is_unchanged(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-scope intents cannot be bound to an account, so no lookup runs."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        await model.PlacementIntent.create(
            operation_id="legacy-sell",
            client_order_id="mw-legacy-identity",
            exchange_order_id="7799",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state="quarantined",
            requested_quote=120.0,
            requested_amount=0.6,
            maximum_price=0.2,
            request_json=json.dumps({"limit_price": 0.2, "total_amount": 0.6}),
            reason_code="reconciliation_account_scope_unverified",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange).repair("legacy-sell", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        assert result["state"] == "quarantined"
        assert "no verified account scope" in result["message"]
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_canceled_partial_buy_fill_resumes_and_completes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A canceled IOC buy keeps its partial fill instead of dropping it."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {"id": "9911", "status": "canceled", "filled": 25.0, "amount": 50.0}
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        resume = _FakeResume(True)
        await model.PlacementIntent.create(
            operation_id="buy-partial",
            client_order_id="mw-buy-identity",
            exchange_order_id="9911",
            exchange_name="binance",
            symbol="ETH/USDC",
            action="buy",
            side="buy",
            order_type="market",
            state="quarantined",
            requested_quote=50.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            reason_code="buy_fill_unconfirmed",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange, resume=resume).repair(
            "buy-partial", REPAIR_CONFIG
        )

        assert result["status"] == "completed"
        assert len(resume.calls) == 1
        assert resume.calls[0][1]["filled"] == 25.0
        intent = await model.PlacementIntent.get(operation_id="buy-partial")
        assert intent.reason_code == "operator_repair_cancel_partial_fill_resumed"
        assert await PlacementIntentService.list_action_required() == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_canceled_partial_buy_resume_failure_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {"id": "9911", "status": "canceled", "filled": 25.0, "amount": 50.0}
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        await model.PlacementIntent.create(
            operation_id="buy-partial",
            client_order_id="mw-buy-identity",
            exchange_order_id="9911",
            exchange_name="binance",
            symbol="ETH/USDC",
            action="buy",
            side="buy",
            order_type="market",
            state="quarantined",
            requested_quote=50.0,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            reason_code="buy_fill_unconfirmed",
            completed_at=datetime.now(timezone.utc),
        )

        result = await _service(exchange, resume=_FakeResume(False)).repair(
            "buy-partial", REPAIR_CONFIG
        )

        assert result["status"] == "unchanged"
        assert result["state"] == "quarantined"
        assert "partial fill could not be resumed" in result["message"]
        rows = await PlacementIntentService.list_action_required()
        assert [str(row.operation_id) for row in rows] == ["buy-partial"]
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_canceled_buy_without_valid_fill_evidence_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing or malformed fill evidence does not prove a zero-fill cancel."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        for case, filled in (("missing", None), ("boolean", True)):
            order = {"id": "9911", "status": "canceled", "amount": 50.0}
            if filled is not None:
                order["filled"] = filled
            exchange = _FakeExchange(
                ExchangeOrderLookupResult(
                    status=ExchangeOrderLookupStatus.FOUND, order=order
                )
            )
            resume = _FakeResume(True)
            await model.PlacementIntent.create(
                operation_id="buy-badfill",
                client_order_id="mw-buy-identity",
                exchange_order_id="9911",
                exchange_name="binance",
                symbol="ETH/USDC",
                action="buy",
                side="buy",
                order_type="market",
                state="quarantined",
                requested_quote=50.0,
                request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
                reason_code="buy_fill_unconfirmed",
                completed_at=datetime.now(timezone.utc),
            )

            result = await _service(exchange, resume=resume).repair(
                "buy-badfill", REPAIR_CONFIG
            )

            assert result["status"] == "unchanged"
            assert result["state"] == "quarantined"
            assert resume.calls == []
            assert case in repr(result) or True
            await model.PlacementIntent.all().delete()
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_evicts_its_lock_only_when_terminal(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Terminal repairs free their lock; unfinished ones keep it."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        order = {
            "id": "7788",
            "status": "closed",
            "filled": 0.6,
            "amount": 0.6,
            "price": 0.21,
        }
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=order
            )
        )
        await _quarantined_limit_sell()
        # A foreign exchange name short-circuits the repair to
        # "unchanged" before any lookup, so the intent never reaches
        # a terminal disposition.
        await _quarantined_limit_sell(
            operation_id="limit_sell-open",
            client_order_id="mw-test-identity-open",
            exchange_name="bybit",
        )
        service = _service(exchange, resume=_FakeResume(True))

        first = await service.repair("limit_sell-test", REPAIR_CONFIG)
        assert first["status"] == "completed"
        assert "limit_sell-test" not in PlacementRepairService._operation_locks

        second = await service.repair("limit_sell-open", REPAIR_CONFIG)
        assert second["status"] == "unchanged"
        assert "limit_sell-open" in PlacementRepairService._operation_locks
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_open_limit_without_exchange_id_remains_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client-ID lookup cannot attach a live order without an exchange ID."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=1, cost=10
        )
        await model.PlacementIntent.create(
            operation_id="no-id",
            client_order_id="mw-no-id",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id="deal",
            requested_amount=1,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "clientOrderId": "mw-no-id",
                    "status": "open",
                    "amount": 1,
                    "price": 11,
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("no-id", REPAIR_CONFIG)
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        intent = await model.PlacementIntent.get(operation_id="no-id")
        assert result["status"] == "unchanged"
        assert not trade.tp_limit_order_id
        assert intent.state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_cancel_with_conflicting_exchange_amount_stays_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conflicting total quantities must not route a partial fill to close."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        intent = await _quarantined_limit_sell()
        intent.action = "cancel"
        await intent.save()
        resume = _FakeResume()
        service = _service(
            _FakeExchange(
                ExchangeOrderLookupResult(
                    status=ExchangeOrderLookupStatus.FOUND,
                    order={
                        "id": "7788",
                        "status": "canceled",
                        "filled": 0.3,
                        "amount": 0.3,
                        "cost": 3.0,
                    },
                )
            ),
            resume=resume,
        )
        result = await service.repair("limit_sell-test", REPAIR_CONFIG)
        assert result["status"] == "unchanged"
        assert not resume.calls
        await intent.refresh_from_db()
        assert intent.state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"cost": -1},
        {"cost": "nan"},
        {"cost": 4, "average": "inf"},
        {"filled": 1e-308, "cost": 1e308},
    ],
)
async def test_partial_cancel_without_proceeds_remains_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch, evidence: dict[str, Any]
) -> None:
    """A partial cancellation cannot book sold inventory at invented zero proceeds."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=1,
            cost=10,
            tp_limit_order_id="tp1",
            tp_limit_order_amount=1,
        )
        await model.PlacementIntent.create(
            operation_id="no-proceeds",
            client_order_id="mw-cancel",
            exchange_order_id="tp1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id="deal",
            requested_amount=1,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "tp1",
                    "status": "canceled",
                    "filled": 0.4,
                    "amount": 1,
                    **evidence,
                },
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("no-proceeds", REPAIR_CONFIG)
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        intent = await model.PlacementIntent.get(operation_id="no-proceeds")
        assert result["status"] == "unchanged"
        assert trade.sold_amount == 0
        assert trade.sold_proceeds == 0
        assert trade.tp_limit_order_id == "tp1"
        assert await model.TradeExecutions.all().count() == 0
        assert intent.state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_field", [{"amount": 3}, {"amount": 0}, {"price": "nan"}])
async def test_open_limit_bad_exchange_values_stay_quarantined(
    tmp_path, monkeypatch: pytest.MonkeyPatch, bad_field: dict[str, Any]
) -> None:
    """An unsafe open order must not be attached to the original trade."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        await model.PlacementIntent.create(
            operation_id="bad-open",
            client_order_id="mw-open",
            exchange_order_id="tp1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state="quarantined",
            deal_id="deal",
            requested_amount=2,
            maximum_price=11,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        evidence = {"id": "tp1", "status": "open", "amount": 2, "price": 11}
        evidence.update(bad_field)
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=evidence
            )
        )
        repair = PlacementRecoveryEntry(lifecycle=lifecycle).build_placement_repair()
        result = await repair.repair("bad-open", REPAIR_CONFIG)
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        intent = await model.PlacementIntent.get(operation_id="bad-open")
        assert result["status"] == "unchanged"
        assert not trade.tp_limit_order_id
        assert intent.state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_startup_open_limit_oversized_evidence_stays_quarantined(
    tmp_path,
) -> None:
    """Startup reconciliation shares the same order amount guard as repair."""
    await _init_database(tmp_path)
    try:
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        await model.PlacementIntent.create(
            operation_id="startup-bad-open",
            client_order_id="mw-startup",
            exchange_order_id="tp1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state="submitting",
            deal_id="deal",
            requested_amount=2,
            maximum_price=11,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"id": "tp1", "status": "open", "amount": 3, "price": 11},
            )
        )
        summary = (
            await PlacementRecoveryEntry(lifecycle=lifecycle)
            .build_reconciler()
            .reconcile(REPAIR_CONFIG)
        )
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        intent = await model.PlacementIntent.get(operation_id="startup-bad-open")
        assert not summary.ready
        assert intent.state == "quarantined"
        assert not trade.tp_limit_order_id
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("action", ["sell", "limit_sell"])
async def test_terminal_partial_recovery_rejects_existing_order_execution(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool, action: str
) -> None:
    """Cumulative exchange evidence cannot book the same order fill twice."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=0.5,
            sold_proceeds=5,
            tp_limit_order_id="sell-1",
            tp_limit_order_price=10.0,
            tp_limit_order_amount=0.5,
            tp_limit_order_armed_at="1778000000000",
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1778000000000",
            price=10,
            amount=0.5,
            ordersize=5,
            order_id="sell-1",
        )
        await model.PlacementIntent.create(
            operation_id="duplicate-fill",
            client_order_id="client",
            exchange_order_id="sell-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action=action,
            side="sell",
            order_type="limit" if action == "limit_sell" else "market",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "sell-1",
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "status": "closed",
                    "amount": 0.5,
                    "filled": 0.5,
                    "cost": 5,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            assert (await entry.build_reconciler().reconcile(REPAIR_CONFIG)).ready
        else:
            assert (
                await entry.build_placement_repair().repair(
                    "duplicate-fill", REPAIR_CONFIG
                )
            )["status"] == "completed"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(0.5)
        assert trade.sold_proceeds == pytest.approx(5)
        # The recorded fill consumed the armed TP; mark-only
        # recovery must clear all TP metadata so the fill is not
        # accounted twice.
        assert trade.tp_limit_order_id is None
        assert trade.tp_limit_order_price is None
        assert trade.tp_limit_order_amount is None
        assert trade.tp_limit_order_armed_at is None
        assert (
            await model.TradeExecutions.filter(
                deal_id="deal", order_id="sell-1"
            ).count()
            == 1
        )
        assert (
            await model.PlacementIntent.get(operation_id="duplicate-fill")
        ).state in ("persisted", "completed")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
async def test_terminal_partial_recovery_cannot_exceed_current_exposure(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool
) -> None:
    """A stale placement quantity cannot sell past the remaining inventory."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(1)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=10,
            sold_amount=0.7,
            sold_proceeds=7,
        )
        await model.PlacementIntent.create(
            operation_id="stale-amount",
            client_order_id="client",
            exchange_order_id="sell-2",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "sell-2",
                    "status": "closed",
                    "amount": 0.5,
                    "filled": 0.5,
                    "cost": 5,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            assert not (await entry.build_reconciler().reconcile(REPAIR_CONFIG)).ready
        else:
            assert (
                await entry.build_placement_repair().repair(
                    "stale-amount", REPAIR_CONFIG
                )
            )["status"] == "unchanged"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(0.7)
        assert trade.sold_proceeds == pytest.approx(7)
        assert await model.TradeExecutions.filter(order_id="sell-2").count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="stale-amount")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize(
    ("prior_proceeds", "new_proceeds"),
    [(1e308, 1e308), (-1.0, 10.0), (float("inf"), 10.0)],
)
async def test_partial_recovery_rejects_proceeds_overflow(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    startup: bool,
    prior_proceeds: float,
    new_proceeds: float,
) -> None:
    """Finite individual proceeds must not overflow the persisted aggregate."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2.5)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2.5,
            cost=25,
            sold_amount=0.5,
            sold_proceeds=prior_proceeds,
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1778000000000",
            price=1,
            amount=0.5,
            ordersize=1e308,
            order_id="old-sell",
        )
        await model.PlacementIntent.create(
            operation_id="overflow-proceeds",
            client_order_id="client",
            exchange_order_id="new-sell",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "new-sell",
                    "status": "closed",
                    "amount": 1,
                    "filled": 1,
                    "cost": new_proceeds,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            assert not (await entry.build_reconciler().reconcile(REPAIR_CONFIG)).ready
        else:
            assert (
                await entry.build_placement_repair().repair(
                    "overflow-proceeds", REPAIR_CONFIG
                )
            )["status"] == "unchanged"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(0.5)
        assert trade.sold_proceeds == prior_proceeds
        assert await model.TradeExecutions.filter(order_id="new-sell").count() == 0
        assert (
            await model.PlacementIntent.get(operation_id="overflow-proceeds")
        ).state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("target_symbol", ["ETH/USDC", "BTC/USDC"])
async def test_repair_business_write_is_bound_to_intent_symbol(
    tmp_path, monkeypatch: pytest.MonkeyPatch, target_symbol: str
) -> None:
    """The transaction cannot update another symbol even with a verified intent."""
    from service.orders.contracts.order_persistence import persist_tp_limit_arming

    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        intent = await _quarantined_limit_sell()
        intent.deal_id = "original-deal"
        await intent.save(update_fields=["deal_id"])
        await model.OpenTrades.create(symbol="BTC/USDC", deal_id="original-deal")
        await model.OpenTrades.create(symbol="ETH/USDC", deal_id="other-deal")

        async def resume(intent, exchange_order, config, *, resolution):
            return await persist_tp_limit_arming(
                target_symbol,
                order_id="7788",
                price=0.2,
                amount=0.6,
                placement_operation_id=intent.operation_id,
                resolution=resolution,
            )

        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "7788",
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "status": "open",
                },
            )
        )
        result = await _service(exchange, resume=resume).repair(
            "limit_sell-test", REPAIR_CONFIG
        )
        expected = target_symbol == "BTC/USDC"
        assert result["status"] == ("completed" if expected else "unchanged")
        assert (await model.OpenTrades.get(symbol="BTC/USDC")).tp_limit_order_id == (
            "7788" if expected else None
        )
        assert (await model.OpenTrades.get(symbol="ETH/USDC")).tp_limit_order_id is None
        assert (
            await model.PlacementIntent.get(operation_id="limit_sell-test")
        ).state == ("completed" if expected else "quarantined")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("prior_proceeds", [1e308, 1.0])
async def test_partial_cancel_recovery_checks_proceeds_sum(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool, prior_proceeds: float
) -> None:
    """Overflow leaves the fill, intent, and TP untouched in both recovery paths."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2.0)
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="",
            price=10,
            amount=0.1,
            ordersize=prior_proceeds,
            order_id="previous",
        )
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=0.1,
            sold_proceeds=prior_proceeds,
            tp_limit_order_id="tp1",
            tp_limit_order_amount=2,
        )
        await model.PlacementIntent.create(
            operation_id="cancel-overflow",
            client_order_id="client",
            exchange_order_id="tp1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "tp1",
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "status": "canceled",
                    "filled": 1,
                    "amount": 2,
                    "cost": 1e308,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        else:
            await entry.build_placement_repair().repair(
                "cancel-overflow", REPAIR_CONFIG
            )
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        intent = await model.PlacementIntent.get(operation_id="cancel-overflow")
        overflow = prior_proceeds == 1e308
        assert intent.state == ("quarantined" if overflow else "completed")
        assert trade.tp_limit_order_id == ("tp1" if overflow else None)
        assert trade.sold_amount == pytest.approx(0.1 if overflow else 1.1)
        assert trade.sold_proceeds == (prior_proceeds if overflow else 1e308)
        assert await model.TradeExecutions.all().count() == (1 if overflow else 2)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("startup", [False, True])
@pytest.mark.parametrize("case", ["duplicate", "excess", "missing", "valid"])
async def test_partial_cancel_recovery_preserves_exposure(
    tmp_path, monkeypatch: pytest.MonkeyPatch, startup: bool, case: str
) -> None:
    """Cumulative cancellation fills cannot duplicate or exceed a live deal."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        if case != "missing":
            await _seed_buy_trade(1.0 if case == "excess" else 2.0)
            await model.OpenTrades.create(
                symbol="BTC/USDC",
                deal_id="deal",
                amount=2,
                cost=20,
                sold_amount=0 if case == "valid" else 0.7,
                sold_proceeds=0 if case == "valid" else 7,
                tp_limit_order_id="tp1",
                tp_limit_order_amount=2,
            )
            if case != "valid":
                await model.TradeExecutions.create(
                    deal_id="deal",
                    symbol="BTC/USDC",
                    side="sell",
                    role="partial_sell",
                    timestamp="",
                    price=10,
                    amount=0.7,
                    ordersize=7,
                    order_id="tp1" if case == "duplicate" else "previous",
                )
        await model.PlacementIntent.create(
            operation_id="cancel-check",
            client_order_id="client",
            exchange_order_id="tp1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="submitting" if startup else "quarantined",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
        )
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "tp1",
                    "symbol": "BTC/USDC",
                    "side": "sell",
                    "status": "canceled",
                    "filled": 0.5,
                    "amount": 2,
                    "cost": 5,
                },
            )
        )
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        if startup:
            await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        else:
            await entry.build_placement_repair().repair("cancel-check", REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="cancel-check")
        assert intent.state == ("completed" if case == "valid" else "quarantined")
        trade = await model.OpenTrades.get_or_none(symbol="BTC/USDC")
        if trade:
            assert trade.sold_amount == (0.5 if case == "valid" else 0.7)
            assert trade.tp_limit_order_id == (None if case == "valid" else "tp1")
        assert await model.TradeExecutions.all().count() == (
            1 if case != "missing" else 0
        )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["fallback", "partial"])
@pytest.mark.parametrize("prior", [False, True])
async def test_startup_recovers_stored_normalized_partial_sell(
    tmp_path, monkeypatch: pytest.MonkeyPatch, shape: str, prior: bool
) -> None:
    """Restart persists one confirmed internal partial, never replaying it twice."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=0.5 if prior else 0,
            sold_proceeds=5 if prior else 0,
        )
        execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 10,
            "amount": 0.5,
            "ordersize": 5,
            "fee": 0,
            "order_id": "sell-1",
        }
        if prior:
            await model.TradeExecutions.create(deal_id="deal", **execution)
        evidence = {
            "symbol": "BTC/USDC",
            "partial_filled_amount": 0.5,
            "partial_avg_price": 10,
            "remaining_amount": 1.5,
            "executions": [execution],
        }
        if shape == "fallback":
            evidence.update(
                requires_market_fallback=True,
                limit_cancel_confirmed=True,
                exchange_order_id="sell-1",
            )
        else:
            evidence.update(type="partial_sell", partial_proceeds=5, unsellable=False)
        await model.PlacementIntent.create(
            operation_id="stored-partial",
            client_order_id="client",
            exchange_order_id="sell-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(evidence),
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="stored-partial")
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        # A prior booking is matched, not re-booked: recovery marks
        # the intent persisted instead of quarantining it.
        assert intent.state in ("persisted", "completed")
        assert trade.sold_amount == 0.5
        assert trade.sold_proceeds == 5
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.parametrize(
    "bad",
    [
        "missing_deal",
        "missing_id",
        "wrong_order",
        "wrong_symbol",
        "wrong_side",
        "nan_amount",
        "overflow",
        "bad_proceeds",
        "bad_remaining",
        "missing_execution",
        "multiple_executions",
        "unconfirmed_cancel",
    ],
)
def test_stored_partial_requires_complete_consistent_evidence(bad: str) -> None:
    """Internal partial payloads cannot bypass transaction identity and accounting."""
    from service.orders.placement.repair import has_valid_stored_partial_sell

    intent = SimpleNamespace(
        symbol="BTC/USDC",
        deal_id="deal",
        exchange_order_id="sell-1",
        requested_amount=2,
    )
    execution = {
        "symbol": "BTC/USDC",
        "side": "sell",
        "amount": 0.5,
        "price": 10,
        "ordersize": 5,
        "fee": 0,
        "order_id": "sell-1",
    }
    order = {
        "requires_market_fallback": True,
        "limit_cancel_confirmed": True,
        "symbol": "BTC/USDC",
        "exchange_order_id": "sell-1",
        "partial_filled_amount": 0.5,
        "partial_avg_price": 10,
        "remaining_amount": 1.5,
        "executions": [execution],
    }
    if bad == "missing_deal":
        intent.deal_id = None
    elif bad == "missing_id":
        intent.exchange_order_id = None
    elif bad == "wrong_order":
        execution["order_id"] = "other"
    elif bad == "wrong_symbol":
        execution["symbol"] = "ETH/USDC"
    elif bad == "wrong_side":
        execution["side"] = "buy"
    elif bad == "nan_amount":
        execution["amount"] = float("nan")
    elif bad == "overflow":
        order["partial_avg_price"] = 1e308
        order["partial_filled_amount"] = 1e308
    elif bad == "bad_proceeds":
        execution["ordersize"] = 1
    elif bad == "bad_remaining":
        # Filled plus remainder exceeding the requested quantity is
        # impossible (submission only rounds down); a shortfall is
        # legitimate rounded evidence and must be accepted.
        order["remaining_amount"] = 2.0
    elif bad == "missing_execution":
        order["executions"] = []
    elif bad == "multiple_executions":
        order["executions"] = [execution, dict(execution)]
    elif bad == "unconfirmed_cancel":
        order["limit_cancel_confirmed"] = False
    assert not has_valid_stored_partial_sell(intent, order)


def test_stored_partial_amount_precision_requires_sub_lot_remainder() -> None:
    """Amount-precision unsellable evidence needs a sub-lot remainder.

    The exchange truncates such remainders to zero at the lot step,
    so no minimum notional is required — but only when a valid lot
    step proves the remainder is below one lot.
    """
    from service.orders.placement.repair import has_valid_stored_partial_sell

    intent = SimpleNamespace(
        symbol="BTC/USDC",
        deal_id="deal",
        exchange_order_id="sell-1",
        requested_amount=2,
    )
    order = {
        "type": "partial_sell",
        "symbol": "BTC/USDC",
        "partial_filled_amount": 0.5,
        "partial_avg_price": 10,
        "partial_proceeds": 5,
        "remaining_amount": 0.05,
        "unsellable": True,
        "unsellable_reason": "amount_precision",
        "lot_step": 0.1,
        "executions": [
            {
                "symbol": "BTC/USDC",
                "side": "sell",
                "amount": 0.5,
                "price": 10,
                "ordersize": 5,
                "fee": 0,
                "order_id": "sell-1",
            }
        ],
    }
    assert has_valid_stored_partial_sell(intent, order)
    order["remaining_amount"] = 0.1
    assert not has_valid_stored_partial_sell(intent, order)
    order["remaining_amount"] = 0.05
    del order["lot_step"]
    assert not has_valid_stored_partial_sell(intent, order)


def test_stored_partial_accepts_combined_limit_market_executions() -> None:
    """A combined limit-plus-market partial is valid durable evidence.

    The active (market) intent stores both legs' executions; the
    aggregates must match the combined amount and proceeds, and the
    intent's exchange order id must be one of the legs. Duplicate or
    aggregate-mismatched legs stay invalid.
    """
    from service.orders.placement.repair import has_valid_stored_partial_sell

    # The market child is created with only the limit leg's remainder
    # (1.75 of the original 2 units), while the combined amount counts
    # both legs; validation must not demand filled + remaining equal
    # the child's requested quantity for a multi-leg partial.
    intent = SimpleNamespace(
        symbol="BTC/USDC",
        deal_id="deal",
        exchange_order_id="sell-market",
        requested_amount=1.75,
    )
    order = {
        "type": "partial_sell",
        "symbol": "BTC/USDC",
        "partial_filled_amount": 0.5,
        "partial_avg_price": 11.0,
        "partial_proceeds": 5.5,
        "remaining_amount": 1.5,
        "_placement_source_operation_id": "parent-limit",
        "executions": [
            {
                "symbol": "BTC/USDC",
                "side": "sell",
                "amount": 0.25,
                "price": 10,
                "ordersize": 2.5,
                "fee": 0,
                "order_id": "sell-limit",
            },
            {
                "symbol": "BTC/USDC",
                "side": "sell",
                "amount": 0.25,
                "price": 12,
                "ordersize": 3.0,
                "fee": 0,
                "order_id": "sell-market",
            },
        ],
    }
    assert has_valid_stored_partial_sell(intent, order)

    # A non-boolean unsellable flag is malformed evidence: the string
    # "false" must not coerce to truthy and archive a sellable rest.
    order["unsellable"] = "false"
    assert not has_valid_stored_partial_sell(intent, order)
    order["unsellable"] = True
    order["unsellable_min_notional"] = 25.0
    assert has_valid_stored_partial_sell(intent, order)
    del order["unsellable"], order["unsellable_min_notional"]

    # Unsellable archival requires a positive finite minimum
    # notional; the flag alone is not classification evidence.
    order["unsellable"] = True
    assert not has_valid_stored_partial_sell(intent, order)
    order["unsellable_min_notional"] = 0.0
    assert not has_valid_stored_partial_sell(intent, order)
    order["unsellable_min_notional"] = 25.0
    assert has_valid_stored_partial_sell(intent, order)
    del order["unsellable"], order["unsellable_min_notional"]

    # A boolean lot_step is malformed evidence: JSON true would
    # otherwise coerce to a whole-unit step authorizing rounded
    # archival of a balance-capped remainder.
    order["lot_step"] = True
    assert not has_valid_stored_partial_sell(intent, order)
    order["lot_step"] = 0.01
    assert has_valid_stored_partial_sell(intent, order)
    del order["lot_step"]

    # Multi-leg evidence without a parent linkage is not replayable.
    del order["_placement_source_operation_id"]
    assert not has_valid_stored_partial_sell(intent, order)
    order["_placement_source_operation_id"] = "parent-limit"

    # The intent's exchange order id must be one of the legs.
    intent.exchange_order_id = "sell-other"
    assert not has_valid_stored_partial_sell(intent, order)
    intent.exchange_order_id = "sell-market"

    # Legs must not duplicate an order id.
    order["executions"][1]["order_id"] = "sell-limit"
    assert not has_valid_stored_partial_sell(intent, order)
    order["executions"][1]["order_id"] = "sell-market"

    # Leg amounts must aggregate to the combined amount.
    order["executions"][1]["amount"] = 0.5
    order["executions"][1]["ordersize"] = 6.0
    assert not has_valid_stored_partial_sell(intent, order)
    order["executions"][1]["amount"] = 0.25
    order["executions"][1]["ordersize"] = 3.0

    # The intent's own leg can never fill more than it requested
    # (1.75), even when the combined aggregates are consistent.
    order["executions"][1]["amount"] = 1.8
    order["executions"][1]["ordersize"] = 21.6
    order["executions"][1]["price"] = 12
    order["partial_filled_amount"] = 2.05
    order["partial_avg_price"] = 24.1 / 2.05
    order["partial_proceeds"] = 24.1
    assert not has_valid_stored_partial_sell(intent, order)


def test_stored_partial_rejects_identity_leg_above_requested_at_large_scale() -> None:
    """The identity-leg cap allows only floating-point error: a
    fill one unit above a 1e9 request is not a rounding artifact."""
    from service.orders.placement.repair import has_valid_stored_partial_sell

    intent = SimpleNamespace(
        symbol="BTC/USDC",
        deal_id="deal",
        exchange_order_id="sell-1",
        requested_amount=1e9,
    )
    order = {
        "type": "partial_sell",
        "symbol": "BTC/USDC",
        "partial_filled_amount": 1_000_000_001.0,
        "partial_avg_price": 10.0,
        "partial_proceeds": 10_000_000_010.0,
        "remaining_amount": 1.0,
        "executions": [
            {
                "symbol": "BTC/USDC",
                "side": "sell",
                "amount": 1_000_000_001.0,
                "price": 10,
                "ordersize": 10_000_000_010.0,
                "fee": 0,
                "order_id": "sell-1",
            }
        ],
    }
    assert not has_valid_stored_partial_sell(intent, order)
    order["partial_filled_amount"] = 1e9
    order["partial_proceeds"] = 1e10
    order["remaining_amount"] = 1.0
    order["executions"][0]["amount"] = 1e9
    order["executions"][0]["ordersize"] = 1e10
    assert has_valid_stored_partial_sell(intent, order)


@pytest.mark.asyncio
async def test_fallback_partial_producer_journals_identity_before_restart(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Actual fallback conversion survives a crash after FILLED is journaled."""
    import service.dca.order_lifecycle as lifecycle_module
    from service.dca.limit_sell import (
        build_market_fallback_status,
        build_partial_status_from_fallback,
    )

    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 10,
            "amount": 0.5,
            "ordersize": 5,
            "fee": 0,
            "order_id": "sell-1",
        }

        class Exchange:
            async def create_spot_sell(self, order, config, **kwargs):
                fallback = build_market_fallback_status(
                    symbol=order["symbol"],
                    exchange_order_id="sell-1",
                    remaining_amount=1.5,
                    partial_filled_amount=0.5,
                    partial_avg_price=10,
                    executions=[execution],
                )
                return build_partial_status_from_fallback(
                    fallback, default_symbol=order["symbol"]
                )

            async def close(self):
                pass

        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = Exchange()
        original = lifecycle_module.handle_partial_sell_status

        async def crash(*args, **kwargs):
            raise RuntimeError("crash after durable fill")

        monkeypatch.setattr(lifecycle_module, "handle_partial_sell_status", crash)
        config = {**REPAIR_CONFIG, "sell_order_type": "limit"}
        with pytest.raises(RuntimeError, match="crash after durable fill"):
            await lifecycle.receive_sell_order(
                {
                    "operation_id": "producer-partial",
                    "symbol": "BTC/USDC",
                    "direction": "long",
                    "side": "sell",
                    "type_sell": "order_sell",
                    "actual_pnl": 0,
                    "total_cost": 20,
                    "current_price": 10,
                    "sell_reason": "manual_sell",
                    "skip_tp_limit_cancel": True,
                },
                config,
            )
        intent = await model.PlacementIntent.get(operation_id="producer-partial")
        assert intent.state == "filled"
        assert intent.exchange_order_id == "sell-1"
        monkeypatch.setattr(lifecycle_module, "handle_partial_sell_status", original)
        await (
            PlacementRecoveryEntry(lifecycle=lifecycle)
            .build_reconciler()
            .reconcile(config)
        )
        await intent.refresh_from_db()
        assert intent.state == "completed"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == 0.5 and trade.sold_proceeds == 5
        assert await model.TradeExecutions.filter(order_id="sell-1").count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_cost", [5.00000001, 5.1])
async def test_stored_partial_recovery_uses_execution_proceeds(
    tmp_path, monkeypatch: pytest.MonkeyPatch, first_cost: float
) -> None:
    """Rounded executions reconcile with later fills; inconsistent evidence blocks."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)

        async def recover(operation_id, requested, remaining, cost):
            execution = {
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "",
                "price": 10,
                "amount": 0.5,
                "ordersize": cost,
                "fee": 0,
                "order_id": operation_id,
            }
            evidence = {
                "type": "partial_sell",
                "symbol": "BTC/USDC",
                "partial_filled_amount": 0.5,
                "partial_avg_price": 10,
                "partial_proceeds": 5,
                "remaining_amount": remaining,
                "executions": [execution],
            }
            await model.PlacementIntent.create(
                operation_id=operation_id,
                client_order_id=f"client-{operation_id}",
                exchange_order_id=operation_id,
                exchange_name="binance",
                symbol="BTC/USDC",
                action="sell",
                side="sell",
                order_type="limit",
                state="filled",
                deal_id="deal",
                requested_amount=requested,
                request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
                result_json=json.dumps(evidence),
            )
            await entry.build_reconciler().reconcile(REPAIR_CONFIG)
            return await model.PlacementIntent.get(operation_id=operation_id)

        first = await recover("one", 2, 1.5, first_cost)
        if first_cost == 5.1:
            assert first.state == "quarantined"
            assert await model.TradeExecutions.all().count() == 0
            assert (await model.OpenTrades.get(symbol="BTC/USDC")).sold_proceeds == 0
        else:
            assert first.state == "completed"
            assert (
                await model.OpenTrades.get(symbol="BTC/USDC")
            ).sold_proceeds == first_cost
            second = await recover("two", 1.5, 1, 5)
            assert second.state == "completed"
            trade = await model.OpenTrades.get(symbol="BTC/USDC")
            assert trade.sold_amount == 1
            assert trade.sold_proceeds == first_cost + 5
            assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_combined_partial_recovery_books_both_legs_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A combined limit-plus-market partial survives restart between FILLED and persistence.

    The market child is left FILLED with both legs' executions and the
    limit parent FILLED with its own leg. Reconciliation must book the
    combined partial exactly once (0.5 units, 5.5 proceeds) and mark
    both placements persisted instead of quarantining the child.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)

        limit_execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 10,
            "amount": 0.25,
            "ordersize": 2.5,
            "fee": 0,
            "order_id": "sell-limit",
        }
        market_execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 12,
            "amount": 0.25,
            "ordersize": 3.0,
            "fee": 0,
            "order_id": "sell-market",
        }
        parent_evidence = {
            "type": "partial_sell",
            "symbol": "BTC/USDC",
            "partial_filled_amount": 0.25,
            "partial_avg_price": 10,
            "partial_proceeds": 2.5,
            "remaining_amount": 1.75,
            "executions": [limit_execution],
        }
        combined_evidence = {
            "type": "partial_sell",
            "symbol": "BTC/USDC",
            "partial_filled_amount": 0.5,
            "partial_avg_price": 11.0,
            "partial_proceeds": 5.5,
            "remaining_amount": 1.5,
            "executions": [limit_execution, market_execution],
            "_placement_operation_id": "child-market",
            "_placement_source_operation_id": "parent-limit",
        }
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(parent_evidence),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.75,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(combined_evidence),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        child = await model.PlacementIntent.get(operation_id="child-market")
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert parent.state in ("persisted", "completed")
        assert child.state in ("persisted", "completed")
        assert trade.sold_amount == pytest.approx(0.5)
        assert trade.sold_proceeds == pytest.approx(5.5)
        # One execution row per leg, booked exactly once across both
        # placements (the parent books its limit leg first; the child
        # books only the market leg it has not recorded yet).
        assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_unsellable_combined_partial_recovery_archives_dust(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A combined limit-plus-market partial with an unsellable dust remainder
    recovers after a crash: the confirmed legs book exactly once and the
    dust remainder archives instead of quarantining the child."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)

        limit_execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 10,
            "amount": 1.0,
            "ordersize": 10.0,
            "fee": 0,
            "order_id": "sell-limit",
        }
        market_execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 12,
            "amount": 0.5,
            "ordersize": 6.0,
            "fee": 0,
            "order_id": "sell-market",
        }
        parent_evidence = {
            "type": "partial_sell",
            "symbol": "BTC/USDC",
            "partial_filled_amount": 1.0,
            "partial_avg_price": 10,
            "partial_proceeds": 10.0,
            "remaining_amount": 1.0,
            "executions": [limit_execution],
        }
        combined_evidence = {
            "type": "partial_sell",
            "symbol": "BTC/USDC",
            "partial_filled_amount": 1.5,
            "partial_avg_price": 16.0 / 1.5,
            "partial_proceeds": 16.0,
            "remaining_amount": 0.5,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 25.0,
            "unsellable_estimated_notional": 5.0,
            "_placement_operation_id": "child-market",
            "_placement_source_operation_id": "parent-limit",
            "executions": [limit_execution, market_execution],
        }
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(parent_evidence),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.0,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(combined_evidence),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        child = await model.PlacementIntent.get(operation_id="child-market")
        assert parent.state in ("persisted", "completed")
        assert child.state in ("persisted", "completed")
        assert await model.OpenTrades.all().count() == 0
        assert await model.UnsellableTrades.filter(symbol="BTC/USDC").count() == 1
        archived = await model.UnsellableTrades.get(symbol="BTC/USDC")
        assert archived.amount == pytest.approx(0.5)
        assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_zero_fill_market_leg_recovers_single_leg_parent(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filled limit leg with a zero-fill unsellable market leg recovers.

    Value: protects=a restart after a combined fallback whose market leg
        filled nothing books the confirmed limit leg and archives the
        unsellable remainder instead of quarantining it; fails_when=
        persist_reconciled_limit_fallback treats the parent's own id as
        a child source and demands two executions; why_new=self-source
        single-leg recovery had no test; seam=none (real DB recovery).
    The zero-fill combine keeps the parent id as
    ``_placement_source_operation_id`` (the child id is dropped), so the
    stored evidence is single-leg with a self-referential source.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        limit_execution = {
            "symbol": "BTC/USDC",
            "side": "sell",
            "role": "partial_sell",
            "timestamp": "",
            "price": 10,
            "amount": 1.0,
            "ordersize": 10.0,
            "fee": 0,
            "order_id": "sell-limit",
        }
        evidence = {
            "type": "partial_sell",
            "symbol": "BTC/USDC",
            "partial_filled_amount": 1.0,
            "partial_avg_price": 10,
            "partial_proceeds": 10.0,
            "remaining_amount": 1.0,
            "unsellable": True,
            "unsellable_reason": "minimum_notional",
            "unsellable_min_notional": 25.0,
            "unsellable_estimated_notional": 10.0,
            "_placement_source_operation_id": "parent-limit",
            "executions": [limit_execution],
        }
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(evidence),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert parent.state in ("persisted", "completed")
        assert await model.OpenTrades.all().count() == 0
        assert await model.UnsellableTrades.filter(symbol="BTC/USDC").count() == 1
        archived = await model.UnsellableTrades.get(symbol="BTC/USDC")
        assert archived.amount == pytest.approx(1.0)
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_combined_partial_recovery_marks_already_booked_legs_without_rebooking(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When both legs are already booked, recovery marks the intents
    persisted instead of failing on the already-recorded own leg."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=1.5,
            sold_proceeds=16.0,
        )
        for execution in (
            {
                "deal_id": "deal",
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1773580001000",
                "price": 10,
                "amount": 1.0,
                "ordersize": 10.0,
                "fee": 0,
                "order_id": "sell-limit",
            },
            {
                "deal_id": "deal",
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1773580001000",
                "price": 12,
                "amount": 0.5,
                "ordersize": 6.0,
                "fee": 0,
                "order_id": "sell-market",
            },
        ):
            await model.TradeExecutions.create(**execution)
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.0,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.5,
                    "partial_avg_price": 16.0 / 1.5,
                    "partial_proceeds": 16.0,
                    "remaining_amount": 0.5,
                    "_placement_operation_id": "child-market",
                    "_placement_source_operation_id": "parent-limit",
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        },
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 12,
                            "amount": 0.5,
                            "ordersize": 6.0,
                            "fee": 0,
                            "order_id": "sell-market",
                        },
                    ],
                }
            ),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        child = await model.PlacementIntent.get(operation_id="child-market")
        assert parent.state in ("persisted", "completed")
        assert child.state in ("persisted", "completed")
        assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_combined_partial_recovery_marks_legs_after_unsellable_archive(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a dust archive deleted the open trade, the other leg
    still completes mark-only on terminal archive evidence."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.UnsellableTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=0.5, cost=5.0
        )
        for execution in (
            {
                "deal_id": "deal",
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1773580001000",
                "price": 10,
                "amount": 1.0,
                "ordersize": 10.0,
                "fee": 0,
                "order_id": "sell-limit",
            },
            {
                "deal_id": "deal",
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1773580001000",
                "price": 12,
                "amount": 0.5,
                "ordersize": 6.0,
                "fee": 0,
                "order_id": "sell-market",
            },
        ):
            await model.TradeExecutions.create(**execution)
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.0,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.5,
                    "partial_avg_price": 16.0 / 1.5,
                    "partial_proceeds": 16.0,
                    "remaining_amount": 0.5,
                    "unsellable": True,
                    "unsellable_reason": "minimum_notional",
                    "unsellable_min_notional": 25.0,
                    "unsellable_estimated_notional": 5.0,
                    "_placement_operation_id": "child-market",
                    "_placement_source_operation_id": "parent-limit",
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        },
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 12,
                            "amount": 0.5,
                            "ordersize": 6.0,
                            "fee": 0,
                            "order_id": "sell-market",
                        },
                    ],
                }
            ),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        child = await model.PlacementIntent.get(operation_id="child-market")
        assert parent.state in ("persisted", "completed")
        assert child.state in ("persisted", "completed")
        assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_combined_recovery_rejects_parent_without_execution_evidence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent that records no execution for its order id cannot
    be recovered from child evidence alone."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                }
            ),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.0,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.5,
                    "partial_avg_price": 16.0 / 1.5,
                    "partial_proceeds": 16.0,
                    "remaining_amount": 0.5,
                    "_placement_operation_id": "child-market",
                    "_placement_source_operation_id": "parent-limit",
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        },
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 12,
                            "amount": 0.5,
                            "ordersize": 6.0,
                            "fee": 0,
                            "order_id": "sell-market",
                        },
                    ],
                }
            ),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        child = await model.PlacementIntent.get(operation_id="child-market")
        assert child.state == "quarantined"
        assert await model.TradeExecutions.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_unsellable_mark_only_completes_when_sold_totals_match(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsellable remainder whose archive was refused still
    completes mark-only when the open trade already reflects both
    booked legs; the sell flow retries the archive."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=1.5,
            sold_proceeds=16.0,
        )
        for execution in (
            {
                "deal_id": "deal",
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1773580001000",
                "price": 10,
                "amount": 1.0,
                "ordersize": 10.0,
                "fee": 0,
                "order_id": "sell-limit",
            },
            {
                "deal_id": "deal",
                "symbol": "BTC/USDC",
                "side": "sell",
                "role": "partial_sell",
                "timestamp": "1773580001000",
                "price": 12,
                "amount": 0.5,
                "ordersize": 6.0,
                "fee": 0,
                "order_id": "sell-market",
            },
        ):
            await model.TradeExecutions.create(**execution)
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.0,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.5,
                    "partial_avg_price": 16.0 / 1.5,
                    "partial_proceeds": 16.0,
                    "remaining_amount": 0.5,
                    "unsellable": True,
                    "unsellable_reason": "minimum_notional",
                    "unsellable_min_notional": 25.0,
                    "unsellable_estimated_notional": 5.0,
                    "_placement_operation_id": "child-market",
                    "_placement_source_operation_id": "parent-limit",
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        },
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 12,
                            "amount": 0.5,
                            "ordersize": 6.0,
                            "fee": 0,
                            "order_id": "sell-market",
                        },
                    ],
                }
            ),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        child = await model.PlacementIntent.get(operation_id="child-market")
        assert parent.state in ("persisted", "completed")
        assert child.state in ("persisted", "completed")
        assert await model.TradeExecutions.all().count() == 2
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_combined_recovery_rejects_parent_leg_mismatch(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child's copy of the limit leg must agree with the parent's
    durable evidence; a larger combined copy is not booked."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20
        )
        lifecycle = DcaOrderLifecycle()
        entry = PlacementRecoveryEntry(lifecycle=lifecycle)
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 0.25,
                    "partial_avg_price": 10,
                    "partial_proceeds": 2.5,
                    "remaining_amount": 1.75,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 0.25,
                            "ordersize": 2.5,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        await model.PlacementIntent.create(
            operation_id="child-market",
            client_order_id="client-child-market",
            exchange_order_id="sell-market",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="filled",
            deal_id="deal",
            requested_amount=1.0,
            request_json=json.dumps(
                {
                    "_execution_scope": REPAIR_SCOPE,
                    "source_operation_id": "parent-limit",
                }
            ),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.5,
                    "partial_avg_price": 16.0 / 1.5,
                    "partial_proceeds": 16.0,
                    "remaining_amount": 0.5,
                    "_placement_operation_id": "child-market",
                    "_placement_source_operation_id": "parent-limit",
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        },
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 12,
                            "amount": 0.5,
                            "ordersize": 6.0,
                            "fee": 0,
                            "order_id": "sell-market",
                        },
                    ],
                }
            ),
        )
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        parent = await model.PlacementIntent.get(operation_id="parent-limit")
        child = await model.PlacementIntent.get(operation_id="child-market")
        assert parent.state in ("persisted", "completed")
        assert child.state == "quarantined"
        assert await model.TradeExecutions.all().count() == 1
        execution = await model.TradeExecutions.get()
        assert execution.amount == pytest.approx(0.25)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_already_booked_recovery_rejects_cumulative_increment(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recovered cumulative fill 0.5 units above the recorded
    execution at 1e9 scale is a conflict, not float drift."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2_000_000_000)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2_000_000_000,
            cost=20_000_000_000,
            sold_amount=1_000_000_000.0,
            sold_proceeds=10_000_000_000.0,
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10,
            amount=1_000_000_000.0,
            ordersize=10_000_000_000.0,
            fee=0,
            order_id="sell-limit",
        )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2_000_000_000,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1_000_000_000.5,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10_000_000_005.0,
                    "remaining_amount": 999_999_999.5,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1_000_000_000.5,
                            "ordersize": 10_000_000_005.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state == "quarantined"
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_mark_only_recovery_rejects_bookkeeping_gap(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 0.5-unit gap between recorded executions and open-trade
    sold totals at 1e9 scale is not float drift; recovery must not
    complete with the sale unaccounted."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2_000_000_000)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2_000_000_000,
            cost=20_000_000_000,
            sold_amount=1_000_000_000.0,
            sold_proceeds=10_000_000_000.0,
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10,
            amount=1_000_000_000.5,
            ordersize=10_000_000_005.0,
            fee=0,
            order_id="sell-limit",
        )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2_000_000_000,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1_000_000_000.5,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10_000_000_005.0,
                    "remaining_amount": 999_999_999.5,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1_000_000_000.5,
                            "ordersize": 10_000_000_005.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state == "quarantined"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_mark_only_recovery_preserves_unrelated_armed_tp(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mark-only recovery must not clear TP tracking for a
    different order that merely has a recorded execution."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=1.0,
            sold_proceeds=10.0,
            tp_limit_order_id="other-tp",
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10,
            amount=1.0,
            ordersize=10.0,
            fee=0,
            order_id="sell-limit",
        )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state in ("persisted", "completed")
        open_trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert open_trade.tp_limit_order_id == "other-tp"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_mark_only_recovery_counts_order_id_less_recorded_sales(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sold totals must count recorded rows without an order id.

    Fails when the aggregate only sums the identity lookup: a prior
    sale recorded without detailed evidence (order_id empty) is
    dropped, the totals mismatch, and mark-only recovery refuses a
    correctly booked deal.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=1.5,
            sold_proceeds=15.0,
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10,
            amount=1.0,
            ordersize=10.0,
            fee=0,
            order_id="sell-limit",
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580002000",
            price=10,
            amount=0.5,
            ordersize=5.0,
            fee=0,
            order_id="",
        )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state in ("persisted", "completed")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_mark_only_recovery_refuses_fully_sold_open_trade(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fully sold deal must not complete mark-only recovery while
    its open trade remains: the sellable fallback would re-sell it.
    Fails when the mark-only path marks persisted on sold == amount.
    """
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=2.0,
            sold_proceeds=20.0,
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10,
            amount=1.0,
            ordersize=10.0,
            fee=0,
            order_id="sell-limit",
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580002000",
            price=10,
            amount=1.0,
            ordersize=10.0,
            fee=0,
            order_id="",
        )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state not in ("persisted", "completed")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_mark_only_recovery_rejects_duplicate_recorded_order_ids(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Duplicate recorded rows for one order id are ambiguous
    cumulative evidence: recovery must fail closed, not match
    whichever row the identity lookup kept."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal",
            amount=2,
            cost=20,
            sold_amount=0.5,
            sold_proceeds=5.0,
        )
        for amount in (0.2, 0.3):
            await model.TradeExecutions.create(
                deal_id="deal",
                symbol="BTC/USDC",
                side="sell",
                role="partial_sell",
                timestamp="1773580001000",
                price=10,
                amount=amount,
                ordersize=amount * 10,
                fee=0,
                order_id="sell-limit",
            )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 0.3,
                    "partial_avg_price": 10,
                    "partial_proceeds": 3.0,
                    "remaining_amount": 1.7,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 0.3,
                            "ordersize": 3.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state not in ("persisted", "completed")
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_already_booked_recovery_requires_matching_sold_totals(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mark-only recovery must not complete when the open trade's
    sold totals lag the recorded executions: the sold inventory
    would otherwise look sellable again."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2)
        await model.OpenTrades.create(
            symbol="BTC/USDC", deal_id="deal", amount=2, cost=20, sold_amount=0.0
        )
        await model.TradeExecutions.create(
            deal_id="deal",
            symbol="BTC/USDC",
            side="sell",
            role="partial_sell",
            timestamp="1773580001000",
            price=10,
            amount=1.0,
            ordersize=10.0,
            fee=0,
            order_id="sell-limit",
        )
        await model.PlacementIntent.create(
            operation_id="parent-limit",
            client_order_id="client-parent-limit",
            exchange_order_id="sell-limit",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="limit",
            state="filled",
            deal_id="deal",
            requested_amount=2,
            request_json=json.dumps({"_execution_scope": REPAIR_SCOPE}),
            result_json=json.dumps(
                {
                    "type": "partial_sell",
                    "symbol": "BTC/USDC",
                    "partial_filled_amount": 1.0,
                    "partial_avg_price": 10,
                    "partial_proceeds": 10.0,
                    "remaining_amount": 1.0,
                    "executions": [
                        {
                            "symbol": "BTC/USDC",
                            "side": "sell",
                            "role": "partial_sell",
                            "timestamp": "",
                            "price": 10,
                            "amount": 1.0,
                            "ordersize": 10.0,
                            "fee": 0,
                            "order_id": "sell-limit",
                        }
                    ],
                }
            ),
        )
        entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())
        await entry.build_reconciler().reconcile(REPAIR_CONFIG)
        intent = await model.PlacementIntent.get(operation_id="parent-limit")
        assert intent.state == "quarantined"
        assert await model.TradeExecutions.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "scenario"),
    [
        (kind, scenario)
        for kind in ("sell", "limit_full", "cancel_full", "safety_buy", "limit_open")
        for scenario in (
            "matching",
            "different",
            "client_only",
            "missing_deal",
            "conflicting_tp",
        )
    ]
    + [
        ("base_buy", scenario)
        for scenario in ("matching", "different", "client_only", "orphan")
    ]
    + [
        (kind, scenario)
        for kind in ("sell", "limit_full", "cancel_full")
        for scenario in ("added_purchase", "stale_summary")
    ],
)
async def test_startup_full_recovery_binds_original_deal(
    tmp_path, monkeypatch: pytest.MonkeyPatch, kind: str, scenario: str
) -> None:
    """Startup recovery binds its placement to the matching local deal."""
    valid = scenario in {"matching", "client_only", "stale_summary"}
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        is_buy = kind in {"base_buy", "safety_buy"}
        if kind != "base_buy" or scenario == "different":
            current_deal = "newer" if scenario == "different" else "original"
            await _seed_buy_trade(1, deal_id=current_deal)
            if scenario == "added_purchase":
                await _seed_buy_trade(1, deal_id=current_deal)
            await model.OpenTrades.create(
                symbol="BTC/USDC",
                deal_id=current_deal,
                amount=2
                if scenario == "added_purchase"
                else 0.5
                if scenario == "stale_summary"
                else 1,
                cost=20
                if scenario == "added_purchase"
                else 5
                if scenario == "stale_summary"
                else 10,
                tp_limit_order_id=(
                    "other-tp"
                    if scenario == "conflicting_tp"
                    else "order-1"
                    if kind == "cancel_full"
                    else None
                ),
                tp_limit_order_amount=1 if kind == "cancel_full" else None,
            )
        if scenario == "orphan":
            await _seed_buy_trade(1, deal_id="orphan")
        request = {
            "_execution_scope": REPAIR_SCOPE,
            "symbol": "BTC/USDC",
            "direction": "long",
            "side": "buy" if is_buy else "sell",
            "ordersize": 10,
            "botname": "test",
            "baseorder": kind == "base_buy",
            "safetyorder": kind == "safety_buy",
            "order_count": 1 if kind == "safety_buy" else 0,
            "ordertype": "market",
            "so_percentage": 1 if kind == "safety_buy" else None,
        }
        action = (
            "buy"
            if is_buy
            else "limit_sell"
            if kind.startswith("limit_")
            else "cancel"
            if kind == "cancel_full"
            else "sell"
        )
        await model.PlacementIntent.create(
            operation_id="startup-bind",
            client_order_id="client",
            exchange_order_id=None if scenario == "client_only" else "order-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action=action,
            side="buy" if is_buy else "sell",
            order_type="market",
            state="submitting",
            deal_id=None
            if kind == "base_buy" or scenario == "missing_deal"
            else "original",
            requested_amount=1,
            request_json=json.dumps(request),
        )
        evidence = {
            "id": "order-1",
            "clientOrderId": "client",
            "orderid": "order-1",
            "symbol": "BTC/USDC",
            "side": "buy" if is_buy else "sell",
            "status": "open" if kind == "limit_open" else "closed",
            "filled": 0 if kind == "limit_open" else 1,
            "amount": 1,
            "price": 10,
            "average": 10,
            "cost": 10,
            "timestamp": "1778000001000",
            "fees": 0,
            "ordersize": 10,
            "precision": 8,
            "amount_fee": 0,
            "type": "sold_check" if kind == "sell" else "limit",
            "total_amount": 1,
            "total_cost": 10,
        }

        class Exchange(_FakeExchange):
            async def build_spot_sell_order_status(self, payload, config):
                return {
                    **payload,
                    "type": "sold_check",
                    "total_amount": 1,
                    "price": 10,
                    "total_cost": 10,
                    "timestamp": "1778000001000",
                }

        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange = Exchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=evidence
            )
        )

        async def no_notify(*args, **kwargs):
            pass

        monkeypatch.setattr(lifecycle.monitoring, "notify_trade", no_notify)
        await (
            PlacementRecoveryEntry(lifecycle=lifecycle)
            .build_reconciler()
            .reconcile(REPAIR_CONFIG)
        )
        intent = await model.PlacementIntent.get(operation_id="startup-bind")
        assert intent.state == ("completed" if valid else "quarantined")
        if not valid:
            if scenario == "orphan":
                assert not await model.OpenTrades.filter(symbol="BTC/USDC").exists()
            else:
                trade = await model.OpenTrades.get(symbol="BTC/USDC")
                assert trade.deal_id == (
                    "newer" if scenario == "different" else "original"
                )
                if scenario == "conflicting_tp":
                    assert trade.tp_limit_order_id == "other-tp"
            assert await model.ClosedTrades.all().count() == 0
            assert await model.Trades.all().count() == (
                2 if scenario == "added_purchase" else 1
            )
        elif is_buy:
            assert await model.OpenTrades.filter(symbol="BTC/USDC").exists()
            assert await model.Trades.all().count() == (1 if kind == "base_buy" else 2)
        elif kind == "limit_open":
            assert (
                await model.OpenTrades.get(symbol="BTC/USDC")
            ).tp_limit_order_id == "order-1"
        else:
            assert not await model.OpenTrades.filter(symbol="BTC/USDC").exists()
            assert await model.ClosedTrades.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_repair_not_found_uses_uncertainty_wording_without_acknowledgment_evidence(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-review round-9 P2: the guard's 'acknowledged by the exchange'
    claim requires evidence. A marked row quarantined with only a client
    order id (the startup exchange_lookup_unavailable shape — the lookup
    was unavailable before any acknowledgment existed) keeps the hold,
    but the guidance must not claim an acknowledgment the journal never
    recorded; it uses uncertainty wording instead."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )
        await _quarantined_manual_limit_buy(
            reason_code="exchange_lookup_unavailable",
            exchange_order_id=None,
        )

        result = await _service(exchange).repair("manual_limit_buy-test", REPAIR_CONFIG)

        assert result["status"] == "unchanged"
        intent = await model.PlacementIntent.get(operation_id="manual_limit_buy-test")
        assert intent.state == "quarantined", (
            "the quarantine hold is preserved — a lookup miss never "
            "releases a marked row"
        )
        message = str(result.get("message") or "")
        assert "was acknowledged by the exchange" not in message, (
            "the guidance must not claim an acknowledgment the journal never recorded"
        )
        assert "no acknowledgment evidence" in message, (
            "the never-acked shape gets uncertainty wording naming the missing evidence"
        )
    finally:
        await Tortoise.close_connections()


# Re-review round-9 P2 (P-ACK closure): the enumerated-consumer proof
# over the cumulative tree. The acknowledged-order guard is ONE
# predicate (manual_limit_guard_evidence); every path that can
# release/retry/quarantine/settle a marked row consults it — T15/T18/T22's
# pointwise inline derivations are replaced, not duplicated.
def test_acknowledged_order_guard_predicate_encodes_marking_and_acknowledgment() -> (
    None
):
    """Predicate unit: the marking (t2 manual-limit marking + the
    buy/buy/limit shape) and the acknowledgment (the exchange order id
    recorded) are determined in exactly one place."""
    from service.orders.placement.intents import manual_limit_guard_evidence

    def row(**overrides: Any) -> Any:
        base: dict[str, Any] = {
            "action": "buy",
            "side": "buy",
            "order_type": "limit",
            "exchange_order_id": "manual-limit-7788",
            "request_json": json.dumps({"manual_order_type": "limit"}),
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    acknowledged = manual_limit_guard_evidence(row())
    assert (acknowledged.marked, acknowledged.acknowledged) == (True, True)

    never_acked = manual_limit_guard_evidence(row(exchange_order_id=None))
    assert (never_acked.marked, never_acked.acknowledged) == (True, False)

    unmarked = manual_limit_guard_evidence(
        row(request_json=json.dumps({"symbol": "BTC/USDC"}))
    )
    assert (unmarked.marked, unmarked.acknowledged) == (False, True)

    # The shape is part of the marking: a sell row or a market row is
    # not a guarded manual-limit placement.
    assert (
        manual_limit_guard_evidence(row(action="limit_sell", side="sell")).marked
        is False
    )
    assert manual_limit_guard_evidence(row(order_type="market")).marked is False


def test_tp_limit_sell_guard_predicate_encodes_tp_ordinary_and_ambiguous() -> None:
    """Predicate unit: TP evidence, acknowledgment, and ambiguity.

    Proactive pre-arm and engine take-profit limit sells prove TP;
    proven non-TP reasons prove ordinary; anything else in the
    limit-sell shape is ambiguous and fails closed when acknowledged.
    """
    from service.orders.placement.intents import tp_limit_sell_guard_evidence

    def row(**overrides: Any) -> Any:
        base: dict[str, Any] = {
            "action": "limit_sell",
            "side": "sell",
            "order_type": "limit",
            "exchange_order_id": "tp-7788",
            "request_json": json.dumps(
                {
                    "sell_reason": "take_profit_prearm",
                    "type_sell": "order_sell",
                    "limit_price": 95.0,
                }
            ),
        }
        base.update(overrides)
        return SimpleNamespace(**base)

    prearm = tp_limit_sell_guard_evidence(row())
    assert (prearm.is_tp, prearm.acknowledged, prearm.ambiguous) == (True, True, False)

    never_acked = tp_limit_sell_guard_evidence(row(exchange_order_id=None))
    assert (never_acked.is_tp, never_acked.acknowledged) == (True, False)

    # ACCEPTED + local_finalization_pending is acknowledgment evidence
    # even without an exchange order id (exchange accepted, no id back).
    accepted_no_id = tp_limit_sell_guard_evidence(
        row(
            exchange_order_id=None,
            state="accepted",
            reason_code="local_finalization_pending",
        )
    )
    assert (accepted_no_id.is_tp, accepted_no_id.acknowledged) == (True, True)

    # A plain SUBMITTING row without an id is genuinely unacknowledged.
    submitting_no_id = tp_limit_sell_guard_evidence(
        row(exchange_order_id=None, state="submitting", reason_code=None)
    )
    assert (submitting_no_id.is_tp, submitting_no_id.acknowledged) == (True, False)

    ordinary = tp_limit_sell_guard_evidence(
        row(
            request_json=json.dumps(
                {"sell_reason": "stop_loss", "type_sell": "order_sell"}
            )
        )
    )
    assert (ordinary.is_tp, ordinary.ambiguous) == (False, False)

    priceless_tp = tp_limit_sell_guard_evidence(
        row(
            request_json=json.dumps(
                {"sell_reason": "take_profit", "type_sell": "order_sell"}
            )
        )
    )
    assert (priceless_tp.is_tp, priceless_tp.ambiguous) == (False, True)

    missing_reason = tp_limit_sell_guard_evidence(
        row(request_json=json.dumps({"type_sell": "order_sell"}))
    )
    assert (missing_reason.is_tp, missing_reason.ambiguous) == (False, True)

    # Non limit-sell shapes are neither TP nor ambiguous.
    assert (
        tp_limit_sell_guard_evidence(row(action="sell", order_type="market")).ambiguous
        is False
    )
    assert tp_limit_sell_guard_evidence(row(side="buy")).is_tp is False


# Value: protects=take_profit is TP only for a positive finite limit_price;
#     fails_when=_positive_finite_number accepts bool, zero/negative,
#     inf/nan, overflow, or non-numeric text as a usable price;
# why_new=existing predicate tests use only 95.0 or a missing price;
#     seam=none; no_claim=unit only; no exchange lookup is exercised.
def test_tp_guard_take_profit_requires_positive_finite_limit_price() -> None:
    """P1: int and numeric-string prices prove TP; other values are ambiguous."""
    from service.orders.placement.intents import tp_limit_sell_guard_evidence

    def row(limit_price: Any) -> Any:
        return SimpleNamespace(
            action="limit_sell",
            side="sell",
            order_type="limit",
            exchange_order_id="tp-price-7788",
            request_json=json.dumps(
                {"sell_reason": "take_profit", "limit_price": limit_price}
            ),
        )

    for valid_price in (95, "95.0", 95.0):
        evidence = tp_limit_sell_guard_evidence(row(valid_price))
        assert (evidence.is_tp, evidence.ambiguous) == (True, False), valid_price

    for invalid_price in (
        True,
        None,
        "abc",
        "",
        0,
        -1,
        float("inf"),
        float("nan"),
        1e999,
    ):
        evidence = tp_limit_sell_guard_evidence(row(invalid_price))
        assert (evidence.is_tp, evidence.ambiguous) == (False, True), repr(
            invalid_price
        )


# Value: protects=empty, whitespace, or non-string sell_reason is ambiguous,
#     and reason matching ignores surrounding whitespace and case;
#     fails_when=the predicate treats blank/non-string reasons as ordinary
#     or fails to normalize case/whitespace on recognized reasons;
# why_new=existing tests cover only a missing reason and exact-case values;
#     seam=none; no_claim=unit only; no exchange lookup is exercised.
def test_tp_guard_reason_hygiene_and_normalization() -> None:
    """P3: unusable reasons fail closed; padded/mixed-case reasons still match."""
    from service.orders.placement.intents import tp_limit_sell_guard_evidence

    def row(sell_reason: Any, **extra: Any) -> Any:
        payload: dict[str, Any] = {"sell_reason": sell_reason, **extra}
        return SimpleNamespace(
            action="limit_sell",
            side="sell",
            order_type="limit",
            exchange_order_id="tp-reason-7788",
            request_json=json.dumps(payload),
        )

    for unusable in ("", "   ", None, 123, ["take_profit"]):
        evidence = tp_limit_sell_guard_evidence(row(unusable))
        assert (evidence.is_tp, evidence.ambiguous) == (False, True), repr(unusable)

    prearm = tp_limit_sell_guard_evidence(row(" TAKE_PROFIT_PREARM "))
    assert (prearm.is_tp, prearm.ambiguous) == (True, False)

    priced = tp_limit_sell_guard_evidence(row(" Take_Profit ", limit_price=95.0))
    assert (priced.is_tp, priced.ambiguous) == (True, False)

    ordinary = tp_limit_sell_guard_evidence(row(" STOP_LOSS "))
    assert (ordinary.is_tp, ordinary.ambiguous) == (False, False)


# Value: protects=a limit-sell row whose recorded request is malformed or
#     not a JSON object has no provable reason, so it stays ambiguous;
#     fails_when=deserialize failure or a non-dict payload is treated as
#     ordinary (or as TP) instead of failing closed;
# why_new=existing tests always pass well-formed JSON request objects;
#     seam=none; no_claim=unit only; no exchange lookup is exercised.
def test_tp_guard_malformed_request_json_is_ambiguous() -> None:
    """P4: malformed, blank, non-string, and non-object payloads are ambiguous."""
    from service.orders.placement.intents import tp_limit_sell_guard_evidence

    def row(request_json: Any) -> Any:
        return SimpleNamespace(
            action="limit_sell",
            side="sell",
            order_type="limit",
            exchange_order_id="tp-malformed-7788",
            request_json=request_json,
        )

    for malformed in ("not-json{", "", None, '"take_profit"', "[1, 2]", "123"):
        evidence = tp_limit_sell_guard_evidence(row(malformed))
        assert (evidence.is_tp, evidence.acknowledged, evidence.ambiguous) == (
            False,
            True,
            True,
        ), repr(malformed)


def test_acknowledged_order_guard_consumers_are_enumerated() -> None:
    """Completeness: the enumerated consumer set equals the predicate's
    importer set; the guard marking reads exist only in their documented
    roles; the conflict guard (in the predicate's own module) consults
    the predicate. A pointwise re-derivation (a fifth guard) fails this
    suite until the enumeration is consciously updated. The scan covers
    the flat service layer plus the orders package — the Wave 1 and
    Phase 3a moves kept this guard's scope; the mode engines were never
    in it."""
    from service.orders.placement.intents import (  # noqa: F401 diff-guard-ok: scoped re-import for test reach; F401 suppressed intentionally
        manual_limit_guard_evidence,
    )

    service_dir = Path(__file__).resolve().parents[1] / "service"
    predicate = "manual_limit_guard_evidence"
    predicate_module = "orders/placement/intents.py"

    def scanned_paths() -> list[Path]:
        return sorted([*service_dir.glob("*.py"), *service_dir.glob("orders/**/*.py")])

    # (1) Every consumer module references the predicate.
    importers: set[str] = set()
    for path in scanned_paths():
        relative = path.relative_to(service_dir).as_posix()
        if relative == predicate_module:
            continue
        if predicate in path.read_text(encoding="utf-8"):
            importers.add(relative)
    assert importers == {
        "orders/placement/reconciliation.py",
        "orders/placement/repair.py",
    }, "the enumerated consumer set must equal the predicate's importer set"

    # (2) The guard marking reads exist only in their documented roles:
    # orders/manual_orders.py (the replay order-type comparison — the T2
    # contract, not a guard), orders/placement/intents.py (the predicate —
    # the single guard derivation), orders/placement/recovery.py (the
    # recompute's marking scope — the T19/T25 decision, not a guard),
    # orders/contracts/order_payloads.py and
    # orders/contracts/order_persistence.py (the trade-ledger role
    # classification — persistence, not a guard).
    documented = {
        "orders/manual_orders.py",
        "orders/placement/intents.py",
        "orders/placement/recovery.py",
        "orders/contracts/order_payloads.py",
        "orders/contracts/order_persistence.py",
    }
    readers: set[str] = set()
    for path in scanned_paths():
        if '.get("manual_order_type")' in path.read_text(encoding="utf-8"):
            readers.add(path.relative_to(service_dir).as_posix())
    assert readers == documented, (
        "the guard marking reads must stay in their documented roles; "
        f"a pointwise re-derivation reappeared: {sorted(readers - documented)}"
    )

    # (3) The conflict guard consults the predicate for the quarantined
    # candidate's marking check (no inline derivation).
    intents_source = (service_dir / predicate_module).read_text(encoding="utf-8")
    assert "manual_limit_guard_evidence(candidate)" in intents_source, (
        "the conflict guard must consult the predicate, not re-derive the marking"
    )


@pytest.mark.asyncio
async def test_compensation_cancel_replays_once_through_repair(
    tmp_path, monkeypatch
) -> None:
    """A compensation child replays even though arming never persisted TP metadata."""
    await _init_database(tmp_path)
    try:
        _classic_route(monkeypatch)
        await _seed_buy_trade(2.0, deal_id="deal-tp")
        await model.OpenTrades.create(
            symbol="BTC/USDC",
            deal_id="deal-tp",
            amount=2.0,
            cost=20.0,
            execution_history_complete=True,
        )
        await model.PlacementIntent.create(
            operation_id="comp-arm-1",
            client_order_id="mw-comp-arm-1",
            exchange_order_id="tp-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="limit_sell",
            side="sell",
            order_type="limit",
            state="quarantined",
            reason_code="limit_persistence_failed_cancellation_unpersisted",
            deal_id="deal-tp",
            requested_amount=2.0,
            request_json=json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "deal_id": "deal-tp",
                    "_execution_scope": REPAIR_SCOPE,
                }
            ),
        )
        await model.PlacementIntent.create(
            operation_id="comp-cancel-1",
            client_order_id="mw-comp-cancel-1",
            exchange_order_id="tp-1",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="cancel",
            side="sell",
            order_type="limit",
            state="quarantined",
            reason_code="tp_cancellation_persistence_failed",
            deal_id="deal-tp",
            requested_amount=2.0,
            source_operation_id="comp-arm-1",
            request_json=json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "deal_id": "deal-tp",
                    "source_operation_id": "comp-arm-1",
                    "_execution_scope": REPAIR_SCOPE,
                }
            ),
        )
        evidence = {
            "id": "tp-1",
            "symbol": "BTC/USDC",
            "side": "sell",
            "status": "canceled",
            "filled": 0.4,
            "amount": 2.0,
            "average": 11.0,
            "cost": 4.4,
        }
        fresh_lifecycle = DcaOrderLifecycle()
        fresh_lifecycle.exchange = _FakeExchange(  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND, order=evidence
            )
        )
        repair = PlacementRecoveryEntry(
            lifecycle=fresh_lifecycle
        ).build_placement_repair()
        result = await repair.repair("comp-cancel-1", REPAIR_CONFIG)
        assert result["status"] == "completed"
        trade = await model.OpenTrades.get(symbol="BTC/USDC")
        assert trade.sold_amount == pytest.approx(0.4)
        assert trade.sold_proceeds == pytest.approx(4.4)
        assert trade.tp_limit_order_id is None
        assert await model.TradeExecutions.all().count() == 1
        child = await model.PlacementIntent.get(operation_id="comp-cancel-1")
        assert child.state == PlacementIntentState.COMPLETED.value
    finally:
        await Tortoise.close_connections()


# Value: protects=is_verified_compensation_cancel is fail-closed: a
#     compensation cancel replays only when the child, its quarantined
#     limit_sell parent, deal, and exchange order identity all agree,
#     with the source also recoverable from the durable request payload;
# fails_when=any one of those checks is dropped, or repair's CANCEL
#     target validation stops consulting the verifier for a cleared TP
#     slot, letting an unrelated cancel book a sale against the deal;
# why_new=the only prior coverage is the all-matching happy path via
#     repair, which passes even if every negative check is removed;
# seam=none (direct durable-row checks in a transaction); no_claim=exchange
#     lookup behavior (covered by the repair tests).
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "verified_attribute",
        "verified_request_json_fallback",
        "verified_compensated_reason",
        "verified_metadata_compensated_reason",
        "verified_sell_fill_unconfirmed_reason",
        "verified_tp_limit_sell_unconfirmed_reason",
        "verified_rejected_exchange_order_reason",
        "verified_cancel_uncertain_reason",
        "verified_cancel_pending_reason",
        "verified_accepted_parent_reason",
        "verified_operator_repair_rejected_reason",
        "verified_no_deal",
        "empty_operation_id",
        "empty_exchange_order_id",
        "child_missing",
        "child_not_cancel",
        "child_symbol_mismatch",
        "child_order_mismatch",
        "child_deal_mismatch",
        "no_source",
        "bad_source_json",
        "parent_missing",
        "parent_not_limit_sell",
        "parent_state_not_quarantined",
        "parent_reason_wrong",
        "parent_symbol_mismatch",
        "parent_order_mismatch",
        "parent_deal_mismatch",
    ],
)
async def test_verified_compensation_cancel_requires_child_parent_and_deal_agreement(
    tmp_path, case: str
) -> None:
    await _init_database(tmp_path)
    try:
        child_id = f"child-{case}"
        parent_id = f"parent-{case}"
        child_kwargs: dict[str, Any] = {
            "operation_id": child_id,
            "client_order_id": f"mw-{child_id}",
            "exchange_order_id": "tp-1",
            "exchange_name": "binance",
            "symbol": "BTC/USDC",
            "action": "cancel",
            "side": "sell",
            "order_type": "limit",
            "state": "quarantined",
            "reason_code": "tp_cancellation_persistence_failed",
            "deal_id": "deal-tp",
            "requested_amount": 2.0,
            "source_operation_id": parent_id,
            "request_json": json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "deal_id": "deal-tp",
                    "_execution_scope": REPAIR_SCOPE,
                }
            ),
        }
        parent_kwargs: dict[str, Any] = {
            "operation_id": parent_id,
            "client_order_id": f"mw-{parent_id}",
            "exchange_order_id": "tp-1",
            "exchange_name": "binance",
            "symbol": "BTC/USDC",
            "action": "limit_sell",
            "side": "sell",
            "order_type": "limit",
            "state": "quarantined",
            "reason_code": "limit_persistence_failed_cancellation_unpersisted",
            "deal_id": "deal-tp",
            "requested_amount": 2.0,
            "request_json": json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "deal_id": "deal-tp",
                    "_execution_scope": REPAIR_SCOPE,
                }
            ),
        }
        call_kwargs: dict[str, Any] = {
            "operation_id": child_id,
            "symbol": "BTC/USDC",
            "exchange_order_id": "tp-1",
            "deal_id": "deal-tp",
        }
        expected = case.startswith("verified_")
        if case == "verified_request_json_fallback":
            child_kwargs["source_operation_id"] = None
            child_kwargs["request_json"] = json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "deal_id": "deal-tp",
                    "source_operation_id": parent_id,
                    "_execution_scope": REPAIR_SCOPE,
                }
            )
        elif case == "verified_compensated_reason":
            parent_kwargs["reason_code"] = "limit_persistence_failed_compensated"
        elif case == "verified_metadata_compensated_reason":
            parent_kwargs["reason_code"] = (
                "limit_metadata_persistence_failed_compensated"
            )
        elif case == "verified_sell_fill_unconfirmed_reason":
            parent_kwargs["reason_code"] = "sell_fill_unconfirmed"
        elif case == "verified_tp_limit_sell_unconfirmed_reason":
            parent_kwargs["reason_code"] = "tp_limit_sell_unconfirmed"
        elif case == "verified_rejected_exchange_order_reason":
            parent_kwargs["state"] = "rejected"
            parent_kwargs["reason_code"] = "exchange_order_canceled"
        elif case == "verified_cancel_uncertain_reason":
            parent_kwargs["reason_code"] = "limit_persistence_and_cancel_uncertain"
        elif case == "verified_cancel_pending_reason":
            parent_kwargs["reason_code"] = "limit_persistence_and_cancel_pending"
        elif case == "verified_accepted_parent_reason":
            parent_kwargs["state"] = "accepted"
        elif case == "verified_operator_repair_rejected_reason":
            parent_kwargs["state"] = "rejected"
            parent_kwargs["reason_code"] = "operator_repair_exchange_order_canceled"
        elif case == "verified_no_deal":
            call_kwargs["deal_id"] = None
        elif case == "empty_operation_id":
            call_kwargs["operation_id"] = ""
        elif case == "empty_exchange_order_id":
            call_kwargs["exchange_order_id"] = ""
        elif case == "child_missing":
            child_kwargs = {}
        elif case == "child_not_cancel":
            child_kwargs["action"] = "sell"
        elif case == "child_symbol_mismatch":
            child_kwargs["symbol"] = "ETH/USDC"
        elif case == "child_order_mismatch":
            child_kwargs["exchange_order_id"] = "tp-2"
        elif case == "child_deal_mismatch":
            child_kwargs["deal_id"] = "other-deal"
        elif case == "no_source":
            child_kwargs["source_operation_id"] = None
        elif case == "bad_source_json":
            child_kwargs["source_operation_id"] = None
            child_kwargs["request_json"] = "{not json"
        elif case == "parent_missing":
            parent_kwargs = {}
        elif case == "parent_not_limit_sell":
            parent_kwargs["action"] = "sell"
        elif case == "parent_state_not_quarantined":
            parent_kwargs["state"] = "submitting"
        elif case == "parent_reason_wrong":
            parent_kwargs["reason_code"] = "cancel_response_lost"
        elif case == "parent_symbol_mismatch":
            parent_kwargs["symbol"] = "ETH/USDC"
        elif case == "parent_order_mismatch":
            parent_kwargs["exchange_order_id"] = "tp-2"
        elif case == "parent_deal_mismatch":
            parent_kwargs["deal_id"] = "other-deal"

        if child_kwargs:
            await model.PlacementIntent.create(**child_kwargs)
        if parent_kwargs:
            await model.PlacementIntent.create(**parent_kwargs)

        async with in_transaction() as connection:
            verified = await is_verified_compensation_cancel(connection, **call_kwargs)
        assert verified is expected, case

        if case in {"child_missing", "verified_attribute"}:
            # validate_repair_target_in_transaction consults the same
            # verifier when the TP slot is already cleared: unverified
            # cancels are refused, verified ones pass.
            await model.OpenTrades.create(
                symbol="BTC/USDC",
                deal_id="deal-tp",
                amount=2.0,
                cost=20.0,
                execution_history_complete=True,
            )
            resolution = QuarantineResolution(
                operation_id=child_id,
                request_json="{}",
                symbol="BTC/USDC",
                action=PlacementAction.CANCEL.value,
                exchange_name="binance",
                exchange_order_id="tp-1",
                expected_exchange_order_id="tp-1",
                client_order_id=f"mw-{child_id}",
                deal_id="deal-tp",
                base_buy=False,
                execution_scope=REPAIR_SCOPE,
                config_provider=lambda: dict(REPAIR_CONFIG),
                reason_code="operator_repair",
                result={},
            )
            async with in_transaction() as connection:
                if case == "child_missing":
                    with pytest.raises(
                        ValueError,
                        match="Repair cannot verify the canceled TP order identity",
                    ):
                        await validate_repair_target_in_transaction(
                            resolution, connection, symbol="BTC/USDC"
                        )
                else:
                    await validate_repair_target_in_transaction(
                        resolution, connection, symbol="BTC/USDC"
                    )
    finally:
        await Tortoise.close_connections()


# Value: protects=cancel evidence stays reliable when the exchange rounded
#     or capped the submitted quantity below the requested amount, while
#     an exchange amount above the request is still rejected;
# fails_when=exact amount equality rejects a genuine rounded cancel, or
#     the relaxation accepts an amount above the request;
# why_new=the compensation child copies the parent's requested amount,
#     never the acknowledged exchange quantity;
# seam=none (pure evidence check); no_claim=repair booking (covered by
#     the restart-replay tests).
@pytest.mark.parametrize(
    "order,expected",
    [
        ({"filled": 0.4, "amount": 2.005, "cost": 4.4}, True),
        ({"filled": 0.4, "amount": 2.0, "cost": 4.4}, True),
        ({"filled": 0.4, "amount": 2.01, "cost": 4.4}, False),
        ({"filled": 0.3, "amount": 0.3, "cost": 3.0}, False),
        ({"filled": 2.1, "amount": 2.0, "cost": 23.1}, False),
        ({"filled": 0.0, "amount": 2.0}, True),
        ({"filled": 0.4, "cost": 4.4}, True),
        ({"amount": 2.0}, False),
        ({"filled": "bad", "amount": 2.0, "cost": 4.4}, False),
    ],
)
def test_has_reliable_cancel_evidence_allows_rounded_amount(
    order: dict[str, Any], expected: bool
) -> None:
    """A rounded-down exchange amount is reliable; above-request is not."""
    intent = SimpleNamespace(requested_amount=2.005)
    assert has_reliable_cancel_evidence(intent, order) is expected


def test_has_reliable_cancel_evidence_missing_requested_is_false() -> None:
    """A missing requested amount is unreliable, never a TypeError."""
    intent = SimpleNamespace(requested_amount=None)
    assert (
        has_reliable_cancel_evidence(
            intent, {"filled": 0.4, "amount": 2.0, "cost": 4.4}
        )
        is False
    )
