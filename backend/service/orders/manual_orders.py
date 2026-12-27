"""Shared manual-order service for operator-initiated order paths.

Owns the manual-order hardening shared by lifecycle adapters: manual
order-type validation, the per-symbol deny gate with a targeted fresh
denylist read under the caller's symbol lock, the venue (demo/live)
re-check against a state-aware config snapshot, operation-id retry
request comparison, and receipt assembly from durable placement/fill
evidence. The DCA execution adapter lives in service/dca/order_lifecycle.py.
"""

from __future__ import annotations

import math
from typing import Any

import helper
from service.config import Config, parse_denylist_tokens, to_base_token
from service.orders.contracts.order_requests import normalize_order_symbol
from service.orders.placement.intents import (
    PlacementIntentState,
    deserialize_placement_payload,
)
from service.signals import Filter

logging = helper.LoggerFactory.get_logger("logs/orders.log", "orders")

# The frozen t2 marking contract: a real manual buy payload carries the
# top-level ``manual_order_type`` marker with the exchange order type.
MANUAL_ORDER_TYPE_MARKET = "market"
MANUAL_ORDER_TYPE_LIMIT = "limit"

_shared_filter = Filter()


def resolve_manual_order_type(raw_type: Any) -> str | None:
    """Return the normalized manual order type, or None when unsupported.

    An absent type keeps the historical market behavior. ``market`` places
    the market buy; ``limit`` arms a resting manual limit buy whose price
    must conform to exchange precision before submission.

    Args:
        raw_type: Raw order-type value from a request (query parameter or body).

    Returns:
        The normalized order type, or None when the type is unsupported.
    """
    normalized = str(raw_type or "").strip().lower()
    if not normalized or normalized == MANUAL_ORDER_TYPE_MARKET:
        return MANUAL_ORDER_TYPE_MARKET
    if normalized == MANUAL_ORDER_TYPE_LIMIT:
        return MANUAL_ORDER_TYPE_LIMIT
    return None


def _venue_key(config: dict[str, Any]) -> tuple[bool, str]:
    """Return the venue-selection fields that must not drift mid-request."""
    return (
        bool(config.get("dry_run", True)),
        str(config.get("exchange") or "").strip().lower(),
    )


async def manual_buy_admission_blocked(
    *,
    symbol: str,
    receipt_config: dict[str, Any],
) -> str | None:
    """Return a reason code when a manual buy must not be submitted.

    The caller holds the symbol lifecycle lock. The denylist check is a
    targeted FRESH read of the live config store (never the request-time
    frozen snapshot), so a deny landing while the buy waits for the symbol
    lock is seen. The venue re-check compares a state-aware config snapshot
    (``Config.snapshot_with_revision``) against the receipt-time venue, so
    an in-place dry_run/venue flip between request receipt and submission
    refuses the order with zero exchange effects. Both checks fail closed
    when the config state cannot be read.

    Args:
        symbol: Normalized trading pair of the manual buy.
        receipt_config: The receipt-time config snapshot bound to the request.

    Returns:
        None when admission may proceed; otherwise the rejection reason code.
    """
    try:
        config_service = await Config.instance()
        snapshot, _revision = await config_service.snapshot_with_revision()
    except Exception:  # noqa: BLE001 - fail closed on unreadable config state diff-guard-ok: intentional fail-closed catch on config state
        logging.warning(
            "Manual buy admission for %s failed closed: config state unreadable.",
            symbol,
            exc_info=True,
        )
        return "config_state_unavailable"
    if _venue_key(snapshot) != _venue_key(receipt_config):
        logging.warning(
            "Refusing manual buy for %s: the venue environment changed "
            "between request receipt and submission.",
            symbol,
        )
        return "venue_environment_mismatch"
    try:
        denylist_tokens = parse_denylist_tokens(config_service.get("pair_denylist"))
    except Exception:  # noqa: BLE001 - fail closed on unreadable denylist state diff-guard-ok: intentional fail-closed catch on denylist state
        logging.warning(
            "Manual buy admission for %s failed closed: denylist unreadable.",
            symbol,
            exc_info=True,
        )
        return "config_state_unavailable"
    base_token = to_base_token(symbol)
    if base_token and _shared_filter.is_on_deny_list(base_token, denylist_tokens):
        logging.warning("Refusing manual buy for %s: the pair is denylisted.", symbol)
        return "pair_denylisted"
    return None


