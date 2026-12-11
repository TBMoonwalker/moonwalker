"""Shared manual-order service: validation, badge source, receipts.

Both trading modes place operator-initiated real orders through this
service. It owns order-type validation, the three-state environment badge
(design D7), mutation-result mapping from durable placement state, and
receipt assembly from exchange fill evidence — never inferred fills.
Mode adapters (DCA, accumulation) own the accounting attribution and the
guard sets; the exchange submission primitives stay with each adapter.
"""

from __future__ import annotations

import math
from typing import Any

from service.order_mutation_result import (
    OrderMutationResult,
    OrderMutationStatus,
)
from service.placement_intents import PlacementIntentState

MANUAL_ORDER_TYPE_MARKET = "market"
MANUAL_ORDER_TYPE_LIMIT = "limit"
MANUAL_ORDER_TYPES = (MANUAL_ORDER_TYPE_MARKET, MANUAL_ORDER_TYPE_LIMIT)

# Receipt lifecycle states understood by the frontend receipt component.
RECEIPT_STATE_ARMED = "armed"
RECEIPT_STATE_AWAITING = "awaiting_reconciliation"
RECEIPT_STATE_FILLED = "filled"
RECEIPT_STATE_FAILED = "failed"

# Environment badge states (design D7): dry_run enables CCXT demo trading,
# so orders reach the demo exchange — the badge must say DEMO, not read-only.
ENVIRONMENT_LIVE = "live"
ENVIRONMENT_SANDBOX = "sandbox"
ENVIRONMENT_DEMO = "demo"


class ManualOrderRequestError(ValueError):
    """Raised when a manual-order request fails shared validation."""


def parse_manual_order_type(raw: Any) -> str:
    """Normalize and validate the requested manual order type.

    Args:
        raw: Client-supplied order type ("market" or "limit").

    Returns:
        The normalized order type.

    Raises:
        ManualOrderRequestError: When the type is missing or unknown.
    """
    order_type = str(raw or "").strip().lower()
    if not order_type:
        return MANUAL_ORDER_TYPE_MARKET
    if order_type not in MANUAL_ORDER_TYPES:
        raise ManualOrderRequestError("Manual order type must be 'market' or 'limit'.")
    return order_type


def validate_manual_order_request(
    *,
    ordersize: Any,
    order_type: str,
    limit_price: Any = None,
) -> tuple[float, float | None]:
    """Validate one manual-order request shared by both modes.

    Args:
        ordersize: Requested spend in quote currency.
        order_type: Normalized order type from parse_manual_order_type.
        limit_price: Limit price, required when order_type is "limit".

    Returns:
        The validated (quote amount, limit price) pair; the price is None
        for market orders.

    Raises:
        ManualOrderRequestError: When amounts are non-positive, non-finite,
            or a limit order is missing its price.
    """
    try:
        quote = float(ordersize)
    except (TypeError, ValueError) as exc:
        raise ManualOrderRequestError("Manual order spend must be a number.") from exc
    if not math.isfinite(quote) or quote <= 0:
        raise ManualOrderRequestError("Manual order spend must be greater than zero.")

    if order_type != MANUAL_ORDER_TYPE_LIMIT:
        return quote, None

    if limit_price is None or str(limit_price).strip() == "":
        raise ManualOrderRequestError("A limit manual order requires a limit price.")
    try:
        price = float(limit_price)
    except (TypeError, ValueError) as exc:
        raise ManualOrderRequestError(
            "Manual order limit price must be a number."
        ) from exc
    if not math.isfinite(price) or price <= 0:
        raise ManualOrderRequestError(
            "Manual order limit price must be greater than zero."
        )
    return quote, price


def resolve_environment_badge(config: dict[str, Any]) -> str:
    """Return the three-state venue badge for dialog and receipt.

    Verified mapping (design D7, exchange_client_manager.py): ``dry_run``
    enables CCXT demo trading so orders reach the demo exchange (DEMO);
    ``sandbox`` without dry_run routes to the exchange sandbox (SANDBOX);
    otherwise orders go to the live venue (LIVE).

    Args:
        config: Runtime configuration snapshot.

    Returns:
        One of "live", "sandbox", "demo".
    """
    if bool(config.get("dry_run", True)):
        return ENVIRONMENT_DEMO
    if bool(config.get("sandbox", False)):
        return ENVIRONMENT_SANDBOX
    return ENVIRONMENT_LIVE


