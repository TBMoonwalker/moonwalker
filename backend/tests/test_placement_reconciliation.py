"""Regression coverage for fail-closed placement reconciliation."""

from __future__ import annotations

import json
from collections.abc import Awaitable
from typing import Any
from unittest.mock import AsyncMock

import ccxt.async_support as ccxt
import model
import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.exchange.capabilities import (
    ExchangeOrderLookupResult,
    ExchangeOrderLookupStatus,
    exchange_execution_scope,
)
from service.orders.exchange.lookup import build_parsed_order_status
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
)
from service.orders.placement.reconciliation import PlacementReconciler
from service.orders.placement.recovery_entry import PlacementRecoveryEntry
from tortoise import Tortoise


async def _init_database(tmp_path) -> None:
    database_path = tmp_path / "placement-reconciliation.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()


class _FakeExchange:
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


async def _prepare_live_intent(
    service: PlacementIntentService,
    operation_id: str,
) -> Any:
    return await service.prepare(
        {
            "operation_id": operation_id,
            "symbol": "BTC/USDC",
            "total_amount": 1.0,
        },
        {"exchange": "binance", "market": "spot", "dry_run": False},
        action=PlacementAction.SELL,
        side="sell",
        order_type="market",
        requested_amount=1.0,
    )


def _reject_resume(*_args: Any) -> Awaitable[bool]:
    raise AssertionError("local persistence must not run")


