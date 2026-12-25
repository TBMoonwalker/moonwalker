"""Pure helpers for partial sell and unsellable remainder close flows."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from service.orders.contracts.order_payloads import calculate_trade_duration
from service.orders.contracts.persistence_records import (
    ClosedTradeSummaryRecord,
    UnsellableTradePersistenceRecord,
)
from service.orders.exchange.evidence_types import (
    PartialSellStatus,
    TradeExecutionPayload,
)
from service.trading import (
    format_trade_datetime,
    normalize_trade_datetime,
    trade_datetime_from_ms,
)


@dataclass(frozen=True)
class UnsellableStatusSnapshot:
    """Normalized unsellable partial-sell status values."""

    symbol: str
    partial_amount: float
    partial_proceeds: float
    remaining_amount: float
    reason: str
    min_notional: float | None
    estimated_notional: float | None
    lot_step: float | None = None
    partial_executions: tuple[TradeExecutionPayload, ...] = ()
    # Sell-time reference price for the minimum-notional recheck.
    # OpenTrades.current_price is the entry price and goes stale, so
    # it must never gate archival.
    reference_price: float | None = None


@dataclass(frozen=True)
class UnsellableRemainderContext:
    """Calculated payloads and notification data for an unsellable remainder."""

    symbol: str
    partial_amount: float
    partial_proceeds: float
    remaining_amount: float
    reason: str
    min_notional: float | None
    estimated_notional: float | None
    already_notified: bool
    closed_trade_payload: ClosedTradeSummaryRecord | None
    unsellable_payload: UnsellableTradePersistenceRecord
    monitor_payload: dict[str, Any]


def build_unsellable_status_snapshot(
    order_status: PartialSellStatus,
) -> UnsellableStatusSnapshot:
    """Normalize partial sell status values for unsellable remainder handling."""
    min_notional_raw = order_status.get("unsellable_min_notional")
    estimated_notional_raw = order_status.get("unsellable_estimated_notional")
    return UnsellableStatusSnapshot(
        symbol=str(order_status.get("symbol") or ""),
        partial_amount=max(
            0.0,
            float(order_status.get("partial_filled_amount") or 0.0),
        ),
        partial_proceeds=max(
            0.0,
            float(order_status.get("partial_proceeds") or 0.0),
        ),
        remaining_amount=max(
            0.0,
            float(order_status.get("remaining_amount") or 0.0),
        ),
        reason=str(order_status.get("unsellable_reason") or "minimum_notional"),
        min_notional=(
            float(min_notional_raw) if min_notional_raw is not None else None
        ),
        estimated_notional=(
            float(estimated_notional_raw)
            if estimated_notional_raw is not None
            else None
        ),
        lot_step=(
            float(order_status["lot_step"])
            if isinstance(order_status.get("lot_step"), (int, float))
            and float(order_status["lot_step"]) > 0
            else None
        ),
        partial_executions=tuple(
            execution
            for execution in order_status.get("executions", [])
            if isinstance(execution, dict)
        ),
        reference_price=_sell_time_reference_price(order_status),
    )


def _sell_time_reference_price(order_status: PartialSellStatus) -> float | None:
    """Sell-time price for the minimum-notional recheck.

    Prefer the price that classified the remainder unsellable
    (the market leg's price on combined statuses); fall back to
    the partial fill's average price, then to the estimated
    notional over the reported remainder. Returns None when
    neither is usable, so the archive fails closed rather than
    trusting the stale entry price.
    """
    avg_price = order_status.get("_unsellable_reference_price")
    if not (
        isinstance(avg_price, (int, float))
        and not isinstance(avg_price, bool)
        and float(avg_price) > 0
    ):
        avg_price = order_status.get("partial_avg_price")
    if (
        isinstance(avg_price, (int, float))
        and not isinstance(avg_price, bool)
        and float(avg_price) > 0
    ):
        return float(avg_price)
    estimated = order_status.get("unsellable_estimated_notional")
    remaining = float(order_status.get("remaining_amount") or 0.0)
    if (
        isinstance(estimated, (int, float))
        and not isinstance(estimated, bool)
        and float(estimated) > 0
        and remaining > 0
    ):
        reconstructed = float(estimated) / remaining
        # The estimated notional was itself computed as
        # remaining * price in float, so reconstruction can land
        # one ULP below the classification price (7.499999999999999
        # for 7.50). Snap only within float-representation error
        # of a 12-decimal price, never a materially different one.
        snapped = float(Decimal(str(reconstructed)).quantize(Decimal("0.000000000001")))
        if abs(reconstructed - snapped) <= max(1e-12, math.ulp(reconstructed) * 8):
            return snapped
        return reconstructed
    return None


def build_unsellable_remainder_context(
    snapshot: UnsellableStatusSnapshot,
    *,
    open_trade: dict[str, Any] | None,
    so_count: int,
    open_timestamp_ms: float | None = None,
    closed_at: datetime | None = None,
    unsellable_since: str | None = None,
) -> UnsellableRemainderContext:
    """Build persistence and notification context for an unsellable remainder."""
    already_notified = bool(open_trade and open_trade.get("unsellable_notice_sent"))
    total_amount = float(open_trade.get("amount") or 0.0) if open_trade else 0.0
    total_cost = float(open_trade.get("cost") or 0.0) if open_trade else 0.0
    avg_buy_price = (total_cost / total_amount) if total_amount > 0 else 0.0
    # Prior partial sells stay booked on the open trade (amount/cost
    # unchanged, sold_* accumulated); they must reduce the remainder's
    # cost and be summarized, not re-costed into the dust.
    prior_sold_amount = (
        float(open_trade.get("sold_amount") or 0.0) if open_trade else 0.0
    )
    prior_sold_proceeds = (
        float(open_trade.get("sold_proceeds") or 0.0) if open_trade else 0.0
    )
    total_sold_amount = prior_sold_amount + snapshot.partial_amount
    total_sold_proceeds = prior_sold_proceeds + snapshot.partial_proceeds
    sold_cost = avg_buy_price * total_sold_amount
    remaining_cost = max(0.0, total_cost - sold_cost)
    current_price = float(open_trade.get("current_price") or 0.0) if open_trade else 0.0
    deal_id = str(open_trade.get("deal_id") or "") if open_trade else ""
    execution_history_complete = bool(
        open_trade.get("execution_history_complete", True) if open_trade else True
    )
    remaining_profit = current_price * snapshot.remaining_amount - remaining_cost
    remaining_profit_percent = (
        ((current_price - avg_buy_price) / avg_buy_price) * 100
        if avg_buy_price > 0
        else 0.0
    )
    open_date_value = open_trade.get("open_date") if open_trade else None

    closed_trade_payload: ClosedTradeSummaryRecord | None = None
    if total_sold_amount > 0 and open_timestamp_ms is not None:
        close_date = (
            normalize_trade_datetime(closed_at)
            if closed_at is not None
            else datetime.now(timezone.utc)
        )
        close_timestamp = close_date.timestamp() * 1000
        open_date = trade_datetime_from_ms(open_timestamp_ms)
        duration_data = calculate_trade_duration(open_timestamp_ms, close_timestamp)
        sold_avg_sell_price = total_sold_proceeds / total_sold_amount
        sold_profit = total_sold_proceeds - sold_cost
        sold_profit_percent = (
            ((sold_avg_sell_price - avg_buy_price) / avg_buy_price) * 100
            if avg_buy_price > 0
            else 0.0
        )
        closed_trade_payload = {
            "symbol": snapshot.symbol,
            "deal_id": deal_id or None,
            "execution_history_complete": execution_history_complete,
            "so_count": so_count,
            "profit": sold_profit,
            "profit_percent": sold_profit_percent,
            "amount": total_sold_amount,
            "cost": sold_cost,
            "tp_price": sold_avg_sell_price,
            "avg_price": avg_buy_price,
            "open_date": format_trade_datetime(open_date),
            "close_date": format_trade_datetime(close_date),
            "duration": duration_data,
        }

    unsellable_payload: UnsellableTradePersistenceRecord = {
        "symbol": snapshot.symbol,
        "deal_id": deal_id or None,
        "execution_history_complete": execution_history_complete,
        "so_count": so_count,
        "profit": remaining_profit,
        "profit_percent": remaining_profit_percent,
        "amount": snapshot.remaining_amount,
        "cost": remaining_cost,
        "current_price": current_price,
        "avg_price": (
            (remaining_cost / snapshot.remaining_amount)
            if snapshot.remaining_amount > 0
            else 0.0
        ),
        "open_date": str(open_date_value) if open_date_value is not None else None,
        "unsellable_reason": snapshot.reason,
        "unsellable_min_notional": snapshot.min_notional,
        "unsellable_estimated_notional": snapshot.estimated_notional,
        "reference_price": snapshot.reference_price,
        "unsellable_since": unsellable_since or datetime.now().isoformat(),
    }
    monitor_payload = {
        "symbol": snapshot.symbol,
        "side": "sell",
        "reason": snapshot.reason,
        "partial_filled_amount": snapshot.partial_amount,
        "partial_proceeds": snapshot.partial_proceeds,
        "remaining_amount": snapshot.remaining_amount,
        "unsellable_min_notional": snapshot.min_notional,
        "unsellable_estimated_notional": snapshot.estimated_notional,
    }
    return UnsellableRemainderContext(
        symbol=snapshot.symbol,
        partial_amount=snapshot.partial_amount,
        partial_proceeds=snapshot.partial_proceeds,
        remaining_amount=snapshot.remaining_amount,
        reason=snapshot.reason,
        min_notional=snapshot.min_notional,
        estimated_notional=snapshot.estimated_notional,
        already_notified=already_notified,
        closed_trade_payload=closed_trade_payload,
        unsellable_payload=unsellable_payload,
        monitor_payload=monitor_payload,
    )
