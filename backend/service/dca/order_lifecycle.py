"""Classic-DCA order execution lifecycle: buys, sells, TP limits, manual ops.

Owns the DCA execution entry points (receive_* / arm / cancel / reconcile /
stop / manual) and the durable placement-intent transitions behind them.
Trade finalization lives in service/dca/finalization.py; lifecycle routing
(ownership guard, snapshot validation, operator mutation results) lives in
service/orders/contracts/order_routing.py.
"""

import json
import math
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

import helper
import model
from service.autopilot import evaluate_entry_enforcement
from service.dca.exchange import DcaExchange
from service.dca.finalization import (
    DcaFinalizationContext,
    build_entry_size_retry_order,
    build_tp_limit_sell_payload,
    calculate_closed_trade_stats,
    finalize_buy_order,
    finalize_completed_sell,
    handle_partial_sell_status,
    has_valid_buy_fill,
    is_exchange_order_filled,
    is_exchange_order_inactive,
    is_partial_sell_status,
    is_sold_check_status,
    log_buy_failure,
    persist_reconciled_limit_fallback,
)
from service.dca.limit_sell import build_partial_status_from_fallback
from service.ledger import Trades, TradeStateUnavailableError
from service.orders.admission.capital_budget import CapitalBudgetService
from service.orders.admission.delisting_protection import DelistingProtectionService
from service.orders.admission.trading_controls import evaluate_buy_like_gate
from service.orders.contracts.lifecycle_mutation import lifecycle_mutation_coordinator
from service.orders.contracts.lifecycle_snapshot import (
    LifecycleSnapshotIdentity,
    snapshots_match,
)
from service.orders.contracts.order_intents import (
    build_manual_buy_order_intent,
    build_manual_sell_order_intent,
)
from service.orders.contracts.order_mutation_result import (
    OrderMutationResult,
    OrderMutationStatus,
)
from service.orders.contracts.order_payloads import (
    build_manual_buy_open_trade_payload,
    build_manual_buy_trade_payload,
)
from service.orders.contracts.order_persistence import (
    persist_closed_trade,
    persist_manual_buy_add,
    persist_tp_limit_arming,
    persist_tp_limit_cancellation,
)
from service.orders.contracts.order_requests import (
    normalize_order_symbol,
    parse_manual_buy_add_request,
    parse_positive_float,
)
from service.orders.contracts.order_routing import OrderLifecycleRouting
from service.orders.exchange.balances import BalanceNotifier
from service.orders.exchange.capabilities import (
    ExchangePostSubmissionFailure,
    ExchangeSubmissionIndeterminate,
    UnsupportedExchangeCapability,
)
from service.orders.manual_orders import (
    MANUAL_ORDER_TYPE_LIMIT,
    MANUAL_ORDER_TYPE_MARKET,
    assemble_manual_buy_receipt,
    manual_buy_admission_blocked,
    recorded_placement_is_resolved,
    replay_matches_recorded_order_type,
    retry_request_matches_intent,
)
from service.orders.monitoring import MonitoringService
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentState,
    build_derived_operation_id,
    deserialize_placement_payload,
    ensure_operation_id,
    is_exchange_placement_enabled,
    is_terminal_placement_state,
    placement_scope_matches,
    serialize_placement_payload,
)
from service.orders.placement.reconciliation import PlacementReconciler
from service.orders.placement.recovery import PlacementRecoveryHandler
from service.orders.placement.workflow import PlacementWorkflow
from service.sell_fallback_workflow import DurableSellFallback
from service.trading import (
    BuyIntent,
    SellIntent,
    calculate_order_size,
    calculate_so_percentage,
)
from tortoise.exceptions import (
    BaseORMException,
    ConfigurationError,
    IntegrityError,
)

logging = helper.LoggerFactory.get_logger("logs/dca.log", "dca")

# The operator mutation action for real manual limit buys (typed contract).
MANUAL_LIMIT_ACTION = "manual_limit_buy"

# The operator mutation action for canceling an armed manual limit buy.
MANUAL_LIMIT_CANCEL_ACTION = "manual_limit_cancel"

# Journal dispositions that keep a manual limit potentially live (or
# quarantined) for the close-while-armed guard: neither a confirmed cancel
# nor a proven fill has resolved them. FILLED/PERSISTED rows are proven
# fills owned by the deal bookkeeping and never block a close.
_MANUAL_LIMIT_CLOSE_BLOCKING_STATES = frozenset(
    {
        PlacementIntentState.PREPARED.value,
        PlacementIntentState.SUBMITTING.value,
        PlacementIntentState.ACCEPTED.value,
        PlacementIntentState.INDETERMINATE.value,
        PlacementIntentState.RECONCILING.value,
        PlacementIntentState.QUARANTINED.value,
        PlacementIntentState.RESTORED_QUARANTINED.value,
    }
)


def _evidence_number(value: Any) -> float:
    """Return a finite non-negative number from one order evidence field."""
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(parsed) or parsed < 0:
        return 0.0
    return parsed


def _evidence_filled_quantity(evidence: dict[str, Any]) -> float:
    """Return the proven filled quantity from one order evidence payload."""
    return _evidence_number(evidence.get("filled"))


@dataclass(frozen=True)
class DefaultOrderCollaborators:
    """The default collaborator set shared by both construction paths."""

    utils: helper.Utils
    capital_budget: CapitalBudgetService
    delisting_protection: DelistingProtectionService
    exchange: DcaExchange
    monitoring: MonitoringService
    placement_workflow: PlacementWorkflow
    trades: Trades


def build_default_order_collaborators(
    *, balance_notifier: BalanceNotifier | None = None
) -> DefaultOrderCollaborators:
    """Build the default order collaborators from the single wiring list."""
    return DefaultOrderCollaborators(
        utils=helper.Utils(),
        capital_budget=CapitalBudgetService(),
        delisting_protection=DelistingProtectionService.shared(),
        exchange=DcaExchange(balance_notifier=balance_notifier),
        monitoring=MonitoringService(),
        placement_workflow=PlacementWorkflow(),
        trades=Trades(),
    )


