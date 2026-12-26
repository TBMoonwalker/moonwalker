"""DCA-only dust orchestration over the existing atomic persistence owner.

Confirmed partial fill -> DCA archive context -> atomic persistence -> caches
-> optional notification. A persistence error must not invalidate or notify.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from logging import Logger
from typing import Any

from service.orders.contracts.order_close_context import (
    build_unsellable_remainder_context,
    build_unsellable_status_snapshot,
)
from service.orders.contracts.order_persistence import persist_unsellable_remainder
from service.orders.exchange.evidence_types import PartialSellStatus
from service.orders.monitoring import MonitoringService
from service.orders.placement.intents import QuarantineResolution
from service.trades import Trades
from service.trading import parse_date_to_ms, trade_datetime_from_ms


@dataclass(frozen=True)
class DcaDustContext:
    """Existing Orders dependencies required to archive a DCA remainder."""

    trades: Trades
    monitoring: MonitoringService
    logger: Logger
    resolve_so_count: Callable[[str], Awaitable[int]]
    resolve_open_timestamp: Callable[[str], Awaitable[float]]


async def handle_unsellable_remainder(
    order_status: PartialSellStatus,
    config: dict[str, Any],
    *,
    dependencies: DcaDustContext,
    placement_operation_id: str | None = None,
    placement_operation_ids: list[str] | None = None,
    audit_only_operation_ids: list[str] | None = None,
    resolution: QuarantineResolution | None = None,
) -> None:
    """Record the partial close and archive dust before notifying observers."""
    snapshot = build_unsellable_status_snapshot(order_status)
    if not snapshot.symbol:
        return

    closed_at = resolve_partial_sell_closed_at(order_status)

    # Strict read: the lenient accessor swallows ORM errors as [], which
    # would build a zero-cost archive payload. Fail closed instead.
    open_trade_rows = await dependencies.trades.get_open_trades_by_symbol_strict(
        snapshot.symbol
    )
    open_trade = open_trade_rows[0] if open_trade_rows else None
    # Prefer the strictly loaded row: the resolver re-reads leniently and
    # would silently report 0 on a transient ORM error.
    if open_trade is not None:
        so_count = int(open_trade.get("so_count") or 0)
    else:
        so_count = await dependencies.resolve_so_count(snapshot.symbol)
    # Prefer the strict-loaded row's open_date (ISO text or epoch ms).
    # When it is missing or unparseable and a positive sale needs a
    # closed-trade summary, recover it from the strict base-order
    # lookup; if neither source yields a timestamp, abort instead of
    # fabricating now() (the callers' ValueError handling keeps the
    # open trade for retry).
    open_date_raw = (open_trade or {}).get("open_date")
    sold_amount = float((open_trade or {}).get("sold_amount") or 0.0)
    strict_open_timestamp = (
        parse_date_to_ms(str(open_date_raw)) if open_date_raw else None
    )
    if strict_open_timestamp is not None:
        open_timestamp = float(strict_open_timestamp)
    elif snapshot.partial_amount > 0 or sold_amount > 0:
        base_orders = await dependencies.trades.get_trade_by_ordertype_strict(
            snapshot.symbol, baseorder=True
        )
        recovered = (
            parse_date_to_ms(str(base_orders[0]["timestamp"]))
            if base_orders and base_orders[0].get("timestamp") is not None
            else None
        )
        if recovered is None:
            raise ValueError(
                "Cannot archive an unsellable remainder without a reliable "
                "open timestamp for the closed-trade summary."
            )
        open_timestamp = float(recovered)
    else:
        open_timestamp = None
    context = build_unsellable_remainder_context(
        snapshot,
        open_trade=open_trade,
        so_count=so_count,
        open_timestamp_ms=open_timestamp,
        closed_at=closed_at,
        unsellable_since=closed_at.isoformat(),
    )

    committed_amount = await persist_unsellable_remainder(
        snapshot.symbol,
        context.unsellable_payload,
        partial_amount=context.partial_amount,
        partial_proceeds=context.partial_proceeds,
        lot_step=snapshot.lot_step,
        sell_executions=snapshot.partial_executions,
        closed_trade_payload=context.closed_trade_payload,
        placement_operation_id=placement_operation_id,
        placement_operation_ids=placement_operation_ids,
        **(
            {"audit_only_operation_ids": audit_only_operation_ids}
            if audit_only_operation_ids
            else {}
        ),
        **({"resolution": resolution} if resolution else {}),
        **(
            {"recovery_deal_id": order_status["recovery_deal_id"]}
            if order_status.get("recovery_deal_id")
            else {}
        ),
        **(
            {"recovery_tp_order_id": order_status["recovery_tp_order_id"]}
            if order_status.get("recovery_tp_order_id")
            else {}
        ),
    )
    await dependencies.trades.invalidate_trade_caches()

    remaining_amount = (
        committed_amount
        if isinstance(committed_amount, (int, float))
        else context.remaining_amount
    )
    if isinstance(committed_amount, (int, float)):
        context.monitor_payload["remaining_amount"] = committed_amount

    if not context.already_notified:
        await dependencies.monitoring.notify_trade(
            "trade.unsellable_notional",
            context.monitor_payload,
            config,
        )
    dependencies.logger.warning(
        "Marked %s remainder as unsellable (reason=%s, remaining=%s, min_notional=%s, estimated_notional=%s).",
        context.symbol,
        context.reason,
        remaining_amount,
        context.min_notional,
        context.estimated_notional,
    )


def resolve_partial_sell_closed_at(
    order_status: PartialSellStatus,
) -> datetime:
    """Return the best-effort close timestamp for a partial sell status."""
    for execution in order_status.get("executions", []) or []:
        raw_timestamp = execution.get("timestamp")
        if raw_timestamp in (None, ""):
            continue
        try:
            return trade_datetime_from_ms(float(raw_timestamp))
        except (TypeError, ValueError):
            continue
    return datetime.now(timezone.utc)
