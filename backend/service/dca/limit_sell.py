"""Helpers for limit-sell timeout and fallback status handling."""

from typing import Any

from service.dca.sell_status import build_partial_sell_status
from service.orders.exchange.evidence_types import (
    MarketFallbackStatus,
    PartialSellStatus,
)
from service.trading import is_finite_number, positive_finite_number

EXIT_TIMEOUT_FALLBACK_REASONS = frozenset(
    {
        "limit_order_timeout",
        "limit_order_partial_timeout",
        "limit_order_placement_failed",
        "limit_order_missing_id",
    }
)


def get_limit_sell_timeout_seconds(config: dict[str, Any]) -> int:
    """Return a validated limit sell timeout in seconds."""
    try:
        return max(1, int(config.get("limit_sell_timeout_sec", 60)))
    except (TypeError, ValueError):
        return 60


def build_market_fallback_status(
    *,
    symbol: str,
    remaining_amount: float,
    partial_filled_amount: float = 0.0,
    partial_avg_price: float = 0.0,
    executions: list[dict[str, Any]] | None = None,
    limit_cancel_confirmed: bool = True,
    fallback_reason: str = "limit_order_timeout",
    exchange_order_id: str | None = None,
    minimum_notional: float | None = None,
    estimated_notional: float | None = None,
    lot_step: float | None = None,
) -> MarketFallbackStatus:
    """Build a status payload that signals market fallback handling."""
    return {
        "requires_market_fallback": True,
        "limit_cancel_confirmed": bool(limit_cancel_confirmed),
        "fallback_reason": fallback_reason,
        "symbol": symbol,
        **({"exchange_order_id": str(exchange_order_id)} if exchange_order_id else {}),
        "remaining_amount": float(remaining_amount),
        "partial_filled_amount": float(partial_filled_amount),
        "partial_avg_price": float(partial_avg_price),
        **({"lot_step": float(lot_step)} if positive_finite_number(lot_step) else {}),
        **(
            {"unsellable_min_notional": float(minimum_notional)}
            if is_finite_number(minimum_notional)
            else {}
        ),
        **(
            {"unsellable_estimated_notional": float(estimated_notional)}
            if is_finite_number(estimated_notional)
            else {}
        ),
        **({"executions": list(executions)} if executions else {}),
    }


def build_partial_status_from_fallback(
    fallback_status: MarketFallbackStatus,
    *,
    default_symbol: str,
) -> PartialSellStatus:
    """Convert a fallback status payload into a partial sell status."""
    status = build_partial_sell_status(
        symbol=str(fallback_status.get("symbol", default_symbol)),
        partial_amount=float(fallback_status.get("partial_filled_amount") or 0.0),
        partial_avg_price=float(fallback_status.get("partial_avg_price") or 0.0),
        remaining_amount=float(fallback_status.get("remaining_amount") or 0.0),
        executions=list(fallback_status.get("executions") or []),
        # Literal True only: a stored string "false" is truthy under
        # bool() and would archive a sellable position.
        unsellable=fallback_status.get("unsellable") is True,
        unsellable_reason=(
            str(fallback_status.get("unsellable_reason"))
            if fallback_status.get("unsellable_reason")
            else None
        ),
        unsellable_min_notional=(
            float(fallback_status["unsellable_min_notional"])
            if fallback_status.get("unsellable_min_notional") is not None
            else None
        ),
        unsellable_estimated_notional=(
            float(fallback_status["unsellable_estimated_notional"])
            if fallback_status.get("unsellable_estimated_notional") is not None
            else None
        ),
        lot_step=fallback_status.get("lot_step"),
    )

    # Preserve the market-leg valuation price so recovery
    # rechecks use the classification price, not the blend.
    reference_price = fallback_status.get("_unsellable_reference_price")
    if (
        isinstance(reference_price, (int, float))
        and not isinstance(reference_price, bool)
        and float(reference_price) > 0
    ):
        status["_unsellable_reference_price"] = float(reference_price)
    order_id = fallback_status.get("exchange_order_id")
    if order_id:
        status["id"] = str(order_id)
        if (
            fallback_status.get("limit_cancel_confirmed") is True
            and fallback_status.get("partial_filled_amount") == 0
            and not fallback_status.get("executions")
        ):
            status["confirmed_canceled_zero_fill"] = True
    return status
