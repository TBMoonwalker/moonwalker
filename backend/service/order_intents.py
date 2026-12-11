"""Pure helpers for manual dashboard order intents."""

from __future__ import annotations

from typing import Any

from service.trading_contracts import BuyIntent, SellIntent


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
    *,
    order_type: str = "market",
    limit_price: float | None = None,
) -> BuyIntent:
    """Build the buy order payload from aggregated trade data.

    Args:
        symbol: Trading pair symbol.
        ordersize: Requested spend in quote currency.
        trades: Aggregated open-trade data for the deal.
        actual_pnl: Realized PnL used for the safety-order percentage.
        order_type: "market" or "limit" for the real manual order.
        limit_price: Required when order_type is "limit".

    Returns:
        The buy intent payload; ``manual_order`` marks it as an operator
        real-order buy so the ledger records the dedicated role.
    """
    safety_order_count = len(trades.get("safetyorders") or [])
    intent: BuyIntent = {
        "ordersize": float(ordersize),
        "symbol": symbol,
        "direction": str(trades["direction"]),
        "botname": str(trades["bot"]),
        "baseorder": False,
        "safetyorder": True,
        "order_count": safety_order_count + 1,
        "ordertype": order_type,
        "so_percentage": float(actual_pnl),
        "side": "buy",
        "manual_order": True,
    }
    if limit_price is not None:
        intent["limit_price"] = float(limit_price)
    return intent
