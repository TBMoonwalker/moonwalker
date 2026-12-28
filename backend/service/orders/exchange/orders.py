"""Shared exchange order submission, price resolution, and cancellation.

Consolidates the four order managers formerly in ``orders_buy.py``,
``orders_sell.py``, ``orders_limit.py`` and ``orders_limit_sell.py``:
market and price-capped buys, one-shot market sells, limit-sell price
resolution and submission, and bounded order observation and
cancellation. Capabilities and evidence types stay in their own
modules. Managers keep injected loggers and late exchange lookup, so
replacing the client still affects existing managers.
"""

import asyncio
import math
from collections.abc import Mapping
from typing import Any, cast

import ccxt.async_support as ccxt
from service.orders.exchange.capabilities import (
    ExchangePostSubmissionFailure,
    ExchangeSubmissionIndeterminate,
    build_client_order_params,
)
from service.orders.exchange.evidence_types import ExchangeOrderPayload


class ExchangeBuyManager:
    """Submit buys and retain bounded exchange execution evidence."""

    def __init__(self, logger: Any, get_exchange: Any):
        self._logger = logger
        self._get_exchange = get_exchange

    async def submit_buy_once(
        self,
        *,
        symbol: str,
        order_type: str,
        amount: float | str,
        price: float | str,
        params: dict[str, Any],
    ) -> Any:
        """Submit once, retaining raw evidence for the owning lifecycle.

        No retry, cancellation or accounting is performed here. Callers journal
        uncertainty if transport fails after they claim submission.
        """
        exchange = self._get_exchange()
        if exchange is None:
            raise RuntimeError("Exchange client is unavailable.")
        client_order_id = params.get(
            "clientOrderId", params.get("newClientOrderId", "unavailable")
        )
        self._logger.info(
            "Submitting journaled buy symbol=%s type=%s amount=%s price=%s client_order_id=%s",
            symbol,
            order_type,
            amount,
            price,
            client_order_id,
        )
        try:
            result = await exchange.create_order(
                symbol, order_type, "buy", amount, price, params
            )
        except asyncio.CancelledError:
            self._logger.warning(
                "Journaled buy requires reconciliation symbol=%s client_order_id=%s failure=CancelledError",
                symbol,
                client_order_id,
            )
            raise
        except (
            ccxt.BaseError,
            TimeoutError,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            self._logger.warning(
                "Journaled buy requires reconciliation symbol=%s client_order_id=%s failure=%s",
                symbol,
                client_order_id,
                type(exc).__name__,
            )
            raise
        self._logger.info(
            "Journaled buy request returned symbol=%s client_order_id=%s",
            symbol,
            client_order_id,
        )
        return result

    async def execute_market_buy(
        self, order: ExchangeOrderPayload
    ) -> ExchangeOrderPayload | None:
        """Place a market buy or a price-capped IOC recovery buy."""
        exchange = self._get_exchange()
        if exchange is None:
            return None

        try:
            self._logger.info("Try to buy %s %s", order["amount"], order["symbol"])
            maximum_buy_price = float(order.get("maximum_buy_price") or 0.0)
            order_type = order["ordertype"]
            order_price = order["price"]
            params: dict[str, Any] = build_client_order_params(
                order.get("client_order_id")
            )
            if maximum_buy_price > 0:
                order_type = "limit"
                order_price = exchange.price_to_precision(
                    order["symbol"],
                    maximum_buy_price,
                )
                params["timeInForce"] = "IOC"
                self._logger.info(
                    "Using capped IOC recovery buy for %s at maximum price %s.",
                    order["symbol"],
                    order_price,
                )
            trade = await self.submit_buy_once(
                symbol=order["symbol"],
                order_type=order_type,
                amount=order["amount"],
                price=order_price,
                params=params,
            )
            if not isinstance(trade, dict):
                raise ExchangePostSubmissionFailure(
                    action="buy",
                    symbol=str(order["symbol"]),
                    order=order,
                    cause=TypeError("Exchange returned a non-object order result"),
                    operation_id=str(order.get("operation_id") or "") or None,
                )
            if (
                maximum_buy_price > 0
                and getattr(exchange, "id", None) in {"bybit", "bybiteu"}
                and trade.get("filled") in (None, "")
            ):
                try:
                    trade = await self._resolve_bybit_ioc(exchange, order, trade)
                except (
                    ccxt.BaseError,
                    TimeoutError,
                    OSError,
                    TypeError,
                    ValueError,
                    RuntimeError,
                    KeyError,
                    AttributeError,
                ) as exc:
                    raise ExchangePostSubmissionFailure(
                        action="buy",
                        symbol=str(order["symbol"]),
                        order={**order, **trade},
                        cause=exc,
                        operation_id=str(order.get("operation_id") or "") or None,
                    ) from exc
            try:
                order.update(cast(ExchangeOrderPayload, trade))
            except (TypeError, ValueError, RuntimeError, KeyError) as exc:
                raise ExchangePostSubmissionFailure(
                    action="buy",
                    symbol=str(order["symbol"]),
                    order={**order, **trade},
                    cause=exc,
                    operation_id=str(order.get("operation_id") or "") or None,
                ) from exc
            if maximum_buy_price > 0:
                order["ordertype"] = "limit"
                try:
                    raw_filled_amount = trade.get("filled")
                    if raw_filled_amount is None or raw_filled_amount == "":
                        raise ValueError(
                            "Capped buy response omitted explicit fill evidence"
                        )
                    filled_amount = float(raw_filled_amount)
                    if not math.isfinite(filled_amount) or filled_amount < 0:
                        raise ValueError(
                            "Capped buy response returned invalid fill evidence"
                        )
                    status = str(trade.get("status") or "").lower()
                except (TypeError, ValueError, RuntimeError, KeyError) as exc:
                    raise ExchangePostSubmissionFailure(
                        action="buy",
                        symbol=str(order["symbol"]),
                        order=order,
                        cause=exc,
                        operation_id=str(order.get("operation_id") or "") or None,
                    ) from exc
                if filled_amount <= 0:
                    order_id = trade.get("id")
                    if order_id and status == "open":
                        try:
                            await exchange.cancel_order(order_id, order["symbol"])
                        except ccxt.NetworkError as exc:
                            raise ExchangeSubmissionIndeterminate(
                                action="cancel_unfilled_buy",
                                symbol=str(order["symbol"]),
                                client_order_id=str(order.get("client_order_id") or "")
                                or None,
                            ) from exc
                        except ccxt.BaseError as exc:
                            raise ExchangePostSubmissionFailure(
                                action="cancel_unfilled_buy",
                                symbol=str(order["symbol"]),
                                order=order,
                                cause=exc,
                                operation_id=str(order.get("operation_id") or "")
                                or None,
                            ) from exc
                    elif status in {"closed", "filled"}:
                        raise ExchangePostSubmissionFailure(
                            action="buy",
                            symbol=str(order["symbol"]),
                            order=order,
                            cause=RuntimeError(
                                "Capped buy returned a filled terminal status with "
                                "an explicit zero fill"
                            ),
                            operation_id=str(order.get("operation_id") or "") or None,
                        )
                    elif status not in {
                        "canceled",
                        "cancelled",
                        "rejected",
                        "expired",
                    }:
                        raise ExchangePostSubmissionFailure(
                            action="buy",
                            symbol=str(order["symbol"]),
                            order=order,
                            cause=RuntimeError(
                                "Unfilled capped buy did not return a definitive "
                                "terminal status or cancelable exchange order id"
                            ),
                            operation_id=str(order.get("operation_id") or "") or None,
                        )
                    self._logger.info(
                        "Capped recovery buy for %s did not fill at or below %s.",
                        order["symbol"],
                        order_price,
                    )
                    return None
            return order
        except (ccxt.InvalidOrder, ccxt.BadRequest):
            # A rejected submission is distinct from an accepted IOC with no fill.
            raise
        except ccxt.ExchangeError as exc:
            self._logger.error(
                "Buying pair %s failed due to an exchange error: %s",
                order["symbol"],
                exc,
            )
            return None
        except ccxt.NetworkError as exc:
            raise ExchangeSubmissionIndeterminate(
                action="buy",
                symbol=str(order["symbol"]),
                client_order_id=str(order.get("client_order_id") or "") or None,
            ) from exc
        except ExchangePostSubmissionFailure:
            raise
        except ccxt.BaseError as exc:
            self._logger.error(
                "Buying pair %s failed due to an error: %s", order["symbol"], exc
            )
            return None
        except (TypeError, ValueError, RuntimeError, KeyError) as exc:
            self._logger.error("Buying pair %s failed with: %s", order["symbol"], exc)
            return None

    async def _resolve_bybit_ioc(
        self,
        exchange: Any,
        order: ExchangeOrderPayload,
        acknowledgement: dict[str, Any],
    ) -> dict[str, Any]:
        """Read an acknowledged IOC to terminal status without resubmitting it."""
        order_id = str(acknowledgement.get("id") or "")
        if not order_id:
            raise ValueError("Acknowledged IOC has no exchange order identity")
        async with asyncio.timeout(5):
            for attempt in range(3):
                try:
                    result = await exchange.fetch_order(order_id, order["symbol"])
                except ccxt.OrderNotFound:
                    result = None
                if isinstance(result, dict):
                    if str(result.get("id") or "") != order_id or (
                        result.get("symbol") is not None
                        and result["symbol"] != order["symbol"]
                    ):
                        raise ValueError("IOC lookup returned a different order")
                    status = str(result.get("status") or "").lower()
                    if result.get("filled") is not None and status in {
                        "closed",
                        "filled",
                        "canceled",
                        "cancelled",
                        "rejected",
                        "expired",
                    }:
                        return {**acknowledgement, **result}
                if attempt < 2:
                    await asyncio.sleep(0.2)
        raise ValueError("Acknowledged IOC still has no terminal fill evidence")


class ExchangeSellManager:
    """Submit market sales once without lifecycle accounting."""

    def __init__(self, logger: Any, get_exchange: Any):
        self._logger = logger
        self._get_exchange = get_exchange

    async def submit_market_sell_once(
        self, *, symbol: str, amount: str | float, params: dict[str, Any]
    ) -> Any:
        """Submit a journaled market sale once, preserving raw exchange evidence."""
        exchange = self._get_exchange()
        if exchange is None:
            raise RuntimeError("Exchange client is unavailable.")
        client_order_id = params.get("clientOrderId", "unavailable")
        self._logger.info(
            "Submitting journaled sell symbol=%s amount=%s client_order_id=%s",
            symbol,
            amount,
            client_order_id,
        )
        try:
            result = await exchange.create_market_sell_order(symbol, amount, params)
        except (
            asyncio.CancelledError,
            ccxt.BaseError,
            TimeoutError,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as exc:
            self._logger.warning(
                "Journaled sell requires reconciliation symbol=%s client_order_id=%s failure=%s",
                symbol,
                client_order_id,
                type(exc).__name__,
            )
            raise
        self._logger.info(
            "Journaled sell request returned symbol=%s client_order_id=%s",
            symbol,
            client_order_id,
        )
        return result


class ExchangeLimitOrderManager:
    """Resolve exchange prices and submit limit sales without close accounting."""

    def __init__(self, logger: Any, get_exchange: Any):
        self._logger = logger
        self._get_exchange = get_exchange

    async def resolve_limit_sell_price(
        self,
        *,
        order: ExchangeOrderPayload,
        resolved_symbol: str,
        get_price_for_symbol: Any,
    ) -> str:
        """Resolve the limit price from payload or live ticker."""
        exchange = self._get_exchange()
        explicit_limit_price = order.get("limit_price")
        current_price = order.get("current_price")
        if exchange is None:
            raise ValueError("Exchange client is not available")
        if explicit_limit_price and float(explicit_limit_price) > 0:
            return exchange.price_to_precision(
                resolved_symbol,
                float(explicit_limit_price),
            )
        if current_price and float(current_price) > 0:
            return exchange.price_to_precision(resolved_symbol, float(current_price))

        self._logger.debug(
            "Limit sell for %s has no current_price payload. "
            "Fetching live ticker price.",
            resolved_symbol,
        )
        live_price = await get_price_for_symbol(resolved_symbol)
        return exchange.price_to_precision(resolved_symbol, float(live_price))

    async def execute_limit_sell(
        self,
        *,
        resolved_symbol: str,
        amount: str,
        limit_price: str,
        order: ExchangeOrderPayload,
    ) -> dict[str, Any] | None:
        """Place a limit sell order through the current exchange client."""
        exchange = self._get_exchange()
        if exchange is None:
            return None

        try:
            trade = await exchange.create_order(
                resolved_symbol,
                "limit",
                "sell",
                amount,
                limit_price,
                build_client_order_params(order.get("client_order_id")),
            )
            if not isinstance(trade, dict) or not trade.get("id"):
                evidence = dict(order)
                if isinstance(trade, dict):
                    evidence.update(trade)
                evidence["symbol"] = resolved_symbol
                raise ExchangePostSubmissionFailure(
                    action="limit_sell",
                    symbol=resolved_symbol,
                    order=evidence,
                    cause=TypeError(
                        "Exchange accepted the limit sell but returned no order id"
                    ),
                    operation_id=str(order.get("operation_id") or "") or None,
                )
            return trade
        except ccxt.ExchangeError as exc:
            self._logger.error(
                "Limit sell for %s failed due to an exchange error: %s",
                order["symbol"],
                exc,
            )
            return None
        except ccxt.NetworkError as exc:
            raise ExchangeSubmissionIndeterminate(
                action="limit_sell",
                symbol=str(order["symbol"]),
                client_order_id=str(order.get("client_order_id") or "") or None,
            ) from exc
        except ccxt.BaseError as exc:
            self._logger.error(
                "Limit sell for %s failed due to an error: %s",
                order["symbol"],
                exc,
            )
            return None
        except (TypeError, ValueError, RuntimeError, KeyError) as exc:
            self._logger.error(
                "Limit sell for %s failed with: %s",
                order["symbol"],
                exc,
            )
            return None


class ExchangeLimitSellManager:
    """Observe and cancel exchange orders without mode-specific fallback policy."""

    def __init__(self, logger: Any, get_exchange: Any):
        self._logger = logger
        self._get_exchange = get_exchange

    @staticmethod
    def _merge_exchange_order_fields(
        order: ExchangeOrderPayload,
        exchange_order: dict[str, Any],
    ) -> None:
        """Merge relevant CCXT order fields into the mutable sell payload."""
        if "id" in exchange_order:
            order["id"] = str(exchange_order["id"])
        if "symbol" in exchange_order:
            order["symbol"] = str(exchange_order["symbol"])
        if "amount" in exchange_order and exchange_order["amount"] is not None:
            order["amount"] = exchange_order["amount"]
        if "price" in exchange_order and exchange_order["price"] is not None:
            order["price"] = exchange_order["price"]
        if "cost" in exchange_order and exchange_order["cost"] is not None:
            order["cost"] = float(exchange_order["cost"])
        if "filled" in exchange_order and exchange_order["filled"] is not None:
            order["filled"] = float(exchange_order["filled"])
        if "remaining" in exchange_order and exchange_order["remaining"] is not None:
            order["remaining"] = float(exchange_order["remaining"])
        if "average" in exchange_order and exchange_order["average"] is not None:
            order["average"] = float(exchange_order["average"])
        if "status" in exchange_order and exchange_order["status"] is not None:
            order["status"] = str(exchange_order["status"])
        if "timestamp" in exchange_order and exchange_order["timestamp"] is not None:
            order["timestamp"] = int(exchange_order["timestamp"])
        if "fee" in exchange_order:
            order["fee"] = exchange_order["fee"]
        if "side" in exchange_order and exchange_order["side"] is not None:
            order["side"] = str(exchange_order["side"])

    async def wait_for_limit_sell_fill(
        self,
        symbol: str,
        order_id: str,
        timeout_seconds: int,
    ) -> dict[str, Any] | None:
        """Poll an order until it is closed or times out."""
        exchange = self._get_exchange()
        if exchange is None:
            return None

        start_time = asyncio.get_running_loop().time()
        while (asyncio.get_running_loop().time() - start_time) < timeout_seconds:
            try:
                status = await exchange.fetch_order(order_id, symbol)
                order_status = str(status.get("status", "")).lower()
                filled = float(status.get("filled") or 0.0)
                amount = float(status.get("amount") or 0.0)

                if order_status in {"closed", "filled"} or (
                    amount > 0 and filled >= amount
                ):
                    return status

                if order_status in {"canceled", "cancelled", "rejected", "expired"}:
                    return None
            except ccxt.NetworkError as exc:
                self._logger.warning(
                    "Polling limit sell status failed due to network error: %s", exc
                )
            except ccxt.ExchangeError as exc:
                self._logger.warning(
                    "Polling limit sell status failed due to exchange error: %s", exc
                )
            except ccxt.BaseError as exc:
                self._logger.warning("Polling limit sell status failed: %s", exc)
            except (TypeError, ValueError, RuntimeError, KeyError) as exc:
                self._logger.warning("Polling limit sell status failed: %s", exc)

            await asyncio.sleep(1)

        return None

    async def cancel_order_safe(self, symbol: str, order_id: str) -> None:
        """Cancel an order and only log failures."""
        exchange = self._get_exchange()
        if exchange is None:
            return

        try:
            await exchange.cancel_order(order_id, symbol)
        except ccxt.NetworkError as exc:
            raise ExchangeSubmissionIndeterminate(
                action="cancel",
                symbol=symbol,
                client_order_id=None,
            ) from exc
        except (ccxt.BaseError, RuntimeError, TypeError, ValueError) as exc:
            self._logger.warning(
                "Cancel order %s for %s failed or order is already closed: %s",
                order_id,
                symbol,
                exc,
            )

    async def cancel_order_and_confirm(
        self,
        symbol: str,
        order_id: str,
    ) -> dict[str, Any] | None:
        """Cancel an order and return its final exchange state."""
        exchange = self._get_exchange()
        if exchange is None:
            return None

        await self.cancel_order_safe(symbol, order_id)

        for _ in range(5):
            try:
                latest = await exchange.fetch_order(order_id, symbol)
                order_status = str(latest.get("status", "")).lower()
                if order_status in {
                    "closed",
                    "filled",
                    "canceled",
                    "cancelled",
                    "rejected",
                    "expired",
                }:
                    return latest
            except (ccxt.BaseError, RuntimeError, TypeError, ValueError) as exc:
                self._logger.warning(
                    "Could not verify cancel status for order %s on %s: %s",
                    order_id,
                    symbol,
                    exc,
                )
            await asyncio.sleep(0.5)

        return None

    @staticmethod
    def _explicit_number(payload: Mapping[str, Any], key: str) -> float | None:
        """Return a finite numeric field only when the exchange supplied it."""
        value = payload.get(key)
        if value is None or value == "":
            return None
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"Exchange order field {key!r} is not finite")
        return number

    @staticmethod
    def _cancel_is_filled(
        *,
        status: str,
        filled: float | None,
        amount: float | None,
        remaining: float | None,
    ) -> bool:
        """Return whether final cancel reconciliation proves the order filled."""
        if status in {"closed", "filled"}:
            return True
        if filled is not None and amount is not None and filled >= amount > 0:
            return True
        return (
            filled is not None
            and filled > 0
            and remaining is not None
            and remaining <= 0
        )

    @staticmethod
    def _cancel_quantities_are_consistent(
        *,
        filled: float | None,
        remaining: float | None,
        submitted_amount: float | None,
        reported_amount: float | None,
        precision: int | None,
    ) -> bool:
        """Validate non-negative canceled quantities against the known total."""
        if (
            filled is None
            or remaining is None
            or submitted_amount is None
            or submitted_amount <= 0
        ):
            return False
        if filled < 0 or remaining < 0:
            return False

        precision_digits = max(8, min(precision or 8, 12))
        absolute_tolerance = 10 ** (-precision_digits)
        if reported_amount is not None and not math.isclose(
            reported_amount,
            submitted_amount,
            rel_tol=1e-9,
            abs_tol=absolute_tolerance,
        ):
            return False
        return math.isclose(
            filled + remaining,
            submitted_amount,
            rel_tol=1e-9,
            abs_tol=absolute_tolerance,
        )