class DcaOrderLifecycle:
    """Execute classic-DCA orders: buys, sells, TP limits, manual ops, stops."""

    def __init__(
        self,
        *,
        exchange: DcaExchange | None = None,
        trades: Trades | None = None,
        monitoring: MonitoringService | None = None,
        capital_budget: CapitalBudgetService | None = None,
        delisting_protection: DelistingProtectionService | None = None,
        utils: helper.Utils | None = None,
        placement_workflow: PlacementWorkflow | None = None,
        routing: OrderLifecycleRouting | None = None,
        reconciler_factory: Callable[[], PlacementReconciler] | None = None,
        balance_notifier: BalanceNotifier | None = None,
    ) -> None:
        """Wire collaborators; each omitted collaborator is self-wired.

        The finalization context is built at CALL TIME from the current
        self.<collaborator> values (see the finalization property), not once
        in __init__, so post-construction test reassignment keeps working.
        ``balance_notifier`` only reaches a self-wired exchange; an injected
        exchange keeps the notifier it was built with.
        """
        defaults = build_default_order_collaborators(balance_notifier=balance_notifier)
        self.utils = utils if utils is not None else defaults.utils
        self.capital_budget = (
            capital_budget if capital_budget is not None else defaults.capital_budget
        )
        self.delisting_protection = (
            delisting_protection
            if delisting_protection is not None
            else defaults.delisting_protection
        )
        self.exchange = exchange if exchange is not None else defaults.exchange
        self.monitoring = monitoring if monitoring is not None else defaults.monitoring
        self.placement_workflow = (
            placement_workflow
            if placement_workflow is not None
            else defaults.placement_workflow
        )
        self.placement_intents = self.placement_workflow.intents
        self.trades = trades if trades is not None else defaults.trades
        self.routing = routing
        if self.routing is None:
            self.routing = OrderLifecycleRouting(
                trades=self.trades,
                placement_intents=self.placement_intents,
            )
        self.reconciler_factory = reconciler_factory

    @property
    def finalization(self) -> DcaFinalizationContext:
        """Build the finalization context from the current collaborators."""
        return DcaFinalizationContext(
            trades=self.trades,
            monitoring=self.monitoring,
            placement_workflow=self.placement_workflow,
            exchange=self.exchange,
            utils=self.utils,
        )

    def build_recovery_handler(self) -> PlacementRecoveryHandler:
        """Build the DCA recovery handler with the call-time finalization context.

        Single owner of the recovery callback wiring: the bybit default reconciler
        and the root placement-recovery entry both compose this handler.
        """
        return PlacementRecoveryHandler(
            exchange=self.exchange,
            trades=self.trades,
            validate_buy=has_valid_buy_fill,
            validate_sell=is_sold_check_status,
            finalize_buy=lambda status, config, **kwargs: finalize_buy_order(
                status,
                config,
                dependencies=self.finalization,
                **kwargs,
            ),
            finalize_sell=lambda status, config, **kwargs: finalize_completed_sell(
                status,
                config,
                dependencies=self.finalization,
                **kwargs,
            ),
            build_limit_sell_payload=lambda trades, evidence: (
                build_tp_limit_sell_payload(
                    trades,
                    evidence,
                    dependencies=self.finalization,
                )
            ),
            persist_limit_fallback=lambda limit_status, config, operation_id, **kwargs: (
                persist_reconciled_limit_fallback(
                    limit_status,
                    config,
                    operation_id,
                    dependencies=self.finalization,
                    **kwargs,
                )
            ),
            persist_tp_arming=lambda symbol, **kwargs: persist_tp_limit_arming(
                symbol, trades=self.trades, **kwargs
            ),
            persist_tp_cancellation=lambda symbol, **kwargs: (
                persist_tp_limit_cancellation(symbol, trades=self.trades, **kwargs)
            ),
        )

    def _build_placement_reconciler(self) -> PlacementReconciler:
        """Build the accepted-buy recovery reconciler for the bybit branch."""
        if self.reconciler_factory is not None:
            return self.reconciler_factory()
        return self._build_default_placement_reconciler()

    def _build_default_placement_reconciler(self) -> PlacementReconciler:
        """Build a recovery reconciler without the accumulation seam."""
        recovery = self.build_recovery_handler()
        return PlacementReconciler(
            self.exchange,
            recovery.resume,
            self.placement_intents,
            accumulation_recovery=None,
        )

    async def close(self) -> None:
        """Close exchange resources owned by this order service."""
        await self.exchange.close()

    async def reconcile_tp_limit_order(
        self,
        trades: dict[str, Any],
        config: dict[str, Any],
        *,
        expected_snapshot: LifecycleSnapshotIdentity | None = None,
    ) -> bool:
        """Close the trade if its proactive TP limit order filled."""
        symbol = str(trades.get("symbol") or "")
        if not trades.get("tp_limit_order_id") or not symbol:
            return False
        async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
            if not admitted:
                logging.info("Skipping proactive TP reconciliation during maintenance.")
                return False
            if not await self.routing.snapshot_is_current(
                expected_snapshot,
                symbol,
                config,
            ):
                return False
            return await self._reconcile_tp_limit_order(trades, config)

    async def _reconcile_tp_limit_order(
        self,
        trades: dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Reconcile one proactive TP limit order with the symbol prelocked."""
        symbol = str(trades.get("symbol") or "")
        if not trades.get("tp_limit_order_id") or not symbol:
            return False
        async with lifecycle_mutation_coordinator.prelocked(symbol):
            return await self._reconcile_tp_limit_order_locked(trades, config)

    async def _reconcile_tp_limit_order_locked(
        self,
        trades: dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Reconcile a persisted proactive TP limit order while holding sell lock."""
        order_id = str(trades.get("tp_limit_order_id") or "").strip()
        symbol = str(trades.get("symbol") or "").strip()
        if not order_id or not symbol:
            return False

        try:
            exchange_status = await self.exchange.fetch_spot_order(
                symbol,
                order_id,
                config,
            )
            if not exchange_status:
                return False
            if is_exchange_order_filled(exchange_status):
                payload = build_tp_limit_sell_payload(
                    trades,
                    exchange_status,
                    dependencies=self.finalization,
                )
                order_status = await self.exchange.build_spot_sell_order_status(
                    payload,
                    config,
                )
                if not order_status:
                    logging.error(
                        "Filled proactive TP limit order %s for %s could not be "
                        "normalized. Keeping metadata for retry.",
                        order_id,
                        symbol,
                    )
                    return False
                if not is_sold_check_status(order_status):
                    if is_partial_sell_status(order_status):
                        try:
                            # Booking and TP-metadata clearing share one
                            # transaction: a failed write rolls both back so
                            # the fill can be booked exactly once on retry.
                            await handle_partial_sell_status(
                                order_status,
                                config,
                                dependencies=self.finalization,
                                tp_order_id_to_clear=order_id,
                            )
                        except (BaseORMException, ValueError) as exc:
                            logging.error(
                                "Partial proactive TP limit fill for %s from order "
                                "%s could not be persisted. Keeping metadata "
                                "for retry. Cause: %s",
                                symbol,
                                order_id,
                                exc,
                            )
                            return False
                        logging.info(
                            "Processed partial proactive TP limit fill for %s from order %s.",
                            symbol,
                            order_id,
                        )
                        return True
                    logging.error(
                        "Filled proactive TP limit order %s for %s returned "
                        "unsupported status: %s",
                        order_id,
                        symbol,
                        order_status,
                    )
                    return False
                await finalize_completed_sell(
                    order_status,
                    config,
                    dependencies=self.finalization,
                )
                logging.info(
                    "Closed %s from proactive TP limit order %s.",
                    symbol,
                    order_id,
                )
                return True
            if is_exchange_order_inactive(exchange_status):
                # Any nonterminal cancel owns this order: only its resume
                # or repair may settle it. Booking here without the
                # operation would clear the TP metadata and strand the
                # intent, whose recovery then fails the TP identity check.
                # Action-required rows alone miss INDETERMINATE/ACCEPTED
                # cancels, so check every nonterminal intent.
                try:
                    # QUARANTINED is a terminal state, so action-required
                    # rows and nonterminal rows are disjoint ownership sets.
                    pending_rows = list(
                        await self.placement_intents.list_nonterminal()
                    ) + list(await self.placement_intents.list_action_required())
                except (BaseORMException, ConfigurationError) as exc:
                    # Fail closed: ownership cannot be established, so keep
                    # the TP metadata for retry instead of consuming an
                    # order a pending cancel may own.
                    logging.error(
                        "Could not list pending placements while reconciling "
                        "inactive proactive TP limit order %s for %s. Keeping "
                        "metadata for retry. Cause: %s",
                        order_id,
                        symbol,
                        exc,
                    )
                    return False
                for pending in pending_rows:
                    if (
                        str(getattr(pending, "action", ""))
                        == PlacementAction.CANCEL.value
                        and str(getattr(pending, "symbol", "")) == symbol
                        and str(getattr(pending, "exchange_order_id", "") or "")
                        == order_id
                    ):
                        logging.info(
                            "Leaving inactive proactive TP limit order %s for "
                            "%s to its pending cancel %s.",
                            order_id,
                            symbol,
                            pending.operation_id,
                        )
                        return False
                try:
                    persisted = await persist_tp_limit_cancellation(
                        symbol, exchange_status, trades=self.trades
                    )
                except ValueError as exc:
                    logging.error(
                        "Inactive proactive TP limit order %s for %s carries "
                        "invalid cancellation evidence. Keeping metadata for "
                        "retry. Cause: %s",
                        order_id,
                        symbol,
                        exc,
                    )
                    return False
                if not persisted:
                    logging.error(
                        "Could not persist cancellation of inactive proactive "
                        "TP limit order %s for %s. Keeping metadata for retry.",
                        order_id,
                        symbol,
                    )
                    return False
                logging.info(
                    "Cleared inactive proactive TP limit order %s for %s.",
                    order_id,
                    symbol,
                )
            return False
        finally:
            await self.exchange.close()

    async def _cancel_tp_limit_order_locked(
        self,
        symbol: str,
        config: dict[str, Any],
    ) -> bool:
        """Cancel an armed proactive TP limit order while holding sell lock."""
        open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        open_trade = open_trade_rows[0] if open_trade_rows else None
        order_id = str((open_trade or {}).get("tp_limit_order_id") or "").strip()
        if not order_id:
            return True

        trade_data = await self.trades.get_trades_for_orders(symbol)
        if trade_data and await self._reconcile_tp_limit_order_locked(
            trade_data, config
        ):
            return False

        open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        open_trade = open_trade_rows[0] if open_trade_rows else None
        order_id = str((open_trade or {}).get("tp_limit_order_id") or "").strip()
        if not order_id:
            return True

        cancel_order = {
            "symbol": symbol,
            "side": "sell",
            "ordertype": "limit",
            "deal_id": (open_trade or {}).get("deal_id"),
            "operation_id": build_derived_operation_id(
                PlacementAction.CANCEL,
                config.get("exchange"),
                symbol,
                order_id,
            ),
        }
        placement = await self.placement_workflow.begin(
            cancel_order,
            config,
            action=PlacementAction.CANCEL,
            side="sell",
            order_type="limit",
            exchange_order_id=order_id,
            requested_amount=float(
                (open_trade or {}).get("tp_limit_order_amount") or 0.0
            ),
        )
        if placement.completed:
            return True
        if not placement.claimed:
            logging.warning(
                "Skipping duplicate cancel for %s order %s: operation=%s state=%s.",
                symbol,
                order_id,
                placement.operation_id,
                placement.state,
            )
            return False
        try:
            try:
                exchange_status = await self.exchange.cancel_spot_order(
                    symbol,
                    order_id,
                    config,
                )
            except ExchangeSubmissionIndeterminate as exc:
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.INDETERMINATE,
                    reason_code="cancel_response_lost",
                    error_message=str(exc),
                )
                return False
            if exchange_status and is_exchange_order_filled(exchange_status):
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.FILLED,
                    exchange_order_id=order_id,
                    result=dict(exchange_status),
                )
                if trade_data:
                    payload = build_tp_limit_sell_payload(
                        trade_data,
                        exchange_status,
                        dependencies=self.finalization,
                    )
                    order_status = await self.exchange.build_spot_sell_order_status(
                        payload,
                        config,
                    )
                    if order_status and is_sold_check_status(order_status):
                        await finalize_completed_sell(
                            order_status,
                            config,
                            placement_operation_id=placement.operation_id,
                            dependencies=self.finalization,
                        )
                    elif order_status and is_partial_sell_status(order_status):
                        try:
                            await handle_partial_sell_status(
                                order_status,
                                config,
                                placement_operation_id=placement.operation_id,
                                dependencies=self.finalization,
                                tp_order_id_to_clear=order_id,
                            )
                        except (BaseORMException, ValueError) as exc:
                            # Fall through to the recovered-state check
                            # below, which quarantines the unpersisted
                            # placement instead of propagating the error.
                            logging.error(
                                "Partial sell for %s could not be persisted; "
                                "quarantining the placement. Cause: %s",
                                symbol,
                                exc,
                            )
                recovered = await self.placement_intents.get(
                    str(placement.operation_id or "")
                )
                if (
                    recovered is None
                    or str(recovered.state) != PlacementIntentState.PERSISTED.value
                ):
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.QUARANTINED,
                        reason_code="order_filled_before_cancel_recovery_failed",
                    )
                    return False
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.COMPLETED,
                )
                return False
            if exchange_status is None:
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.INDETERMINATE,
                    reason_code="cancel_not_confirmed",
                )
                logging.warning(
                    "Could not confirm proactive TP limit order %s for %s after "
                    "cancel request. Keeping metadata for retry.",
                    order_id,
                    symbol,
                )
                return False

            if is_exchange_order_inactive(exchange_status):
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.ACCEPTED,
                    exchange_order_id=order_id,
                    result=dict(exchange_status),
                )
                try:
                    persisted = await persist_tp_limit_cancellation(
                        symbol,
                        exchange_status,
                        placement_operation_id=placement.operation_id,
                        trades=self.trades,
                    )
                except ValueError as exc:
                    persisted = False
                    logging.error(
                        "Confirmed cancel of proactive TP limit order %s for "
                        "%s carries invalid cancellation evidence: %s",
                        order_id,
                        symbol,
                        exc,
                    )
                if not persisted:
                    # The write rolled back, so the trade still shows the
                    # armed order. Quarantine the intent for repair instead
                    # of completing it on a false persistence result.
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.QUARANTINED,
                        reason_code="tp_cancellation_persistence_failed",
                    )
                    logging.error(
                        "Could not persist cancellation of proactive TP limit "
                        "order %s for %s. Keeping metadata for repair.",
                        order_id,
                        symbol,
                    )
                    return False
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.COMPLETED,
                )
                logging.info(
                    "Canceled proactive TP limit order %s for %s.",
                    order_id,
                    symbol,
                )
                return True

            logging.warning(
                "Could not confirm proactive TP limit order %s for %s was canceled. "
                "Keeping the trade unchanged.",
                order_id,
                symbol,
            )
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.INDETERMINATE,
                reason_code="cancel_status_still_open",
                result=dict(exchange_status),
            )
            return False
        finally:
            await self.exchange.close()

    async def cancel_tp_limit_order(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        expected_snapshot: LifecycleSnapshotIdentity | None = None,
    ) -> bool:
        """Cancel a persisted proactive TP limit order if one exists."""
        async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
            if not admitted:
                logging.info(
                    "Skipping proactive TP cancellation for %s during maintenance.",
                    symbol,
                )
                return False
            return await self.cancel_tp_limit_order_prelocked(
                symbol,
                config,
                expected_snapshot=expected_snapshot,
            )

    async def cancel_tp_limit_order_prelocked(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        expected_snapshot: LifecycleSnapshotIdentity | None = None,
    ) -> bool:
        """Cancel a proactive TP order while the caller owns the symbol lock."""
        lifecycle_mutation_coordinator.assert_prelocked(symbol)
        if not await self.routing.snapshot_is_current(
            expected_snapshot,
            symbol,
            config,
        ):
            return False
        return await self._cancel_tp_limit_order(symbol, config)

    async def _cancel_tp_limit_order(
        self,
        symbol: str,
        config: dict[str, Any],
    ) -> bool:
        """Cancel one proactive TP order with the symbol prelocked."""
        async with lifecycle_mutation_coordinator.prelocked(symbol):
            return await self._cancel_tp_limit_order_locked(symbol, config)

    async def arm_tp_limit_order(
        self,
        order: dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Place and persist a proactive TP limit sell order."""
        async with lifecycle_mutation_coordinator.mutation(
            str(order["symbol"])
        ) as admitted:
            if not admitted:
                logging.info(
                    "Skipping proactive TP limit order for %s during maintenance.",
                    order["symbol"],
                )
                return False
            return await self._arm_tp_limit_order(order, config)

    async def _bind_order_to_open_deal(self, order: dict[str, Any]) -> None:
        """Bind recoverable placement evidence to the current locked deal."""
        order.pop("deal_id", None)
        rows = await self.trades.get_open_trades_by_symbol(str(order["symbol"]))
        if len(rows) == 1 and rows[0].get("deal_id"):
            order["deal_id"] = str(rows[0]["deal_id"])

    async def _arm_tp_limit_order(
        self,
        order: dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Arm one proactive TP order with the symbol prelocked."""
        symbol = str(order["symbol"])
        async with lifecycle_mutation_coordinator.prelocked(symbol):
            if await self.routing.reject_legacy_lifecycle(symbol, "take_profit_prearm"):
                return False
            if not await self.routing.order_snapshot_is_current(order, config):
                return False
            await self._bind_order_to_open_deal(order)
            placement = await self.placement_workflow.begin(
                order,
                config,
                action=PlacementAction.LIMIT_SELL,
                side="sell",
                order_type="limit",
                requested_amount=float(order.get("total_amount") or 0.0),
            )
            if placement.completed:
                return True
            if not placement.claimed:
                logging.warning(
                    "Skipping duplicate proactive TP placement for %s: "
                    "operation=%s state=%s.",
                    symbol,
                    placement.operation_id,
                    placement.state,
                )
                return False
            try:
                try:
                    order_status = await self.placement_workflow.submit(
                        placement.operation_id,
                        symbol=symbol,
                        side="sell",
                        submit=lambda: self.exchange.place_spot_limit_sell(
                            order, config
                        ),
                    )
                except (ExchangePostSubmissionFailure, ExchangeSubmissionIndeterminate):
                    return False
                if not order_status or order_status.get("requires_market_fallback"):
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.REJECTED,
                        reason_code=str(
                            (order_status or {}).get("fallback_reason")
                            or "limit_order_not_placed"
                        ),
                        result=dict(order_status) if order_status else None,
                    )
                    if (
                        order_status
                        and order_status.get("requires_market_fallback")
                        and order_status.get("fallback_reason") == "minimum_notional"
                    ):
                        partial_status = build_partial_status_from_fallback(
                            order_status,
                            default_symbol=symbol,
                        )
                        partial_status["unsellable"] = True
                        partial_status["unsellable_reason"] = "minimum_notional"
                        # The intent is already terminal REJECTED: no order
                        # executed, so its id is audit-only. Passing it as
                        # an executed placement would make the archive try
                        # to mark it PERSISTED and roll the whole write
                        # back. The archive still commits any real partial
                        # accounting and removes the open trade atomically.
                        try:
                            await handle_partial_sell_status(
                                partial_status,
                                config,
                                audit_only_operation_ids=(
                                    [placement.operation_id]
                                    if placement.operation_id
                                    else None
                                ),
                                dependencies=self.finalization,
                            )
                        except (BaseORMException, ValueError) as exc:
                            logging.error(
                                "Unsellable remainder for %s could not be "
                                "archived after a minimum-notional TP "
                                "rejection. Keeping the open trade for "
                                "retry. Cause: %s",
                                symbol,
                                exc,
                            )
                    logging.info(
                        "Proactive TP limit order for %s was not armed: %s",
                        symbol,
                        (order_status or {}).get("fallback_reason"),
                    )
                    return False

                order_id = str(order_status.get("id") or "").strip()
                if not order_id:
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.ACCEPTED,
                        result=dict(order_status),
                    )
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.QUARANTINED,
                        reason_code="limit_order_missing_id",
                    )
                    logging.error(
                        "Proactive TP limit order for %s returned no order id.",
                        symbol,
                    )
                    return False

                price = float(
                    order_status.get("price")
                    or order_status.get("limit_price")
                    or order.get("limit_price")
                    or 0.0
                )
                amount = float(
                    order_status.get("total_amount")
                    or order_status.get("amount")
                    or order.get("total_amount")
                    or 0.0
                )
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.ACCEPTED,
                    exchange_order_id=order_id,
                    result=dict(order_status),
                )
                if placement.operation_id:
                    persisted = await persist_tp_limit_arming(
                        symbol,
                        order_id=order_id,
                        price=price,
                        amount=amount,
                        placement_operation_id=placement.operation_id,
                        trades=self.trades,
                    )
                else:
                    persisted = await persist_tp_limit_arming(
                        symbol,
                        order_id=order_id,
                        price=price,
                        amount=amount,
                        trades=self.trades,
                    )
                if not persisted:
                    compensation_reason = await self._cancel_unpersisted_tp_limit_order(
                        symbol,
                        order_id,
                        config,
                        source_operation_id=placement.operation_id,
                        acknowledged_amount=amount,
                    )
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.QUARANTINED,
                        reason_code=compensation_reason,
                    )
                    return False

                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.COMPLETED,
                )
                logging.info(
                    "Armed proactive TP limit order for %s: id=%s amount=%s price=%s.",
                    symbol,
                    order_id,
                    amount,
                    price,
                )
                return True
            finally:
                await self.exchange.close()

    async def _cancel_unpersisted_tp_limit_order(
        self,
        symbol: str,
        order_id: str,
        config: dict[str, Any],
        *,
        source_operation_id: str | None,
        acknowledged_amount: float = 0.0,
    ) -> str:
        """Durably compensate a limit order whose local metadata was not saved."""
        source = (
            await self.placement_intents.get(source_operation_id)
            if source_operation_id
            else None
        )
        source_matches = bool(
            source is not None
            and str(source.symbol) == symbol
            and str(source.exchange_name).lower()
            == str(config.get("exchange") or "").lower()
            and str(source.exchange_order_id or "") == order_id
            and placement_scope_matches(source, config)
        )
        cancel_order = {
            "symbol": symbol,
            "side": "sell",
            "ordertype": "limit",
            "operation_id": build_derived_operation_id(
                PlacementAction.CANCEL,
                config.get("exchange"),
                symbol,
                order_id,
            ),
            "source_operation_id": source_operation_id,
            "deal_id": str(source.deal_id)
            if source_matches and source.deal_id
            else None,
        }
        cancellation = await self.placement_workflow.begin(
            cancel_order,
            config,
            action=PlacementAction.CANCEL,
            side="sell",
            order_type="limit",
            exchange_order_id=order_id,
            # Durably record the exchange-acknowledged quantity: repair and
            # reconciliation gate on the intent's requested_amount, and the
            # parent's request may have been rounded or capped below it.
            requested_amount=float(acknowledged_amount or 0.0)
            if acknowledged_amount
            else (float(source.requested_amount or 0.0) if source_matches else 0.0),
        )
        if cancellation.completed:
            return "limit_metadata_persistence_failed_compensated"
        if not cancellation.claimed:
            return "limit_persistence_and_cancel_pending"

        try:
            exchange_status = await self.exchange.cancel_spot_order(
                symbol,
                order_id,
                config,
            )
        except ExchangeSubmissionIndeterminate as exc:
            await self.placement_intents.transition(
                cancellation.operation_id,
                PlacementIntentState.INDETERMINATE,
                reason_code="cancel_response_lost",
                error_message=str(exc),
            )
            return "limit_persistence_and_cancel_uncertain"

        if exchange_status is None:
            await self.placement_intents.transition(
                cancellation.operation_id,
                PlacementIntentState.INDETERMINATE,
                reason_code="cancel_not_confirmed",
            )
            return "limit_persistence_and_cancel_uncertain"

        if not is_exchange_order_inactive(exchange_status):
            if not is_exchange_order_filled(exchange_status):
                await self.placement_intents.transition(
                    cancellation.operation_id,
                    PlacementIntentState.INDETERMINATE,
                    exchange_order_id=order_id,
                    result=dict(exchange_status),
                    reason_code="cancel_status_still_open",
                )
                return "limit_persistence_and_cancel_uncertain"
            # The order filled before the cancel landed: book the
            # confirmed fill through the same persistence path as the
            # inactive branch instead of terminally rejecting it, so
            # the sale is recorded and the child stays recoverable.
            await self.placement_intents.transition(
                cancellation.operation_id,
                PlacementIntentState.ACCEPTED,
                exchange_order_id=order_id,
                result=dict(exchange_status),
            )
            try:
                persisted = await persist_tp_limit_cancellation(
                    symbol,
                    exchange_status,
                    placement_operation_id=cancellation.operation_id,
                    trades=self.trades,
                )
            except ValueError as exc:
                persisted = False
                logging.error(
                    "Filled compensation cancel of unpersisted TP limit order "
                    "%s for %s carries invalid cancellation evidence: %s",
                    order_id,
                    symbol,
                    exc,
                )
            if not persisted:
                await self.placement_intents.transition(
                    cancellation.operation_id,
                    PlacementIntentState.QUARANTINED,
                    reason_code="tp_cancellation_persistence_failed",
                )
                logging.error(
                    "Could not persist filled compensation cancel of TP limit "
                    "order %s for %s. Keeping the cancellation for repair.",
                    order_id,
                    symbol,
                )
                return "limit_persistence_failed_cancellation_unpersisted"
            await self.placement_intents.transition(
                cancellation.operation_id,
                PlacementIntentState.COMPLETED,
            )
            return "limit_metadata_persistence_failed_compensated"

        await self.placement_intents.transition(
            cancellation.operation_id,
            PlacementIntentState.ACCEPTED,
            exchange_order_id=order_id,
            result=dict(exchange_status),
        )
        # Book any exchange-reported partial fill and clear TP metadata in
        # the same transaction that marks the cancel persisted; completing
        # the intent without this write would lose a confirmed fill.
        try:
            persisted = await persist_tp_limit_cancellation(
                symbol,
                exchange_status,
                placement_operation_id=cancellation.operation_id,
                trades=self.trades,
            )
        except ValueError as exc:
            persisted = False
            logging.error(
                "Compensating cancel of unpersisted TP limit order %s for %s "
                "carries invalid cancellation evidence: %s",
                order_id,
                symbol,
                exc,
            )
        if not persisted:
            await self.placement_intents.transition(
                cancellation.operation_id,
                PlacementIntentState.QUARANTINED,
                reason_code="tp_cancellation_persistence_failed",
            )
            logging.error(
                "Could not persist compensating cancel of TP limit order %s "
                "for %s. Keeping the cancellation for repair.",
                order_id,
                symbol,
            )
            return "limit_persistence_failed_cancellation_unpersisted"
        await self.placement_intents.transition(
            cancellation.operation_id,
            PlacementIntentState.COMPLETED,
        )
        return "limit_metadata_persistence_failed_compensated"

    async def receive_sell_order(
        self, order: SellIntent | dict[str, Any], config: dict[str, Any]
    ) -> bool:
        """Create a sell order and persist closed trades."""
        order.pop("_exit_guard_canceled_zero_fill", None)
        order.pop("_operator_close_block", None)
        async with lifecycle_mutation_coordinator.mutation(
            str(order["symbol"])
        ) as admitted:
            if not admitted:
                logging.info(
                    "Skipping sell order for %s during maintenance.",
                    order["symbol"],
                )
                return False
            return await self._receive_sell_order(order, config)

    async def _create_durable_market_fallback(
        self,
        remaining_order: dict[str, Any],
        config: dict[str, Any],
        limit_status: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Delegate fallback to the durable parent/child state machine."""
        return await DurableSellFallback(
            exchange=self.exchange,
            workflow=self.placement_workflow,
            persist_limit_fallback=lambda limit_status, config, operation_id: (
                persist_reconciled_limit_fallback(
                    limit_status,
                    config,
                    operation_id,
                    dependencies=self.finalization,
                )
            ),
            logger=logging,
        ).execute(remaining_order, config, limit_status)

    async def _receive_sell_order(
        self, order: SellIntent | dict[str, Any], config: dict[str, Any]
    ) -> bool:
        """Execute one sell order with the symbol prelocked."""
        logging.info("Incoming sell order for %s", order["symbol"])
        async with lifecycle_mutation_coordinator.prelocked(order["symbol"]):
            try:
                if await self.routing.reject_legacy_lifecycle(order["symbol"], "sell"):
                    return False
                if not await self.routing.order_snapshot_is_current(order, config):
                    return False
                # Operator exits are refused while a manual limit is armed or
                # potentially live; the guard re-evaluates under the symbol
                # lock (arming can land while the request waits). Engine-
                # driven sells carry no guard marker: they are never blocked
                # here because the engine cancels the armed limit first.
                if order.get("_operator_exit_guard"):
                    close_block = await self._manual_limit_close_block(
                        str(order["symbol"])
                    )
                    if close_block is not None:
                        order["_operator_close_block"] = close_block
                        logging.warning(
                            "Refusing operator sell for %s: %s.",
                            order["symbol"],
                            close_block[0],
                        )
                        return False
                await self._bind_order_to_open_deal(order)
                if not bool(order.get("skip_tp_limit_cancel", False)):
                    canceled = await self._cancel_tp_limit_order_locked(
                        order["symbol"],
                        config,
                    )
                    if not canceled:
                        logging.warning(
                            "Skipping sell for %s because an armed proactive TP "
                            "limit order could not be canceled first.",
                            order["symbol"],
                        )
                        return False

                # Cancel-first rule (mirrors the engine hook): a lifecycle
                # sell cancels an armed manual limit through the
                # confirmed-cancel path BEFORE submitting the sell.
                if not await self._cancel_manual_limit_before_sell_locked(
                    str(order["symbol"]),
                    config,
                ):
                    logging.warning(
                        "Skipping sell for %s because an armed manual limit "
                        "order could not be canceled first.",
                        order["symbol"],
                    )
                    return False

                order["total_amount"] = await self.trades.get_token_amount_from_trades(
                    order["symbol"]
                )
                order["requested_total_amount"] = float(order["total_amount"] or 0.0)
                sell_order_type = str(config.get("sell_order_type") or "market").lower()

                placement = await self.placement_workflow.begin(
                    order,
                    config,
                    action=(
                        PlacementAction.LIMIT_SELL
                        if sell_order_type == "limit"
                        else PlacementAction.SELL
                    ),
                    side="sell",
                    order_type=sell_order_type,
                    requested_amount=float(order["requested_total_amount"]),
                )
                if placement.completed:
                    return True
                if not placement.claimed:
                    logging.warning(
                        "Skipping duplicate sell submission for %s: operation=%s "
                        "state=%s.",
                        order.get("symbol"),
                        placement.operation_id,
                        placement.state,
                    )
                    return False
                try:

                    async def submit_sell() -> dict[str, Any] | None:
                        if sell_order_type == "limit":
                            return await self.exchange.create_spot_sell(
                                order,
                                config,
                                create_market_fallback=self._create_durable_market_fallback,
                            )
                        return await self.exchange.create_spot_sell(order, config)

                    order_status = await self.placement_workflow.submit(
                        placement.operation_id,
                        symbol=order["symbol"],
                        side="sell",
                        submit=submit_sell,
                    )
                except (ExchangePostSubmissionFailure, ExchangeSubmissionIndeterminate):
                    return False

                if not order_status:
                    latest_placement = await self.placement_intents.get(
                        str(placement.operation_id or "")
                    )
                    if latest_placement is not None and is_terminal_placement_state(
                        latest_placement.state
                    ):
                        return (
                            latest_placement.state
                            == PlacementIntentState.COMPLETED.value
                        )
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.REJECTED,
                        reason_code="exchange_rejected_or_unfilled",
                    )
                    logging.error(
                        "Failed creating sell order for %s. "
                        "No exchange sell result was returned.",
                        order["symbol"],
                    )
                    return False

                active_operation_id = str(
                    order_status.get("_placement_operation_id")
                    or placement.operation_id
                    or ""
                )
                source_operation_id = str(
                    order_status.get("_placement_source_operation_id") or ""
                )
                persistence_operation_ids = [
                    operation_id
                    for operation_id in (
                        active_operation_id,
                        source_operation_id,
                    )
                    if operation_id
                ]

                for key in (
                    "strategy_name",
                    "strategy_slug",
                    "strategy_version",
                    "timeframe",
                ):
                    if order_status.get(key) is None and order.get(key) is not None:
                        order_status[key] = order[key]

                if is_partial_sell_status(order_status):
                    if (
                        order_status.get("close_reason") is None
                        and order.get("sell_reason") is not None
                    ):
                        order_status["close_reason"] = str(order["sell_reason"])
                    partial_amount = float(
                        order_status.get("partial_filled_amount") or 0.0
                    )
                    if partial_amount <= 0:
                        if order_status.get("confirmed_canceled_zero_fill") is True:
                            # The acknowledged order was explicitly canceled without
                            # a fill; record that evidence through reconciliation.
                            await self.placement_intents.transition(
                                active_operation_id,
                                PlacementIntentState.RECONCILING,
                            )
                        rejected = await self.placement_intents.transition(
                            active_operation_id,
                            PlacementIntentState.REJECTED,
                            result=dict(order_status),
                            reason_code=str(
                                (
                                    "exit_guard_canceled_zero_fill"
                                    if order_status.get("exit_guard_canceled_zero_fill")
                                    else None
                                )
                                or order_status.get("unsellable_reason")
                                or order_status.get("fallback_reason")
                                or "no_sell_fill"
                            ),
                        )
                        try:
                            await handle_partial_sell_status(
                                order_status,
                                config,
                                dependencies=self.finalization,
                            )
                        except (BaseORMException, ValueError) as exc:
                            logging.error(
                                "Unsellable remainder for %s could not be "
                                "archived. Keeping the open trade for "
                                "retry. Cause: %s",
                                order["symbol"],
                                exc,
                            )
                            return False
                        if (
                            order_status.get("exit_guard_canceled_zero_fill") is True
                            and rejected is not None
                            and str(rejected.state)
                            == PlacementIntentState.REJECTED.value
                        ):
                            order["_exit_guard_canceled_zero_fill"] = True
                        return False
                    await self.placement_intents.transition(
                        active_operation_id,
                        PlacementIntentState.FILLED,
                        exchange_order_id=str(order_status.get("id") or "") or None,
                        result=dict(order_status),
                    )
                    try:
                        if source_operation_id:
                            await handle_partial_sell_status(
                                order_status,
                                config,
                                placement_operation_ids=persistence_operation_ids,
                                dependencies=self.finalization,
                            )
                        else:
                            await handle_partial_sell_status(
                                order_status,
                                config,
                                placement_operation_id=active_operation_id,
                                dependencies=self.finalization,
                            )
                    except (BaseORMException, ValueError) as exc:
                        logging.error(
                            "Partial sell for %s could not be persisted; "
                            "leaving the intent uncompleted for retry. "
                            "Cause: %s",
                            order["symbol"],
                            exc,
                        )
                        return False
                    for operation_id in persistence_operation_ids:
                        await self.placement_intents.transition(
                            operation_id,
                            PlacementIntentState.COMPLETED,
                        )
                    return True

                if not is_sold_check_status(order_status):
                    await self.placement_intents.transition(
                        active_operation_id,
                        PlacementIntentState.ACCEPTED,
                        exchange_order_id=str(order_status.get("id") or "") or None,
                        result=dict(order_status),
                    )
                    await self.placement_intents.transition(
                        active_operation_id,
                        PlacementIntentState.QUARANTINED,
                        reason_code="unsupported_sell_result",
                    )
                    logging.error(
                        "Unsupported sell order status for %s: %s",
                        order["symbol"],
                        order_status,
                    )
                    return False

                if (
                    order_status.get("close_reason") is None
                    and order.get("sell_reason") is not None
                ):
                    order_status["close_reason"] = order["sell_reason"]

                await self.placement_intents.transition(
                    active_operation_id,
                    PlacementIntentState.FILLED,
                    exchange_order_id=str(
                        order_status.get("id") or order_status.get("orderid") or ""
                    )
                    or None,
                    result=dict(order_status),
                )
                if source_operation_id:
                    await finalize_completed_sell(
                        order_status,
                        config,
                        placement_operation_ids=persistence_operation_ids,
                        dependencies=self.finalization,
                    )
                else:
                    await finalize_completed_sell(
                        order_status,
                        config,
                        placement_operation_id=active_operation_id,
                        dependencies=self.finalization,
                    )
                for operation_id in persistence_operation_ids:
                    await self.placement_intents.transition(
                        operation_id,
                        PlacementIntentState.COMPLETED,
                    )
                return True
            finally:
                await self.exchange.close()

    async def receive_buy_order(
        self, order: BuyIntent | dict[str, Any], config: dict[str, Any]
    ) -> bool:
        """Create a buy order and persist open trades."""
        async with lifecycle_mutation_coordinator.mutation(
            str(order["symbol"])
        ) as admitted:
            if not admitted:
                logging.info(
                    "Skipping buy order for %s during maintenance.",
                    order["symbol"],
                )
                return False
            return await self.receive_buy_order_prelocked(order, config)

    async def receive_buy_order_prelocked(
        self,
        order: BuyIntent | dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Execute a buy while the caller owns the symbol lifecycle lock."""
        lifecycle_mutation_coordinator.assert_prelocked(str(order["symbol"]))
        return await self._receive_buy_order(order, config)

    async def _receive_buy_order(
        self, order: BuyIntent | dict[str, Any], config: dict[str, Any]
    ) -> bool:
        """Execute one buy order with the symbol prelocked."""
        lifecycle_mutation_coordinator.assert_prelocked(str(order["symbol"]))
        logging.info("Incoming buy order for %s", order["symbol"])
        if not await self.routing.order_snapshot_is_current(order, config):
            return False
        if await self.routing.reject_legacy_lifecycle(order["symbol"], "buy"):
            return False

        # Manual-order admission (symbol lock held): the deny gate reads the
        # denylist fresh under the lock, and the venue re-check refuses an
        # in-place venue flip between request receipt and submission.
        if order.get("manual_order_type") is not None:
            blocked_reason = await manual_buy_admission_blocked(
                symbol=str(order.get("symbol") or ""),
                receipt_config=config,
            )
            if blocked_reason is not None:
                logging.warning(
                    "Refusing manual %s buy for %s: %s.",
                    order.get("manual_order_type"),
                    order["symbol"],
                    blocked_reason,
                )
                return False

        try:
            existing_trade = await self.trades.get_trades_for_orders(order["symbol"])
        except (RuntimeError, ConfigurationError):
            # Isolated tests may exercise order orchestration without a live DB
            # context; runtime paths still resolve the full mission snapshot.
            existing_trade = None
        gate = evaluate_buy_like_gate(
            symbol=str(order.get("symbol") or ""),
            config=config,
            trade_data=existing_trade,
        )
        if not gate.allowed:
            logging.warning(
                "Skipping buy order for %s: %s (%s).",
                order["symbol"],
                gate.reason_code,
                gate.message,
            )
            return False

        delisting_decision = await self.delisting_protection.evaluate_buy(
            str(order.get("symbol") or ""),
            config,
        )
        if not delisting_decision.allowed:
            order_role = (
                "safety_order"
                if bool(order.get("safetyorder")) and not bool(order.get("baseorder"))
                else "base_or_reentry"
            )
            logging.warning(
                "Skipping %s buy for %s: %s (%s). source=%s delist_at=%s",
                order_role,
                order["symbol"],
                delisting_decision.reason_code,
                delisting_decision.message,
                delisting_decision.source,
                delisting_decision.delist_at,
            )
            return False

        ai_gate = await evaluate_entry_enforcement(
            str(order.get("symbol") or ""),
            order,
            config,
        )
        if not ai_gate.allowed:
            if ai_gate.reason_code == "ai_trust_unavailable":
                logging.warning(
                    "Skipping entry order for %s: AI trust enforcement requires "
                    "a scored response but provider_status=%s.",
                    order["symbol"],
                    ai_gate.provider_status,
                )
            else:
                logging.warning(
                    "Skipping entry order for %s: AI trust warning enforcement "
                    "blocked the entry (risk=%s severity=%s note=%s).",
                    order["symbol"],
                    ai_gate.risk_score,
                    ai_gate.warning_severity,
                    ai_gate.operator_note,
                )
            return False
        order["_ai_entry_evaluation"] = ai_gate

        try:
            if bool(order.get("safetyorder")) and not bool(order.get("baseorder")):
                canceled = await self._cancel_tp_limit_order_locked(
                    order["symbol"],
                    config,
                )
                if not canceled:
                    logging.warning(
                        "Skipping safety order for %s because an armed proactive "
                        "TP limit order could not be canceled first.",
                        order["symbol"],
                    )
                    return False

            order_filled, precheck = await self._execute_budgeted_buy_order(
                dict(order),
                config,
            )
            if order_filled:
                return True
            retry_order = build_entry_size_retry_order(order, precheck)
            if retry_order is not None:
                logging.warning(
                    "Retrying buy order for %s with baseline base order %s after entry sizing fallback (%s).",
                    order["symbol"],
                    retry_order["ordersize"],
                    (precheck or {}).get("reason", "unknown"),
                )
                retry_filled, precheck = await self._execute_budgeted_buy_order(
                    dict(retry_order),
                    config,
                )
                if retry_filled:
                    return True

            log_buy_failure(order["symbol"], precheck)
            return False
        finally:
            await self.exchange.close()

    async def _execute_budgeted_buy_order(
        self,
        order: dict[str, Any],
        config: dict[str, Any],
    ) -> tuple[bool, dict[str, Any] | None]:
        """Run capital-budget preflight, exchange buy, and persistence."""
        if bool(order.get("safetyorder")):
            await self._bind_order_to_open_deal(order)
        if config.get("exchange") in {
            "bybit",
            "bybiteu",
        } and is_exchange_placement_enabled(config):
            for pending in await self.placement_intents.list_nonterminal():
                if (
                    str(pending.exchange_name) == config.get("exchange")
                    and str(pending.symbol) == str(order.get("symbol") or "")
                    and str(pending.action) == PlacementAction.BUY.value
                    and str(pending.state)
                    in {
                        PlacementIntentState.ACCEPTED.value,
                        PlacementIntentState.RECONCILING.value,
                        PlacementIntentState.FILLED.value,
                        PlacementIntentState.PERSISTED.value,
                    }
                ):
                    outcome = (
                        await self._build_placement_reconciler().reconcile_operation(
                            str(pending.operation_id), config
                        )
                    )
                    return outcome == PlacementIntentState.COMPLETED.value, (
                        None
                        if outcome == PlacementIntentState.COMPLETED.value
                        else {
                            "ok": False,
                            "reason": f"placement_{outcome}",
                            "symbol": str(order.get("symbol") or ""),
                        }
                    )
        budget_lease, budget_check = await self.capital_budget.acquire_order_lease(
            order,
            config,
        )
        if not budget_check.ok:
            precheck = budget_check.to_precheck_result()
            logging.warning(
                "Skipping buy for %s: capital budget check failed (%s). required=%s available=%s",
                order.get("symbol"),
                precheck.get("reason", "unknown"),
                precheck.get("required_quote"),
                precheck.get("available_quote"),
            )
            return False, precheck

        order_type = (
            "limit"
            if float(order.get("maximum_buy_price") or 0.0) > 0
            else str(order.get("ordertype") or "market")
        )
        placement = await self.placement_workflow.begin(
            order,
            config,
            action=PlacementAction.BUY,
            side="buy",
            order_type=order_type,
            requested_quote=float(budget_check.order_quote or 0.0),
            reserved_quote=float(budget_check.required_quote or 0.0),
        )
        await budget_lease.bind_operation(placement.operation_id)
        try:
            if placement.completed:
                return True, None
            if not placement.claimed:
                if (
                    placement.state == PlacementIntentState.ACCEPTED.value
                    and placement.operation_id
                    and config.get("exchange") in {"bybit", "bybiteu"}
                ):
                    outcome = (
                        await self._build_placement_reconciler().reconcile_operation(
                            placement.operation_id, config
                        )
                    )
                    if outcome == PlacementIntentState.COMPLETED.value:
                        return True, None
                    return False, {
                        "ok": False,
                        "reason": f"placement_{outcome}",
                        "symbol": str(order.get("symbol") or ""),
                    }
                logging.warning(
                    "Skipping duplicate buy submission for %s: operation=%s state=%s.",
                    order.get("symbol"),
                    placement.operation_id,
                    placement.state,
                )
                return (
                    False,
                    {
                        "ok": False,
                        "reason": f"placement_{placement.state}",
                        "symbol": str(order.get("symbol") or ""),
                    },
                )

            try:
                order_status = await self.placement_workflow.submit(
                    placement.operation_id,
                    symbol=order["symbol"],
                    side="buy",
                    submit=lambda: self.exchange.create_spot_market_buy(order, config),
                )
            except ExchangePostSubmissionFailure:
                return False, {
                    "ok": False,
                    "reason": "placement_reconciliation_pending",
                    "symbol": str(order.get("symbol") or ""),
                }
            except ExchangeSubmissionIndeterminate:
                return False, {
                    "ok": False,
                    "reason": "placement_indeterminate",
                    "symbol": str(order.get("symbol") or ""),
                }
            if not order_status:
                precheck = self.exchange.get_last_buy_precheck_result()
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.REJECTED,
                    reason_code=str((precheck or {}).get("reason") or "not_filled"),
                )
                return False, precheck
            if not has_valid_buy_fill(order_status):
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.ACCEPTED,
                    exchange_order_id=str(order_status.get("id") or "") or None,
                    result=dict(order_status),
                )
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.QUARANTINED,
                    reason_code="invalid_buy_fill",
                    error_message="Exchange returned an accepted buy without a valid fill.",
                )
                return (
                    False,
                    {
                        "ok": False,
                        "reason": "placement_quarantined",
                        "symbol": str(order.get("symbol") or ""),
                    },
                )
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.FILLED,
                exchange_order_id=str(
                    order_status.get("id") or order_status.get("orderid") or ""
                )
                or None,
                result=dict(order_status),
            )
            finalized = await finalize_buy_order(
                order_status,
                config,
                original_order=order,
                placement_operation_id=placement.operation_id,
                dependencies=self.finalization,
            )
            if not finalized:
                return False, None
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.COMPLETED,
            )
            return True, None
        finally:
            await budget_lease.release()

    async def receive_manual_buy_add(
        self,
        symbol: str,
        date_input: Any,
        price_raw: Any,
        amount_raw: Any,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Append a manual buy as a safety-order row without exchange execution."""
        normalized_symbol = normalize_order_symbol(symbol)
        async with lifecycle_mutation_coordinator.mutation(
            normalized_symbol
        ) as admitted:
            if not admitted:
                raise ValueError("Cannot add a manual buy during backup restore.")
            return await self._receive_manual_buy_add(
                normalized_symbol,
                date_input,
                price_raw,
                amount_raw,
                config,
            )

    async def _receive_manual_buy_add(
        self,
        symbol: str,
        date_input: Any,
        price_raw: Any,
        amount_raw: Any,
        config: dict[str, Any],
    ) -> dict[str, Any]:
        """Persist one manual buy with the symbol prelocked."""
        request = parse_manual_buy_add_request(
            symbol=symbol,
            date_input=date_input,
            price_raw=price_raw,
            amount_raw=amount_raw,
        )
        normalized_symbol = request.symbol
        lifecycle_mutation_coordinator.assert_prelocked(normalized_symbol)

        rejection = await self.routing.reject_legacy_lifecycle(
            normalized_symbol, "manual_buy_add"
        )
        if rejection is not None:
            raise ValueError(rejection.user_message)

        open_trade_rows = await self.trades.get_open_trades_by_symbol(normalized_symbol)
        if not open_trade_rows:
            raise ValueError(f"No open trade found for {normalized_symbol}.")
        open_trade = open_trade_rows[0]

        existing_trades = await self.trades.get_trades_by_symbol(normalized_symbol)
        if not existing_trades:
            raise ValueError(f"No existing trade rows found for {normalized_symbol}.")

        last_trade = max(
            existing_trades,
            key=lambda trade: float(trade.get("timestamp") or 0.0),
        )
        last_timestamp = int(float(last_trade.get("timestamp") or 0.0))
        if request.timestamp_ms < last_timestamp:
            raise ValueError(
                "Date must be greater than or equal to the latest existing buy date."
            )

        trade_data = await self.trades.get_trades_for_orders(normalized_symbol)
        if not trade_data:
            raise ValueError(f"Cannot resolve trade context for {normalized_symbol}.")
        gate = evaluate_buy_like_gate(
            symbol=normalized_symbol,
            config=config,
            trade_data=trade_data,
        )
        if not gate.allowed:
            raise ValueError(gate.message or "Manual buy add is currently blocked.")

        previous_price = float(last_trade.get("price") or 0.0)
        ordersize = calculate_order_size(price=request.price, amount=request.amount)
        so_percentage = calculate_so_percentage(
            price=request.price,
            previous_price=previous_price,
            is_base=False,
        )
        safetyorders_count = int(trade_data.get("safetyorders_count") or 0)
        order_count = safetyorders_count + 1

        trade_payload = build_manual_buy_trade_payload(
            normalized_symbol=normalized_symbol,
            timestamp_ms=request.timestamp_ms,
            price=request.price,
            amount=request.amount,
            ordersize=float(ordersize),
            amount_precision=request.amount_precision,
            order_count=order_count,
            so_percentage=so_percentage,
            trade_data=trade_data,
        )
        open_trade_payload = build_manual_buy_open_trade_payload(
            open_trade=open_trade,
            amount=request.amount,
            ordersize=float(ordersize),
            order_count=order_count,
            tp_percent=float(config.get("tp", 0.0) or 0.0),
        )
        budget_warning = await self._build_manual_buy_budget_warning(
            normalized_symbol,
            float(ordersize),
            order_count,
            config,
        )

        canceled = await self._cancel_tp_limit_order_locked(
            normalized_symbol,
            config,
        )
        if not canceled:
            raise ValueError(
                "Cannot add manual buy while the proactive TP limit order is filled "
                "or could not be canceled."
            )

        await persist_manual_buy_add(
            normalized_symbol,
            trade_payload,
            open_trade_payload,
        )
        await self.trades.invalidate_trade_caches()
        return {
            "symbol": normalized_symbol,
            "timestamp": request.timestamp_ms,
            "price": request.price,
            "amount": request.amount,
            "ordersize": float(ordersize),
            "so_percentage": float(so_percentage),
            "order_count": order_count,
            **({"capital_budget_warning": budget_warning} if budget_warning else {}),
        }

    async def _build_manual_buy_budget_warning(
        self,
        symbol: str,
        ordersize: float,
        order_count: int,
        config: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Return a warning payload for ledger-only manual buys that exceed budget."""
        budget_check = await self.capital_budget.check_order(
            {
                "ordersize": float(ordersize),
                "symbol": symbol,
                "baseorder": False,
                "safetyorder": True,
                "order_count": order_count,
            },
            config,
        )
        if budget_check.ok:
            return None
        warning = budget_check.to_precheck_result()
        logging.warning(
            "Manual ledger buy add for %s exceeds capital budget (%s). "
            "Recording ledger row without exchange execution.",
            symbol,
            warning.get("reason", "unknown"),
        )
        return warning

    async def receive_stop_signal(
        self,
        symbol: str,
        config: dict[str, Any] | None = None,
        *,
        expected_snapshot: LifecycleSnapshotIdentity | None = None,
        operator_exit_block: dict[str, str] | None = None,
    ) -> bool:
        """Stop trading for a symbol."""
        try:
            normalized_symbol = normalize_order_symbol(symbol)
            async with lifecycle_mutation_coordinator.mutation(
                normalized_symbol
            ) as admitted:
                if not admitted:
                    logging.info(
                        "Skipping stop order for %s during maintenance.",
                        normalized_symbol,
                    )
                    return False
                if not await self.routing.snapshot_is_current(
                    expected_snapshot,
                    normalized_symbol,
                    config or {},
                ):
                    return False
                return await self._receive_stop_signal(
                    normalized_symbol,
                    config,
                    operator_exit_block=operator_exit_block,
                )
        except ValueError:
            logging.warning("Skipping stop order with invalid symbol: %s", symbol)
            return False

    async def receive_stop_signal_result(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> OrderMutationResult:
        """Stop a trade and return an explicit operator-visible outcome."""
        try:
            normalized_symbol = normalize_order_symbol(symbol)
        except ValueError:
            return OrderMutationResult(
                operation_id=str(operation_id or ""),
                symbol=str(symbol or ""),
                action="manual_stop",
                status=OrderMutationStatus.REJECTED,
                reason_code="invalid_symbol",
                user_message="The symbol is invalid.",
            )
        rejection = await self.routing.reject_legacy_lifecycle(
            normalized_symbol, "manual_stop", operation_id
        )
        if rejection is not None:
            return rejection
        try:
            trade = await self.routing.load_authoritative_trade(normalized_symbol)
        except TradeStateUnavailableError:
            return self.routing.trade_state_unavailable_result(
                operation_id=operation_id,
                symbol=normalized_symbol,
                action="manual_stop",
            )
        if trade is None:
            return OrderMutationResult(
                operation_id=str(operation_id or ""),
                symbol=normalized_symbol,
                action="manual_stop",
                status=OrderMutationStatus.REJECTED,
                reason_code="trade_not_found",
                user_message="No active trade was found.",
            )
        snapshot = LifecycleSnapshotIdentity.from_trade(trade, config)
        resolved_operation_id = str(
            operation_id
            or build_derived_operation_id(
                "manual_stop",
                snapshot.deal_id,
                snapshot.execution_count,
            )
        )
        operator_exit_block: dict[str, str] = {}
        applied = await self.receive_stop_signal(
            normalized_symbol,
            config,
            expected_snapshot=snapshot,
            operator_exit_block=operator_exit_block,
        )
        if applied:
            status = OrderMutationStatus.APPLIED
            reason_code = "mutation_applied"
            message = "The trade was stopped."
        elif operator_exit_block:
            # The close-while-armed guard refused before any close: report the
            # typed, condition-naming rejection directly.
            return OrderMutationResult(
                operation_id=resolved_operation_id,
                symbol=normalized_symbol,
                action="manual_stop",
                status=OrderMutationStatus.REJECTED,
                reason_code=operator_exit_block["reason_code"],
                user_message=operator_exit_block["user_message"],
            )
        else:
            current_trade = await self.routing.load_fresh_trade(normalized_symbol)
            is_stale = current_trade is not None and not snapshots_match(
                snapshot,
                current_trade,
                config,
            )
            status = (
                OrderMutationStatus.STALE if is_stale else OrderMutationStatus.REJECTED
            )
            reason_code = "stale_snapshot" if is_stale else "mutation_rejected"
            message = (
                "Trade state changed before execution. Refresh and try again."
                if is_stale
                else "The trade could not be stopped."
            )
        return OrderMutationResult(
            operation_id=resolved_operation_id,
            symbol=normalized_symbol,
            action="manual_stop",
            status=status,
            reason_code=reason_code,
            user_message=message,
        )

    async def _receive_stop_signal(
        self,
        symbol: str,
        config: dict[str, Any] | None = None,
        *,
        operator_exit_block: dict[str, str] | None = None,
    ) -> bool:
        """Close the ledger at its current market mark without selling inventory."""
        logging.info("Incoming stop order")
        symbol = normalize_order_symbol(symbol)
        lifecycle_mutation_coordinator.assert_prelocked(symbol)
        if await self.routing.reject_legacy_lifecycle(symbol, "manual_stop"):
            return False
        # A stop is an operator exit: refuse while a manual limit is armed or
        # potentially live (the deal's OpenTrades row owns the armed slot, and
        # a closing deal must never orphan a resting order). The guard
        # re-evaluates under the symbol lock.
        close_block = await self._manual_limit_close_block(symbol)
        if close_block is not None:
            if operator_exit_block is not None:
                operator_exit_block["reason_code"] = close_block[0]
                operator_exit_block["user_message"] = close_block[1]
            logging.warning(
                "Refusing stop for %s: %s.",
                symbol,
                close_block[0],
            )
            return False
        try:
            canceled = await self._cancel_tp_limit_order_locked(
                symbol,
                config or {},
            )
            if not canceled:
                return False
            # Cancellation can record another partial fill. Reload under the
            # lifecycle lock so only the remaining coins receive the market mark.
            trade = await self.routing.load_authoritative_trade(symbol)
            if trade is None:
                return False
            price = float(trade.get("current_price") or 0.0)
            amount = float(trade["sellable_amount"])
            cost = float(trade["total_cost"])
            if (
                not all(math.isfinite(value) for value in (price, amount, cost))
                or price <= 0
                or amount < 0
                or cost <= 0
            ):
                logging.warning("Cannot value stopped trade for %s.", symbol)
                return False
            # A stop must trust the already-sold proceeds: read them fail-closed
            # so a transient error aborts the close instead of committing wrong
            # P&L on silently swallowed zero totals (the persist reuses a retrying
            # write, so a read failure must not be tolerated here).
            (
                partial_amount,
                partial_proceeds,
            ) = await self.trades.get_partial_sell_execution(symbol, fail_on_error=True)
            close_context = await calculate_closed_trade_stats(
                {
                    "symbol": symbol,
                    "total_cost": cost,
                    "total_amount": amount,
                    "price": price,
                    "close_reason": "manual_stop",
                    "metadata_json": json.dumps(
                        {"valuation_only": True, "source": "manual_stop"}
                    ),
                },
                dependencies=self.finalization,
                partial_amount=partial_amount,
                partial_proceeds=partial_proceeds,
            )
            payload = close_context["payload"]
            payload["valuation_quantity"] = amount
            payload["valuation_price"] = price
            payload["sell_executions"] = []
            # Existing partial-sale totals are gross and do not prove fee coverage.
            payload["profit"] = None
            payload["profit_percent"] = None
            payload["tp_price"] = (
                partial_proceeds / partial_amount if partial_amount > 0 else None
            )
            await persist_closed_trade(symbol, close_context["payload"])
            await self.trades.invalidate_trade_caches()
            return True
        except (
            BaseORMException,
            RuntimeError,
            TypeError,
            ValueError,
            OSError,
            sqlite3.Error,
        ) as e:
            logging.error(
                "Cannot stop trade for %s. See trade logs for errors. Cause: %s",
                symbol,
                e,
                exc_info=True,
            )
            return False

    async def receive_sell_signal(self, symbol: str, config: dict[str, Any]) -> bool:
        """Handle a manual sell signal."""
        symbol = normalize_order_symbol(symbol)
        if await self.routing.reject_legacy_lifecycle(symbol, "manual_sell"):
            return False
        trades = await self.trades.get_trades_for_orders(symbol)
        if not trades:
            logging.error("No running trade found for manual sell of %s.", symbol)
            return False

        actual_pnl = self.utils.calculate_actual_pnl(trades)
        order = build_manual_sell_order_intent(trades, actual_pnl)
        # Operator exits are guarded under the symbol lock (close-while-armed).
        order["_operator_exit_guard"] = True
        return await self.receive_sell_order(order, config)

    async def receive_sell_signal_result(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> OrderMutationResult:
        """Handle a manual sell and report its durable execution outcome."""
        symbol = normalize_order_symbol(symbol)
        rejection = await self.routing.reject_legacy_lifecycle(
            symbol, "manual_sell", operation_id
        )
        if rejection is not None:
            return rejection
        try:
            trades = await self.routing.load_authoritative_trade(symbol)
        except TradeStateUnavailableError:
            return self.routing.trade_state_unavailable_result(
                operation_id=operation_id,
                symbol=symbol,
                action="manual_sell",
            )
        if not trades:
            if operation_id:
                existing = await self.routing.get_placement_intent(str(operation_id))
                if existing is not None:
                    status = (
                        OrderMutationStatus.DEDUPLICATED
                        if str(existing.state) == PlacementIntentState.COMPLETED.value
                        else OrderMutationStatus.INDETERMINATE
                    )
                    return OrderMutationResult(
                        operation_id=str(operation_id),
                        symbol=symbol,
                        action="manual_sell",
                        status=status,
                        reason_code=(
                            "duplicate_operation"
                            if status is OrderMutationStatus.DEDUPLICATED
                            else str(existing.reason_code or existing.state)
                        ),
                        user_message=(
                            "This operation was already completed; no duplicate "
                            "order was sent."
                            if status is OrderMutationStatus.DEDUPLICATED
                            else "The exchange outcome is not yet known. "
                            "Reconciliation is required."
                        ),
                        exchange_order_id=str(existing.exchange_order_id or "") or None,
                        client_order_id=str(existing.client_order_id or "") or None,
                        # Scoped re-verification P2: the deduplicated
                        # replay is the journal's terminal outcome; the
                        # indeterminate branch leaves the record unresolved.
                        journal_resolved=(status is OrderMutationStatus.DEDUPLICATED),
                    )
            logging.error("No running trade found for manual sell of %s.", symbol)
            return OrderMutationResult(
                operation_id=str(operation_id or ""),
                symbol=symbol,
                action="manual_sell",
                status=OrderMutationStatus.REJECTED,
                reason_code="trade_not_found",
                user_message="No active trade was found.",
            )

        snapshot = LifecycleSnapshotIdentity.from_trade(trades, config)
        actual_pnl = self.utils.calculate_actual_pnl(trades)
        order = build_manual_sell_order_intent(trades, actual_pnl)
        order["lifecycle_snapshot"] = snapshot.to_dict()
        # Operator exits are guarded under the symbol lock (close-while-armed).
        order["_operator_exit_guard"] = True
        if operation_id:
            order["operation_id"] = str(operation_id)
        else:
            ensure_operation_id(order, "manual_sell")
        preexisting = await self.routing.get_placement_intent(order["operation_id"])
        applied = await self.receive_sell_order(order, config)
        close_block = order.get("_operator_close_block")
        if close_block is not None:
            # The close-while-armed guard refused before any exchange effect:
            # report the typed, condition-naming rejection directly.
            return OrderMutationResult(
                operation_id=str(order.get("operation_id") or ""),
                symbol=symbol,
                action="manual_sell",
                status=OrderMutationStatus.REJECTED,
                reason_code=close_block[0],
                user_message=close_block[1],
            )
        return await self.routing.operator_mutation_result(
            order=order,
            action="manual_sell",
            applied=applied,
            preexisting_operation=preexisting is not None,
            expected_snapshot=snapshot,
            config=config,
        )

    async def receive_buy_signal(
        self, symbol: str, ordersize: float, config: dict[str, Any]
    ) -> bool:
        """Handle a manual buy signal."""
        symbol = normalize_order_symbol(symbol)
        if await self.routing.reject_legacy_lifecycle(symbol, "manual_buy"):
            return False
        trades = await self.trades.get_trades_for_orders(symbol)

        if not trades:
            return False

        actual_pnl = self.utils.calculate_actual_pnl(trades)
        order = build_manual_buy_order_intent(symbol, ordersize, trades, actual_pnl)
        return await self.receive_buy_order(order, config)

    async def receive_buy_signal_result(
        self,
        symbol: str,
        ordersize: float,
        config: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> OrderMutationResult:
        """Handle a manual safety buy and report its durable outcome."""
        symbol = normalize_order_symbol(symbol)
        rejection = await self.routing.reject_legacy_lifecycle(
            symbol, "manual_buy", operation_id
        )
        if rejection is not None:
            return rejection
        if operation_id:
            existing = await self.routing.get_placement_intent(str(operation_id))
            if existing is not None:
                recorded = deserialize_placement_payload(
                    getattr(existing, "request_json", None)
                )
                payload_matches = retry_request_matches_intent(
                    intent=existing,
                    symbol=symbol,
                    ordersize=ordersize,
                ) and replay_matches_recorded_order_type(
                    recorded=recorded,
                    requested_type=MANUAL_ORDER_TYPE_MARKET,
                )
                if not payload_matches:
                    # One operation id never places a second order, and never
                    # crosses order types: a different payload (including a
                    # market request over a recorded manual limit placement)
                    # under the same id must not read as a silent dedup
                    # success either. A definitively resolved record reports
                    # the release-eligible variant so the client may retry
                    # with a fresh id; an unresolved record keeps the
                    # retention code (re-review P1: retaining a resolved
                    # record's id locks the dialog out for the session).
                    resolved = recorded_placement_is_resolved(existing)
                    return OrderMutationResult(
                        operation_id=str(operation_id),
                        symbol=symbol,
                        action="manual_buy",
                        status=OrderMutationStatus.REJECTED,
                        reason_code=(
                            "operation_payload_mismatch_resolved"
                            if resolved
                            else "operation_payload_mismatch"
                        ),
                        user_message=(
                            "This operation id was already used with a "
                            "different order that has since resolved; no "
                            "duplicate order was sent. You may submit a new "
                            "order."
                            if resolved
                            else "This operation id was already used with a "
                            "different order; no duplicate order was sent."
                        ),
                        exchange_order_id=str(existing.exchange_order_id or "") or None,
                        client_order_id=str(existing.client_order_id or "") or None,
                        # Scoped re-verification P2: only the resolved
                        # variant is the journal's terminal outcome; the
                        # plain variant leaves the record unresolved.
                        journal_resolved=resolved,
                    )
                return self.routing.operator_result_from_intent(
                    intent=existing,
                    operation_id=str(operation_id),
                    symbol=symbol,
                    action="manual_buy",
                    applied=False,
                    preexisting_operation=True,
                )
        try:
            trades = await self.routing.load_authoritative_trade(symbol)
        except TradeStateUnavailableError:
            return self.routing.trade_state_unavailable_result(
                operation_id=operation_id,
                symbol=symbol,
                action="manual_buy",
            )

        if not trades:
            return OrderMutationResult(
                operation_id=str(operation_id or ""),
                symbol=symbol,
                action="manual_buy",
                status=OrderMutationStatus.REJECTED,
                reason_code="trade_not_found",
                user_message="No active trade was found.",
            )

        snapshot = LifecycleSnapshotIdentity.from_trade(trades, config)
        actual_pnl = self.utils.calculate_actual_pnl(trades)
        order = build_manual_buy_order_intent(symbol, ordersize, trades, actual_pnl)
        order["lifecycle_snapshot"] = snapshot.to_dict()
        # The frozen t2 marking contract: a real manual buy persists with the
        # manual_order_type marker so the ledger resolves role manual_order.
        order["manual_order_type"] = MANUAL_ORDER_TYPE_MARKET
        if operation_id:
            order["operation_id"] = str(operation_id)
        else:
            ensure_operation_id(order, "manual_buy")
        preexisting = await self.routing.get_placement_intent(order["operation_id"])
        applied = await self.receive_buy_order(order, config)
        result = await self.routing.operator_mutation_result(
            order=order,
            action="manual_buy",
            applied=applied,
            preexisting_operation=preexisting is not None,
            expected_snapshot=snapshot,
            config=config,
        )
        if applied:
            receipt = await self._manual_buy_receipt(order)
            if receipt is not None:
                result = replace(result, receipt=receipt)
        return result

    async def _manual_buy_receipt(self, order: dict[str, Any]) -> dict[str, Any] | None:
        """Assemble receipt figures from the durable fill evidence."""
        operation_id = str(order.get("operation_id") or "")
        if not operation_id:
            return None
        intent = await self.routing.get_placement_intent(operation_id)
        if intent is None:
            return None
        return assemble_manual_buy_receipt(intent)

    # -- Manual limit buy: arming, TP-cancel-at-arm, evidence reconcile ----

    @staticmethod
    def _manual_limit_rejection(
        *,
        operation_id: Any,
        symbol: str,
        reason_code: str,
        user_message: str,
    ) -> OrderMutationResult:
        """Build one typed rejection for a manual limit buy request."""
        return OrderMutationResult(
            operation_id=str(operation_id or ""),
            symbol=symbol,
            action=MANUAL_LIMIT_ACTION,
            status=OrderMutationStatus.REJECTED,
            reason_code=reason_code,
            user_message=user_message,
        )

    async def _manual_limit_indeterminate_result(
        self,
        operation_id: str | None,
        symbol: str,
    ) -> OrderMutationResult:
        """Report an unknown exchange outcome for a manual limit submission."""
        intent = await self.routing.get_placement_intent(str(operation_id or ""))
        if intent is not None:
            return self.routing.operator_result_from_intent(
                intent=intent,
                operation_id=str(operation_id or ""),
                symbol=symbol,
                action=MANUAL_LIMIT_ACTION,
                applied=False,
                preexisting_operation=False,
            )
        return OrderMutationResult(
            operation_id=str(operation_id or ""),
            symbol=symbol,
            action=MANUAL_LIMIT_ACTION,
            status=OrderMutationStatus.INDETERMINATE,
            reason_code="placement_indeterminate",
            user_message=(
                "The exchange outcome is not yet known. Reconciliation is required."
            ),
        )

    async def receive_manual_limit_buy_result(
        self,
        symbol: str,
        ordersize: Any,
        config: dict[str, Any],
        *,
        price_raw: Any,
        operation_id: str | None = None,
    ) -> OrderMutationResult:
        """Arm one operator manual limit buy and report its durable outcome.

        The request carries the limit price (query or body). A missing or
        exchange-precision-failing price is a typed rejection with zero
        exchange effects. A valid request passes the same gate set as the
        market manual buy (fresh under-lock denylist read, venue binding,
        global/mission pause, delisting), submits a resting LIMIT order
        through the placement workflow, and arms the deal's manual_limit_*
        single slot. Exactly one manual limit may be armed per deal; a
        second submission while armed is refused with reason
        ``manual_limit_armed``.
        """
        try:
            normalized_symbol = normalize_order_symbol(symbol)
        except ValueError:
            return self._manual_limit_rejection(
                operation_id=operation_id,
                symbol=str(symbol or ""),
                reason_code="invalid_symbol",
                user_message="The symbol is invalid.",
            )
        if price_raw is None or not str(price_raw).strip():
            return self._manual_limit_rejection(
                operation_id=operation_id,
                symbol=normalized_symbol,
                reason_code="limit_price_required",
                user_message=("A limit price is required for a manual limit buy."),
            )
        try:
            price = parse_positive_float(price_raw, "limit price")
        except ValueError:
            return self._manual_limit_rejection(
                operation_id=operation_id,
                symbol=normalized_symbol,
                reason_code="limit_price_invalid",
                user_message="The limit price is not a valid positive number.",
            )
        try:
            requested_ordersize = parse_positive_float(ordersize, "order size")
        except ValueError:
            return self._manual_limit_rejection(
                operation_id=operation_id,
                symbol=normalized_symbol,
                reason_code="invalid_order_size",
                user_message="The order size is not a valid positive number.",
            )
        rejection = await self.routing.reject_legacy_lifecycle(
            normalized_symbol, MANUAL_LIMIT_ACTION, operation_id
        )
        if rejection is not None:
            return rejection
        try:
            trade = await self.routing.load_authoritative_trade(normalized_symbol)
        except TradeStateUnavailableError:
            return self.routing.trade_state_unavailable_result(
                operation_id=operation_id,
                symbol=normalized_symbol,
                action=MANUAL_LIMIT_ACTION,
            )
        if not trade:
            return self._manual_limit_rejection(
                operation_id=operation_id,
                symbol=normalized_symbol,
                reason_code="trade_not_found",
                user_message="No active trade was found.",
            )
        if operation_id:
            existing = await self.routing.get_placement_intent(operation_id)
            if existing is not None:
                replay = False
                if retry_request_matches_intent(
                    intent=existing,
                    symbol=normalized_symbol,
                    ordersize=requested_ordersize,
                ):
                    # One operation id never places a second order, and never
                    # crosses order types: a different limit price under the
                    # same id — or a recorded manual market placement — is a
                    # payload mismatch, never a silent dedup success.
                    recorded = deserialize_placement_payload(existing.request_json)
                    if replay_matches_recorded_order_type(
                        recorded=recorded,
                        requested_type=MANUAL_ORDER_TYPE_LIMIT,
                    ):
                        recorded_price = recorded.get("limit_price")
                        replay = recorded_price is None
                        if not replay:
                            try:
                                replay = math.isclose(
                                    float(recorded_price),
                                    price,
                                    rel_tol=1e-12,
                                    abs_tol=1e-12,
                                )
                            except (TypeError, ValueError):
                                replay = False
                if replay:
                    return self.routing.operator_result_from_intent(
                        intent=existing,
                        operation_id=operation_id,
                        symbol=normalized_symbol,
                        action=MANUAL_LIMIT_ACTION,
                        applied=False,
                        preexisting_operation=True,
                    )
                # Same resolved/unresolved mismatch split as the market
                # entry: a definitively resolved record releases the
                # client's retry id; an unresolved record keeps it.
                resolved = recorded_placement_is_resolved(existing)
                return OrderMutationResult(
                    operation_id=operation_id,
                    symbol=normalized_symbol,
                    action=MANUAL_LIMIT_ACTION,
                    status=OrderMutationStatus.REJECTED,
                    reason_code=(
                        "operation_payload_mismatch_resolved"
                        if resolved
                        else "operation_payload_mismatch"
                    ),
                    user_message=(
                        "This operation id was already used with a "
                        "different order that has since resolved; no "
                        "duplicate order was sent. You may submit a new "
                        "order."
                        if resolved
                        else "This operation id was already used with a "
                        "different order; no duplicate order was sent."
                    ),
                    exchange_order_id=(str(existing.exchange_order_id or "") or None),
                    client_order_id=(str(existing.client_order_id or "") or None),
                    # Scoped re-verification P2: only the resolved
                    # variant is the journal's terminal outcome; the
                    # plain variant leaves the record unresolved.
                    journal_resolved=resolved,
                )
        snapshot = LifecycleSnapshotIdentity.from_trade(trade, config)
        order: dict[str, Any] = {
            "ordersize": float(requested_ordersize),
            "symbol": normalized_symbol,
            "direction": str(trade.get("direction") or "long"),
            "botname": str(trade.get("bot") or ""),
            "baseorder": False,
            "safetyorder": True,
            "order_count": int(trade.get("safetyorders_count") or 0) + 1,
            "ordertype": "limit",
            "so_percentage": float(self.utils.calculate_actual_pnl(trade)),
            "side": "buy",
            "manual_order_type": MANUAL_ORDER_TYPE_LIMIT,
            "limit_price": float(price),
            "deal_id": trade.get("deal_id"),
            "lifecycle_snapshot": snapshot.to_dict(),
        }
        if operation_id:
            order["operation_id"] = str(operation_id)
        else:
            ensure_operation_id(order, MANUAL_LIMIT_ACTION)
        async with lifecycle_mutation_coordinator.mutation(
            normalized_symbol
        ) as admitted:
            if not admitted:
                logging.info(
                    "Refusing manual limit buy for %s during maintenance.",
                    normalized_symbol,
                )
                return self._manual_limit_rejection(
                    operation_id=order.get("operation_id"),
                    symbol=normalized_symbol,
                    reason_code="trading_maintenance",
                    user_message=(
                        "Trading maintenance is in progress; no order was sent."
                    ),
                )
            if not await self.routing.order_snapshot_is_current(order, config):
                return OrderMutationResult(
                    operation_id=str(order.get("operation_id") or ""),
                    symbol=normalized_symbol,
                    action=MANUAL_LIMIT_ACTION,
                    status=OrderMutationStatus.STALE,
                    reason_code="stale_snapshot",
                    user_message=(
                        "Trade state changed before execution. Refresh and try again."
                    ),
                )
            return await self._receive_manual_limit_buy(order, config, price=price)

    async def _receive_manual_limit_buy(
        self,
        order: dict[str, Any],
        config: dict[str, Any],
        *,
        price: float,
    ) -> OrderMutationResult:
        """Execute one manual limit buy arming with the symbol prelocked."""
        symbol = str(order["symbol"])
        lifecycle_mutation_coordinator.assert_prelocked(symbol)
        blocked_reason = await manual_buy_admission_blocked(
            symbol=symbol,
            receipt_config=config,
        )
        if blocked_reason is not None:
            logging.warning(
                "Refusing manual limit buy for %s: %s.", symbol, blocked_reason
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code=blocked_reason,
                user_message=("The manual limit buy was refused before submission."),
            )
        trade_data = await self.trades.get_trades_for_orders(symbol)
        gate = evaluate_buy_like_gate(
            symbol=symbol,
            config=config,
            trade_data=trade_data,
        )
        if not gate.allowed:
            logging.warning(
                "Refusing manual limit buy for %s: %s (%s).",
                symbol,
                gate.reason_code,
                gate.message,
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code=str(gate.reason_code or "buy_gate_blocked"),
                user_message=str(gate.message or "The manual limit buy is blocked."),
            )
        delisting_decision = await self.delisting_protection.evaluate_buy(
            symbol,
            config,
        )
        if not delisting_decision.allowed:
            logging.warning(
                "Refusing manual limit buy for %s: %s (%s).",
                symbol,
                delisting_decision.reason_code,
                delisting_decision.message,
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code=str(delisting_decision.reason_code or "blocked_delisting"),
                user_message=str(
                    delisting_decision.message
                    or "The manual limit buy is blocked by delisting protection."
                ),
            )
        ai_gate = await evaluate_entry_enforcement(symbol, order, config)
        if not ai_gate.allowed:
            logging.warning(
                "Refusing manual limit buy for %s: AI trust entry enforcement "
                "blocked the entry.",
                symbol,
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code=str(ai_gate.reason_code or "ai_trust_entry_blocked"),
                user_message=(
                    "The manual limit buy was blocked by AI trust entry enforcement."
                ),
            )
        open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        open_trade = open_trade_rows[0] if open_trade_rows else None
        if open_trade is None:
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code="trade_not_found",
                user_message="No active trade was found.",
            )
        # One armed manual limit per deal: the single slot never holds two
        # orders, so a second submission is refused before any exchange
        # effect (typed reason pinned by the frozen contract).
        if str(open_trade.get("manual_limit_order_id") or "").strip():
            logging.warning(
                "Refusing manual limit buy for %s: a manual limit is already armed.",
                symbol,
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code="manual_limit_armed",
                user_message=(
                    "A manual limit order is already armed for this deal; "
                    "only one armed manual limit is allowed."
                ),
            )
        # Price validation is a read-only exchange check that must precede
        # every exchange mutation (including the TP-cancel-at-arm step).
        try:
            conforming_price = await self.exchange.validate_spot_limit_buy_price(
                symbol,
                price,
                config,
            )
        except UnsupportedExchangeCapability as exc:
            logging.error("%s", exc)
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code="unsupported_exchange_reconciliation",
                user_message=(
                    "The configured exchange cannot reconcile limit orders safely."
                ),
            )
        if conforming_price is None:
            logging.warning(
                "Refusing manual limit buy for %s: price %s fails exchange "
                "price precision.",
                symbol,
                price,
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code="limit_price_precision",
                user_message=(
                    "The limit price does not conform to the exchange's price "
                    "precision."
                ),
            )
        # An armed manual limit requires no conflicting armed TP limit: the
        # TP limit is cancelled through the confirmed-cancel path first, and
        # arming is refused if that cancel fails (mirrors the TP-limit stop
        # rule).
        canceled = await self._cancel_tp_limit_for_manual_arm_locked(
            symbol,
            config,
            open_trade,
        )
        if not canceled:
            logging.warning(
                "Refusing manual limit buy for %s: an armed proactive TP "
                "limit order could not be canceled first.",
                symbol,
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code="tp_limit_cancel_unconfirmed",
                user_message=(
                    "The manual limit buy was refused: an armed TP limit "
                    "order could not be canceled and confirmed."
                ),
            )
        budget_lease, budget_check = await self.capital_budget.acquire_order_lease(
            order,
            config,
        )
        if not budget_check.ok:
            precheck = budget_check.to_precheck_result()
            logging.warning(
                "Refusing manual limit buy for %s: capital budget check "
                "failed (%s). required=%s available=%s",
                symbol,
                precheck.get("reason", "unknown"),
                precheck.get("required_quote"),
                precheck.get("available_quote"),
            )
            return self._manual_limit_rejection(
                operation_id=order.get("operation_id"),
                symbol=symbol,
                reason_code=str(precheck.get("reason") or "capital_budget"),
                user_message=(
                    "The manual limit buy was refused by the capital budget."
                ),
            )
        try:
            placement = await self.placement_workflow.begin(
                order,
                config,
                action=PlacementAction.BUY,
                side="buy",
                order_type="limit",
                requested_quote=float(budget_check.order_quote or 0.0),
                reserved_quote=float(budget_check.required_quote or 0.0),
            )
            await budget_lease.bind_operation(placement.operation_id)
            if placement.completed:
                intent = await self.routing.get_placement_intent(
                    str(placement.operation_id or "")
                )
                if intent is not None:
                    return self.routing.operator_result_from_intent(
                        intent=intent,
                        operation_id=str(placement.operation_id or ""),
                        symbol=symbol,
                        action=MANUAL_LIMIT_ACTION,
                        applied=True,
                        preexisting_operation=True,
                    )
                return self._manual_limit_rejection(
                    operation_id=placement.operation_id,
                    symbol=symbol,
                    reason_code="placement_completed",
                    user_message=(
                        "This operation was already completed; no duplicate "
                        "order was sent."
                    ),
                )
            if not placement.claimed:
                logging.warning(
                    "Refusing manual limit buy for %s: placement not claimed "
                    "(operation=%s state=%s).",
                    symbol,
                    placement.operation_id,
                    placement.state,
                )
                intent = await self.routing.get_placement_intent(
                    str(placement.operation_id or "")
                )
                if intent is not None:
                    return self.routing.operator_result_from_intent(
                        intent=intent,
                        operation_id=str(placement.operation_id or ""),
                        symbol=symbol,
                        action=MANUAL_LIMIT_ACTION,
                        applied=False,
                        preexisting_operation=True,
                    )
                return self._manual_limit_rejection(
                    operation_id=placement.operation_id,
                    symbol=symbol,
                    reason_code=f"placement_{placement.state or 'blocked'}",
                    user_message=(
                        "The manual limit buy was refused before submission."
                    ),
                )
            try:
                order_status = await self.placement_workflow.submit(
                    placement.operation_id,
                    symbol=symbol,
                    side="buy",
                    submit=lambda: self.exchange.place_spot_limit_buy(order, config),
                )
            except (ExchangePostSubmissionFailure, ExchangeSubmissionIndeterminate):
                return await self._manual_limit_indeterminate_result(
                    placement.operation_id,
                    symbol,
                )
            if not order_status:
                precheck = self.exchange.get_last_buy_precheck_result()
                reason_code = str(
                    (precheck or {}).get("reason") or "limit_order_not_placed"
                )
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.REJECTED,
                    reason_code=reason_code,
                )
                return self._manual_limit_rejection(
                    operation_id=placement.operation_id,
                    symbol=symbol,
                    reason_code=reason_code,
                    user_message=(
                        "The manual limit order was not placed by the exchange."
                    ),
                )
            order_id = str(order_status.get("id") or "").strip()
            if not order_id:
                # A non-empty acknowledgement without an identity may mean a
                # live order on the venue: fail closed as indeterminate.
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.INDETERMINATE,
                    reason_code="ack_missing_identity",
                )
                return await self._manual_limit_indeterminate_result(
                    placement.operation_id,
                    symbol,
                )
            armed_price = _evidence_number(order_status.get("price")) or float(price)
            armed_amount = _evidence_number(order_status.get("amount"))
            if armed_amount <= 0:
                armed_amount = float(order.get("ordersize") or 0.0) / max(
                    armed_price, 1e-12
                )
            armed = await self.trades.set_manual_limit_order(
                symbol,
                order_id=order_id,
                price=float(armed_price),
                amount=float(armed_amount),
            )
            if not armed:
                # The order is live on the exchange and the journal row
                # tracks it, but without the armed slot nothing monitors it
                # per-tick and the cancel endpoint reports not-armed. Fail
                # closed: the confirmed-arm result is reserved for a
                # verified durable slot write. Quarantine the placement so
                # the existing repair/notice/startup-gate machinery owns
                # the live-but-unmonitored order instead of stranding it
                # as ACCEPTED (the repair endpoint accepts only quarantined
                # intents). The setter already logged the incident with its
                # traceback — no duplicate error entry here.
                quarantine_failed = False
                try:
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.QUARANTINED,
                        reason_code="manual_limit_arming_unconfirmed",
                        error_message=(
                            "The armed manual limit slot could not be "
                            "persisted after the exchange accepted the "
                            "order."
                        ),
                    )
                except (BaseORMException, RuntimeError, ValueError):
                    # Re-review P2: a second DB failure must not bypass
                    # the typed result. The row stays ACCEPTED — still
                    # blocking competing placements — and the failure is
                    # logged; the unconfirmed result still fails closed.
                    # Round-4 P3: the log names the JOURNAL placement by
                    # its operation id (plus the exchange order id and
                    # symbol) so operators can correlate both identities.
                    quarantine_failed = True
                    logging.error(
                        "Could not quarantine journal placement %s (exchange "
                        "order %s, %s) after the armed-slot write failed; the "
                        "row stays blocking.",
                        placement.operation_id,
                        order_id,
                        symbol,
                        exc_info=True,
                    )
                return OrderMutationResult(
                    operation_id=str(placement.operation_id or ""),
                    symbol=symbol,
                    action=MANUAL_LIMIT_ACTION,
                    status=OrderMutationStatus.INDETERMINATE,
                    reason_code="manual_limit_arming_unconfirmed",
                    user_message=(
                        "The manual limit order was placed on the exchange, "
                        "but Moonwalker could not arm its monitor or record "
                        "the placement for recovery. Reconcile the order "
                        "before placing anything new."
                        if quarantine_failed
                        else "The manual limit order was placed on the "
                        "exchange, but Moonwalker could not arm its "
                        "monitor. Reconcile the order before placing "
                        "anything new."
                    ),
                    exchange_order_id=order_id,
                    client_order_id=str(order.get("client_order_id") or "") or None,
                )
            logging.info(
                "Armed manual limit buy for %s: id=%s price=%s amount=%s.",
                symbol,
                order_id,
                armed_price,
                armed_amount,
            )
            # The order was placed and is monitored, but the fill outcome is
            # not yet known: the journal stays non-terminal (ACCEPTED) and
            # the per-ticker reconcile owns the outcome.
            return OrderMutationResult(
                operation_id=str(placement.operation_id or ""),
                symbol=symbol,
                action=MANUAL_LIMIT_ACTION,
                status=OrderMutationStatus.INDETERMINATE,
                reason_code="manual_limit_arming_pending",
                user_message=(
                    "The manual limit order was placed and is monitored; the "
                    "fill outcome is not yet known."
                ),
                exchange_order_id=order_id,
                client_order_id=str(order.get("client_order_id") or "") or None,
            )
        finally:
            await budget_lease.release()
            await self.exchange.close()

    async def _cancel_tp_limit_for_manual_arm_locked(
        self,
        symbol: str,
        config: dict[str, Any],
        open_trade: dict[str, Any],
    ) -> bool:
        """Cancel a deal's armed TP limit before a manual limit arms.

        Mirrors the proactive TP cancellation's confirmed-cancel contract
        (cancel + re-fetch confirmation, journal-recorded, TP slot cleared
        only on confirmation) without the client-teardown step, because the
        arming flow keeps using the same client for the limit submission
        that follows. An unconfirmable cancel leaves the TP slot intact and
        refuses the arming.
        """
        order_id = str(open_trade.get("tp_limit_order_id") or "").strip()
        if not order_id:
            return True
        cancel_order = {
            "symbol": symbol,
            "side": "sell",
            "ordertype": "limit",
            "deal_id": open_trade.get("deal_id"),
            "operation_id": build_derived_operation_id(
                PlacementAction.CANCEL,
                config.get("exchange"),
                symbol,
                order_id,
            ),
        }
        placement = await self.placement_workflow.begin(
            cancel_order,
            config,
            action=PlacementAction.CANCEL,
            side="sell",
            order_type="limit",
            exchange_order_id=order_id,
            requested_amount=float(open_trade.get("tp_limit_order_amount") or 0.0),
        )
        if placement.completed:
            return True
        if not placement.claimed:
            logging.warning(
                "Skipping manual limit arm for %s: a TP cancel is already in "
                "progress (operation=%s state=%s).",
                symbol,
                placement.operation_id,
                placement.state,
            )
            return False
        try:
            exchange_status = await self.exchange.cancel_spot_order(
                symbol,
                order_id,
                config,
            )
        except ExchangeSubmissionIndeterminate as exc:
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.INDETERMINATE,
                reason_code="cancel_response_lost",
                error_message=str(exc),
            )
            return False
        if exchange_status is None:
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.INDETERMINATE,
                reason_code="cancel_not_confirmed",
            )
            return False
        if is_exchange_order_filled(exchange_status):
            # The TP limit filled before the cancel took effect; the sell
            # machinery owns the fill, and arming must not proceed against a
            # deal that is closing.
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.REJECTED,
                exchange_order_id=order_id,
                result=dict(exchange_status),
                reason_code="order_filled_before_cancel",
            )
            return False
        if is_exchange_order_inactive(exchange_status):
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.ACCEPTED,
                exchange_order_id=order_id,
                result=dict(exchange_status),
            )
            try:
                persisted = await persist_tp_limit_cancellation(
                    symbol,
                    exchange_status,
                    placement_operation_id=placement.operation_id,
                    trades=self.trades,
                )
            except ValueError as exc:
                persisted = False
                logging.error(
                    "Confirmed cancel of proactive TP limit order %s for %s "
                    "before manual limit arming carries invalid cancellation "
                    "evidence: %s",
                    order_id,
                    symbol,
                    exc,
                )
            if not persisted:
                # The write rolled back, so the TP slot stays intact and
                # the manual limit must not arm over it. Quarantine the
                # intent for repair instead of completing it on a false
                # persistence result.
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.QUARANTINED,
                    reason_code="tp_cancellation_persistence_failed",
                )
                logging.error(
                    "Could not persist cancellation of proactive TP limit "
                    "order %s for %s before manual limit arming. Keeping "
                    "the TP limit untouched.",
                    order_id,
                    symbol,
                )
                return False
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.COMPLETED,
            )
            logging.info(
                "Canceled proactive TP limit order %s for %s before manual "
                "limit arming.",
                order_id,
                symbol,
            )
            return True
        logging.warning(
            "Could not confirm TP limit order %s for %s was canceled before "
            "manual limit arming. Keeping the TP limit untouched.",
            order_id,
            symbol,
        )
        await self.placement_intents.transition(
            placement.operation_id,
            PlacementIntentState.INDETERMINATE,
            reason_code="cancel_status_still_open",
            result=dict(exchange_status),
        )
        return False

    async def reconcile_manual_limit_order(
        self,
        trades: dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Reconcile the deal's armed manual limit from fetch-order evidence.

        Per-ticker monitoring entry: it decides only from exchange evidence.
        A proven fill is booked exactly once with the deal's actual SO math;
        a resting or partially filled order stays armed (there is no timeout
        expiry); terminal evidence without a fill quarantines with a reason
        code (never silently dropped); inactive evidence clears the slot.
        Returns True when terminal evidence was consumed (the caller may
        reload the trade state). It never closes the exchange client: the
        ticker loop owns the client lifecycle.
        """
        symbol = str((trades or {}).get("symbol") or "")
        if not symbol:
            return False
        async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
            if not admitted:
                logging.info("Skipping manual limit reconciliation during maintenance.")
                return False
            return await self._reconcile_manual_limit_order(symbol, config)

    async def _reconcile_manual_limit_order(
        self,
        symbol: str,
        config: dict[str, Any],
    ) -> bool:
        """Consume one armed manual limit's evidence with the symbol prelocked."""
        open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        open_trade = open_trade_rows[0] if open_trade_rows else None
        order_id = str((open_trade or {}).get("manual_limit_order_id") or "").strip()
        if not order_id:
            return False
        evidence = await self.exchange.fetch_spot_order(symbol, order_id, config)
        if not evidence:
            # A failed read never drops, books, or mutates a resting order;
            # the next tick consumes fresh evidence.
            return False
        filled_qty = _evidence_filled_quantity(evidence)
        if filled_qty > 0 and (
            is_exchange_order_filled(evidence) or is_exchange_order_inactive(evidence)
        ):
            return await self._book_manual_limit_fill(
                symbol,
                order_id,
                evidence,
                config,
            )
        if is_exchange_order_inactive(evidence):
            # Inactive/canceled with no fill: clear the slot and release the
            # reserved quote through the journal.
            await self._retire_manual_limit_intent(symbol, order_id)
            await self._clear_manual_limit_slot(symbol)
            logging.info(
                "Cleared inactive manual limit order %s for %s.",
                order_id,
                symbol,
            )
            return True
        if is_exchange_order_filled(evidence):
            # Terminal evidence that proves no fill quantity: quarantine it
            # with the owner-pinned reason (never silently dropped) and
            # release the slot; the journal row stays for operator review.
            await self._quarantine_manual_limit_intent(
                symbol,
                order_id,
                reason_code="buy_fill_evidence_missing",
            )
            await self._clear_manual_limit_slot(symbol)
            logging.error(
                "Quarantined manual limit order %s for %s: terminal evidence "
                "without a proven fill.",
                order_id,
                symbol,
            )
            return True
        # Resting or partially filled: the order stays armed with its
        # reserved quote; arming metadata is untouched while it rests (a
        # resting manual limit never times out). Partial-fill evidence is
        # still persisted: CCXT fetch-order 'filled' is cumulative, so the
        # durable figure tracks the latest cumulative evidence.
        if filled_qty > 0:
            await self._persist_manual_limit_fill_evidence(
                symbol,
                open_trade,
                filled_qty,
            )
        return False

    async def _persist_manual_limit_fill_evidence(
        self,
        symbol: str,
        open_trade: dict[str, Any] | None,
        filled_qty: float,
    ) -> None:
        """Persist the latest cumulative fill evidence of an armed manual limit."""
        persisted = (open_trade or {}).get("manual_limit_order_filled")
        try:
            current = float(persisted) if persisted is not None else None
        except (TypeError, ValueError):
            current = None
        if current is not None and current == filled_qty:
            return
        await self.trades.update_open_trades(
            {"manual_limit_order_filled": filled_qty},
            symbol,
        )

    async def _latest_manual_limit_intent(
        self,
        symbol: str,
        order_id: str,
    ) -> tuple[Any | None, bool]:
        """Return (newest bound buy intent, journal readable) for one order."""
        try:
            rows = await model.PlacementIntent.filter(
                symbol=symbol,
                action=PlacementAction.BUY.value,
                side="buy",
                exchange_order_id=order_id,
            ).order_by("-created_at")
        except (BaseORMException, RuntimeError, ConfigurationError):
            logging.error(
                "Manual limit reconciliation could not read the placement "
                "journal for %s order %s.",
                symbol,
                order_id,
                exc_info=True,
            )
            return None, False
        return (rows[0] if rows else None), True

    async def _book_manual_limit_fill(
        self,
        symbol: str,
        order_id: str,
        evidence: dict[str, Any],
        config: dict[str, Any],
    ) -> bool:
        """Book one proven manual limit fill exactly once, then clear the slot.

        The fill is recorded with the deal's actual SO math (the position's
        real PnL at booking, never requested-amount figures) and the frozen
        manual_order_type=limit marking. The bound journal row advances
        ACCEPTED/RECONCILING/INDETERMINATE -> FILLED -> PERSISTED (inside the
        booking transaction) -> COMPLETED, so the reserved quote is released
        and a replayed tick can never book the fill twice.
        """
        intent, journal_readable = await self._latest_manual_limit_intent(
            symbol,
            order_id,
        )
        if not journal_readable:
            # Fail closed: keep the order armed and retry on the next tick.
            return False
        state = str(intent.state) if intent is not None else None
        if state in {
            PlacementIntentState.COMPLETED.value,
            PlacementIntentState.PERSISTED.value,
        }:
            # The fill is already booked (crash-window replay): complete the
            # journal and release the slot without booking a second time.
            if state == PlacementIntentState.PERSISTED.value:
                await self.placement_intents.transition(
                    intent.operation_id,
                    PlacementIntentState.COMPLETED,
                )
            await self._clear_manual_limit_slot(symbol)
            return True
        if state in {
            PlacementIntentState.REJECTED.value,
            PlacementIntentState.QUARANTINED.value,
            PlacementIntentState.RESTORED_QUARANTINED.value,
        }:
            # A terminal disposition contradicts the fill evidence; the
            # journal row stays untouched for operator review, and the slot
            # is released so the deal is not blocked by a dead order.
            logging.error(
                "Manual limit order %s for %s shows fill evidence but its "
                "placement is %s; the journal disposition is left untouched.",
                order_id,
                symbol,
                state,
            )
            await self._clear_manual_limit_slot(symbol)
            return True
        operation_id = str(intent.operation_id) if intent is not None else None
        if state == PlacementIntentState.PREPARED.value:
            await self.placement_intents.transition(
                operation_id,
                PlacementIntentState.SUBMITTING,
            )
            state = PlacementIntentState.SUBMITTING.value
        if state == PlacementIntentState.INDETERMINATE.value:
            await self.placement_intents.mark_reconciling(operation_id)
            state = PlacementIntentState.RECONCILING.value
        if state in {
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.RECONCILING.value,
            PlacementIntentState.SUBMITTING.value,
        }:
            await self.placement_intents.transition(
                operation_id,
                PlacementIntentState.FILLED,
                exchange_order_id=order_id,
                result=dict(evidence),
            )
        # A FILLED row (or a slot without a journal row) proceeds to the
        # booking finalization.
        trade_data = await self.trades.get_trades_for_orders_fresh(symbol)
        if not trade_data:
            logging.error(
                "Cannot book manual limit fill %s for %s: the trade ledger "
                "could not be loaded.",
                order_id,
                symbol,
            )
            return False
        try:
            actual_pnl = self.utils.calculate_actual_pnl(trade_data)
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            logging.error(
                "Cannot compute the actual SO math for manual limit fill %s "
                "on %s; keeping the order armed for review.",
                order_id,
                symbol,
            )
            return False
        request = deserialize_placement_payload(
            intent.request_json if intent is not None else None
        )
        recorded_ordersize = request.get("ordersize")
        if recorded_ordersize is None and intent is not None:
            recorded_ordersize = intent.requested_quote
        filled_qty = _evidence_filled_quantity(evidence)
        fill_price = _evidence_number(evidence.get("average")) or _evidence_number(
            evidence.get("price")
        )
        # The booked cost is what the fill actually cost: the exchange
        # evidence's cost wins, else the evidence-only arithmetic
        # filled x average (the receipt path's precedence), and only
        # then the requested quote — partial fills must never book the
        # full requested amount as spent.
        evidence_cost = _evidence_number(evidence.get("cost"))
        if evidence_cost <= 0:
            evidence_cost = filled_qty * fill_price
        ordersize = (
            evidence_cost if evidence_cost > 0 else _evidence_number(recorded_ordersize)
        )
        try:
            order_count = int(request.get("order_count"))
        except (TypeError, ValueError):
            order_count = int(trade_data.get("safetyorders_count") or 0) + 1
        timestamp_raw = evidence.get("timestamp")
        try:
            timestamp = str(int(timestamp_raw)) if timestamp_raw is not None else None
        except (TypeError, ValueError):
            timestamp = None
        if timestamp is None:
            timestamp = str(int(datetime.now(timezone.utc).timestamp() * 1000))
        try:
            precision = int(evidence.get("precision") or 8)
        except (TypeError, ValueError):
            precision = 8
        order_status: dict[str, Any] = {
            "timestamp": timestamp,
            "ordersize": ordersize,
            "fees": _evidence_number(evidence.get("fees")),
            "precision": precision,
            "amount_fee": _evidence_number(evidence.get("amount_fee")),
            "amount": filled_qty,
            "price": fill_price,
            "symbol": symbol,
            "orderid": order_id,
            "botname": str(trade_data.get("bot") or ""),
            "ordertype": "limit",
            "baseorder": False,
            "safetyorder": True,
            "order_count": order_count,
            "so_percentage": float(actual_pnl),
            "direction": str(trade_data.get("direction") or "long"),
            "side": "buy",
            "manual_order_type": MANUAL_ORDER_TYPE_LIMIT,
        }
        finalized = await finalize_buy_order(
            order_status,
            config,
            original_order=order_status,
            placement_operation_id=operation_id,
            dependencies=self.finalization,
        )
        if not finalized:
            logging.error(
                "Manual limit fill %s for %s could not be finalized; the "
                "journal row stays for the next reconcile attempt.",
                order_id,
                symbol,
            )
            return False
        if operation_id:
            await self.placement_intents.transition(
                operation_id,
                PlacementIntentState.COMPLETED,
            )
        await self.trades.invalidate_trade_caches()
        await self._clear_manual_limit_slot(symbol)
        logging.info(
            "Booked manual limit fill %s for %s: amount=%s price=%s.",
            order_id,
            symbol,
            filled_qty,
            fill_price,
        )
        return True

    async def _retire_manual_limit_intent(
        self,
        symbol: str,
        order_id: str,
    ) -> None:
        """Move the bound journal row to a terminal rejection, releasing quote."""
        intent, journal_readable = await self._latest_manual_limit_intent(
            symbol,
            order_id,
        )
        if not journal_readable or intent is None:
            return
        state = str(intent.state)
        if is_terminal_placement_state(state):
            return
        if state in {
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.INDETERMINATE.value,
        }:
            # The state machine routes through reconciliation before a
            # rejection disposition.
            await self.placement_intents.mark_reconciling(intent.operation_id)
            state = PlacementIntentState.RECONCILING.value
        if state == PlacementIntentState.FILLED.value:
            # A filled order cannot be rejected; quarantine it for review.
            await self.placement_intents.transition(
                intent.operation_id,
                PlacementIntentState.QUARANTINED,
                reason_code="buy_fill_evidence_missing",
            )
            return
        await self.placement_intents.transition(
            intent.operation_id,
            PlacementIntentState.REJECTED,
            reason_code="manual_limit_canceled",
        )

    async def _quarantine_manual_limit_intent(
        self,
        symbol: str,
        order_id: str,
        *,
        reason_code: str,
    ) -> None:
        """Quarantine the bound journal row for terminal unproven evidence."""
        intent, journal_readable = await self._latest_manual_limit_intent(
            symbol, order_id
        )
        if not journal_readable or intent is None:
            return
        state = str(intent.state)
        if state in {
            PlacementIntentState.QUARANTINED.value,
            PlacementIntentState.RESTORED_QUARANTINED.value,
        }:
            return
        if is_terminal_placement_state(state):
            return
        await self.placement_intents.transition(
            intent.operation_id,
            PlacementIntentState.QUARANTINED,
            reason_code=reason_code,
        )

    async def _clear_manual_limit_slot(self, symbol: str) -> None:
        """Release the deal's armed manual-limit single slot."""
        await self.trades.update_open_trades(
            {
                "manual_limit_order_id": None,
                "manual_limit_order_price": None,
                "manual_limit_order_amount": None,
                "manual_limit_order_armed_at": None,
                "manual_limit_order_filled": None,
            },
            symbol,
        )

    # -- Manual limit cancel: operator command, engine cancel-before-sell,
    #    and the close-while-armed guard -----------------------------------

    @staticmethod
    def _manual_limit_cancel_result(
        *,
        symbol: str,
        request_operation_id: str | None,
        order_id: str,
        status: OrderMutationStatus,
        reason_code: str,
        user_message: str,
    ) -> OrderMutationResult:
        """Build one typed result for a manual-limit cancel attempt."""
        return OrderMutationResult(
            operation_id=str(request_operation_id or ""),
            symbol=symbol,
            action=MANUAL_LIMIT_CANCEL_ACTION,
            status=status,
            reason_code=reason_code,
            user_message=user_message,
            exchange_order_id=order_id,
        )

    async def _announce_engine_manual_limit_cancel(
        self,
        symbol: str,
        order_id: str,
        exchange_status: dict[str, Any],
        config: dict[str, Any],
    ) -> None:
        """Announce an engine-triggered manual-limit cancel (never silent).

        The operator's order was canceled by an engine-driven sell; the
        monitoring message names the manual-limit engine-sell condition. A
        failed announcement never undoes the confirmed exchange cancel.
        """
        try:
            await self.monitoring.notify_trade(
                "manual_limit_engine_cancel_before_sell",
                {
                    "symbol": symbol,
                    "exchange_order_id": order_id,
                    "engine_sell_context": True,
                    "exchange_status": str(exchange_status.get("status") or ""),
                },
                config,
            )
        except Exception:  # noqa: BLE001 - the cancel is confirmed; never fail it diff-guard-ok: intentional broad catch at the cancel lifecycle boundary
            logging.warning(
                "Engine manual limit cancel for %s order %s could not be "
                "announced to monitoring.",
                symbol,
                order_id,
                exc_info=True,
            )

    async def _cancel_manual_limit_order_locked(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        canceled_by: str,
        request_operation_id: str | None,
        engine_sell_reason: str | None = None,
    ) -> OrderMutationResult:
        """Cancel one armed manual limit through the confirmed-cancel path.

        The cancel runs through the placement journal with a derived CANCEL
        operation id and the confirmed-cancel exchange path. A confirmed
        cancel retires the armed placement (releasing the reserved quote),
        clears the slot, and durably closes the cancel operation; an
        uncertain outcome stays fail-closed (the slot and reservation are
        kept and the journal row records the unresolved outcome). Engine-
        triggered cancels are always announced, never silent. An engine
        cancel also durably attributes the engine sell reason that
        triggered it, so the notice feed can name the sell context.
        """
        lifecycle_mutation_coordinator.assert_prelocked(symbol)
        open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        open_trade = open_trade_rows[0] if open_trade_rows else None
        order_id = str((open_trade or {}).get("manual_limit_order_id") or "").strip()
        if not order_id:
            return self._manual_limit_cancel_result(
                symbol=symbol,
                request_operation_id=request_operation_id,
                order_id="",
                status=OrderMutationStatus.REJECTED,
                reason_code="manual_limit_not_armed",
                user_message="No manual limit order is armed for this deal.",
            )
        cancel_metadata: dict[str, Any] = {
            "manual_limit_cancel": True,
            "canceled_by": canceled_by,
        }
        if engine_sell_reason:
            # Durable attribution of WHY an engine sell canceled the armed
            # manual limit (the raw engine sell_reason); the notice feed
            # maps it onto the frontend's engine-sell-context vocabulary.
            cancel_metadata["engine_sell_reason"] = str(engine_sell_reason)
        cancel_order: dict[str, Any] = {
            "symbol": symbol,
            "side": "buy",
            "ordertype": "limit",
            "deal_id": (open_trade or {}).get("deal_id"),
            "operation_id": build_derived_operation_id(
                PlacementAction.CANCEL,
                config.get("exchange"),
                symbol,
                order_id,
            ),
            # Durable attribution from the claim: a lost cancel response can
            # never drop who triggered the cancel (engine vs operator).
            "metadata_json": json.dumps(cancel_metadata, sort_keys=True),
        }
        placement = await self.placement_workflow.begin(
            cancel_order,
            config,
            action=PlacementAction.CANCEL,
            side="buy",
            order_type="limit",
            exchange_order_id=order_id,
            requested_amount=float(
                (open_trade or {}).get("manual_limit_order_amount") or 0.0
            ),
        )
        if placement.completed:
            # A prior confirmed cancel already journaled this cancellation;
            # make the local bookkeeping idempotent and report it confirmed.
            await self._retire_manual_limit_intent(symbol, order_id)
            await self._clear_manual_limit_slot(symbol)
            return self._manual_limit_cancel_result(
                symbol=symbol,
                request_operation_id=request_operation_id,
                order_id=order_id,
                status=OrderMutationStatus.APPLIED,
                reason_code="manual_limit_canceled",
                user_message=(
                    "The armed manual limit order was canceled and confirmed."
                ),
            )
        if not placement.claimed:
            logging.warning(
                "Manual limit cancel for %s order %s is pending: "
                "operation=%s state=%s.",
                symbol,
                order_id,
                placement.operation_id,
                placement.state,
            )
            return self._manual_limit_cancel_result(
                symbol=symbol,
                request_operation_id=request_operation_id,
                order_id=order_id,
                status=OrderMutationStatus.INDETERMINATE,
                reason_code="cancel_pending",
                user_message=(
                    "A manual limit cancel is already unresolved; the armed "
                    "order is kept. Reconciliation is required."
                ),
            )
        try:
            try:
                exchange_status = await self.exchange.cancel_spot_order(
                    symbol,
                    order_id,
                    config,
                )
            except ExchangeSubmissionIndeterminate as exc:
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.INDETERMINATE,
                    reason_code="cancel_response_lost",
                    error_message=str(exc),
                )
                return self._manual_limit_cancel_result(
                    symbol=symbol,
                    request_operation_id=request_operation_id,
                    order_id=order_id,
                    status=OrderMutationStatus.INDETERMINATE,
                    reason_code="cancel_response_lost",
                    user_message=(
                        "The manual limit cancel response was lost; the armed "
                        "order is kept. Reconciliation is required."
                    ),
                )
            if exchange_status is None:
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.INDETERMINATE,
                    reason_code="cancel_not_confirmed",
                )
                return self._manual_limit_cancel_result(
                    symbol=symbol,
                    request_operation_id=request_operation_id,
                    order_id=order_id,
                    status=OrderMutationStatus.INDETERMINATE,
                    reason_code="cancel_not_confirmed",
                    user_message=(
                        "The manual limit cancel could not be confirmed; the "
                        "armed order is kept. Reconciliation is required."
                    ),
                )
            if is_exchange_order_filled(exchange_status):
                # The order filled before the cancel took effect: the fill
                # belongs to the deal and the per-ticker reconcile owns the
                # booking; the cancel itself stays fail-closed.
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.REJECTED,
                    exchange_order_id=order_id,
                    result=dict(exchange_status),
                    reason_code="order_filled_before_cancel",
                )
                return self._manual_limit_cancel_result(
                    symbol=symbol,
                    request_operation_id=request_operation_id,
                    order_id=order_id,
                    status=OrderMutationStatus.REJECTED,
                    reason_code="order_filled_before_cancel",
                    user_message=(
                        "The manual limit order filled before the cancel took "
                        "effect; the fill is reconciled into the deal."
                    ),
                )
            if is_exchange_order_inactive(exchange_status):
                if _evidence_filled_quantity(exchange_status) > 0:
                    # The cancel took effect on a partially filled order:
                    # the fill is real money and must reach the ledger.
                    # Book it through the exactly-once contract (it
                    # advances the bound buy journal to FILLED ->
                    # PERSISTED -> COMPLETED and releases the slot). If
                    # booking fails closed, keep the slot armed so the
                    # per-ticker reconcile retries instead of dropping
                    # the fill.
                    booked = await self._book_manual_limit_fill(
                        symbol,
                        order_id,
                        exchange_status,
                        config,
                    )
                    if booked:
                        await self.placement_intents.transition(
                            placement.operation_id,
                            PlacementIntentState.ACCEPTED,
                            exchange_order_id=order_id,
                            result=dict(exchange_status),
                        )
                        await self.placement_intents.transition(
                            placement.operation_id,
                            PlacementIntentState.PERSISTED,
                        )
                        await self.placement_intents.transition(
                            placement.operation_id,
                            PlacementIntentState.COMPLETED,
                        )
                        logging.info(
                            "Canceled partially filled manual limit order %s "
                            "for %s (by=%s); the partial fill was booked.",
                            order_id,
                            symbol,
                            canceled_by,
                        )
                        if canceled_by == "engine":
                            await self._announce_engine_manual_limit_cancel(
                                symbol,
                                order_id,
                                exchange_status,
                                config,
                            )
                        return self._manual_limit_cancel_result(
                            symbol=symbol,
                            request_operation_id=request_operation_id,
                            order_id=order_id,
                            status=OrderMutationStatus.APPLIED,
                            reason_code="manual_limit_canceled",
                            user_message=(
                                "The armed manual limit order was canceled "
                                "and confirmed; the partial fill was booked "
                                "into the deal."
                            ),
                        )
                    await self.placement_intents.transition(
                        placement.operation_id,
                        PlacementIntentState.INDETERMINATE,
                        exchange_order_id=order_id,
                        reason_code="cancel_fill_booking_pending",
                        result=dict(exchange_status),
                    )
                    logging.warning(
                        "Cancel of partially filled manual limit order %s "
                        "for %s took effect but the fill booking failed "
                        "closed; the armed slot is kept for the per-ticker "
                        "reconcile.",
                        order_id,
                        symbol,
                    )
                    return self._manual_limit_cancel_result(
                        symbol=symbol,
                        request_operation_id=request_operation_id,
                        order_id=order_id,
                        status=OrderMutationStatus.INDETERMINATE,
                        reason_code="cancel_fill_booking_pending",
                        user_message=(
                            "The manual limit cancel took effect; the "
                            "partial fill is pending reconciliation. The "
                            "armed order is kept until the fill is booked."
                        ),
                    )
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.ACCEPTED,
                    exchange_order_id=order_id,
                    result=dict(exchange_status),
                )
                await self._retire_manual_limit_intent(symbol, order_id)
                await self._clear_manual_limit_slot(symbol)
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.PERSISTED,
                )
                await self.placement_intents.transition(
                    placement.operation_id,
                    PlacementIntentState.COMPLETED,
                )
                logging.info(
                    "Canceled armed manual limit order %s for %s (by=%s).",
                    order_id,
                    symbol,
                    canceled_by,
                )
                if canceled_by == "engine":
                    await self._announce_engine_manual_limit_cancel(
                        symbol,
                        order_id,
                        exchange_status,
                        config,
                    )
                return self._manual_limit_cancel_result(
                    symbol=symbol,
                    request_operation_id=request_operation_id,
                    order_id=order_id,
                    status=OrderMutationStatus.APPLIED,
                    reason_code="manual_limit_canceled",
                    user_message=(
                        "The armed manual limit order was canceled and confirmed."
                    ),
                )
            logging.warning(
                "Could not confirm manual limit order %s for %s was canceled; "
                "keeping the armed slot (fail-closed).",
                order_id,
                symbol,
            )
            await self.placement_intents.transition(
                placement.operation_id,
                PlacementIntentState.INDETERMINATE,
                reason_code="cancel_status_still_open",
                result=dict(exchange_status),
            )
            return self._manual_limit_cancel_result(
                symbol=symbol,
                request_operation_id=request_operation_id,
                order_id=order_id,
                status=OrderMutationStatus.INDETERMINATE,
                reason_code="cancel_status_still_open",
                user_message=(
                    "The exchange has not confirmed the manual limit cancel "
                    "yet; the armed order is kept. Reconciliation is required."
                ),
            )
        finally:
            await self.exchange.close()

    async def cancel_manual_limit_order(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        operation_id: str | None = None,
    ) -> OrderMutationResult:
        """Cancel the deal's armed manual limit buy (operator command).

        The cancel runs through the placement journal with a derived CANCEL
        operation id and the confirmed-cancel exchange path. A confirmed
        cancel clears the armed slot and releases the reserved quote; an
        uncertain outcome stays indeterminate or quarantined (fail-closed)
        and never silently clears the slot. A request operation id honors
        the buy path's replay contract: a same-payload replay deduplicates,
        a different payload under one id is a typed mismatch, and neither
        produces a second cancel effect.
        """
        try:
            normalized_symbol = normalize_order_symbol(symbol)
        except ValueError:
            return self._manual_limit_cancel_result(
                symbol=str(symbol or ""),
                request_operation_id=operation_id,
                order_id="",
                status=OrderMutationStatus.REJECTED,
                reason_code="invalid_symbol",
                user_message="The symbol is invalid.",
            )
        rejection = await self.routing.reject_legacy_lifecycle(
            normalized_symbol, MANUAL_LIMIT_CANCEL_ACTION, operation_id
        )
        if rejection is not None:
            return rejection
        if operation_id:
            replay = await self._manual_limit_cancel_replay_result(
                normalized_symbol, str(operation_id)
            )
            if replay is not None:
                return replay
        async with lifecycle_mutation_coordinator.mutation(
            normalized_symbol
        ) as admitted:
            if not admitted:
                return self._manual_limit_cancel_result(
                    symbol=normalized_symbol,
                    request_operation_id=operation_id,
                    order_id="",
                    status=OrderMutationStatus.REJECTED,
                    reason_code="trading_maintenance",
                    user_message=(
                        "Trading maintenance is in progress; no order was sent."
                    ),
                )
            result = await self._cancel_manual_limit_order_locked(
                normalized_symbol,
                config,
                canceled_by="operator",
                request_operation_id=operation_id,
            )
            if operation_id and result.status is OrderMutationStatus.APPLIED:
                await self._record_manual_limit_cancel_operation(
                    normalized_symbol,
                    str(operation_id),
                    result,
                    config,
                )
            return result

    async def _manual_limit_cancel_replay_result(
        self,
        symbol: str,
        operation_id: str,
    ) -> OrderMutationResult | None:
        """Resolve an operator cancel replay against its recorded operation.

        Mirrors the buy path's operation-id guard: one operation id never
        produces a second cancel effect. A recorded manual-limit cancel
        whose payload matches the retry replays its durable outcome (a
        confirmed cancel reads as deduplicated); a different payload under
        the same id is a typed mismatch, never a silent dedup success.
        Returns None when the operation id has no recorded cancel, so the
        request proceeds as a fresh attempt.
        """
        existing = await self.routing.get_placement_intent(operation_id)
        if existing is None:
            return None
        recorded = deserialize_placement_payload(
            getattr(existing, "request_json", None)
        )
        recorded_symbol = str(recorded.get("symbol") or "").strip()
        is_cancel_record = (
            str(getattr(existing, "action", "") or "") == PlacementAction.CANCEL.value
            and recorded.get("manual_limit_cancel") is True
        )
        try:
            symbol_matches = (
                bool(recorded_symbol)
                and normalize_order_symbol(recorded_symbol) == symbol
            )
        except ValueError:
            symbol_matches = False
        if not (is_cancel_record and symbol_matches):
            return OrderMutationResult(
                operation_id=operation_id,
                symbol=symbol,
                action=MANUAL_LIMIT_CANCEL_ACTION,
                status=OrderMutationStatus.REJECTED,
                reason_code="operation_payload_mismatch",
                user_message=(
                    "This operation id was already used with a different "
                    "cancel request; no duplicate cancel was sent."
                ),
                exchange_order_id=str(existing.exchange_order_id or "") or None,
                client_order_id=str(existing.client_order_id or "") or None,
            )
        return self.routing.operator_result_from_intent(
            intent=existing,
            operation_id=operation_id,
            symbol=symbol,
            action=MANUAL_LIMIT_CANCEL_ACTION,
            applied=False,
            preexisting_operation=True,
        )

    async def _record_manual_limit_cancel_operation(
        self,
        symbol: str,
        operation_id: str,
        result: OrderMutationResult,
        config: dict[str, Any],
    ) -> None:
        """Bind a confirmed operator cancel to its request operation id.

        The derived CANCEL journal row owns the exchange effect; this
        durable record gives the operator's operation id a stable completed
        outcome, so a replay deduplicates instead of producing a second
        cancel effect (the buy path's one-operation-id invariant).
        Uncertain outcomes stay owned by the nonterminal derived row
        (fail-closed reconciliation) and are never recorded here, and
        pre-journal rejections stay traceless.
        """
        exchange_name = str(config.get("exchange") or "").strip().lower()
        if not exchange_name or not result.exchange_order_id:
            return
        try:
            await model.PlacementIntent.create(
                operation_id=operation_id,
                exchange_name=exchange_name,
                symbol=symbol,
                action=PlacementAction.CANCEL.value,
                side="buy",
                order_type="limit",
                state=PlacementIntentState.COMPLETED.value,
                exchange_order_id=result.exchange_order_id,
                reason_code=result.reason_code,
                request_json=serialize_placement_payload(
                    {
                        "symbol": symbol,
                        "side": "buy",
                        "ordertype": "limit",
                        "manual_limit_cancel": True,
                    }
                ),
                completed_at=datetime.now(timezone.utc),
            )
        except IntegrityError:
            # A concurrent request already recorded this operation id: the
            # first writer's durable record stands, and the derived CANCEL
            # row remains the exchange-effect journal of record.
            logging.warning(
                "Manual limit cancel operation %s was already recorded; the "
                "replay record was not duplicated.",
                operation_id,
            )

    async def cancel_manual_limit_for_engine_sell(
        self,
        symbol: str,
        config: dict[str, Any],
        *,
        engine_sell_reason: str | None = None,
    ) -> bool:
        """Cancel an armed manual limit before an engine-driven sell.

        Engine sells are never blocked by an armed manual limit: this entry
        cancels the armed limit through the confirmed-cancel path and always
        announces a successful cancel (monitoring message + durable journal
        attribution). The optional ``engine_sell_reason`` durably attributes
        the engine sell that triggered the cancel (the raw sell_reason); the
        notice feed maps it onto the frontend's engine-sell-context
        vocabulary. Returns True when the sell may proceed (nothing armed,
        or the cancel was confirmed); False aborts the sell (fail-closed).
        """
        async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
            if not admitted:
                logging.info(
                    "Skipping manual limit cancel for %s during maintenance.",
                    symbol,
                )
                return False
            open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
            order_id = str(
                (open_trade_rows[0] if open_trade_rows else {}).get(
                    "manual_limit_order_id"
                )
                or ""
            ).strip()
            if not order_id:
                return True
            result = await self._cancel_manual_limit_order_locked(
                symbol,
                config,
                canceled_by="engine",
                request_operation_id=None,
                engine_sell_reason=engine_sell_reason,
            )
            return result.applied

    async def _cancel_manual_limit_before_sell_locked(
        self,
        symbol: str,
        config: dict[str, Any],
    ) -> bool:
        """Cancel an armed manual limit before a lifecycle sell proceeds.

        The non-engine sell path mirrors the engine cancel-first rule.
        Returns True when no manual limit is armed or the confirmed cancel
        completed; False aborts the sell (the fail-closed journal row keeps
        the unresolved outcome).
        """
        open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        order_id = str(
            (open_trade_rows[0] if open_trade_rows else {}).get("manual_limit_order_id")
            or ""
        ).strip()
        if not order_id:
            return True
        result = await self._cancel_manual_limit_order_locked(
            symbol,
            config,
            canceled_by="lifecycle_sell",
            request_operation_id=None,
        )
        return result.applied

    async def _manual_limit_close_block(
        self,
        symbol: str,
    ) -> tuple[str, str] | None:
        """Return a typed close block when a manual limit guards the deal.

        The close-while-armed guard mirrors the manual-limit entry guard and
        re-evaluates under the symbol lock: the armed slot first, then the
        placement journal's potentially-live (non-terminal) and quarantined
        manual-limit placements. A confirmed-cancelled slot no longer
        blocks. Returns (reason_code, user_message), or None when the
        operator close may proceed.
        """
        try:
            open_trade_rows = await self.trades.get_open_trades_by_symbol(symbol)
        except (BaseORMException, RuntimeError, ConfigurationError):
            logging.error(
                "Close-while-armed guard for %s could not read the open-trade state.",
                symbol,
                exc_info=True,
            )
            return (
                "manual_limit_unresolved",
                "Close blocked: the open-trade state is unavailable; retry.",
            )
        armed_order_id = str(
            (open_trade_rows[0] if open_trade_rows else {}).get("manual_limit_order_id")
            or ""
        ).strip()
        if armed_order_id:
            return (
                "manual_limit_armed",
                "Close blocked: cancel the armed manual limit order first.",
            )
        # No slot does not prove no live manual limit: a placement
        # acknowledgement lost before the slot write leaves a non-terminal
        # buy placement the slot-based view cannot see while the venue may
        # still hold a live resting order. The journal protects the deal
        # until the placement resolves (fail-closed).
        try:
            blocking = (
                await model.PlacementIntent.filter(
                    symbol=symbol,
                    action=PlacementAction.BUY.value,
                    side="buy",
                    order_type="limit",
                    state__in=sorted(_MANUAL_LIMIT_CLOSE_BLOCKING_STATES),
                )
                .order_by("-created_at")
                .first()
            )
        except (BaseORMException, RuntimeError, ConfigurationError):
            logging.error(
                "Close-while-armed guard for %s could not read the placement journal.",
                symbol,
                exc_info=True,
            )
            return (
                "manual_limit_unresolved",
                "Close blocked: the placement journal is unavailable; retry.",
            )
        if blocking is None:
            return None
        if str(blocking.state) in {
            PlacementIntentState.QUARANTINED.value,
            PlacementIntentState.RESTORED_QUARANTINED.value,
        }:
            return (
                "manual_limit_unresolved",
                "Close blocked: a manual limit order is quarantined with an "
                "unresolved placement outcome; resolve it before closing.",
            )
        return (
            "manual_limit_unresolved",
            "Close blocked: a manual limit order has an unresolved placement "
            "outcome; resolve it before closing.",
        )
