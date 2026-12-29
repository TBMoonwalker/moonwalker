"""Pure helpers for order requests, intents, payloads and close flows."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from service.orders.contracts.symbols import normalize_order_symbol
from service.orders.exchange.evidence_types import (
    ExchangeOrderPayload,
    PartialSellStatus,
    SoldCheckStatus,
    TradeExecutionPayload,
)
from service.trading import (
    BuyIntent,
    SellIntent,
    coerce_finite_number,
    count_decimal_places,
    float_error_tolerance,
    format_trade_datetime,
    normalize_trade_datetime,
    parse_date_to_ms,
    positive_finite_number,
    trade_datetime_from_ms,
)

if TYPE_CHECKING:
    # Annotation-only: a runtime import would load the transactional
    # persistence boundary (placement intents, analytics, autopilot)
    # from flow, breaking its isolation from the mode engines.
    from service.orders.contracts.persistence import (
        ClosedTradePayloadBundle,
        ClosedTradePersistenceRecord,
        ClosedTradeSummaryRecord,
        OpenTradeUpdateRecord,
        TradePersistenceRecord,
        UnsellableTradePersistenceRecord,
    )


@dataclass(frozen=True)
class ManualBuyAddRequest:
    """Validated manual buy-add request payload."""

    symbol: str
    timestamp_ms: int
    price: float
    amount: float
    amount_precision: int


def parse_positive_float(value: Any, field_name: str) -> float:
    """Parse and validate positive numeric payload fields."""
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {field_name}.") from exc
    if parsed <= 0:
        raise ValueError(f"{field_name} must be greater than 0.")
    return parsed


def parse_manual_buy_add_request(
    symbol: str,
    date_input: Any,
    price_raw: Any,
    amount_raw: Any,
) -> ManualBuyAddRequest:
    """Validate and normalize a manual buy-add request."""
    normalized_symbol = normalize_order_symbol(symbol)
    price = parse_positive_float(price_raw, "price")
    amount = parse_positive_float(amount_raw, "amount")
    timestamp_ms = parse_date_to_ms(str(date_input or "").strip())
    if timestamp_ms is None:
        raise ValueError("Invalid date.")

    return ManualBuyAddRequest(
        symbol=normalized_symbol,
        timestamp_ms=int(timestamp_ms),
        price=float(price),
        amount=float(amount),
        amount_precision=count_decimal_places(str(amount_raw)),
    )


def build_manual_sell_order_intent(
    trades: dict[str, Any], actual_pnl: float
) -> SellIntent:
    """Build the sell order payload from aggregated trade data."""
    return {
        "symbol": str(trades["symbol"]),
        "direction": str(trades["direction"]),
        "side": "sell",
        "type_sell": "order_sell",
        "actual_pnl": float(actual_pnl),
        "total_cost": float(trades["total_cost"]),
        "current_price": float(trades["current_price"]),
        "sell_reason": "manual_sell",
    }


def build_manual_buy_order_intent(
    symbol: str,
    ordersize: float,
    trades: dict[str, Any],
    actual_pnl: float,
) -> BuyIntent:
    """Build the buy order payload from aggregated trade data."""
    safety_order_count = len(trades.get("safetyorders") or [])
    return {
        "ordersize": float(ordersize),
        "symbol": symbol,
        "direction": str(trades["direction"]),
        "botname": str(trades["bot"]),
        "baseorder": False,
        "safetyorder": True,
        "order_count": safety_order_count + 1,
        "ordertype": "market",
        "so_percentage": float(actual_pnl),
        "side": "buy",
    }


def calculate_trade_duration(start_date_ms: float, end_date_ms: float) -> str:
    """Return trade duration as a JSON string from millisecond timestamps."""
    date1 = trade_datetime_from_ms(start_date_ms)
    date2 = trade_datetime_from_ms(end_date_ms)
    time_difference = date2 - date1

    days = time_difference.days
    seconds = time_difference.seconds
    hours, reminder = divmod(seconds, 3600)
    minutes, seconds = divmod(reminder, 60)

    return json.dumps(
        {
            "days": days,
            "hours": hours,
            "minutes": minutes,
            "seconds": seconds,
        }
    )


def build_closed_trade_payloads(
    order_status: SoldCheckStatus,
    *,
    so_count: int,
    open_timestamp_ms: float,
    partial_amount: float = 0.0,
    partial_proceeds: float = 0.0,
    closed_at: datetime | None = None,
) -> ClosedTradePayloadBundle:
    """Build persistence and monitoring payloads for a completed sell."""
    symbol = str(order_status["symbol"])
    total_cost = float(order_status.get("total_cost") or 0.0)

    final_amount = float(order_status.get("total_amount") or 0.0)
    final_price = float(order_status.get("price") or 0.0)
    total_amount = partial_amount + final_amount
    total_proceeds = partial_proceeds + (final_amount * final_price)

    avg_sell_price = float(order_status.get("tp_price") or final_price or 0.0)
    avg_buy_price = float(order_status.get("avg_price") or 0.0)
    profit = float(order_status.get("profit") or 0.0)
    profit_percent = float(order_status.get("profit_percent") or 0.0)

    if total_amount > 0:
        avg_sell_price = total_proceeds / total_amount
        avg_buy_price = total_cost / total_amount if total_cost else 0.0
        profit = total_proceeds - total_cost
        profit_percent = (
            ((avg_sell_price - avg_buy_price) / avg_buy_price) * 100
            if avg_buy_price > 0
            else 0.0
        )

    sell_timestamp_raw = order_status.get("timestamp")
    if closed_at is not None:
        sell_date = normalize_trade_datetime(closed_at)
    elif sell_timestamp_raw is not None:
        sell_date = trade_datetime_from_ms(float(sell_timestamp_raw))
    else:
        sell_date = datetime.now(timezone.utc)
    sell_timestamp_ms = sell_date.timestamp() * 1000
    open_date = trade_datetime_from_ms(open_timestamp_ms)
    duration_data = calculate_trade_duration(open_timestamp_ms, sell_timestamp_ms)

    payload: ClosedTradePersistenceRecord = {
        "symbol": symbol,
        "so_count": so_count,
        "profit": profit,
        "profit_percent": profit_percent,
        "amount": total_amount,
        "cost": total_cost,
        "tp_price": avg_sell_price,
        "avg_price": avg_buy_price,
        "open_date": format_trade_datetime(open_date),
        "close_date": format_trade_datetime(sell_date),
        "duration": duration_data,
        "close_reason": order_status.get("close_reason"),
        "sell_executions": build_final_sell_executions(
            order_status,
            closed_at=sell_date,
        ),
    }
    monitor_payload = {
        "symbol": symbol,
        "side": "sell",
        "amount": total_amount,
        "cost": total_cost,
        "avg_price": avg_buy_price,
        "tp_price": avg_sell_price,
        "profit": profit,
        "profit_percent": profit_percent,
        "so_count": so_count,
        "open_date": open_date.isoformat(),
        "close_date": sell_date.isoformat(),
        "duration": duration_data,
        "close_reason": order_status.get("close_reason"),
    }
    return {"payload": payload, "monitor_payload": monitor_payload}


def build_final_sell_executions(
    order_status: SoldCheckStatus,
    *,
    closed_at: datetime,
) -> list[TradeExecutionPayload]:
    """Return execution rows for the final sell status payload."""
    executions = list(order_status.get("executions") or [])
    if executions:
        return [
            {
                **execution,
                "strategy_name": execution.get("strategy_name")
                or order_status.get("strategy_name"),
                "strategy_slug": execution.get("strategy_slug")
                or order_status.get("strategy_slug"),
                "strategy_version": (
                    execution.get("strategy_version")
                    if execution.get("strategy_version") is not None
                    else order_status.get("strategy_version")
                ),
                "timeframe": execution.get("timeframe")
                or order_status.get("timeframe"),
            }
            for execution in executions
        ]

    amount = float(order_status.get("total_amount") or 0.0)
    if amount <= 0:
        return []

    timestamp = int(
        float(order_status.get("timestamp") or closed_at.timestamp() * 1000)
    )
    return [
        {
            "symbol": str(order_status["symbol"]),
            "side": str(order_status.get("side") or "sell"),
            "role": "final_sell",
            **(
                {"metadata_json": order_status["metadata_json"]}
                if order_status.get("metadata_json")
                else {}
            ),
            "timestamp": str(timestamp),
            "price": float(order_status.get("price") or 0.0),
            "amount": amount,
            "ordersize": float(
                order_status.get("ordersize")
                or amount * float(order_status.get("price") or 0.0)
            ),
            "fee": float(
                order_status.get("base_fee") or order_status.get("amount_fee") or 0.0
            ),
            "order_id": (
                str(order_status.get("orderid"))
                if order_status.get("orderid") is not None
                else None
            ),
            "order_type": (
                str(order_status.get("ordertype"))
                if order_status.get("ordertype") is not None
                else None
            ),
            "strategy_name": order_status.get("strategy_name"),
            "strategy_slug": order_status.get("strategy_slug"),
            "strategy_version": order_status.get("strategy_version"),
        }
    ]


def build_buy_trade_payload(
    order_status: ExchangeOrderPayload,
) -> TradePersistenceRecord:
    """Build the trade-row payload for a filled exchange buy."""
    raw_manual_order_type = order_status.get("manual_order_type")
    return {
        "timestamp": order_status["timestamp"],
        "ordersize": order_status["ordersize"],
        "fee": order_status["fees"],
        "precision": order_status["precision"],
        "amount_fee": order_status["amount_fee"],
        "amount": float(order_status["amount"]),
        "price": float(order_status["price"]),
        "symbol": order_status["symbol"],
        "orderid": order_status["orderid"],
        "bot": order_status["botname"],
        "ordertype": order_status["ordertype"],
        "baseorder": order_status["baseorder"],
        "safetyorder": order_status["safetyorder"],
        "order_count": order_status["order_count"],
        "so_percentage": order_status["so_percentage"],
        "direction": order_status["direction"],
        "side": order_status["side"],
        "signal_name": order_status.get("signal_name"),
        "strategy_name": order_status.get("strategy_name"),
        "strategy_slug": order_status.get("strategy_slug"),
        "strategy_version": order_status.get("strategy_version"),
        "timeframe": order_status.get("timeframe"),
        "metadata_json": order_status.get("metadata_json"),
        # The frozen t2 marking contract rides through to the persistence
        # boundary so the execution ledger resolves the manual_order role.
        "manual_order_type": (
            raw_manual_order_type if isinstance(raw_manual_order_type, str) else None
        ),
    }


def build_buy_monitor_payload(order_status: ExchangeOrderPayload) -> dict[str, Any]:
    """Build the monitoring payload for a filled exchange buy."""
    return {
        "symbol": order_status["symbol"],
        "side": "buy",
        "timestamp": order_status["timestamp"],
        "ordersize": order_status["ordersize"],
        "price": order_status["price"],
        "amount": order_status["amount"],
        "bot": order_status["botname"],
        "ordertype": order_status["ordertype"],
        "baseorder": order_status["baseorder"],
        "safetyorder": order_status["safetyorder"],
        "order_count": order_status["order_count"],
        "so_percentage": order_status["so_percentage"],
        "signal_name": order_status.get("signal_name"),
        "strategy_name": order_status.get("strategy_name"),
        "timeframe": order_status.get("timeframe"),
        "metadata_json": order_status.get("metadata_json"),
    }


def build_manual_buy_trade_payload(
    *,
    normalized_symbol: str,
    timestamp_ms: int,
    price: float,
    amount: float,
    ordersize: float,
    amount_precision: int,
    order_count: int,
    so_percentage: float,
    trade_data: dict[str, Any],
) -> TradePersistenceRecord:
    """Build the trade-row payload for a manual safety-order add."""
    return {
        "timestamp": str(int(timestamp_ms)),
        "ordersize": float(ordersize),
        "fee": 0.0,
        "precision": amount_precision,
        "amount_fee": 0.0,
        "amount": float(amount),
        "price": float(price),
        "symbol": normalized_symbol,
        "orderid": (
            f"manual-add-{normalized_symbol.replace('/', '')}-"
            f"{int(timestamp_ms)}-{order_count}"
        ),
        "bot": str(trade_data.get("bot") or "manual_add"),
        "ordertype": str(trade_data.get("ordertype") or "market"),
        "baseorder": False,
        "safetyorder": True,
        "order_count": order_count,
        "so_percentage": so_percentage,
        "direction": str(trade_data.get("direction") or "long"),
        "side": "buy",
    }


def build_manual_buy_open_trade_payload(
    *,
    open_trade: dict[str, Any],
    amount: float,
    ordersize: float,
    order_count: int,
    tp_percent: float,
) -> OpenTradeUpdateRecord:
    """Build the open-trade update payload for a manual safety-order add."""
    total_amount = float(open_trade.get("amount") or 0.0) + amount
    total_cost = float(open_trade.get("cost") or 0.0) + ordersize
    avg_price = total_cost / total_amount if total_amount > 0 else 0.0
    tp_price = avg_price * (1 + (tp_percent / 100.0)) if tp_percent else 0.0

    return {
        "so_count": max(int(open_trade.get("so_count") or 0), order_count),
        "amount": total_amount,
        "cost": total_cost,
        "avg_price": avg_price,
        "tp_price": tp_price,
        "unsellable_amount": 0.0,
        "unsellable_reason": None,
        "unsellable_min_notional": None,
        "unsellable_estimated_notional": None,
        "unsellable_since": None,
        "unsellable_notice_sent": False,
    }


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
        min_notional=coerce_finite_number(min_notional_raw),
        estimated_notional=coerce_finite_number(estimated_notional_raw),
        lot_step=(
            lot_step_value
            if (lot_step_value := coerce_finite_number(order_status.get("lot_step")))
            is not None
            and lot_step_value > 0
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
    if not positive_finite_number(avg_price):
        avg_price = order_status.get("partial_avg_price")
    if positive_finite_number(avg_price):
        return float(avg_price)
    estimated = order_status.get("unsellable_estimated_notional")
    remaining = float(order_status.get("remaining_amount") or 0.0)
    if positive_finite_number(estimated) and remaining > 0:
        reconstructed = float(estimated) / remaining
        # The estimated notional was itself computed as
        # remaining * price in float, so reconstruction can land
        # one ULP below the classification price (7.499999999999999
        # for 7.50). Snap only within float-representation error
        # of a 12-decimal price, never a materially different one.
        snapped = float(Decimal(str(reconstructed)).quantize(Decimal("0.000000000001")))
        if abs(reconstructed - snapped) <= float_error_tolerance(reconstructed):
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