def retry_request_matches_intent(
    *,
    intent: Any,
    symbol: str,
    ordersize: Any,
) -> bool:
    """Compare a retry request against the recorded placement request.

    Only the stable economic request identity (symbol and order size) is
    compared: derived fields (safety-order count, SO percentage) drift
    legitimately between the original request and a resubmission of the
    same intent. A recorded request that carries no comparable identity
    is treated as matching so legacy rows keep replaying their durable
    result; a recorded request whose identity cannot be parsed is a
    mismatch and must never read as a silent dedup.

    Args:
        intent: The durable placement intent recorded for the operation id.
        symbol: Normalized symbol of the retry request.
        ordersize: Requested order size of the retry request.

    Returns:
        True when the retry request matches the recorded request identity.
    """
    recorded = deserialize_placement_payload(getattr(intent, "request_json", None))
    if not recorded:
        return True
    try:
        recorded_symbol = normalize_order_symbol(str(recorded.get("symbol") or ""))
        recorded_ordersize = float(recorded.get("ordersize"))
        retry_ordersize = float(ordersize)
    except (TypeError, ValueError):
        return False
    return recorded_symbol == symbol and math.isclose(
        recorded_ordersize, retry_ordersize, rel_tol=1e-9, abs_tol=1e-9
    )


def replay_matches_recorded_order_type(
    *, recorded: dict[str, Any], requested_type: str
) -> bool:
    """Return whether a recorded request may replay a request of one order type.

    One operation id never crosses order types: a market request over a
    recorded manual LIMIT placement (or the mirror limit request over a
    recorded manual MARKET placement) is a payload mismatch, never a silent
    dedup against the other order's durable result. The t2 marking contract
    persists ``manual_order_type`` on manual buy requests; records without
    the marker are legacy and stay type-agnostic so their replay stays
    valid.
    """
    recorded_type = str(recorded.get("manual_order_type") or "").strip().lower()
    if recorded_type not in (MANUAL_ORDER_TYPE_MARKET, MANUAL_ORDER_TYPE_LIMIT):
        return True
    return recorded_type == requested_type


# The mismatch code splits by the recorded placement's resolution. Only a
# definitively resolved record releases the client's retry id: COMPLETED
# (the order filled/closed) and REJECTED (the exchange refused it) leave no
# unresolved exchange effect. QUARANTINED/RESTORED_QUARANTINED are terminal
# in the state machine but the placement is NOT resolved — their exchange
# order's fate is unknown — so they must never release the id. This set is
# deliberately NOT TERMINAL_PLACEMENT_STATES.
_RESOLVED_MISMATCH_STATES = frozenset(
    {
        PlacementIntentState.COMPLETED.value,
        PlacementIntentState.REJECTED.value,
    }
)


def recorded_placement_is_resolved(intent: Any) -> bool:
    """Return whether a recorded placement is definitively resolved.

    A payload mismatch under a retained operation id may release the client's
    retry id only when the recorded placement is definitively resolved (the
    exchange order completed or was rejected), so a fresh order can proceed.
    An unresolved record (accepted, quarantined, reconciling, ...) keeps the
    retention mismatch code: its exchange effect is still unknown and a fresh
    order could race it.

    Args:
        intent: The durable placement intent recorded for the operation id.

    Returns:
        True when the recorded placement is definitively resolved.
    """
    return str(getattr(intent, "state", "") or "") in _RESOLVED_MISMATCH_STATES


def _evidence_executed_cost(
    evidence: dict[str, Any],
    filled_quantity: float,
    average_price: float,
) -> float | None:
    """Return the evidence-derived executed cost for one receipt figure.

    The exchange evidence's ``cost`` wins when it is present and numeric;
    otherwise the cost is the evidence-only arithmetic
    ``filled_quantity x average_price``. The requested order amount is
    never consulted, so a request-derived figure can never leak in.
    """
    raw_cost = evidence.get("cost")
    if raw_cost is not None:
        try:
            return float(raw_cost)
        except (TypeError, ValueError):
            pass
    return filled_quantity * average_price


def assemble_manual_buy_receipt(intent: Any) -> dict[str, Any] | None:
    """Assemble receipt figures from durable placement/fill evidence.

    The figures come from the persisted fill evidence, never from the
    requested order amount: the intended spend reports what the request
    planned, while the filled quantity, average price, fee, exchange order
    id, and executed cost report what the exchange actually returned. The
    executed cost derives from the exchange evidence (its ``cost``, or the
    evidence-only arithmetic filled_quantity x average_price).
    Requested-amount derived fill figures are never synthesized here.

    Args:
        intent: The durable placement intent carrying the fill evidence.

    Returns:
        The receipt payload, or None when the intent holds no fill evidence.
    """
    evidence = deserialize_placement_payload(getattr(intent, "result_json", None))
    amount = evidence.get("amount")
    price = evidence.get("price")
    if amount is None or price is None:
        return None
    try:
        intended_spend = float(evidence.get("ordersize") or 0.0)
        filled_quantity = float(amount)
        average_price = float(price)
        fee = float(evidence.get("fees") or 0.0)
        executed_cost = _evidence_executed_cost(
            evidence, filled_quantity, average_price
        )
    except (TypeError, ValueError):
        return None
    exchange_order_id = evidence.get("orderid")
    if exchange_order_id is None:
        exchange_order_id = evidence.get("id")
    return {
        "intended_spend": intended_spend,
        "filled_quantity": filled_quantity,
        "average_price": average_price,
        "fee": fee,
        "executed_cost": executed_cost,
        "exchange_order_id": (
            str(exchange_order_id) if exchange_order_id is not None else None
        ),
    }