def evaluate_manual_order_deny_gate(
    *,
    symbol: str,
    config: dict[str, Any],
) -> tuple[bool, str | None]:
    """Enforce the per-symbol pair denylist for manual orders (review R3-1).

    Manual buys in both modes and both order types pass the shared deny
    gate here, independent of the signal-plugin layer that normally
    enforces ``pair_denylist``.

    Args:
        symbol: Trading pair symbol (e.g., "BTC/USDT").
        config: Runtime configuration snapshot.

    Returns:
        A (blocked, reason_code) pair; blocked is False when allowed.
    """
    from service.config import parse_denylist_tokens
    from service.filter import Filter

    deny_list = parse_denylist_tokens(config.get("pair_denylist"))
    if not deny_list:
        return False, None
    candidates = {str(symbol or "").strip().upper()}
    base = str(symbol or "").split("/")[0].strip().upper()
    if base:
        candidates.add(base)
    filter_service = Filter()
    for candidate in candidates:
        if filter_service.is_on_deny_list(candidate, deny_list):
            return True, "pair_denied"
    return False, None


def map_placement_state_to_mutation(
    *,
    operation_id: str,
    symbol: str,
    action: str,
    intent: Any,
    preexisting: bool,
) -> OrderMutationResult:
    """Map one durable placement intent onto the typed mutation contract.

    Args:
        operation_id: Durable operation identity.
        symbol: Trading pair symbol.
        action: Mutation action label ("manual_buy" or "manual_limit_cancel").
        intent: Placement intent row (or None when nothing was claimed).
        preexisting: Whether the operation already existed before this call.

    Returns:
        The typed mutation result for API clients.
    """
    state = str(getattr(intent, "state", "") or "") if intent is not None else ""
    exchange_order_id = (
        str(getattr(intent, "exchange_order_id", "") or "") if intent else ""
    ) or None
    client_order_id = (
        str(getattr(intent, "client_order_id", "") or "") if intent else ""
    ) or None
    reason_code = str(getattr(intent, "reason_code", "") or "") if intent else ""

    if state == PlacementIntentState.COMPLETED.value:
        status = (
            OrderMutationStatus.DEDUPLICATED
            if preexisting
            else OrderMutationStatus.APPLIED
        )
        message = (
            "This operation was already completed; no duplicate order was sent."
            if preexisting
            else "The manual order completed."
        )
        return OrderMutationResult(
            operation_id=operation_id,
            symbol=symbol,
            action=action,
            status=status,
            reason_code="duplicate_operation" if preexisting else "mutation_applied",
            user_message=message,
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
    if state == PlacementIntentState.REJECTED.value:
        return OrderMutationResult(
            operation_id=operation_id,
            symbol=symbol,
            action=action,
            status=OrderMutationStatus.REJECTED,
            reason_code=reason_code or "manual_order_rejected",
            user_message="The exchange rejected the manual order.",
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
    if state == PlacementIntentState.QUARANTINED.value:
        return OrderMutationResult(
            operation_id=operation_id,
            symbol=symbol,
            action=action,
            status=OrderMutationStatus.QUARANTINED,
            reason_code=reason_code or "manual_order_quarantined",
            user_message=(
                "The manual order needs repair. Check order status; do not resend."
            ),
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
    if (
        state
        in {
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.RECONCILING.value,
            PlacementIntentState.INDETERMINATE.value,
        }
        and not preexisting
    ):
        # An armed manual limit is intentionally non-terminal while it rests
        # on the exchange; other unknown outcomes await reconciliation.
        return OrderMutationResult(
            operation_id=operation_id,
            symbol=symbol,
            action=action,
            status=OrderMutationStatus.INDETERMINATE,
            reason_code=reason_code or "outcome_unknown",
            user_message=(
                "The exchange outcome is not yet known. Do not resend; "
                "Moonwalker is monitoring the order."
            ),
            exchange_order_id=exchange_order_id,
            client_order_id=client_order_id,
        )
    return OrderMutationResult(
        operation_id=operation_id,
        symbol=symbol,
        action=action,
        status=OrderMutationStatus.INDETERMINATE,
        reason_code=reason_code or "outcome_unknown",
        user_message=(
            "The exchange outcome is not yet known. Do not resend; "
            "reconciliation is required."
        ),
        exchange_order_id=exchange_order_id,
        client_order_id=client_order_id,
    )


def build_manual_order_receipt(
    *,
    symbol: str,
    operation_id: str,
    order_type: str,
    requested_quote: float,
    environment: str,
    exchange_order_id: str | None = None,
    state: str = RECEIPT_STATE_AWAITING,
    filled_amount: float | None = None,
    average_price: float | None = None,
    executed_cost: float | None = None,
    fee: float | None = None,
    requested_amount: float | None = None,
    limit_price: float | None = None,
) -> dict[str, Any]:
    """Assemble the receipt payload for a manual order.

    Only evidence-backed figures are included: an absent value renders as
    unknown in the UI rather than an invented number.

    Args:
        symbol: Trading pair symbol.
        operation_id: Durable operation identity.
        order_type: "market" or "limit".
        requested_quote: Requested spend in quote currency.
        environment: Badge state from resolve_environment_badge.
        exchange_order_id: Exchange order identity when known.
        state: Receipt lifecycle state.
        filled_amount: Filled base quantity from fill evidence.
        average_price: Average fill price from fill evidence.
        executed_cost: Executed quote cost from fill evidence.
        fee: Exchange fee from fill evidence.
        requested_amount: Requested base quantity (limit orders).
        limit_price: Limit price (limit orders).

    Returns:
        JSON-compatible receipt payload.
    """
    return {
        "symbol": symbol,
        "operation_id": operation_id,
        "order_type": order_type,
        "environment": environment,
        "state": state,
        "requested_quote": float(requested_quote),
        "requested_amount": (
            float(requested_amount) if requested_amount is not None else None
        ),
        "limit_price": float(limit_price) if limit_price is not None else None,
        "exchange_order_id": exchange_order_id,
        "filled_amount": (float(filled_amount) if filled_amount is not None else None),
        "average_price": (float(average_price) if average_price is not None else None),
        "executed_cost": (float(executed_cost) if executed_cost is not None else None),
        "fee": float(fee) if fee is not None else None,
    }


def receipt_from_exchange_order(
    *,
    symbol: str,
    operation_id: str,
    order_type: str,
    requested_quote: float,
    environment: str,
    exchange_status: dict[str, Any],
) -> dict[str, Any]:
    """Build a receipt from one exchange order lookup (fill evidence).

    Args:
        symbol: Trading pair symbol.
        operation_id: Durable operation identity.
        order_type: "market" or "limit".
        requested_quote: Requested spend in quote currency.
        environment: Badge state.
        exchange_status: Raw CCXT order status from fetch_order.

    Returns:
        The receipt payload with only exchange-supplied figures.
    """
    status = str(exchange_status.get("status") or "").lower()
    filled = exchange_status.get("filled")
    amount = exchange_status.get("amount")
    state = RECEIPT_STATE_AWAITING
    if status in {"closed", "filled"}:
        state = RECEIPT_STATE_FILLED
    elif status in {"canceled", "cancelled", "rejected", "expired"}:
        state = RECEIPT_STATE_FAILED
    elif filled is not None and amount is not None:
        try:
            if float(filled) > 0 and float(filled) < float(amount):
                state = RECEIPT_STATE_ARMED
        except (TypeError, ValueError):
            pass
    fee_payload = exchange_status.get("fee") or {}
    fee_value = None
    if isinstance(fee_payload, dict):
        raw_fee = fee_payload.get("cost")
        if raw_fee is not None:
            try:
                fee_value = float(raw_fee)
            except (TypeError, ValueError):
                fee_value = None
    return build_manual_order_receipt(
        symbol=symbol,
        operation_id=operation_id,
        order_type=order_type,
        requested_quote=requested_quote,
        environment=environment,
        exchange_order_id=str(exchange_status.get("id") or "") or None,
        state=state,
        filled_amount=_finite_or_none(exchange_status.get("filled")),
        average_price=_finite_or_none(exchange_status.get("average")),
        executed_cost=_finite_or_none(exchange_status.get("cost")),
        fee=fee_value,
        requested_amount=_finite_or_none(amount),
        limit_price=_finite_or_none(
            exchange_status.get("price") or exchange_status.get("limit_price")
        ),
    )


def _finite_or_none(value: Any) -> float | None:
    """Return a finite float for exchange evidence, else None."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
