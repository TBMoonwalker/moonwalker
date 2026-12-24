"""Limit sell order placement helpers."""

import math
from typing import Any

import ccxt.async_support as ccxt
from service.dca.limit_sell import build_market_fallback_status
from service.dca.sell_status import build_partial_sell_status
from service.orders.exchange.contexts import LimitSellPlacementContext
from service.orders.exchange.evidence_types import ExchangeOrderPayload
from service.orders.exchange.orders_limit import ExchangeLimitOrderManager


def _exchange_amount_precision(exchange: Any, symbol: str) -> int | None:
    """Return the exchange amount precision (decimal places) for a symbol."""
    try:
        raw = exchange.market(symbol)["precision"]["amount"]
    except (ccxt.BaseError, TypeError, ValueError, KeyError, AttributeError):
        return None
    if isinstance(raw, int) and raw >= 0:
        return raw
    try:
        step = float(raw)
    except (TypeError, ValueError):
        return None
    if step <= 0 or step > 1:
        return None
    places = round(-math.log10(step))
    return places if 0 <= places <= 12 else None


class DcaLimitOrderManager(ExchangeLimitOrderManager):
    """DCA-specific policy using the shared exchange mechanics."""

    async def create_spot_limit_sell(
        self,
        *,
        order: ExchangeOrderPayload,
        config: dict[str, Any],
        context: LimitSellPlacementContext,
    ) -> dict[str, Any] | None:
        """Create a spot limit sell order and wait for fill handling."""
        await context.ensure_exchange(config)
        await context.ensure_markets_loaded()
        exchange = self._get_exchange()
        if exchange is None:
            self._logger.error(
                "Cannot place limit sell for %s: exchange client is unavailable.",
                order.get("symbol"),
            )
            return None

        resolved_symbol = await context.resolve_symbol(order["symbol"])
        if resolved_symbol is None:
            self._logger.error(
                "Cannot place limit sell. Symbol not found: %s",
                order["symbol"],
            )
            return None

        sell_amount = await context.resolve_sell_amount(
            resolved_symbol,
            float(order["total_amount"]),
        )
        if sell_amount is None:
            self._logger.error(
                "Skipping limit sell for %s: no available amount to sell.",
                resolved_symbol,
            )
            return None

        resolved_symbol, amount_value = sell_amount
        try:
            amount = exchange.amount_to_precision(resolved_symbol, amount_value)
        except (ccxt.BaseError, TypeError, ValueError) as exc:
            reference_price = float(
                order.get("limit_price") or order.get("current_price") or 0.0
            )
            estimated_notional = (
                float(amount_value) * reference_price if reference_price > 0 else None
            )
            self._logger.info(
                "Skipping limit sell for %s: amount %s is below exchange "
                "precision and cannot be placed (%s). Marking the remainder as "
                "unsellable.",
                resolved_symbol,
                amount_value,
                exc,
            )
            return build_partial_sell_status(
                symbol=resolved_symbol,
                partial_amount=0.0,
                partial_avg_price=0.0,
                remaining_amount=float(amount_value),
                unsellable=True,
                unsellable_reason="amount_precision",
                unsellable_estimated_notional=estimated_notional,
                precision=_exchange_amount_precision(exchange, resolved_symbol),
            )
        limit_price = await self.resolve_limit_sell_price(
            order=order,
            resolved_symbol=resolved_symbol,
            get_price_for_symbol=context.get_price_for_symbol,
        )
        limit_price_value = float(limit_price)

        below_min_notional, min_notional, estimated_notional = (
            context.is_notional_below_minimum(
                resolved_symbol,
                amount_value,
                limit_price_value,
            )
        )
        if below_min_notional:
            self._logger.info(
                "Skipping limit sell for %s: estimated notional %.8f is below "
                "minimum %.8f. Trying market fallback if enabled.",
                resolved_symbol,
                estimated_notional,
                float(min_notional or 0.0),
            )
            return build_market_fallback_status(
                symbol=resolved_symbol,
                remaining_amount=float(amount_value),
                fallback_reason="minimum_notional",
                minimum_notional=min_notional,
                estimated_notional=estimated_notional,
                precision=_exchange_amount_precision(exchange, resolved_symbol),
            )

        self._logger.info(
            "Placing limit sell for %s amount=%s price=%s",
            resolved_symbol,
            amount,
            limit_price,
        )
        trade = await self.execute_limit_sell(
            resolved_symbol=resolved_symbol,
            amount=amount,
            limit_price=limit_price,
            order=order,
        )
        if trade is None:
            return build_market_fallback_status(
                symbol=resolved_symbol,
                remaining_amount=float(amount_value),
                fallback_reason="limit_order_placement_failed",
                precision=_exchange_amount_precision(exchange, resolved_symbol),
            )

        sell_order = dict(order)
        sell_order.update(trade)
        sell_order["symbol"] = resolved_symbol
        sell_order["total_amount"] = float(amount_value)

        return await context.handle_limit_sell_fill(
            sell_order,
            resolved_symbol,
            config,
            order,
        )
