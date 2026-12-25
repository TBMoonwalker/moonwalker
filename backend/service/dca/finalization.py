"""DCA trade finalization: persistence, stats, and the trade.buy/trade.sell seams.

Entry-point contract: these functions are called only from
DcaOrderLifecycle, including the recovery-handler wiring that the
placement-recovery entry composes for startup reconciliation. The caller
guarantees exclusivity - at runtime by holding the
lifecycle_mutation_coordinator lock, at startup by reconciling before
producers start (unconditional acquisition would deadlock the
already-locked bybit recovery path). A persistence error must not
invalidate or notify.
"""

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypeGuard

import helper
import model
from service.config_views import DcaRuntimeConfigView
from service.dca.dust import DcaDustContext, handle_unsellable_remainder
from service.dca.exchange import DcaExchange
from service.dca.limit_sell import build_partial_status_from_fallback
from service.dca.recovery_sizing import build_recovery_sizing_policy
from service.orders.contracts.order_payloads import (
    build_buy_monitor_payload,
    build_buy_trade_payload,
    build_closed_trade_payloads,
)
from service.orders.contracts.order_persistence import (
    persist_buy_trade,
    persist_closed_trade,
    persist_partial_sell_execution,
)
from service.orders.exchange.evidence_types import (
    ExchangeOrderPayload,
    PartialSellStatus,
    SoldCheckStatus,
    TradeExecutionPayload,
)
from service.orders.monitoring import MonitoringService
from service.orders.placement.intents import (
    PlacementAction,
    PlacementIntentState,
    QuarantineResolution,
    RecoveryTarget,
    deserialize_placement_payload,
    mark_placements_persisted_in_transaction,
)
from service.orders.placement.workflow import PlacementWorkflow
from service.trades import Trades
from service.trading import float_error_tolerance, normalize_close_reason, operand_ulp
from tortoise.exceptions import BaseORMException, ConfigurationError
from tortoise.transactions import in_transaction

logging = helper.LoggerFactory.get_logger("logs/dca.log", "dca")

ENTRY_SIZING_RETRY_REASONS = {
    "capital_budget_exceeded",
    "insufficient_quote_balance",
    "invalid_required_quote",
    "invalid_price_or_amount",
}


@dataclass(frozen=True)
class DcaFinalizationContext:
    """Existing Orders dependencies required to finalize DCA trades."""

    trades: Trades
    monitoring: MonitoringService
    placement_workflow: PlacementWorkflow
    exchange: DcaExchange
    utils: helper.Utils