@pytest.mark.asyncio
async def test_prepared_intent_is_rejected_without_exchange_lookup(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "prepared-sell")
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )

        summary = await PlacementReconciler(
            exchange,
            _reject_resume,
            service,
        ).reconcile({"exchange": "binance", "market": "spot", "dry_run": False})

        intent = await service.get(str(preparation.operation_id))
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "startup_confirmed_never_submitted"
        assert exchange.calls == []
        assert summary.ready is True
        assert summary.rejected == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_submitting_intent_is_rejected_only_after_typed_not_found(
    tmp_path,
) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "missing-sell")
        assert await service.claim_submission(preparation.operation_id) is True
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(
            exchange,
            _reject_resume,
            service,
        ).reconcile({"exchange": "binance", "market": "spot", "dry_run": False})

        intent = await service.get(str(preparation.operation_id))
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "exchange_identity_not_found"
        assert intent.reconciliation_attempts == 1
        assert exchange.calls[0]["client_order_id"] == preparation.client_order_id
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_canceled_partial_sell_stays_quarantined(tmp_path) -> None:
    """An exchange partial fill cannot be discarded as a rejected sell."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "partial-sell")
        assert await service.claim_submission(preparation.operation_id) is True
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"id": "42", "status": "canceled", "filled": 0.2},
            )
        )
        summary = await PlacementReconciler(
            exchange, _reject_resume, service
        ).reconcile({"exchange": "binance", "market": "spot", "dry_run": False})
        intent = await service.get(str(preparation.operation_id))
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert summary.ready is False
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"filled": True},
        {"filled": -1},
        {"filled": "nan"},
        {"filled": 0.4, "amount": 0.5, "cost": 4},
        {"filled": 0.4},
        {"filled": 0.4, "cost": "inf"},
        {"filled": 0.4, "cost": 4, "average": "inf"},
        {"filled": 1e-308, "cost": 1e308},
    ],
)
async def test_startup_cancel_unreliable_evidence_never_resumes(tmp_path, evidence):
    """Startup must not clear a TP or persist a fill from inconclusive evidence."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        prepared = await service.prepare(
            {"operation_id": "cancel-unsafe", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.CANCEL,
            side="sell",
            order_type="limit",
            requested_amount=1.0,
            exchange_order_id="tp1",
        )
        assert await service.claim_submission(prepared.operation_id)
        calls = []

        async def resume(intent, order, config):
            calls.append(order)
            await service.transition(
                intent.operation_id, PlacementIntentState.PERSISTED
            )
            return True

        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"id": "tp1", "status": "canceled", **evidence},
            )
        )
        summary = await PlacementReconciler(exchange, resume, service).reconcile(config)
        intent = await service.get(prepared.operation_id)
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert not summary.ready
        assert calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", [PlacementAction.SELL, PlacementAction.LIMIT_SELL, PlacementAction.CANCEL]
)
@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"filled": 0.5, "amount": 1.0},
        {"filled": 1.0, "amount": 2.0},
        {"filled": "bad", "amount": 1.0},
        {"filled": "nan", "amount": 1.0},
        {"filled": 1.0, "amount": "bad"},
        {"filled": 1.0, "amount": True},
    ],
)
async def test_startup_closed_sell_requires_complete_fill(tmp_path, action, evidence):
    """A terminal status alone does not prove the intended sell completed."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        prepared = await service.prepare(
            {"operation_id": "incomplete-sell", "symbol": "BTC/USDC"},
            config,
            action=action,
            side="sell",
            order_type="limit",
            requested_amount=1.0,
            exchange_order_id="tp1",
        )
        assert await service.claim_submission(prepared.operation_id)
        calls = []

        async def resume(intent, order, config):
            calls.append(order)
            await service.transition(
                intent.operation_id, PlacementIntentState.PERSISTED
            )
            return True

        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"id": "tp1", "status": "closed", **evidence},
            )
        )
        summary = await PlacementReconciler(exchange, resume, service).reconcile(config)
        assert (
            await service.get(prepared.operation_id)
        ).state == PlacementIntentState.QUARANTINED.value
        assert not summary.ready
        assert calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence", [{"filled": 0}, {"filled": 0.4, "amount": 1, "cost": 4}]
)
async def test_startup_cancel_with_reliable_evidence_resumes(tmp_path, evidence):
    """A confirmed zero or partial cancellation still reaches persistence."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        prepared = await service.prepare(
            {"operation_id": "valid-cancel", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.CANCEL,
            side="sell",
            order_type="limit",
            requested_amount=1,
            exchange_order_id="tp1",
        )
        assert await service.claim_submission(prepared.operation_id)
        calls = []

        async def resume(intent, order, config):
            calls.append(order)
            await service.transition(
                intent.operation_id, PlacementIntentState.PERSISTED
            )
            return True

        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"id": "tp1", "status": "canceled", **evidence},
            )
        )
        summary = await PlacementReconciler(exchange, resume, service).reconcile(config)
        assert summary.ready
        assert len(calls) == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "evidence,expected_ready",
    [({}, False), ({"filled": 0.5}, False), ({"filled": 1.0, "amount": 1.0}, True)],
)
async def test_startup_stored_filled_sell_requires_complete_evidence(
    tmp_path, evidence, expected_ready
):
    """A previously FILLED intent must still prove the whole durable quantity."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        prepared = await service.prepare(
            {"operation_id": "stored-fill", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.SELL,
            side="sell",
            order_type="market",
            requested_amount=1,
        )
        assert await service.claim_submission(prepared.operation_id)
        await service.transition(
            prepared.operation_id, PlacementIntentState.FILLED, result=evidence
        )
        calls = []

        async def resume(intent, order, config):
            calls.append(order)
            await service.transition(
                intent.operation_id, PlacementIntentState.PERSISTED
            )
            return True

        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        summary = await PlacementReconciler(exchange, resume, service).reconcile(config)
        assert summary.ready is expected_ready
        assert len(calls) == int(expected_ready)
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [None, "identity", "quantity", "proceeds"])
async def test_startup_replays_normalized_sell_only_with_matching_report(
    tmp_path, corrupt
):
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        prepared = await _prepare_live_intent(service, "normalized-sell")
        assert await service.claim_submission(prepared.operation_id)
        evidence = build_parsed_order_status(
            {
                "id": "sell-1",
                "symbol": "BTC/USDC",
                "side": "sell",
                "status": "closed",
                "filled": 1,
                "amount": 1,
                "cost": 120,
                "timestamp": 1,
            },
            None,
        )
        if corrupt == "identity":
            evidence["orderid"] = "other"
        elif corrupt == "quantity":
            evidence["total_amount"] = 0.5
        elif corrupt == "proceeds":
            evidence["ordersize"] = 60
        await service.transition(
            prepared.operation_id,
            PlacementIntentState.FILLED,
            exchange_order_id="sell-1",
            result=evidence,
        )
        calls = []

        async def resume(intent, order, config):
            calls.append(intent.operation_id)
            await service.transition(
                intent.operation_id, PlacementIntentState.PERSISTED
            )
            return True

        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.UNAVAILABLE)
        )
        summary = await PlacementReconciler(exchange, resume, service).reconcile(config)
        assert summary.ready is (corrupt is None)
        assert len(calls) == int(corrupt is None)
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_indeterminate_filled_intent_resumes_persistence_once(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "filled-sell")
        assert await service.claim_submission(preparation.operation_id) is True
        await service.transition(
            preparation.operation_id,
            PlacementIntentState.INDETERMINATE,
            reason_code="response_lost",
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={
                    "id": "exchange-sell-1",
                    "clientOrderId": preparation.client_order_id,
                    "status": "closed",
                    "filled": 1.0,
                    "amount": 1.0,
                },
            )
        )
        resumed: list[str] = []

        async def resume(
            intent: Any,
            _order: dict[str, Any],
            _config: dict[str, Any],
        ) -> bool:
            resumed.append(str(intent.operation_id))
            await service.transition(
                str(intent.operation_id),
                PlacementIntentState.PERSISTED,
            )
            return True

        summary = await PlacementReconciler(exchange, resume, service).reconcile(
            {"exchange": "binance", "market": "spot", "dry_run": False}
        )

        intent = await service.get(str(preparation.operation_id))
        assert intent.state == PlacementIntentState.COMPLETED.value
        assert intent.exchange_order_id == "exchange-sell-1"
        assert resumed == ["filled-sell"]
        assert summary.completed == 1
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_unavailable_lookup_quarantines_and_blocks_readiness(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "unknown-sell")
        assert await service.claim_submission(preparation.operation_id) is True
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.UNAVAILABLE,
                error_message="exchange timed out",
            )
        )

        summary = await PlacementReconciler(
            exchange,
            _reject_resume,
            service,
        ).reconcile({"exchange": "binance", "market": "spot", "dry_run": False})

        intent = await service.get(str(preparation.operation_id))
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "exchange_lookup_unavailable"
        assert summary.ready is False
        assert summary.action_required == ("unknown-sell",)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_existing_restored_quarantine_keeps_startup_blocked(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "restored-sell")
        await model.PlacementIntent.filter(
            operation_id=preparation.operation_id
        ).update(state=PlacementIntentState.RESTORED_QUARANTINED.value)
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(status=ExchangeOrderLookupStatus.NOT_FOUND)
        )

        summary = await PlacementReconciler(
            exchange,
            _reject_resume,
            service,
        ).reconcile({"exchange": "binance", "market": "spot", "dry_run": False})

        assert summary.inspected == 0
        assert summary.ready is False
        assert summary.action_required == ("restored-sell",)
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["submitting", "filled", "persisted"])
@pytest.mark.parametrize(
    "change",
    [
        {"dry_run": True},
        {"key": "other-account"},
        {"exchange_hostname": "other.example"},
        {"sandbox": True},
    ],
)
async def test_scope_change_blocks_lookup_and_saved_result_replay(
    tmp_path, state, change
):
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {
            "exchange": "binance",
            "market": "spot",
            "dry_run": False,
            "key": "test-key-original-account",
            "secret": "test-secret-scope-sentinel",
        }
        prepared = await service.prepare(
            {"operation_id": "scoped-buy", "symbol": "BTC/USDC", "amount": 1},
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
        )
        assert await service.claim_submission(prepared.operation_id)
        if state in {"filled", "persisted"}:
            await service.transition(
                prepared.operation_id,
                PlacementIntentState.FILLED,
                result={"id": "accepted-order"},
            )
        if state == "persisted":
            await service.transition(
                prepared.operation_id, PlacementIntentState.PERSISTED
            )
        original = await service.get(prepared.operation_id)
        original_json = original.request_json
        client_id = original.client_order_id
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                ExchangeOrderLookupStatus.FOUND, {"id": "accepted-order"}
            )
        )
        summary = await PlacementReconciler(
            exchange, _reject_resume, service
        ).reconcile({**config, **change})
        row = await service.get(prepared.operation_id)
        assert not summary.ready and summary.action_required == ("scoped-buy",)
        assert row.state == "quarantined"
        assert row.reason_code == "reconciliation_account_scope_unverified"
        assert row.request_json == original_json and row.client_order_id == client_id
        assert exchange.calls == []
        assert "test-secret-scope-sentinel" not in row.request_json
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action, order_type, side",
    [
        ("limit_sell", "limit", "sell"),
        ("buy", "market", "buy"),
    ],
)
async def test_legacy_unscoped_persisted_intent_completes_without_lookup(
    tmp_path,
    action: str,
    order_type: str,
    side: str,
) -> None:
    """Intents persisted before the account-scope field existed must not lock startup.

    A persisted intent already committed its local business state, so
    completing it performs no exchange I/O and needs no verified account
    binding. Quarantining it instead keeps the fail-closed startup gate
    permanently red after an in-place upgrade.
    """
    await _init_database(tmp_path)
    try:
        row = await model.PlacementIntent.create(
            operation_id=f"{action}-legacy-persisted",
            client_order_id="mw-legacy-client",
            symbol="BTC/USDC",
            exchange_name="binance",
            action=action,
            side=side,
            order_type=order_type,
            state="persisted",
            request_json='{"symbol":"BTC/USDC","total_amount":1.0}',
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="lookup must not run for a persisted intent",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(
            {"exchange": "binance", "market": "spot", "dry_run": False}
        )

        await row.refresh_from_db()
        assert row.state == PlacementIntentState.COMPLETED.value
        assert row.reason_code is None
        assert exchange.calls == []
        assert summary.completed == 1
        assert summary.quarantined == 0
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_legacy_unscoped_result_stays_unresolved_without_invented_binding(
    tmp_path,
):
    await _init_database(tmp_path)
    try:
        row = await model.PlacementIntent.create(
            operation_id="old-buy",
            client_order_id="original-client",
            symbol="BTC/USDC",
            exchange_name="binance",
            action="buy",
            side="buy",
            order_type="market",
            state="filled",
            request_json='{"symbol":"BTC/USDC"}',
            result_json='{"id":"old-accepted-order"}',
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(ExchangeOrderLookupStatus.FOUND)
        )
        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(
            {"exchange": "binance", "dry_run": False}
        )
        await row.refresh_from_db()
        assert not summary.ready and row.state == "quarantined"
        assert row.request_json == '{"symbol":"BTC/USDC"}'
        assert row.result_json == '{"id":"old-accepted-order"}'
        assert exchange.calls == []
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("known_id", "lookup_identity", "expected_state"),
    [
        ("exchange-1", {"id": "exchange-1"}, "rejected"),
        ("exchange-1", {"id": "exchange-1", "symbol": "ETH/USDC"}, "quarantined"),
        ("exchange-1", {"id": "exchange-1", "side": "buy"}, "quarantined"),
        (
            "exchange-1",
            {"id": "exchange-1", "symbol": "BTC/USDC", "side": "sell"},
            "rejected",
        ),
        ("exchange-1", {"id": "wrong"}, "quarantined"),
        (None, {"clientOrderId": "match-client"}, "rejected"),
        (None, {"info": {"orderLinkId": "match-client"}}, "rejected"),
        (None, {"clientOrderId": "wrong"}, "quarantined"),
        (None, {"id": "unbound"}, "quarantined"),
    ],
)
async def test_startup_lookup_requires_matching_durable_identity(
    tmp_path, known_id: str | None, lookup_identity: dict[str, Any], expected_state: str
) -> None:
    """A different exchange order cannot release or apply a pending placement."""
    from service.orders.exchange.capabilities import exchange_execution_scope

    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await model.PlacementIntent.create(
            operation_id="identity-check",
            client_order_id="match-client",
            exchange_order_id=known_id,
            exchange_name="binance",
            symbol="BTC/USDC",
            action="sell",
            side="sell",
            order_type="market",
            state="submitting",
            requested_amount=1,
            request_json=json.dumps(
                {"_execution_scope": exchange_execution_scope(config)}
            ),
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.FOUND,
                order={"status": "canceled", "filled": 0, **lookup_identity},
            )
        )
        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)
        intent = await model.PlacementIntent.get(operation_id="identity-check")
        assert intent.state == expected_state
        assert summary.ready is (expected_state == "rejected")
        if expected_state == "quarantined":
            assert intent.reason_code == "exchange_identity_mismatch"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_startup_lookup_miss_keeps_an_acknowledged_manual_limit_quarantined(
    tmp_path,
) -> None:
    """Re-review round-7 P0: startup must not release an acknowledged manual limit.

    The double-write-failure arming path (armed-slot write AND quarantine
    write both fail) leaves the row ACCEPTED carrying the exchange order id
    — the order may still be live. A NOT_FOUND startup lookup must quarantine
    the row under the recovery reason instead of releasing the reservation
    and placement guard; the repair guard, notice, card, and startup gate
    then own it until an operator resolves it.
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await model.PlacementIntent.create(
            operation_id="manual-limit-startup-miss",
            client_order_id="mw-manual-limit-startup",
            exchange_order_id="manual-limit-7788",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="buy",
            side="buy",
            order_type="limit",
            state="accepted",
            deal_id="deal-1",
            requested_quote=25.0,
            requested_amount=0.26,
            request_json=json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "ordersize": 25.0,
                    "manual_order_type": "limit",
                    "limit_price": 95.0,
                    "_execution_scope": exchange_execution_scope(config),
                }
            ),
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(
            operation_id="manual-limit-startup-miss"
        )
        assert intent.state == PlacementIntentState.QUARANTINED.value, (
            "a lookup miss must never release an acknowledged manual limit"
        )
        assert intent.reason_code == "manual_limit_arming_unconfirmed"
        assert summary.ready is False
        assert summary.action_required == ("manual-limit-startup-miss",)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_startup_lookup_miss_still_rejects_unmarked_limit_rows(
    tmp_path,
) -> None:
    """The round-7 P0 guard is marking-scoped.

    Rows without the t2 manual-order marking (e.g. automated price-capped
    safety buys, which share the buy/buy/limit shape) keep the pinned
    NOT_FOUND -> REJECTED release contract (round-4 P1 scoping).
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await model.PlacementIntent.create(
            operation_id="automated-limit-startup-miss",
            client_order_id="mw-automated-limit",
            exchange_order_id="automated-limit-7788",
            exchange_name="binance",
            symbol="BTC/USDC",
            action="buy",
            side="buy",
            order_type="limit",
            state="accepted",
            deal_id="deal-2",
            requested_quote=25.0,
            requested_amount=0.26,
            request_json=json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "ordersize": 25.0,
                    "_execution_scope": exchange_execution_scope(config),
                }
            ),
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(
            operation_id="automated-limit-startup-miss"
        )
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "exchange_identity_not_found"
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_startup_lookup_miss_rejects_never_acked_manual_limit_rows(
    tmp_path,
) -> None:
    """Re-review round-8 P1: the startup NOT_FOUND predicate requires durable
    acknowledgment evidence.

    A client-ID-only SUBMITTING row (the process died after claiming
    submission, before the exchange call) was never acknowledged; a
    definitive lookup miss must release it (the existing contract), not
    quarantine it as 'acknowledged' — which would drag the whole instance
    into recovery mode and tell the operator the exchange acknowledged an
    order it never received.
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await model.PlacementIntent.create(
            operation_id="manual-limit-never-acked",
            client_order_id="mw-t23-never-acked",
            exchange_order_id=None,
            exchange_name="binance",
            symbol="BTC/USDC",
            action="buy",
            side="buy",
            order_type="limit",
            state="submitting",
            deal_id="deal-3",
            requested_quote=25.0,
            requested_amount=0.26,
            request_json=json.dumps(
                {
                    "symbol": "BTC/USDC",
                    "ordersize": 25.0,
                    "manual_order_type": "limit",
                    "limit_price": 95.0,
                    "_execution_scope": exchange_execution_scope(config),
                }
            ),
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(
            operation_id="manual-limit-never-acked"
        )
        assert intent.state == PlacementIntentState.REJECTED.value, (
            "a never-acknowledged row must release, not enter recovery mode"
        )
        assert intent.reason_code == "exchange_identity_not_found"
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


async def _create_limit_sell_intent(
    *,
    operation_id: str,
    state: str,
    exchange_order_id: str | None,
    request: dict[str, Any],
    config: dict[str, Any],
    reason_code: str | None = None,
) -> Any:
    """Stage one limit-sell intent with the given recorded request."""
    return await model.PlacementIntent.create(
        operation_id=operation_id,
        client_order_id=f"mw-{operation_id}",
        exchange_order_id=exchange_order_id,
        exchange_name="binance",
        symbol="BTC/USDC",
        action="limit_sell",
        side="sell",
        order_type="limit",
        state=state,
        deal_id="deal-1",
        reason_code=reason_code,
        requested_amount=0.26,
        request_json=json.dumps(
            {
                "symbol": "BTC/USDC",
                **request,
                "_execution_scope": exchange_execution_scope(config),
            }
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sell_reason", "limit_price"),
    [
        ("take_profit_prearm", 95.0),
        ("take_profit", 95.0),
        ("trailing_take_profit", None),
    ],
)
async def test_startup_lookup_miss_keeps_acknowledged_tp_limit_sell_quarantined(
    tmp_path, sell_reason: str, limit_price: float | None
) -> None:
    """An acknowledged TP sell may still be live on a lookup miss.

    Proactive pre-arm and engine take-profit limit sells both record TP
    evidence in the durable request; a typed NOT_FOUND must quarantine
    the row (keeping its exchange id) instead of retiring it as
    REJECTED, which would let a fresh arm duplicate the protective sell.
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        request: dict[str, Any] = {
            "type_sell": "order_sell",
            "sell_reason": sell_reason,
            "total_amount": 0.26,
        }
        if limit_price is not None:
            request["limit_price"] = limit_price
        await _create_limit_sell_intent(
            operation_id="tp-limit-startup-miss",
            state="accepted",
            exchange_order_id="tp-7788",
            request=request,
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(operation_id="tp-limit-startup-miss")
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "tp_limit_sell_unconfirmed"
        assert intent.exchange_order_id == "tp-7788"
        assert summary.ready is False
        assert summary.action_required == ("tp-limit-startup-miss",)
    finally:
        await Tortoise.close_connections()


# Value: protects=an interrupted startup must not lose a durable
#     acknowledgment: mark_reconciling persists RECONCILING (preserving
#     reason_code=local_finalization_pending) before the lookup, so a
#     restart sees a no-exchange-id TP row that must still quarantine;
#     fails_when=the predicate counts local_finalization_pending only
#     for ACCEPTED rows, releasing the row as REJECTED on NOT_FOUND
#     and letting a fresh arm duplicate the protective sell;
#     why_new=existing acknowledged-TP tests use ACCEPTED rows with an
#     exchange order id; seam=none; no_claim=fake exchange lookup only.
@pytest.mark.asyncio
async def test_startup_lookup_miss_keeps_reconciling_tp_limit_sell_quarantined(
    tmp_path,
) -> None:
    """A restart after mark_reconciling keeps TP acknowledgment evidence.

    The exchange accepted the submission but returned no order id, so
    the durable evidence is ``local_finalization_pending`` on a row
    already moved to RECONCILING. A lookup miss must quarantine it,
    not release it as REJECTED.
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="tp-reconciling-startup-miss",
            state="reconciling",
            exchange_order_id=None,
            request={
                "type_sell": "order_sell",
                "sell_reason": "take_profit_prearm",
                "limit_price": 95.0,
                "total_amount": 0.26,
            },
            config=config,
            reason_code="local_finalization_pending",
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(
            operation_id="tp-reconciling-startup-miss"
        )
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "tp_limit_sell_unconfirmed"
        assert summary.ready is False
        assert summary.action_required == ("tp-reconciling-startup-miss",)
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recorded_request",
    [
        {"type_sell": "order_sell", "total_amount": 0.26},
        {"type_sell": "order_sell", "sell_reason": "take_profit", "total_amount": 0.26},
        {"type_sell": "order_sell", "sell_reason": "signal_exit", "total_amount": 0.26},
    ],
)
async def test_startup_lookup_miss_keeps_ambiguous_acknowledged_limit_sell_quarantined(
    tmp_path, recorded_request: dict[str, Any]
) -> None:
    """Acknowledged limit sells with unprovable evidence fail closed.

    A missing or unknown sell_reason, or take_profit without a positive
    limit_price, cannot prove the row is an ordinary sell, so a lookup
    miss quarantines it rather than guessing.
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="ambiguous-limit-startup-miss",
            state="accepted",
            exchange_order_id="ambiguous-7788",
            request=recorded_request,
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(
            operation_id="ambiguous-limit-startup-miss"
        )
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "tp_limit_sell_unconfirmed"
        assert summary.ready is False
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sell_reason", ["stop_loss", "manual_sell", "autopilot_timeout"]
)
async def test_startup_lookup_miss_still_rejects_ordinary_limit_sells(
    tmp_path, sell_reason: str
) -> None:
    """Proven non-TP limit sells keep the definitive-miss release."""
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="ordinary-limit-startup-miss",
            state="accepted",
            exchange_order_id="ordinary-7788",
            request={
                "type_sell": "order_sell",
                "sell_reason": sell_reason,
                "total_amount": 0.26,
            },
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(
            operation_id="ordinary-limit-startup-miss"
        )
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "exchange_identity_not_found"
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_startup_lookup_miss_rejects_never_acked_tp_limit_sell(tmp_path) -> None:
    """A never-acknowledged TP submission keeps the definitive-miss release."""
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="tp-limit-never-acked",
            state="submitting",
            exchange_order_id=None,
            request={
                "type_sell": "order_sell",
                "sell_reason": "take_profit_prearm",
                "limit_price": 95.0,
                "total_amount": 0.26,
            },
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(operation_id="tp-limit-never-acked")
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "exchange_identity_not_found"
        assert summary.ready is True
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_startup_lookup_miss_keeps_accepted_no_id_tp_limit_sell_quarantined(
    tmp_path,
) -> None:
    """An ACCEPTED row recorded without an id is still acknowledgment evidence.

    PlacementWorkflow records an exchange-accepted submission that returned
    no order id as ACCEPTED with reason local_finalization_pending (and
    keeps the client order id). A client-ID NOT_FOUND on restart must not
    release such a TP sell as never-acknowledged; only a genuinely
    unacknowledged (e.g. SUBMITTING) submission keeps the miss release.
    """
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="tp-limit-accepted-no-id",
            state="accepted",
            exchange_order_id=None,
            reason_code="local_finalization_pending",
            request={
                "type_sell": "order_sell",
                "sell_reason": "take_profit_prearm",
                "limit_price": 95.0,
                "total_amount": 0.26,
            },
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(operation_id="tp-limit-accepted-no-id")
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "tp_limit_sell_unconfirmed"
        assert intent.exchange_order_id is None
        assert summary.ready is False
    finally:
        await Tortoise.close_connections()


# Value: protects=the pre-mapped 'tp' alias proves TP without a price and
#     the 'sl' alias proves an ordinary sell, on the startup miss path;
#     fails_when=alias reasons are dropped from the TP/non-TP sets, making
#     'tp' ambiguous-rejectable or 'sl' quarantined;
# why_new=existing startup tests use only long-form reason strings;
#     seam=none; no_claim=fake exchange lookup only; no real venue is hit.
@pytest.mark.asyncio
async def test_startup_lookup_miss_tp_alias_quarantines_and_sl_alias_rejects(
    tmp_path,
) -> None:
    """P2: 'tp' without a price stays quarantined; 'sl' keeps the release."""
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="tp-alias-startup-miss",
            state="accepted",
            exchange_order_id="tp-alias-7788",
            request={
                "type_sell": "order_sell",
                "sell_reason": "tp",
                "total_amount": 0.26,
            },
            config=config,
        )
        await _create_limit_sell_intent(
            operation_id="sl-alias-startup-miss",
            state="accepted",
            exchange_order_id="sl-alias-7788",
            request={
                "type_sell": "order_sell",
                "sell_reason": "sl",
                "total_amount": 0.26,
            },
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        tp_intent = await model.PlacementIntent.get(
            operation_id="tp-alias-startup-miss"
        )
        assert tp_intent.state == PlacementIntentState.QUARANTINED.value
        assert tp_intent.reason_code == "tp_limit_sell_unconfirmed"
        sl_intent = await model.PlacementIntent.get(
            operation_id="sl-alias-startup-miss"
        )
        assert sl_intent.state == PlacementIntentState.REJECTED.value
        assert sl_intent.reason_code == "exchange_identity_not_found"
        assert summary.ready is False
        assert summary.rejected == 1
        assert summary.quarantined == 1
        assert set(summary.action_required) == {"tp-alias-startup-miss"}
    finally:
        await Tortoise.close_connections()


# Value: protects=a never-acknowledged ambiguous limit sell (SUBMITTING, no
#     exchange id, no sell_reason) still releases on a definitive miss;
#     fails_when=unacknowledged rows are quarantined as if acknowledged,
#     blocking startup for an order the exchange never received;
# why_new=existing never-acked tests use TP evidence; ambiguous ones are
#     acknowledged; seam=none; no_claim=fake exchange lookup only.
@pytest.mark.asyncio
async def test_startup_lookup_miss_rejects_never_acked_ambiguous_limit_sell(
    tmp_path,
) -> None:
    """P5: unacknowledged ambiguity keeps the exchange_identity_not_found release."""
    await _init_database(tmp_path)
    try:
        config = {"exchange": "binance", "market": "spot", "dry_run": False}
        await _create_limit_sell_intent(
            operation_id="ambiguous-never-acked",
            state="submitting",
            exchange_order_id=None,
            request={"type_sell": "order_sell", "total_amount": 0.26},
            config=config,
        )
        exchange = _FakeExchange(
            ExchangeOrderLookupResult(
                status=ExchangeOrderLookupStatus.NOT_FOUND,
                error_message="order does not exist",
            )
        )

        summary = await PlacementReconciler(exchange, _reject_resume).reconcile(config)

        intent = await model.PlacementIntent.get(operation_id="ambiguous-never-acked")
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "exchange_identity_not_found"
        assert summary.ready is True
        assert summary.rejected == 1
    finally:
        await Tortoise.close_connections()


class _NotFoundCcxtStub:
    """CCXT boundary stub reporting every order as absent; never submits."""

    id = "binance"

    def __init__(self) -> None:
        self.markets = {
            "BTC/USDC": {
                "id": "BTCUSDC",
                "symbol": "BTC/USDC",
                "spot": True,
                "active": True,
            }
        }
        self.fetch_calls: list[tuple[str, str]] = []
        self.close_calls = 0

    def market(self, symbol: str) -> dict[str, Any]:
        return self.markets[symbol]

    async def fetch_order(
        self, order_id: str, symbol: Any = None, params: Any = None
    ) -> dict[str, Any]:
        self.fetch_calls.append((str(order_id), str(symbol)))
        raise ccxt.OrderNotFound(f"order {order_id} not found")

    async def close(self) -> None:
        self.close_calls += 1


@pytest.mark.asyncio
async def test_entry_reconcile_rejects_accepted_intent_when_venue_reports_not_found(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production wiring: an accepted intent absent on the venue is rejected.

    Drives the real PlacementRecoveryEntry.reconcile_placement_intents over a
    fresh DcaOrderLifecycle with a CCXT-boundary stub (the
    test_manual_orders_proof.py pattern), not PlacementReconciler directly:
    the entry must build the reconciler through the protocol, reject the
    intent on typed NOT_FOUND evidence, and close the shared exchange.
    """
    await _init_database(tmp_path)
    try:
        config: dict[str, Any] = {
            "exchange": "binance",
            "market": "spot",
            "dry_run": False,
        }
        service = PlacementIntentService()
        preparation = await _prepare_live_intent(service, "accepted-missing")
        assert await service.claim_submission(preparation.operation_id) is True
        await service.transition(
            preparation.operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="missing-1",
        )

        stub = _NotFoundCcxtStub()
        lifecycle = DcaOrderLifecycle()
        lifecycle.exchange.exchange = stub  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
        monkeypatch.setattr(lifecycle.exchange, "_ensure_exchange", AsyncMock())
        monkeypatch.setattr(lifecycle.exchange, "_ensure_markets_loaded", AsyncMock())

        summary = await PlacementRecoveryEntry(
            lifecycle=lifecycle
        ).reconcile_placement_intents(config)

        assert summary.ready is True
        assert summary.inspected == 1
        assert summary.rejected == 1
        assert summary.completed == 0

        intent = await service.get(str(preparation.operation_id))
        assert intent.state == PlacementIntentState.REJECTED.value
        assert intent.reason_code == "exchange_identity_not_found"
        assert intent.reconciliation_attempts == 1

        assert stub.fetch_calls == [("missing-1", "BTC/USDC")]
        assert stub.close_calls == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_entry_reconcile_keeps_acknowledged_tp_sell_quarantined_across_restarts(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production wiring: an acknowledged TP sell survives a lookup miss.

    Drives the real PlacementRecoveryEntry.reconcile_placement_intents over
    fresh DcaOrderLifecycle instances with a CCXT-boundary stub reporting
    NOT_FOUND. The TP sell must stay durably quarantined with its operation
    and exchange ids, keep blocking readiness and placement, and a second
    restart must not look it up or resubmit anything.
    """
    await _init_database(tmp_path)
    try:
        config: dict[str, Any] = {
            "exchange": "binance",
            "market": "spot",
            "dry_run": False,
        }
        service = PlacementIntentService()
        await _create_limit_sell_intent(
            operation_id="tp-startup-miss",
            state="accepted",
            exchange_order_id="tp-7788",
            request={
                "type_sell": "order_sell",
                "sell_reason": "take_profit_prearm",
                "limit_price": 95.0,
                "total_amount": 0.26,
            },
            config=config,
        )

        def _wired_lifecycle(stub: _NotFoundCcxtStub) -> DcaOrderLifecycle:
            lifecycle = DcaOrderLifecycle()
            lifecycle.exchange.exchange = stub  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
            monkeypatch.setattr(lifecycle.exchange, "_ensure_exchange", AsyncMock())
            monkeypatch.setattr(
                lifecycle.exchange, "_ensure_markets_loaded", AsyncMock()
            )
            return lifecycle

        first_stub = _NotFoundCcxtStub()
        first = await PlacementRecoveryEntry(
            lifecycle=_wired_lifecycle(first_stub)
        ).reconcile_placement_intents(config)

        assert first.ready is False
        assert first.inspected == 1
        assert first.rejected == 0
        assert first.action_required == ("tp-startup-miss",)
        intent = await service.get("tp-startup-miss")
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.reason_code == "tp_limit_sell_unconfirmed"
        assert intent.exchange_order_id == "tp-7788"
        assert intent.client_order_id == "mw-tp-startup-miss"
        assert first_stub.fetch_calls == [("tp-7788", "BTC/USDC")]

        # The quarantined TP sell blocks a fresh arm for the symbol.
        fresh_arm = await service.prepare(
            {
                "operation_id": "fresh-tp-arm",
                "symbol": "BTC/USDC",
                "total_amount": 0.26,
            },
            config,
            action=PlacementAction.LIMIT_SELL,
            side="sell",
            order_type="limit",
            requested_amount=0.26,
        )
        assert fresh_arm.blocked_by_conflict is True
        assert fresh_arm.operation_id == "tp-startup-miss"

        second_stub = _NotFoundCcxtStub()
        second = await PlacementRecoveryEntry(
            lifecycle=_wired_lifecycle(second_stub)
        ).reconcile_placement_intents(config)

        assert second.ready is False
        assert second.inspected == 0
        assert second.action_required == ("tp-startup-miss",)
        assert second_stub.fetch_calls == []
        intent = await service.get("tp-startup-miss")
        assert intent.state == PlacementIntentState.QUARANTINED.value
        assert intent.exchange_order_id == "tp-7788"
    finally:
        await Tortoise.close_connections()
