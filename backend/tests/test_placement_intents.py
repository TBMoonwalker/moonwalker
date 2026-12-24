"""Regression coverage for crash-safe exchange placement intents."""

from __future__ import annotations

import json

import model
import pytest
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentService,
    PlacementIntentState,
    mark_placement_persisted_in_transaction,
)
from service.orders.placement.workflow import PlacementStartStatus, PlacementWorkflow
from tortoise import Tortoise
from tortoise.transactions import in_transaction


async def _init_database(tmp_path) -> None:
    database_path = tmp_path / "placement-intents.sqlite"
    await Tortoise.init(
        db_url=f"sqlite://{database_path}",
        modules={"models": ["model"]},
    )
    await Tortoise.generate_schemas()


@pytest.mark.asyncio
# Value: protects=buy request recovery and sizing context survives storage;
# fails_when=allow-list omits recovery fields or admits secret credentials;
# why_new=existing assertion covers only symbol and credential omission;
# seam=none
async def test_prepare_claim_is_durable_sanitized_and_single_owner(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        order = {
            "operation_id": "buy-operation-1",
            "symbol": "BTC/USDC",
            "side": "buy",
            "ordertype": "market",
            "ordersize": 25.0,
            "so_percentage": -4.5,
            "signal_name": "asap",
            "strategy_name": "ema_low",
            "strategy_slug": "ema_low",
            "strategy_version": 2,
            "timeframe": "15m",
            "metadata_json": '{"source":"recovery"}',
            "baseline_order_size": 20.0,
            "entry_size_applied": True,
            "entry_size_reason_code": "entry_scaled",
            "entry_size_fallback_applied": False,
            "entry_size_fallback_reason": "",
            "api_key": "must-not-be-persisted",
            "secret": "must-not-be-persisted",
        }

        first = await service.prepare(
            order,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        duplicate = await service.prepare(
            dict(order),
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )

        assert first.operation_id == "buy-operation-1"
        assert first.client_order_id == duplicate.client_order_id
        assert first.client_order_id is not None
        assert len(first.client_order_id) <= 36
        assert await service.claim_submission(first.operation_id) is True
        assert await service.claim_submission(duplicate.operation_id) is False

        persisted = await model.PlacementIntent.get(operation_id="buy-operation-1")
        request_payload = json.loads(persisted.request_json)
        assert request_payload["symbol"] == "BTC/USDC"
        for key in (
            "so_percentage",
            "signal_name",
            "strategy_name",
            "strategy_slug",
            "strategy_version",
            "timeframe",
            "metadata_json",
            "baseline_order_size",
            "entry_size_applied",
            "entry_size_reason_code",
            "entry_size_fallback_applied",
            "entry_size_fallback_reason",
        ):
            assert request_payload[key] == order[key]
        assert "api_key" not in request_payload
        assert "secret" not in request_payload
        assert persisted.state == PlacementIntentState.SUBMITTING.value
        await service.transition(
            first.operation_id,
            PlacementIntentState.ACCEPTED,
            result={**order, "id": "buy-1", "filled": None},
        )
        await service.transition(
            first.operation_id,
            PlacementIntentState.FILLED,
            result={"id": "buy-1", "filled": 0.25, "price": 100.0},
        )
        persisted = await model.PlacementIntent.get(operation_id=first.operation_id)
        result_payload = json.loads(persisted.result_json)
        assert result_payload["so_percentage"] == -4.5
        assert result_payload["strategy_slug"] == "ema_low"
        assert result_payload["filled"] == 0.25
        assert "secret" not in result_payload
        await service.transition(
            first.operation_id,
            PlacementIntentState.PERSISTED,
            result={"id": "buy-1", "so_percentage": -5.0, "filled": 0.3},
        )
        persisted = await model.PlacementIntent.get(operation_id=first.operation_id)
        result_payload = json.loads(persisted.result_json)
        assert result_payload["so_percentage"] == -5.0
        assert result_payload["strategy_slug"] == "ema_low"
        assert result_payload["baseline_order_size"] == 20.0
        assert result_payload["filled"] == 0.3
        assert "price" not in result_payload
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_fill_and_business_persistence_advance_monotonically(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await service.prepare(
            {
                "operation_id": "sell-operation-1",
                "symbol": "ETH/USDC",
                "total_amount": 1.0,
            },
            {"exchange": "binance", "dry_run": False},
            action=PlacementAction.SELL,
            side="sell",
            order_type="market",
            requested_amount=1.0,
        )

        assert await service.claim_submission(preparation.operation_id) is True
        await service.transition(
            preparation.operation_id,
            PlacementIntentState.FILLED,
            exchange_order_id="exchange-order-1",
            result={"status": "closed", "filled": 1.0},
        )
        async with in_transaction() as connection:
            await mark_placement_persisted_in_transaction(
                preparation.operation_id,
                connection,
            )
        await service.transition(
            preparation.operation_id,
            PlacementIntentState.COMPLETED,
        )

        persisted = await model.PlacementIntent.get(operation_id="sell-operation-1")
        assert persisted.state == PlacementIntentState.COMPLETED.value
        assert persisted.exchange_order_id == "exchange-order-1"
        assert json.loads(persisted.result_json)["filled"] == 1.0
        assert persisted.completed_at is not None
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_invalid_transition_and_operation_id_reuse_fail_closed(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        preparation = await service.prepare(
            {"operation_id": "shared-operation", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
        )

        with pytest.raises(ValueError, match="Invalid placement transition"):
            await service.transition(
                preparation.operation_id,
                PlacementIntentState.COMPLETED,
            )
        with pytest.raises(ValueError, match="reused with a different request"):
            await service.prepare(
                {"operation_id": "shared-operation", "symbol": "ETH/USDC"},
                config,
                action=PlacementAction.BUY,
                side="buy",
                order_type="market",
            )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_operation_id_reuse_with_changed_economic_payload_fails_closed(
    tmp_path,
) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        await service.prepare(
            {
                "operation_id": "economic-operation",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
                "deal_id": "deal-1",
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )

        with pytest.raises(ValueError, match="reused with a different request"):
            await service.prepare(
                {
                    "operation_id": "economic-operation",
                    "symbol": "BTC/USDC",
                    "ordersize": 50.0,
                    "deal_id": "deal-1",
                },
                config,
                action=PlacementAction.BUY,
                side="buy",
                order_type="market",
                requested_quote=50.0,
                reserved_quote=50.0,
            )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_conflicting_pending_prepare_rewrites_order_to_resolved_operation(
    tmp_path,
) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        pending_order = {
            "operation_id": "pending-buy",
            "symbol": "BTC/USDC",
            "ordersize": 25.0,
        }
        pending = await service.prepare(
            pending_order,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        assert await service.claim_submission(pending.operation_id) is True

        competing_order = {
            "operation_id": "new-buy",
            "symbol": "BTC/USDC",
            "ordersize": 25.0,
        }
        blocked = await service.prepare(
            competing_order,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )

        assert blocked.blocked_by_conflict is True
        assert blocked.operation_id == "pending-buy"
        assert competing_order["operation_id"] == "pending-buy"
        assert competing_order["client_order_id"] == pending.client_order_id
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_concurrent_prepare_accepts_only_volatile_payload_changes(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The unique-insert race revalidates stable economic identity."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        original = {
            "operation_id": "concurrent-operation",
            "symbol": "BTC/USDC",
            "ordersize": 25.0,
            "actual_pnl": -1.0,
            "current_price": 99.0,
            "metadata_json": '{"attempt":1}',
        }
        first = await service.prepare(
            original,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        await model.PlacementIntent.filter(operation_id=first.operation_id).update(
            state=PlacementIntentState.COMPLETED.value
        )

        async def miss_concurrent_row(**_kwargs):
            return None

        monkeypatch.setattr(
            model.PlacementIntent,
            "get_or_none",
            miss_concurrent_row,
        )
        retry = await service.prepare(
            {
                **original,
                "actual_pnl": -2.0,
                "current_price": 98.0,
                "metadata_json": '{"attempt":2}',
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=25.0,
            reserved_quote=25.0,
        )

        assert retry.operation_id == first.operation_id
        assert await model.PlacementIntent.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_indeterminate_buy_reservation_survives_process_lease(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await service.prepare(
            {
                "operation_id": "reserved-buy",
                "symbol": "BTC/USDC",
                "ordersize": 30.0,
            },
            {"exchange": "binance", "dry_run": False},
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
            requested_quote=30.0,
            reserved_quote=30.0,
        )
        assert await service.claim_submission(preparation.operation_id) is True
        await service.transition(
            preparation.operation_id,
            PlacementIntentState.INDETERMINATE,
            reason_code="response_lost",
        )

        CapitalBudgetService._leases.clear()
        runtime_state = await CapitalBudgetService().get_runtime_state(
            {
                "capital_max_fund": 100.0,
                "capital_reserve_safety_orders": False,
                "capital_budget_buffer_pct": 0.0,
            }
        )

        assert runtime_state["capital_pending_quote"] == pytest.approx(30.0)
        assert runtime_state["capital_available_quote"] == pytest.approx(70.0)
    finally:
        CapitalBudgetService._leases.clear()
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_exchange_demo_requires_a_scoped_durable_intent(tmp_path) -> None:
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        preparation = await service.prepare(
            {"symbol": "BTC/USDC"},
            {
                "exchange": "binance",
                "dry_run": True,
                "key": "demo-key",
                "secret": "test-secret-scope-sentinel",
            },
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
        )
        assert preparation.intent is not None
        assert preparation.operation_id
        assert preparation.client_order_id
        stored = await service.get(preparation.operation_id)
        assert stored.state == "prepared"
        assert "credential-demo-v1:" in stored.request_json
        assert "demo-key" not in stored.request_json
        assert "test-secret-scope-sentinel" not in stored.request_json
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_new_operation_reuses_pending_symbol_action(tmp_path) -> None:
    """A fresh ticker identity must not bypass an accepted pending buy."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        first_order = {
            "operation_id": "buy-pending-first",
            "symbol": "BTC/USDC",
        }
        first = await service.prepare(
            first_order,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
        )
        assert await service.claim_submission(first.operation_id) is True
        await service.transition(
            first.operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="exchange-buy-pending",
        )

        next_order = {
            "operation_id": "buy-new-ticker-identity",
            "symbol": "BTC/USDC",
        }
        reused = await service.prepare(
            next_order,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
        )

        assert reused.operation_id == "buy-pending-first"
        assert next_order["operation_id"] == "buy-pending-first"
        assert reused.blocked_by_conflict is True
        assert await model.PlacementIntent.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_action", "next_action", "first_side", "next_side"),
    [
        (
            PlacementAction.SELL,
            PlacementAction.LIMIT_SELL,
            "sell",
            "sell",
        ),
        (
            PlacementAction.BUY,
            PlacementAction.SELL,
            "buy",
            "sell",
        ),
    ],
)
async def test_pending_exposure_blocks_other_action_types(
    tmp_path,
    first_action: PlacementAction,
    next_action: PlacementAction,
    first_side: str,
    next_side: str,
) -> None:
    """Hot-reloaded execution modes must not bypass a pending symbol barrier."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        first_order = {
            "operation_id": f"{first_action}-pending",
            "symbol": "BTC/USDC",
        }
        first = await service.prepare(
            first_order,
            config,
            action=first_action,
            side=first_side,
            order_type="market",
        )
        assert await service.claim_submission(first.operation_id) is True
        await service.transition(
            first.operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id="exchange-pending",
        )

        next_order = {
            "operation_id": f"{next_action}-fresh",
            "symbol": "BTC/USDC",
        }
        blocked = await service.prepare(
            next_order,
            config,
            action=next_action,
            side=next_side,
            order_type=(
                "limit" if next_action == PlacementAction.LIMIT_SELL else "market"
            ),
        )

        assert blocked.operation_id == first.operation_id
        assert next_order["operation_id"] == first.operation_id
        assert blocked.blocked_by_conflict is True
        assert await model.PlacementIntent.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value: protects=the deal's journal guard while a quarantined manual-limit
# venue order is unresolved — a fresh arm or an engine sell would otherwise
# race the live order;
# fails_when=the pending query skips terminal quarantined rows;
# why_new=existing conflict coverage stages non-terminal pending rows only;
# seam=none
async def test_quarantined_manual_limit_buy_keeps_blocking_competing_placements(
    tmp_path,
) -> None:
    """Re-review P0: the arming-failure quarantine keeps the journal guard.

    Pre-quarantine the unmonitored order's row was non-terminal and the
    pending query blocked competing placements; the quarantine transition
    must not silently drop that guard. A quarantined manual-limit BUY row
    keeps blocking fresh buys and sells until repair/dismiss releases it;
    CANCEL placements never conflicted with buy rows and stay unblocked.
    """
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        # The t2 marking contract: manual limit buys persist the
        # manual_order_type marker; the round-4 scoping keys on it.
        quarantined = await service.prepare(
            {
                "operation_id": "quarantined-limit-arm",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
                "manual_order_type": "limit",
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="limit",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        await service.transition(
            quarantined.operation_id,
            PlacementIntentState.QUARANTINED,
            reason_code="manual_limit_arming_unconfirmed",
        )

        fresh_buy = await service.prepare(
            {
                "operation_id": "fresh-limit-buy",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="limit",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        assert fresh_buy.blocked_by_conflict is True
        assert fresh_buy.operation_id == "quarantined-limit-arm"

        engine_sell = await service.prepare(
            {"operation_id": "fresh-engine-sell", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.SELL,
            side="sell",
            order_type="market",
        )
        assert engine_sell.blocked_by_conflict is True
        assert engine_sell.operation_id == "quarantined-limit-arm"

        cancel = await service.prepare(
            {"operation_id": "fresh-cancel", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.CANCEL,
            side="buy",
            order_type="market",
        )
        assert cancel.blocked_by_conflict is False, (
            "cancels never conflicted with buy placements; parity preserved"
        )

        # The operator repair/dismiss exit lifts the guard.
        await service.release_quarantine(
            "quarantined-limit-arm",
            PlacementIntentState.REJECTED,
            reason_code="operator_dismissed",
        )
        after_release = await service.prepare(
            {
                "operation_id": "after-release-buy",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="limit",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        assert after_release.blocked_by_conflict is False
        assert after_release.operation_id == "after-release-buy"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value: protects=exposure placements while a TP limit_sell or its cancel
#     is quarantined after failed compensation — the unbooked fill may
#     still be pending, so arming again would use stale holdings;
# fails_when=the pending query skips terminal quarantined sell/cancel rows;
# why_new=existing quarantine coverage stages manual-limit buys only;
# seam=none
async def test_quarantined_tp_limit_sell_keeps_blocking_exposure_placements(
    tmp_path,
) -> None:
    """Failed compensation keeps the journal guard until repair/dismiss."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        parent = await service.prepare(
            {
                "operation_id": "quarantined-tp-limit",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
            },
            config,
            action=PlacementAction.LIMIT_SELL,
            side="sell",
            order_type="limit",
            requested_amount=25.0,
        )
        await service.transition(
            parent.operation_id,
            PlacementIntentState.QUARANTINED,
            reason_code="limit_metadata_persistence_failed_compensated",
        )

        fresh_arm = await service.prepare(
            {
                "operation_id": "fresh-tp-arm",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
            },
            config,
            action=PlacementAction.LIMIT_SELL,
            side="sell",
            order_type="limit",
            requested_amount=25.0,
        )
        assert fresh_arm.blocked_by_conflict is True
        assert fresh_arm.operation_id == "quarantined-tp-limit"

        cancel = await service.prepare(
            {"operation_id": "fresh-cancel", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.CANCEL,
            side="sell",
            order_type="limit",
            requested_amount=25.0,
        )
        assert cancel.blocked_by_conflict is False, (
            "compensation cancels must not be blocked by the guard"
        )
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
# Value: protects=engine exits after an automated safety-buy quarantine stay
# unblocked (the pre-existing quarantine no-block design);
# fails_when=the conflict guard scopes on journal fields alone — the
# buy/buy/limit shape is shared with price-capped automated buys;
# why_new=T7 coverage stages only the manual row;
# seam=none
async def test_quarantined_automated_buy_does_not_block_competing_placements(
    tmp_path,
) -> None:
    """Re-review round-4 P1: automated safety buys keep the no-block design.

    Price-capped automated safety buys share the buy/buy/limit journal
    shape with manual limits (order_lifecycle sets order_type='limit' for
    maximum_buy_price>0) but carry no manual_order_type marking. A
    quarantined automated row must NOT block engine exits (stop-loss/TP)
    or fresh placements; only marked manual-limit rows keep the T7 guard.
    """
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        config = {"exchange": "binance", "dry_run": False}
        automated = await service.prepare(
            {
                "operation_id": "quarantined-automated-buy",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
                "maximum_buy_price": 95.0,
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="limit",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        await service.transition(
            automated.operation_id,
            PlacementIntentState.QUARANTINED,
            reason_code="buy_fill_evidence_missing",
        )

        engine_sell = await service.prepare(
            {"operation_id": "engine-sell-after-automated", "symbol": "BTC/USDC"},
            config,
            action=PlacementAction.SELL,
            side="sell",
            order_type="market",
        )
        assert engine_sell.blocked_by_conflict is False
        assert engine_sell.operation_id == "engine-sell-after-automated"
        # Retire the sell row so the fresh-buy check below sees only
        # terminal rows (the sell prepare created a PREPARED row).
        await service.transition(
            engine_sell.operation_id, PlacementIntentState.REJECTED
        )

        fresh_buy = await service.prepare(
            {
                "operation_id": "fresh-buy-after-automated",
                "symbol": "BTC/USDC",
                "ordersize": 25.0,
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="limit",
            requested_quote=25.0,
            reserved_quote=25.0,
        )
        assert fresh_buy.blocked_by_conflict is False
        assert fresh_buy.operation_id == "fresh-buy-after-automated"
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_prepared_cross_action_conflict_cannot_be_claimed(tmp_path) -> None:
    """A caller for another action must never claim the prepared blocker."""
    await _init_database(tmp_path)
    try:
        service = PlacementIntentService()
        workflow = PlacementWorkflow(service)
        config = {"exchange": "binance", "dry_run": False}
        first = await service.prepare(
            {
                "operation_id": "prepared-buy",
                "symbol": "BTC/USDC",
            },
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type="market",
        )
        next_order = {
            "operation_id": "fresh-sell",
            "symbol": "BTC/USDC",
        }

        blocked = await workflow.begin(
            next_order,
            config,
            action=PlacementAction.SELL,
            side="sell",
            order_type="market",
        )

        assert blocked.status == PlacementStartStatus.BLOCKED
        assert blocked.operation_id == first.operation_id
        assert next_order["operation_id"] == first.operation_id
        persisted = await model.PlacementIntent.get(operation_id="prepared-buy")
        assert persisted.state == PlacementIntentState.PREPARED.value
        assert await model.PlacementIntent.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_shared_submission_journals_acknowledgement_before_accounting(side):
    from unittest.mock import AsyncMock

    intents = AsyncMock()
    evidence = {"id": "exchange-1", "filled": "0.4", "cost": "40"}
    submit = AsyncMock(return_value=evidence)
    result = await PlacementWorkflow(intents).submit(
        "operation-1",
        symbol="BTC/USDC",
        side=side,
        submit=submit,
        require_acknowledgement=True,
    )
    assert result == evidence
    submit.assert_awaited_once()
    intents.transition.assert_awaited_once_with(
        "operation-1",
        PlacementIntentState.ACCEPTED,
        exchange_order_id="exchange-1",
        result=evidence,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "timeout",
        "cancel",
        "post_submission",
        "lost_response",
        "malformed",
        "empty",
        "rejected",
    ],
)
async def test_shared_submission_never_retries_uncertainty_or_invents_a_fill(failure):
    import asyncio
    from unittest.mock import AsyncMock

    from service.orders.exchange.capabilities import (
        ExchangePostSubmissionFailure,
        ExchangeSubmissionIndeterminate,
    )

    intents = AsyncMock()
    submit = AsyncMock()
    if failure == "timeout":
        submit.side_effect = TimeoutError("private-payload")
    elif failure == "cancel":
        submit.side_effect = asyncio.CancelledError()
    elif failure == "post_submission":
        submit.side_effect = ExchangePostSubmissionFailure(
            action="buy",
            symbol="BTC/USDC",
            order={"id": "ack"},
            operation_id="child-1",
        )
    elif failure == "lost_response":
        submit.side_effect = ExchangeSubmissionIndeterminate(
            action="buy",
            symbol="BTC/USDC",
            client_order_id="client-1",
        )
    else:
        submit.return_value = {"amount": "1"} if failure == "malformed" else None
    workflow = PlacementWorkflow(intents)
    if failure == "rejected":
        assert (
            await workflow.submit("op", symbol="BTC/USDC", side="buy", submit=submit)
            is None
        )
        intents.transition.assert_not_awaited()
    else:
        expected = (
            asyncio.CancelledError
            if failure == "cancel"
            else ExchangePostSubmissionFailure
            if failure == "post_submission"
            else ExchangeSubmissionIndeterminate
        )
        with pytest.raises(expected):
            await workflow.submit(
                "op",
                symbol="BTC/USDC",
                side="buy",
                submit=submit,
                require_acknowledgement=True,
            )
        if failure == "cancel":
            intents.transition.assert_not_awaited()
        else:
            state = intents.transition.await_args.args[1]
            assert state == (
                PlacementIntentState.ACCEPTED
                if failure == "post_submission"
                else PlacementIntentState.INDETERMINATE
            )
            assert "private-payload" not in str(intents.transition.await_args)
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_workflow_does_not_complete_unscoped_saved_result(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    intents = AsyncMock()
    # A historical record cannot acquire a new account binding on read.
    intents.prepare.return_value = SimpleNamespace(
        operation_id="old",
        client_order_id="client-old",
        intent=SimpleNamespace(state="persisted", request_json='{"symbol":"BTC/USDC"}'),
    )
    start = await PlacementWorkflow(intents).begin(
        {"symbol": "BTC/USDC"},
        {"exchange": "binance", "dry_run": False},
        action=PlacementAction.BUY,
        side="buy",
        order_type="market",
    )
    assert not start.claimed and not start.completed
    assert start.state == "scope_unverified"
    intents.transition.assert_not_awaited()
    intents.claim_submission.assert_not_awaited()