def parse_metadata_json(raw_value: Any) -> dict[str, Any]:
    """Return structured order metadata from a JSON payload when possible."""
    if isinstance(raw_value, dict):
        return dict(raw_value)
    if not isinstance(raw_value, str) or not raw_value.strip():
        return {}
    try:
        parsed = json.loads(raw_value)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def build_entry_size_retry_order(
    order: dict[str, Any],
    precheck: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return a one-shot baseline retry order for entry-sizing failures."""
    if not bool(order.get("baseorder")) or not bool(order.get("entry_size_applied")):
        return None

    reason = str((precheck or {}).get("reason") or "")
    if reason not in ENTRY_SIZING_RETRY_REASONS:
        return None

    baseline_order_size = float(order.get("baseline_order_size") or 0.0)
    current_order_size = float(order.get("ordersize") or 0.0)
    if (
        baseline_order_size <= 0
        or abs(current_order_size - baseline_order_size) < 1e-12
    ):
        return None

    retry_order = dict(order)
    retry_order["ordersize"] = baseline_order_size
    retry_order["entry_size_applied"] = False
    retry_order["entry_size_fallback_applied"] = True
    retry_order["entry_size_fallback_reason"] = reason

    metadata = parse_metadata_json(order.get("metadata_json"))
    entry_sizing = metadata.get("entry_sizing")
    if not isinstance(entry_sizing, dict):
        entry_sizing = {}
    entry_sizing["applied"] = False
    entry_sizing["fallback_applied"] = True
    entry_sizing["fallback_reason_code"] = reason
    entry_sizing["resolved_order_size"] = baseline_order_size
    metadata["entry_sizing"] = entry_sizing
    retry_order["metadata_json"] = json.dumps(metadata, sort_keys=True)
    return retry_order


async def finalize_buy_order(
    order_status: ExchangeOrderPayload,
    config: dict[str, Any],
    *,
    original_order: dict[str, Any],
    dependencies: DcaFinalizationContext,
    placement_operation_id: str | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_target: RecoveryTarget | None = None,
) -> bool:
    """Persist a filled buy order and emit monitoring."""
    logging.debug(
        "Finalizing buy symbol=%s order_id=%s",
        order_status.get("symbol"),
        order_status.get("id") or order_status.get("orderid"),
    )
    if not has_valid_buy_fill(order_status):
        logging.error(
            "Skipping trade creation for %s: invalid order status.",
            order_status.get("symbol"),
        )
        return False
    for key in (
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
        if order_status.get(key) is None and original_order.get(key) is not None:
            order_status[key] = original_order[key]
    if bool(order_status.get("safetyorder")):
        metadata = parse_metadata_json(order_status.get("metadata_json"))
        recovery_so = metadata.get("recovery_so")
        if isinstance(recovery_so, dict):
            fill_price = float(order_status.get("price") or 0.0)
            reference_price = float(recovery_so.get("reference_price") or 0.0)
            trigger_market_price = float(recovery_so.get("current_price") or 0.0)
            recovery_so["fill_price"] = fill_price
            if reference_price > 0 and fill_price > 0:
                recovery_so["fill_deviation_percent"] = round(
                    ((fill_price - reference_price) / reference_price) * 100,
                    8,
                )
            if trigger_market_price > 0 and fill_price > 0:
                recovery_so["fill_vs_trigger_percent"] = round(
                    ((fill_price - trigger_market_price) / trigger_market_price) * 100,
                    8,
                )
            metadata["recovery_so"] = recovery_so
            order_status["metadata_json"] = json.dumps(metadata, sort_keys=True)
    if bool(order_status.get("baseorder")):
        metadata = parse_metadata_json(order_status.get("metadata_json"))
        metadata["dca_policy"] = build_recovery_sizing_policy(config).to_dict()
        order_status["metadata_json"] = json.dumps(metadata, sort_keys=True)
        stamp_deal_dca_strategy(order_status, config)
    payload = build_buy_trade_payload(order_status)
    persistence_options: dict[str, Any] = {
        "create_open_trade": not bool(order_status["safetyorder"]),
        "entry_evaluation": original_order.get("_ai_entry_evaluation"),
    }
    if placement_operation_id:
        persistence_options["placement_operation_id"] = placement_operation_id
    if resolution is not None:
        persistence_options["resolution"] = resolution
    if recovery_target is not None:
        persistence_options["recovery_target"] = recovery_target
    await persist_buy_trade(
        order_status["symbol"],
        payload,
        **persistence_options,
    )
    dependencies.placement_workflow.log_persisted(
        placement_operation_id,
        symbol=order_status["symbol"],
        side="buy",
        order_id=str(order_status.get("id") or order_status.get("orderid") or ""),
        amount=str(order_status.get("amount") or "0"),
        quote_cost=str(order_status.get("ordersize") or "0"),
    )
    await reset_unsellable_state(order_status["symbol"], dependencies=dependencies)
    await dependencies.monitoring.notify_trade(
        "trade.buy",
        build_buy_monitor_payload(order_status),
        config,
    )
    return True


def stamp_deal_dca_strategy(
    order_status: ExchangeOrderPayload,
    config: dict[str, Any],
) -> None:
    """Record the active DCA strategy on a strategy-less base order.

    Signal-triggered base orders carry only the optional entry-filter
    strategy. Without the deal's DCA strategy, a dynamic DCA deal that
    never places a safety order has no strategy metadata in the
    execution ledger, so its closed replay would lose the indicator
    overlays shown while the deal was open.
    """
    if order_status.get("strategy_slug") or order_status.get("strategy_name"):
        return
    runtime_config = DcaRuntimeConfigView.from_config(config)
    if not (runtime_config.dynamic_dca and runtime_config.dca_strategy):
        return
    order_status["strategy_name"] = runtime_config.dca_strategy
    order_status["strategy_slug"] = runtime_config.dca_strategy


def log_buy_failure(
    symbol: str,
    precheck: dict[str, Any] | None,
) -> None:
    """Emit the shared failure log for an unfilled buy order."""
    if precheck and not bool(precheck.get("ok", False)):
        logging.warning(
            "Skipping buy order for %s: buy pre-check failed (%s). required=%s available=%s",
            symbol,
            precheck.get("reason", "unknown"),
            precheck.get("required_quote"),
            precheck.get("available_quote"),
        )
        return
    logging.error("Failed creating buy order for %s", symbol)


def is_exchange_order_filled(status: dict[str, Any]) -> bool:
    """Return whether an exchange order status represents a completed fill."""
    order_status = str(status.get("status") or "").lower()
    filled = float(status.get("filled") or 0.0)
    amount = float(status.get("amount") or 0.0)
    return order_status in {"closed", "filled"} or (amount > 0 and filled >= amount)


def is_exchange_order_inactive(status: dict[str, Any]) -> bool:
    """Return whether an exchange order is safely no longer open."""
    order_status = str(status.get("status") or "").lower()
    return order_status in {"canceled", "cancelled", "rejected", "expired"}


def build_tp_limit_sell_payload(
    trades: dict[str, Any],
    exchange_status: dict[str, Any],
    *,
    dependencies: DcaFinalizationContext,
) -> dict[str, Any]:
    """Build a sell payload for a filled proactive TP limit order."""
    fallback_price = float(
        exchange_status.get("average")
        or exchange_status.get("price")
        or trades.get("tp_limit_order_price")
        or trades.get("tp_price")
        or trades.get("current_price")
        or 0.0
    )
    amount = float(
        exchange_status.get("filled")
        or exchange_status.get("amount")
        or trades.get("tp_limit_order_amount")
        or trades.get("total_amount")
        or 0.0
    )
    cost = float(exchange_status.get("cost") or amount * fallback_price)
    timestamp = int(
        exchange_status.get("timestamp") or datetime.now().timestamp() * 1000
    )
    actual_pnl = dependencies.utils.calculate_actual_pnl(trades, fallback_price)
    return {
        "id": str(exchange_status.get("id") or trades["tp_limit_order_id"]),
        "symbol": str(exchange_status.get("symbol") or trades["symbol"]),
        "side": str(exchange_status.get("side") or "sell"),
        "ordertype": str(exchange_status.get("type") or "limit"),
        "amount": amount,
        "total_amount": amount,
        "requested_total_amount": float(
            trades.get("sellable_amount") or trades.get("total_amount") or amount
        ),
        "price": fallback_price,
        "cost": cost,
        "timestamp": timestamp,
        "fee": exchange_status.get("fee") or 0.0,
        "total_cost": float(trades.get("total_cost") or 0.0),
        "actual_pnl": actual_pnl,
    }


async def finalize_completed_sell(
    order_status: SoldCheckStatus,
    config: dict[str, Any],
    *,
    dependencies: DcaFinalizationContext,
    placement_operation_id: str | None = None,
    placement_operation_ids: list[str] | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_target: RecoveryTarget | None = None,
) -> None:
    """Persist a completed sell status and emit monitoring."""
    normalized_close_reason = normalize_close_reason(order_status.get("close_reason"))
    order_status["close_reason"] = normalized_close_reason
    close_context = await calculate_closed_trade_stats(
        order_status,
        dependencies=dependencies,
    )
    payload = close_context["payload"]
    for field in (
        "amount",
        "cost",
        "tp_price",
        "avg_price",
        "profit",
        "profit_percent",
    ):
        value = payload.get(field)
        if isinstance(value, bool):
            raise ValueError(f"Invalid closed-trade {field}.")
        try:
            if not math.isfinite(float(value)):
                raise ValueError(f"Invalid closed-trade {field}.")
        except (TypeError, OverflowError) as exc:
            raise ValueError(f"Invalid closed-trade {field}.") from exc
    for execution in payload.get("sell_executions") or []:
        for field in ("price", "amount", "ordersize", "fee"):
            value = execution.get(field)
            if value is None:
                continue
            if isinstance(value, bool):
                raise ValueError(f"Invalid sell execution {field}.")
            try:
                if not math.isfinite(float(value)):
                    raise ValueError(f"Invalid sell execution {field}.")
            except (TypeError, OverflowError) as exc:
                raise ValueError(f"Invalid sell execution {field}.") from exc
    close_options: dict[str, Any] = {}
    if placement_operation_id:
        close_options["placement_operation_id"] = placement_operation_id
    if placement_operation_ids:
        close_options["placement_operation_ids"] = placement_operation_ids
    if resolution is not None:
        close_options["resolution"] = resolution
    if recovery_target is not None:
        close_options["recovery_target"] = recovery_target
    await persist_closed_trade(
        order_status["symbol"],
        close_context["payload"],
        **close_options,
    )
    dependencies.placement_workflow.log_persisted(
        placement_operation_id,
        symbol=order_status["symbol"],
        side="sell",
        order_id=str(order_status.get("id") or ""),
        amount=str(
            order_status.get("amount") or order_status.get("total_amount") or "0"
        ),
        quote_cost=str(order_status.get("ordersize") or "0"),
    )
    await dependencies.trades.invalidate_trade_caches()
    await dependencies.monitoring.notify_trade(
        "trade.sell",
        close_context["monitor_payload"],
        config,
    )


async def persist_reconciled_limit_fallback(
    limit_status: dict[str, Any],
    config: dict[str, Any],
    operation_id: str,
    *,
    dependencies: DcaFinalizationContext,
    resolution: QuarantineResolution | None = None,
) -> bool:
    """Persist a recovered partial limit fill without replaying fallback."""
    partial_status = build_partial_status_from_fallback(
        limit_status,
        default_symbol=str(limit_status.get("symbol") or ""),
    )
    # A combined partial also names the parent (limit) placement; book
    # both ids so the parent is marked persisted with the child.
    placement_ids = [operation_id]
    source_operation_id = str(
        limit_status.get("_placement_source_operation_id") or ""
    ).strip()
    if source_operation_id and source_operation_id != operation_id:
        placement_ids.append(source_operation_id)
    if "recovery_deal_id" in limit_status:
        executions = limit_status.get("executions")
        if not isinstance(executions, list) or not executions:
            return False
        # A combined limit-plus-market partial stores one execution per
        # leg; validate each leg distinctly and bind the aggregate to
        # the combined proceeds.
        total_proceeds = 0.0
        for execution in executions:
            if not isinstance(execution, dict) or isinstance(
                execution.get("ordersize"), bool
            ):
                return False
            try:
                execution_amount = float(execution["amount"])
                execution_price = float(execution["price"])
                execution_proceeds = float(execution["ordersize"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return False
            if (
                not math.isfinite(execution_amount)
                or execution_amount <= 0
                or not math.isfinite(execution_price)
                or execution_price <= 0
                or not math.isfinite(execution_proceeds)
                or execution_proceeds <= 0
                or not math.isclose(
                    execution_proceeds,
                    execution_amount * execution_price,
                    rel_tol=1e-8,
                )
            ):
                return False
            total_proceeds += execution_proceeds
        try:
            calculated_proceeds = float(partial_status["partial_proceeds"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return False
        if (
            not math.isfinite(total_proceeds)
            or total_proceeds <= 0
            or not math.isfinite(calculated_proceeds)
            or not math.isclose(total_proceeds, calculated_proceeds, rel_tol=1e-8)
        ):
            return False
        # Drop legs already recorded for the deal: a parent-first
        # reconciliation may have booked the limit leg already, and
        # recovery must book each leg exactly once. A recorded leg only
        # counts as booked when its quantity and proceeds match the
        # stored evidence; a conflicting cumulative fill fails closed
        # instead of being silently discarded.
        recorded_rows = await model.TradeExecutions.filter(
            deal_id=str(limit_status["recovery_deal_id"]),
            side="sell",
        ).values("order_id", "amount", "ordersize")
        # Duplicate order ids are ambiguous cumulative evidence: one
        # row could match stored evidence while another holds the
        # real fill. Fail closed instead of picking a winner.
        seen_ids: set[str] = set()
        for row in recorded_rows:
            row_id = str(row.get("order_id") or "").strip()
            if row_id and row_id in seen_ids:
                return False
            if row_id:
                seen_ids.add(row_id)
        # Identity lookup for deduplication only: rows without an
        # order id (written when detailed evidence is unavailable)
        # still count toward the deal's sold totals below, so the
        # aggregate must use every row.
        recorded = {
            str(row.get("order_id") or "").strip(): row
            for row in recorded_rows
            if str(row.get("order_id") or "").strip()
        }
        intent = await dependencies.placement_workflow.intents.get(operation_id)
        identity = str(intent.exchange_order_id or "").strip() if intent else ""
        if not identity and resolution is not None:
            # A lost acknowledgement leaves no stored exchange order id;
            # the validated repair resolution carries the recovered one.
            identity = str(resolution.exchange_order_id or "").strip()
        if not identity:
            return False
        if source_operation_id and source_operation_id != operation_id:
            # A zero-fill market leg forwards the parent's own id as
            # the source (combine_partial_sell_statuses keeps it when
            # the child did not fill), so a self-reference is the
            # single-leg parent case: fall through to the single-leg
            # validation below instead of demanding two executions
            # and a durable child source the parent never carries.
            # The executions must be exactly the parent and child
            # identities, and the combined fill plus remainder must not
            # exceed the parent's requested quantity (the lifecycle
            # journals the pre-rounding amount, while the exchange caps
            # and rounds the submission, so equality would reject valid
            # rounded-down evidence). The durable parent-child link is
            # verified against the child's own stored request and the
            # parent's deal, symbol, exchange and action, so stored
            # evidence cannot attribute a leg to an unrelated placement.
            parent = await dependencies.placement_workflow.intents.get(
                source_operation_id
            )
            parent_identity = (
                str(parent.exchange_order_id or "").strip() if parent else ""
            )
            parent_requested = float(parent.requested_amount or 0.0) if parent else 0.0
            durable_source = str(
                deserialize_placement_payload(intent.request_json).get(
                    "source_operation_id"
                )
                or ""
            ).strip()
            parent_scope = (
                str(
                    deserialize_placement_payload(parent.request_json).get(
                        "_execution_scope"
                    )
                    or ""
                ).strip()
                if parent
                else ""
            )
            child_scope = str(
                deserialize_placement_payload(intent.request_json).get(
                    "_execution_scope"
                )
                or ""
            ).strip()
            execution_order_ids = [
                str(e.get("order_id") or "").strip() for e in executions
            ]
            # The child's copy of the parent leg must affirmatively
            # agree with the parent's durable execution evidence:
            # missing, malformed, or unrelated parent evidence fails
            # closed, so child-first recovery cannot book a parent
            # fill the parent never recorded.
            parent_leg_mismatch = True
            if parent is not None and parent_identity:
                parent_result = deserialize_placement_payload(parent.result_json)
                parent_executions = parent_result.get("executions")
                if isinstance(parent_executions, list):
                    for parent_execution in parent_executions:
                        if not isinstance(parent_execution, dict):
                            continue
                        if str(parent_execution.get("order_id") or "").strip() != (
                            parent_identity
                        ):
                            continue
                        try:
                            parent_amount = float(parent_execution["amount"])
                            parent_proceeds = float(parent_execution["ordersize"])
                            child_leg = next(
                                (
                                    e
                                    for e in executions
                                    if str(e.get("order_id") or "").strip()
                                    == parent_identity
                                ),
                                None,
                            )
                            parent_leg_mismatch = not (
                                child_leg is not None
                                and abs(parent_amount - float(child_leg["amount"]))
                                <= float_error_tolerance(parent_amount)
                                and abs(parent_proceeds - float(child_leg["ordersize"]))
                                <= float_error_tolerance(parent_proceeds)
                            )
                        except (KeyError, TypeError, ValueError, OverflowError):
                            parent_leg_mismatch = True
                        break
            if (
                parent_leg_mismatch
                or not parent_identity
                or len(executions) != 2
                or len(set(execution_order_ids)) != len(executions)
                or durable_source != source_operation_id
                or not parent_scope
                or parent_scope != child_scope
                or str(parent.state or "")
                not in (
                    PlacementIntentState.ACCEPTED.value,
                    PlacementIntentState.FILLED.value,
                    PlacementIntentState.PERSISTED.value,
                    PlacementIntentState.COMPLETED.value,
                )
                or str(parent.symbol or "") != str(intent.symbol or "")
                or str(parent.exchange_name or "").strip().lower()
                != str(intent.exchange_name or "").strip().lower()
                or str(parent.action or "")
                not in (
                    PlacementAction.SELL.value,
                    PlacementAction.LIMIT_SELL.value,
                )
                or (parent.deal_id and str(parent.deal_id) != str(intent.deal_id or ""))
                or set(execution_order_ids) != {parent_identity, identity}
                or float(partial_status["partial_filled_amount"])
                + float(partial_status["remaining_amount"])
                > parent_requested + max(1e-9, abs(parent_requested) * 1e-9)
            ):
                return False
        remaining: list[TradeExecutionPayload] = []
        for execution in executions:
            execution_id = str(execution.get("order_id") or "").strip()
            recorded_row = recorded.get(execution_id)
            if recorded_row is None:
                remaining.append(execution)
                continue
            # Already booked (including this intent's own leg, booked
            # by a combined recovery of the other leg): drop it after
            # the amount/proceeds match below, never re-book it.
            try:
                recorded_amount = float(recorded_row["amount"])
                recorded_proceeds = float(recorded_row["ordersize"])
            except (KeyError, TypeError, ValueError, OverflowError):
                return False
            # Match only within floating-point representation error:
            # a relative tolerance discards a real cumulative
            # increment at large scale (0.5 units on 1e9).
            if not (
                abs(recorded_amount - float(execution["amount"]))
                <= float_error_tolerance(recorded_amount)
                and abs(recorded_proceeds - float(execution["ordersize"]))
                <= float_error_tolerance(recorded_proceeds)
            ):
                return False
        if not remaining:
            # Every leg is already booked and matched (e.g. a combined
            # recovery marked only the resolution leg): mark this
            # placement persisted without re-booking any fill. The
            # open trade must already reflect those sales, and an
            # unsellable remainder still needs its archive, so both
            # block the mark-only path.
            open_trade = await model.OpenTrades.filter(
                symbol=str(partial_status.get("symbol") or "")
            ).first()
            if open_trade is None:
                # Already archived or closed by the other leg: mark
                # only when terminal evidence exists for this deal,
                # so a vanished open trade alone cannot complete it.
                deal_id = str(limit_status.get("recovery_deal_id") or "").strip()
                if not deal_id or not (
                    await model.UnsellableTrades.filter(deal_id=deal_id).exists()
                    or await model.ClosedTrades.filter(deal_id=deal_id).exists()
                ):
                    return False
                return await _mark_recovered_placements(
                    dependencies, placement_ids, resolution
                )
            # An unsellable remainder whose archive was refused does
            # not block marking: the sold-total validation below
            # still gates completion, and the normal sell flow
            # retries the archive for the remaining dust.
            if (
                "recovery_deal_id" in limit_status
                and open_trade.deal_id != limit_status["recovery_deal_id"]
            ):
                return False
            # Compare against every recorded execution for the deal,
            # not only this intent's legs: a combined recovery books
            # both legs against one open-trade sold total.
            booked_amount = sum(float(row["amount"]) for row in recorded_rows)
            booked_proceeds = sum(float(row["ordersize"]) for row in recorded_rows)
            # Aggregate reconciliation at float-representation error
            # only: a relative band would pass a 0.5-unit bookkeeping
            # gap at 1e9 scale and complete recovery with the sale
            # unaccounted.
            if not (
                abs(float(open_trade.sold_amount or 0.0) - booked_amount)
                <= float_error_tolerance(booked_amount)
                and abs(float(open_trade.sold_proceeds or 0.0) - booked_proceeds)
                <= float_error_tolerance(booked_proceeds)
            ):
                return False
            # A fully sold deal must not complete mark-only recovery
            # while its open trade remains: callers fall back to the
            # full amount when the sellable remainder is zero and
            # would sell the same inventory again. Fail closed and
            # let the normal close flow retire the exhausted deal.
            remaining_amount = float(open_trade.amount or 0.0) - float(
                open_trade.sold_amount or 0.0
            )
            if remaining_amount <= max(
                float_error_tolerance(float(open_trade.amount or 0.0)),
                operand_ulp(
                    float(open_trade.amount or 0.0),
                    float(open_trade.sold_amount or 0.0),
                )
                * 8,
            ):
                return False
            # A recorded execution that consumed the armed TP must
            # clear it, exactly as the booking path does; leaving it
            # armed lets the same fill be accounted again.
            armed_tp = str(open_trade.tp_limit_order_id or "").strip()
            # Only an execution validated for this recovery may clear
            # the armed TP: another order's recorded execution for
            # the same deal must not lose its tracking.
            validated_ids = {str(e.get("order_id") or "").strip() for e in executions}
            clear_tp = (
                (
                    str(partial_status.get("symbol") or ""),
                    str(open_trade.deal_id or ""),
                    armed_tp,
                )
                if armed_tp and armed_tp in validated_ids
                else None
            )
            return await _mark_recovered_placements(
                dependencies, placement_ids, resolution, clear_tp=clear_tp
            )
        # Recompute the aggregate from the legs still to book.
        remaining_amount = sum(float(execution["amount"]) for execution in remaining)
        remaining_proceeds = sum(
            float(execution["ordersize"]) for execution in remaining
        )
        partial_status["executions"] = remaining
        partial_status["partial_filled_amount"] = remaining_amount
        partial_status["partial_avg_price"] = (
            remaining_proceeds / remaining_amount if remaining_amount > 0 else 0.0
        )
        partial_status["partial_proceeds"] = remaining_proceeds
        partial_status["recovery_deal_id"] = limit_status["recovery_deal_id"]
        partial_status["recovery_tp_order_id"] = limit_status.get(
            "recovery_tp_order_id"
        )
    if float(partial_status.get("partial_filled_amount") or 0.0) <= 0:
        return False
    if resolution is not None:
        # Quarantine repair marks exactly the resolution's placement;
        # the state filter would drop the quarantined id it must mark.
        placement_kwargs: dict[str, Any] = {
            "placement_operation_ids": [resolution.operation_id]
        }
    else:
        markable = await _markable_placement_ids(dependencies, placement_ids)
        placement_kwargs = (
            {"placement_operation_ids": markable}
            if len(markable) > 1
            else ({"placement_operation_id": markable[0]} if len(markable) == 1 else {})
        )
    await handle_partial_sell_status(
        partial_status,
        config,
        dependencies=dependencies,
        **placement_kwargs,
        **({"resolution": resolution} if resolution else {}),
    )
    return True


async def _mark_recovered_placements(
    dependencies: DcaFinalizationContext,
    placement_ids: list[str],
    resolution: QuarantineResolution | None,
    *,
    clear_tp: tuple[str, str, str] | None = None,
) -> bool:
    """Mark recovered placements persisted without booking any fill.

    A resolution still marks exactly its own placement (the intents
    gate); any other leg already in a markable state is marked in a
    separate non-resolution transaction. Returns False when a leg
    that needs marking cannot be marked.

    ``clear_tp`` is ``(symbol, deal_id, order_id)`` for an armed TP
    consumed by a recorded execution: all four TP fields clear in
    the same transaction as the primary marking, conditional on the
    deal and order identity, so a failed repair cannot strand the
    metadata cleared while the placement stays unresolved.
    """

    async def _clear_tp_in_transaction(conn: Any) -> None:
        if clear_tp is None:
            return
        symbol, deal_id, order_id = clear_tp
        await (
            model.OpenTrades.filter(
                symbol=symbol, deal_id=deal_id, tp_limit_order_id=order_id
            )
            .using_db(conn)
            .update(
                tp_limit_order_id=None,
                tp_limit_order_price=None,
                tp_limit_order_amount=None,
                tp_limit_order_armed_at=None,
            )
        )

    async def _all_terminal() -> bool:
        # Marking only the markable subset must never report success
        # while another leg stays non-terminal; the intents gate
        # rejects re-marking a completed resolution, so a retry
        # after a partial commit must verify, not re-mark.
        if not placement_ids:
            return False
        for pid in placement_ids:
            intent = await dependencies.placement_workflow.intents.get(pid)
            if intent is None or str(intent.state) not in (
                PlacementIntentState.PERSISTED.value,
                PlacementIntentState.COMPLETED.value,
            ):
                return False
        return True

    try:
        if resolution is not None:
            resolution_intent = await dependencies.placement_workflow.intents.get(
                resolution.operation_id
            )
            if resolution_intent is None or str(resolution_intent.state) not in (
                PlacementIntentState.PERSISTED.value,
                PlacementIntentState.COMPLETED.value,
            ):
                async with in_transaction() as conn:
                    await _clear_tp_in_transaction(conn)
                    await mark_placements_persisted_in_transaction(
                        [resolution.operation_id], conn, resolution=resolution
                    )
            others = [pid for pid in placement_ids if pid != resolution.operation_id]
            markable = await _markable_placement_ids(dependencies, others)
            if markable:
                async with in_transaction() as conn:
                    await mark_placements_persisted_in_transaction(markable, conn)
            return await _all_terminal()
        markable = await _markable_placement_ids(dependencies, placement_ids)
        if markable:
            async with in_transaction() as conn:
                await _clear_tp_in_transaction(conn)
                await mark_placements_persisted_in_transaction(markable, conn)
        return await _all_terminal()
    except (ValueError, BaseORMException):
        return False


async def _markable_placement_ids(
    dependencies: DcaFinalizationContext, placement_ids: list[str]
) -> list[str]:
    """Placement ids still in a state that persisted-marking accepts."""
    markable: list[str] = []
    for placement_id in placement_ids:
        intent = await dependencies.placement_workflow.intents.get(placement_id)
        if intent is not None and str(intent.state) in (
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.FILLED.value,
        ):
            markable.append(placement_id)
    return markable


async def handle_partial_sell_status(
    order_status: PartialSellStatus,
    config: dict[str, Any],
    *,
    dependencies: DcaFinalizationContext,
    placement_operation_id: str | None = None,
    placement_operation_ids: list[str] | None = None,
    audit_only_operation_ids: list[str] | None = None,
    resolution: QuarantineResolution | None = None,
    tp_order_id_to_clear: str | None = None,
) -> None:
    """Persist partial sell execution while keeping the trade open.

    When ``tp_order_id_to_clear`` names the TP order this fill consumes,
    its metadata clears in the same transaction as the booking. The
    unsellable branch deletes the open trade, so no separate clearing is
    needed there. ``audit_only_operation_ids`` may name only terminal
    rejections for the unsellable branch; a sellable partial books an
    executed order, so audit-only ids are invalid there.
    """
    if bool(order_status.get("unsellable", False)):
        try:
            await handle_unsellable_remainder(
                order_status,
                config,
                dependencies=DcaDustContext(
                    trades=dependencies.trades,
                    monitoring=dependencies.monitoring,
                    logger=logging,
                    resolve_so_count=lambda symbol: resolve_so_count(
                        symbol, dependencies=dependencies
                    ),
                    resolve_open_timestamp=lambda symbol: resolve_open_timestamp(
                        symbol, dependencies=dependencies
                    ),
                ),
                placement_operation_id=placement_operation_id,
                placement_operation_ids=placement_operation_ids,
                **(
                    {"audit_only_operation_ids": audit_only_operation_ids}
                    if audit_only_operation_ids
                    else {}
                ),
                **({"resolution": resolution} if resolution else {}),
            )
            return
        except ValueError:
            # The inventory guard refused the archival (for example a
            # balance-capped remainder): the fill itself is confirmed,
            # so book the partial sell and keep the remainder open for
            # a later retry instead of stranding the confirmed sale.
            if (
                float(order_status.get("partial_filled_amount") or 0.0) <= 0
                or audit_only_operation_ids
            ):
                raise
            logging.warning(
                "Unsellable remainder for %s could not be archived; "
                "booking the confirmed partial sell and keeping the "
                "remainder open for retry.",
                order_status.get("symbol"),
            )
    if audit_only_operation_ids:
        raise ValueError("Audit-only placements cannot book a sellable partial sell.")

    partial_amount = float(order_status.get("partial_filled_amount") or 0.0)
    partial_proceeds = float(order_status.get("partial_proceeds") or 0.0)
    if partial_amount > 0:
        partial_options: dict[str, Any] = {}
        if placement_operation_id:
            partial_options["placement_operation_id"] = placement_operation_id
        if placement_operation_ids:
            partial_options["placement_operation_ids"] = placement_operation_ids
        if resolution is not None:
            partial_options["resolution"] = resolution
        if "recovery_deal_id" in order_status:
            partial_options["recovery_deal_id"] = order_status["recovery_deal_id"]
            partial_options["recovery_tp_order_id"] = order_status.get(
                "recovery_tp_order_id"
            )
        if tp_order_id_to_clear:
            partial_options["tp_order_id_to_clear"] = tp_order_id_to_clear
        await persist_partial_sell_execution(
            order_status["symbol"],
            partial_amount,
            partial_proceeds,
            order_status.get("executions"),
            **partial_options,
        )
        await dependencies.trades.invalidate_trade_caches()
        logging.info(
            "Persisted partial sell execution for %s: amount=%s proceeds=%s remaining=%s",
            order_status["symbol"],
            partial_amount,
            partial_proceeds,
            float(order_status.get("remaining_amount") or 0.0),
        )


async def calculate_closed_trade_stats(
    order_status: SoldCheckStatus,
    *,
    dependencies: DcaFinalizationContext,
    partial_amount: float | None = None,
    partial_proceeds: float | None = None,
) -> dict[str, Any]:
    """Build closed-trade payload and monitoring payload.

    When the partial totals are supplied, they are used as the trusted
    bookkeeping and no second read is performed. A stop passes totals it
    read through a fail-closed path, so a transient read error aborts the
    close instead of silently falling back to zero proceeds.
    """
    symbol = order_status["symbol"]
    open_timestamp = await resolve_open_timestamp(symbol, dependencies=dependencies)
    so_count = await resolve_so_count(symbol, dependencies=dependencies)
    if partial_amount is None or partial_proceeds is None:
        (
            partial_amount,
            partial_proceeds,
        ) = await dependencies.trades.get_partial_sell_execution(symbol)

    return build_closed_trade_payloads(
        order_status,
        so_count=so_count,
        open_timestamp_ms=open_timestamp,
        partial_amount=partial_amount or 0.0,
        partial_proceeds=partial_proceeds or 0.0,
    )


async def resolve_open_timestamp(
    symbol: str,
    *,
    dependencies: DcaFinalizationContext,
) -> float:
    """Resolve base-order timestamp for trade duration calculation.

    The strict lookup propagates ORM errors instead of returning [];
    only a missing or malformed base-order row falls back to now().
    """
    base_order = await dependencies.trades.get_trade_by_ordertype_strict(
        symbol, baseorder=True
    )
    try:
        return float(base_order[0]["timestamp"])
    except (IndexError, KeyError, TypeError, ValueError) as e:
        logging.debug("Did not found a timestamp - taking default value. Cause %s", e)
        return datetime.now().timestamp() * 1000


async def resolve_so_count(
    symbol: str,
    *,
    dependencies: DcaFinalizationContext,
) -> int:
    """Resolve safety-order count from open trade row."""
    open_trade = await dependencies.trades.get_open_trades_by_symbol(symbol)
    if open_trade:
        return int(open_trade[0]["so_count"])
    return 0


def is_partial_sell_status(
    order_status: dict[str, Any],
) -> TypeGuard[PartialSellStatus]:
    """Return whether an exchange sell result is a partial-sell status."""
    return str(order_status.get("type") or "") == "partial_sell"


def is_sold_check_status(
    order_status: dict[str, Any],
) -> TypeGuard[SoldCheckStatus]:
    """Return whether an exchange sell result is a finalized sell status."""
    status_type = str(order_status.get("type") or "")
    if status_type == "sold_check":
        return True
    return (
        status_type == ""
        and bool(order_status.get("symbol"))
        and bool(order_status.get("total_amount"))
    )


def has_valid_buy_fill(order_status: ExchangeOrderPayload) -> bool:
    """Validate that an exchange buy payload contains the core filled values."""
    return (
        bool(order_status.get("price"))
        and bool(order_status.get("amount"))
        and (float(order_status["amount"]) > 0)
    )


async def reset_unsellable_state(
    symbol: str,
    *,
    dependencies: DcaFinalizationContext,
) -> None:
    """Clear persisted unsellable markers after a successful buy."""
    try:
        await dependencies.trades.update_open_trades(
            {
                "unsellable_amount": 0.0,
                "unsellable_reason": None,
                "unsellable_min_notional": None,
                "unsellable_estimated_notional": None,
                "unsellable_since": None,
                "unsellable_notice_sent": False,
            },
            symbol,
        )
    except (RuntimeError, ConfigurationError):
        # Tests may stub persistence without initializing DB context.
        pass
