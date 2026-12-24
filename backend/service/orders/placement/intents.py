"""Durable state and portability rules for exchange placement intents."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4

import helper
import model
from service.database import run_sqlite_write_with_retry
from service.orders.exchange.capabilities import (
    build_client_order_id,
    exchange_execution_scope,
)
from tortoise.exceptions import BaseORMException, ConfigurationError, IntegrityError

logging = helper.LoggerFactory.get_logger("logs/orders.log", "orders")


class PlacementIntentState(StrEnum):
    """Durable states for every exchange-side placement or cancellation."""

    PREPARED = "prepared"
    SUBMITTING = "submitting"
    REJECTED = "rejected"
    INDETERMINATE = "indeterminate"
    RECONCILING = "reconciling"
    ACCEPTED = "accepted"
    FILLED = "filled"
    PERSISTED = "persisted"
    COMPLETED = "completed"
    QUARANTINED = "quarantined"
    RESTORED_QUARANTINED = "restored_quarantined"


class PlacementAction(StrEnum):
    """Exchange effects that require durable identity and reconciliation."""

    BUY = "buy"
    SELL = "sell"
    LIMIT_SELL = "limit_sell"
    CANCEL = "cancel"


@dataclass(frozen=True)
class QuarantineResolution:
    """Bind one verified repair to the unchanged durable placement identity."""

    operation_id: str
    request_json: str
    symbol: str
    action: str
    exchange_name: str
    exchange_order_id: str | None
    expected_exchange_order_id: str | None
    client_order_id: str | None
    deal_id: str | None
    base_buy: bool
    execution_scope: str
    config_provider: Callable[[], dict[str, Any]]
    reason_code: str
    result: dict[str, Any]


@dataclass(frozen=True)
class RecoveryTarget:
    """Bind a startup recovery to its durable placement and owning deal."""

    operation_id: str
    request_json: str
    symbol: str
    action: str
    deal_id: str | None
    exchange_order_id: str | None
    client_order_id: str | None
    base_buy: bool


TERMINAL_PLACEMENT_STATES = frozenset(
    {
        PlacementIntentState.REJECTED.value,
        PlacementIntentState.COMPLETED.value,
        PlacementIntentState.QUARANTINED.value,
        PlacementIntentState.RESTORED_QUARANTINED.value,
    }
)
NONTERMINAL_PLACEMENT_STATES = frozenset(
    state.value
    for state in PlacementIntentState
    if state.value not in TERMINAL_PLACEMENT_STATES
)
EXPOSURE_PLACEMENT_ACTIONS = frozenset(
    {
        PlacementAction.BUY.value,
        PlacementAction.SELL.value,
        PlacementAction.LIMIT_SELL.value,
    }
)

# Re-review P0: a quarantined manual-limit BUY row keeps blocking competing
# placements until repair/dismiss resolves it. Pre-quarantine the row was
# non-terminal and the pending query below flagged it; the quarantine
# transition must not silently drop that guard while the venue order is
# unresolved. QUARANTINED_STATES lives in placement_repair, which imports
# this module — the set is deliberately duplicated here, not imported.
_QUARANTINED_MANUAL_LIMIT_STATES = frozenset(
    {
        PlacementIntentState.QUARANTINED.value,
        PlacementIntentState.RESTORED_QUARANTINED.value,
    }
)

_VALID_TRANSITIONS: dict[str, frozenset[str]] = {
    PlacementIntentState.PREPARED.value: frozenset(
        {
            PlacementIntentState.SUBMITTING.value,
            PlacementIntentState.REJECTED.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
    PlacementIntentState.SUBMITTING.value: frozenset(
        {
            PlacementIntentState.REJECTED.value,
            PlacementIntentState.INDETERMINATE.value,
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.FILLED.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
    PlacementIntentState.INDETERMINATE.value: frozenset(
        {
            PlacementIntentState.RECONCILING.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
    PlacementIntentState.RECONCILING.value: frozenset(
        {
            PlacementIntentState.REJECTED.value,
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.FILLED.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
    PlacementIntentState.ACCEPTED.value: frozenset(
        {
            PlacementIntentState.RECONCILING.value,
            PlacementIntentState.FILLED.value,
            PlacementIntentState.PERSISTED.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
    PlacementIntentState.FILLED.value: frozenset(
        {
            PlacementIntentState.PERSISTED.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
    PlacementIntentState.PERSISTED.value: frozenset(
        {
            PlacementIntentState.COMPLETED.value,
            PlacementIntentState.QUARANTINED.value,
        }
    ),
}

BUY_RECOVERY_CONTEXT_KEYS = frozenset(
    {
        "so_percentage",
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
    }
)

_SAFE_REQUEST_KEYS = BUY_RECOVERY_CONTEXT_KEYS | frozenset(
    {
        "symbol",
        "side",
        "ordertype",
        # The t2 manual-order marking contract (market|limit): startup
        # recovery replays this durable request to book a recovered fill,
        # and the booking path resolves the ledger role from this marker;
        # exchange lookup evidence cannot carry it. Only manual buy
        # submissions set it; engine and accumulation requests never do.
        "manual_order_type",
        "ordersize",
        "amount",
        "total_amount",
        "requested_total_amount",
        "total_cost",
        "actual_pnl",
        "maximum_buy_price",
        "limit_price",
        "current_price",
        "baseorder",
        "safetyorder",
        "order_count",
        "deal_id",
        "sell_reason",
        "type_sell",
        "direction",
        "botname",
        "metadata_json",
        "source_operation_id",
        "accumulation_operation_id",
        "accumulation_action",
        "_execution_scope",
    }
)

_PLACEMENT_IDENTITY_KEYS = frozenset(
    {
        "symbol",
        "side",
        "ordertype",
        "ordersize",
        "amount",
        "total_amount",
        "requested_total_amount",
        "maximum_buy_price",
        "limit_price",
        "baseorder",
        "safetyorder",
        "order_count",
        "deal_id",
        "sell_reason",
        "type_sell",
        "direction",
        "source_operation_id",
        "accumulation_operation_id",
        "accumulation_action",
    }
)


@dataclass(frozen=True)
class PlacementPreparation:
    """Result of preparing or deduplicating one durable operation."""

    intent: Any | None
    operation_id: str | None
    client_order_id: str | None
    blocked_by_conflict: bool = False


def is_exchange_placement_enabled(config: dict[str, Any]) -> bool:
    """Demo and live clients both cause real external exchange effects."""
    return bool(str(config.get("exchange") or "").strip())


def placement_scope_matches(intent: Any, config: dict[str, Any]) -> bool:
    """Reject unproven legacy scope or a different configured client before I/O."""
    request = deserialize_placement_payload(intent.request_json)
    scope = request.get("_execution_scope")
    return isinstance(scope, str) and scope == exchange_execution_scope(config)


def has_execution_scope(intent: Any) -> bool:
    """Return whether a persisted intent carries a verified account scope."""
    return isinstance(
        deserialize_placement_payload(intent.request_json).get("_execution_scope"),
        str,
    )


def ensure_operation_id(
    order: dict[str, Any],
    action: PlacementAction | str,
) -> str:
    """Attach and return a durable operation identity for one effect."""
    existing = str(order.get("operation_id") or "").strip()
    if existing:
        return existing
    operation_id = f"{str(action)}-{uuid4().hex}"
    order["operation_id"] = operation_id
    return operation_id


def build_derived_operation_id(
    action: PlacementAction | str,
    *identity_parts: Any,
) -> str:
    """Build a stable operation id for an effect tied to durable identities."""
    identity = ":".join(str(part or "").strip() for part in identity_parts)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:48]
    return f"{str(action)}-{digest}"


def _safe_request_payload(order: dict[str, Any]) -> dict[str, Any]:
    """Return the allow-listed, JSON-safe portion of an exchange request."""
    payload: dict[str, Any] = {}
    for key in _SAFE_REQUEST_KEYS:
        if key not in order:
            continue
        value = order[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            payload[key] = value
    return payload


def serialize_placement_payload(payload: Any) -> str:
    """Serialize exchange evidence without allowing non-JSON runtime objects."""
    return json.dumps(payload, default=str, sort_keys=True, separators=(",", ":"))


def deserialize_placement_payload(raw_value: Any) -> dict[str, Any]:
    """Return one persisted request/result payload as a mapping."""
    if not isinstance(raw_value, str) or not raw_value.strip():
        return {}
    try:
        payload = json.loads(raw_value)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


@dataclass(frozen=True)
class ManualLimitGuardEvidence:
    """The single evidence determination every manual-limit guard path consults.

    Re-review round-9 P2 consolidation: T15/T18/T22's pointwise inline
    derivations are replaced by this one predicate — every path that can
    release/retry/quarantine/settle a marked row consults it, so the
    marking and the acknowledgment evidence can never diverge between
    paths.
    """

    marked: bool
    """True when the row carries the t2 manual-limit marking: the
    buy/buy/limit shape + manual_order_type='limit' in the recorded
    request (the round-4 P1 scoping — only manual submissions set it)."""

    acknowledged: bool
    """True when the journal holds durable acknowledgment evidence — the
    exchange order id recorded at the acknowledgment transition."""


def manual_limit_guard_evidence(intent: Any) -> ManualLimitGuardEvidence:
    """Determine one placement row's guard evidence (marking + acknowledgment)."""
    recorded_request = deserialize_placement_payload(intent.request_json)
    marked = (
        str(intent.action) == PlacementAction.BUY.value
        and str(intent.side) == "buy"
        and str(intent.order_type) == "limit"
        and str(recorded_request.get("manual_order_type") or "").strip().lower()
        == "limit"
    )
    return ManualLimitGuardEvidence(
        marked=marked,
        acknowledged=bool(intent.exchange_order_id),
    )


# TP and ordinary limit sells share the ``limit_sell``/sell/limit
# shape, so the recorded request distinguishes them. Pre-arm
# (``dca/order_lifecycle.py::_arm_tp_limit_order``) records
# ``sell_reason="take_profit_prearm"`` with a positive ``limit_price``;
# the ordinary path records ``take_profit`` only when a limit price
# was set, otherwise ``stop_loss``, ``trailing_take_profit``,
# ``autopilot_timeout``, or ``manual_sell``. ``trailing_take_profit``
# is TP by reason alone; signal exits persist ``sell_reason=None``
# and are ambiguous. ``type_sell="order_sell"`` is not discriminating.
# Unprovable ordinary evidence fails closed.
_TP_SELL_REASONS_WITHOUT_PRICE = frozenset(
    {"take_profit_prearm", "trailing_take_profit", "tp"}
)
_TP_SELL_REASONS_REQUIRING_PRICE = frozenset({"take_profit"})
_NON_TP_SELL_REASONS = frozenset(
    {"stop_loss", "autopilot_timeout", "manual_sell", "sl"}
)


@dataclass(frozen=True)
class TpLimitSellGuardEvidence:
    """The single evidence determination every TP limit-sell guard consults.

    Startup reconciliation and operator repair both consult this predicate
    on a typed ``NOT_FOUND`` lookup, so the TP/ordinary distinction and
    the acknowledgment evidence can never diverge between paths (the
    ``manual_limit_guard_evidence`` consolidation pattern).
    """

    is_tp: bool
    """True when the recorded request proves a take-profit limit sell:
    ``take_profit_prearm`` or ``trailing_take_profit`` (reason alone is
    unique to a TP exit), ``take_profit`` with a positive finite
    ``limit_price`` (the engine limit-sell shape), or the pre-mapped
    ``tp`` alias."""

    acknowledged: bool
    """True when the journal holds durable acknowledgment evidence — the
    exchange order id recorded at the acknowledgment transition, or a
    row recorded as ``local_finalization_pending`` (the exchange
    accepted the submission but returned no order id, so the client
    order id is the durable acceptance evidence). The state check
    covers ACCEPTED and RECONCILING: ``mark_reconciling`` persists
    RECONCILING (preserving the reason code) before the lookup, so a
    restart in between must still see the acknowledgment."""

    ambiguous: bool
    """True when the row has the limit-sell shape but its recorded
    ``sell_reason`` evidence can neither prove a TP sell nor prove an
    ordinary (non-TP) sell. Ambiguous acknowledged rows fail closed."""


def _positive_finite_number(value: Any) -> bool:
    """Return whether a recorded request value is a positive finite number."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(parsed) and parsed > 0


def tp_limit_sell_guard_evidence(intent: Any) -> TpLimitSellGuardEvidence:
    """Determine one placement row's TP limit-sell guard evidence.

    Only ``limit_sell``/sell/limit rows can be TP evidence; every other
    shape is neither TP nor ambiguous. A never-acknowledged row reports
    ``acknowledged=False`` so startup can still release it on a definitive
    miss, while an acknowledged TP or ambiguous row must stay quarantined
    because the order may still be live.
    """
    shape_matches = (
        str(intent.action) == PlacementAction.LIMIT_SELL.value
        and str(intent.side) == "sell"
        and str(intent.order_type) == "limit"
    )
    # An exchange order id is acknowledgment evidence, and so is a
    # row the workflow recorded as local_finalization_pending: the
    # exchange accepted the submission but returned no id, and the
    # client order id is the durable acceptance evidence. Both
    # ACCEPTED and RECONCILING count: mark_reconciling persists
    # RECONCILING (preserving the reason code) before the lookup, so
    # an interrupted startup must not lose the acknowledgment.
    # Genuinely unacknowledged rows (e.g. SUBMITTING) carry neither.
    acknowledged = bool(str(intent.exchange_order_id or "").strip()) or (
        str(getattr(intent, "state", "") or "")
        in {
            PlacementIntentState.ACCEPTED.value,
            PlacementIntentState.RECONCILING.value,
        }
        and str(getattr(intent, "reason_code", "") or "")
        == "local_finalization_pending"
    )
    if not shape_matches:
        return TpLimitSellGuardEvidence(
            is_tp=False, acknowledged=acknowledged, ambiguous=False
        )
    recorded_request = deserialize_placement_payload(intent.request_json)
    raw_reason = recorded_request.get("sell_reason")
    sell_reason = raw_reason.strip().lower() if isinstance(raw_reason, str) else ""
    has_price = _positive_finite_number(recorded_request.get("limit_price"))
    is_tp = sell_reason in _TP_SELL_REASONS_WITHOUT_PRICE or (
        sell_reason in _TP_SELL_REASONS_REQUIRING_PRICE and has_price
    )
    ambiguous = not is_tp and sell_reason not in _NON_TP_SELL_REASONS
    return TpLimitSellGuardEvidence(
        is_tp=is_tp, acknowledged=acknowledged, ambiguous=ambiguous
    )


def _placement_identity_payload(raw_value: Any) -> dict[str, Any]:
    """Return the stable economic identity of one persisted request."""
    payload = (
        raw_value
        if isinstance(raw_value, dict)
        else deserialize_placement_payload(raw_value)
    )
    return {
        key: payload[key] for key in sorted(_PLACEMENT_IDENTITY_KEYS) if key in payload
    }


class PlacementIntentService:
    """Persist exchange effects before submission and advance them monotonically."""

    _lock = asyncio.Lock()

    async def prepare(
        self,
        order: dict[str, Any],
        config: dict[str, Any],
        *,
        action: PlacementAction | str,
        side: str,
        order_type: str,
        requested_quote: float = 0.0,
        requested_amount: float = 0.0,
        reserved_quote: float = 0.0,
        exchange_order_id: str | None = None,
    ) -> PlacementPreparation:
        """Create the durable intent, or return the existing operation safely."""
        if not is_exchange_placement_enabled(config):
            return PlacementPreparation(
                intent=None,
                operation_id=None,
                client_order_id=None,
            )

        order["_execution_scope"] = exchange_execution_scope(config)
        operation_id = ensure_operation_id(order, action)
        client_order_id = build_client_order_id(operation_id)
        exchange_name = str(config.get("exchange") or "").strip().lower()
        symbol = str(order.get("symbol") or "").strip()
        normalized_action = str(action)
        normalized_side = str(side).strip().lower()
        normalized_order_type = str(order_type).strip().lower()
        request_json = serialize_placement_payload(_safe_request_payload(order))
        normalized_requested_quote = max(0.0, float(requested_quote or 0.0))
        normalized_requested_amount = max(0.0, float(requested_amount or 0.0))
        normalized_reserved_quote = max(0.0, float(reserved_quote or 0.0))
        deal_id = str(order.get("deal_id") or "").strip() or None
        maximum_price = (
            float(order["maximum_buy_price"])
            if float(order.get("maximum_buy_price") or 0.0) > 0
            else (
                float(order["limit_price"])
                if float(order.get("limit_price") or 0.0) > 0
                else None
            )
        )

        async with self._lock:

            async def _prepare() -> Any:
                existing = await model.PlacementIntent.get_or_none(
                    operation_id=operation_id
                )
                if existing is not None:
                    self._validate_existing(
                        existing,
                        exchange_name=exchange_name,
                        symbol=symbol,
                        action=normalized_action,
                        side=normalized_side,
                        order_type=normalized_order_type,
                        source_operation_id=(
                            str(order.get("source_operation_id") or "").strip() or None
                        ),
                        requested_quote=normalized_requested_quote,
                        requested_amount=normalized_requested_amount,
                        maximum_price=maximum_price,
                        reserved_quote=normalized_reserved_quote,
                        deal_id=deal_id,
                        request_json=request_json,
                    )
                    return existing
                conflicting_actions = (
                    sorted(EXPOSURE_PLACEMENT_ACTIONS)
                    if normalized_action in EXPOSURE_PLACEMENT_ACTIONS
                    else [normalized_action]
                )
                pending_query = model.PlacementIntent.filter(
                    exchange_name=exchange_name,
                    symbol=symbol,
                    action__in=conflicting_actions,
                    state__in=sorted(NONTERMINAL_PLACEMENT_STATES),
                )
                source_operation_id = str(
                    order.get("source_operation_id") or ""
                ).strip()
                if (
                    normalized_action == PlacementAction.SELL.value
                    and source_operation_id
                ):
                    source = await model.PlacementIntent.get_or_none(
                        operation_id=source_operation_id
                    )
                    if (
                        source is not None
                        and str(source.exchange_name) == exchange_name
                        and str(source.symbol) == symbol
                        and str(source.action) == PlacementAction.LIMIT_SELL.value
                        and str(source.state) == PlacementIntentState.FILLED.value
                    ):
                        pending_query = pending_query.exclude(
                            operation_id=source_operation_id
                        )
                pending = await pending_query.order_by("created_at").first()
                if pending is None and normalized_action in EXPOSURE_PLACEMENT_ACTIONS:
                    # A quarantined LIMIT_SELL/CANCEL for this symbol may
                    # carry an unbooked fill (e.g. failed compensation);
                    # exposure placements must wait until repair/dismiss
                    # resolves it, or the next sell could arm against
                    # stale holdings. CANCEL placements themselves are not
                    # exposure actions, so compensation is unaffected.
                    pending = (
                        await model.PlacementIntent.filter(
                            exchange_name=exchange_name,
                            symbol=symbol,
                            action__in=[
                                PlacementAction.LIMIT_SELL.value,
                                PlacementAction.CANCEL.value,
                            ],
                            state__in=sorted(_QUARANTINED_MANUAL_LIMIT_STATES),
                        )
                        .order_by("created_at")
                        .first()
                    )
                if pending is None and PlacementAction.BUY.value in conflicting_actions:
                    # Re-review P0: a quarantined manual-limit buy keeps
                    # blocking until repair/dismiss resolves it (parity
                    # with the pre-quarantine non-terminal state); only
                    # exposure actions run this check — CANCEL placements
                    # never conflicted with buy rows. Round-4 P1 scoping:
                    # price-capped automated safety buys share the
                    # buy/buy/limit shape and can quarantine at runtime;
                    # they keep the pre-existing no-block design, so only
                    # rows carrying the t2 manual-limit marking (only
                    # manual buy submissions set manual_order_type) keep
                    # the guard — engine exits stay unblocked by them.
                    candidates = (
                        await model.PlacementIntent.filter(
                            exchange_name=exchange_name,
                            symbol=symbol,
                            action=PlacementAction.BUY.value,
                            side="buy",
                            order_type="limit",
                            state__in=sorted(_QUARANTINED_MANUAL_LIMIT_STATES),
                        )
                        .order_by("created_at")
                        .all()
                    )
                    for candidate in candidates:
                        # Re-review round-9 P2: the marking check consults
                        # the consolidated predicate — no inline derivation.
                        if manual_limit_guard_evidence(candidate).marked:
                            pending = candidate
                            break
                if pending is not None:
                    return pending
                try:
                    return await model.PlacementIntent.create(
                        operation_id=operation_id,
                        source_operation_id=(
                            str(order.get("source_operation_id") or "").strip() or None
                        ),
                        client_order_id=client_order_id,
                        exchange_order_id=exchange_order_id,
                        exchange_name=exchange_name,
                        symbol=symbol,
                        action=normalized_action,
                        side=normalized_side,
                        order_type=normalized_order_type,
                        state=PlacementIntentState.PREPARED.value,
                        deal_id=deal_id,
                        requested_quote=normalized_requested_quote,
                        requested_amount=normalized_requested_amount,
                        maximum_price=maximum_price,
                        reserved_quote=normalized_reserved_quote,
                        request_json=request_json,
                    )
                except IntegrityError:
                    concurrent = await model.PlacementIntent.get(
                        operation_id=operation_id
                    )
                    self._validate_existing(
                        concurrent,
                        exchange_name=exchange_name,
                        symbol=symbol,
                        action=normalized_action,
                        side=normalized_side,
                        order_type=normalized_order_type,
                        source_operation_id=(
                            str(order.get("source_operation_id") or "").strip() or None
                        ),
                        requested_quote=normalized_requested_quote,
                        requested_amount=normalized_requested_amount,
                        maximum_price=maximum_price,
                        reserved_quote=normalized_reserved_quote,
                        deal_id=deal_id,
                        request_json=request_json,
                    )
                    return concurrent

            intent = await run_sqlite_write_with_retry(
                _prepare,
                f"preparing placement intent {operation_id}",
            )

        resolved_operation_id = str(intent.operation_id)
        resolved_client_order_id = str(
            intent.client_order_id or build_client_order_id(resolved_operation_id)
        )
        blocked_by_conflict = resolved_operation_id != operation_id
        order["operation_id"] = resolved_operation_id
        order["client_order_id"] = resolved_client_order_id
        return PlacementPreparation(
            intent=intent,
            operation_id=resolved_operation_id,
            client_order_id=resolved_client_order_id,
            blocked_by_conflict=blocked_by_conflict,
        )

    async def transition(
        self,
        operation_id: str | None,
        target: PlacementIntentState | str,
        *,
        exchange_order_id: str | None = None,
        result: dict[str, Any] | None = None,
        reason_code: str | None = None,
        error_message: str | None = None,
    ) -> Any | None:
        """Advance an intent through one validated durable transition."""
        if not operation_id:
            return None
        target_state = str(target)

        async with self._lock:

            async def _transition() -> Any:
                intent = await model.PlacementIntent.get(operation_id=operation_id)
                current_state = str(intent.state)
                if current_state == target_state:
                    return intent
                allowed = _VALID_TRANSITIONS.get(current_state, frozenset())
                if target_state not in allowed:
                    raise ValueError(
                        f"Invalid placement transition {current_state} -> "
                        f"{target_state} for {operation_id}"
                    )

                intent.state = target_state
                update_fields = ["state", "updated_at"]
                if exchange_order_id:
                    intent.exchange_order_id = str(exchange_order_id)
                    update_fields.append("exchange_order_id")
                if result is not None:
                    persisted_result = result
                    if str(intent.action) == PlacementAction.BUY.value:
                        # Lookup evidence replaces fill data, but cannot supply
                        # the local strategy context saved in an earlier ack.
                        previous = deserialize_placement_payload(intent.result_json)
                        persisted_result = {
                            **{
                                key: previous[key]
                                for key in BUY_RECOVERY_CONTEXT_KEYS
                                if key in previous
                            },
                            **result,
                        }
                    intent.result_json = serialize_placement_payload(persisted_result)
                    update_fields.append("result_json")
                if reason_code is not None:
                    intent.reason_code = str(reason_code)
                    update_fields.append("reason_code")
                if error_message is not None:
                    intent.error_message = str(error_message)
                    update_fields.append("error_message")
                now = datetime.now(timezone.utc)
                if target_state == PlacementIntentState.SUBMITTING.value:
                    intent.submitted_at = now
                    update_fields.append("submitted_at")
                if target_state in TERMINAL_PLACEMENT_STATES:
                    intent.completed_at = now
                    update_fields.append("completed_at")
                await intent.save(update_fields=update_fields)
                return intent

            return await run_sqlite_write_with_retry(
                _transition,
                f"transitioning placement intent {operation_id} to {target_state}",
            )

    async def claim_submission(self, operation_id: str | None) -> bool:
        """Atomically claim the sole right to submit a prepared operation."""
        if not operation_id:
            return True
        async with self._lock:

            async def _claim() -> bool:
                intent = await model.PlacementIntent.get(operation_id=operation_id)
                if str(intent.state) != PlacementIntentState.PREPARED.value:
                    return False
                intent.state = PlacementIntentState.SUBMITTING.value
                intent.submitted_at = datetime.now(timezone.utc)
                await intent.save(update_fields=["state", "submitted_at", "updated_at"])
                return True

            return bool(
                await run_sqlite_write_with_retry(
                    _claim,
                    f"claiming placement intent {operation_id}",
                )
            )

    async def mark_reconciling(self, operation_id: str) -> Any:
        """Increment reconciliation attempts and enter the reconciling state."""
        intent = await self.transition(
            operation_id,
            PlacementIntentState.RECONCILING,
        )
        if intent is None:
            raise ValueError("A durable operation id is required for reconciliation")
        intent.reconciliation_attempts = int(intent.reconciliation_attempts or 0) + 1
        await intent.save(update_fields=["reconciliation_attempts", "updated_at"])
        return intent

    async def release_quarantine(
        self,
        operation_id: str | None,
        target: PlacementIntentState | str,
        *,
        reason_code: str,
        error_message: str | None = None,
        exchange_order_id: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> Any:
        """Apply one explicit operator exit from quarantine to a terminal state.

        Quarantine has no other outgoing transition: restarts and startup
        reconciliation never move a quarantined row, so only this audited
        path can return the installation to trading readiness.

        Args:
            operation_id: Durable identity of the quarantined operation.
            target: Terminal disposition (completed or rejected).
            reason_code: Operator-facing reason for the disposition.
            error_message: Optional note recorded on the row.
            exchange_order_id: Optional exchange identity to attach.
            result: Optional terminal evidence payload to persist.

        Returns:
            The updated durable operation.

        Raises:
            ValueError: When the id is missing, the row is not quarantined,
                or the target is not a terminal disposition.
        """
        normalized = str(operation_id or "").strip()
        if not normalized:
            raise ValueError(
                "A durable operation id is required to release quarantine."
            )
        target_state = str(target)
        if target_state not in {
            PlacementIntentState.COMPLETED.value,
            PlacementIntentState.REJECTED.value,
        }:
            raise ValueError(
                "Quarantine release requires a terminal disposition "
                f"(completed or rejected), got {target_state}."
            )

        async with self._lock:

            async def _release() -> Any:
                intent = await model.PlacementIntent.get(operation_id=normalized)
                current_state = str(intent.state)
                if current_state not in {
                    PlacementIntentState.QUARANTINED.value,
                    PlacementIntentState.RESTORED_QUARANTINED.value,
                }:
                    raise ValueError(
                        f"Cannot release placement {normalized} from state "
                        f"{current_state}; only quarantined rows are releasable."
                    )
                intent.state = target_state
                update_fields = ["state", "updated_at"]
                if exchange_order_id:
                    intent.exchange_order_id = str(exchange_order_id)
                    update_fields.append("exchange_order_id")
                if result is not None:
                    intent.result_json = serialize_placement_payload(result)
                    update_fields.append("result_json")
                if reason_code:
                    intent.reason_code = str(reason_code)
                    update_fields.append("reason_code")
                if error_message is not None:
                    intent.error_message = str(error_message)
                    update_fields.append("error_message")
                intent.completed_at = datetime.now(timezone.utc)
                update_fields.append("completed_at")
                await intent.save(update_fields=update_fields)
                return intent

            return await run_sqlite_write_with_retry(
                _release,
                f"releasing quarantined placement intent {normalized} "
                f"to {target_state}",
            )

    @staticmethod
    async def list_nonterminal() -> list[Any]:
        """Return all operations that startup must reconcile or quarantine."""
        return await model.PlacementIntent.filter(
            state__in=sorted(NONTERMINAL_PLACEMENT_STATES)
        ).order_by("created_at")

    @staticmethod
    async def list_action_required() -> list[Any]:
        """Return quarantined operations that keep startup fail-closed."""
        return await model.PlacementIntent.filter(
            state__in=[
                PlacementIntentState.QUARANTINED.value,
                PlacementIntentState.RESTORED_QUARANTINED.value,
            ]
        ).order_by("created_at")

    @staticmethod
    async def get(operation_id: str) -> Any | None:
        """Return one durable operation by its external identity."""
        return await model.PlacementIntent.get_or_none(operation_id=operation_id)

    @staticmethod
    def _validate_existing(
        intent: Any,
        *,
        exchange_name: str,
        symbol: str,
        action: str,
        side: str,
        order_type: str,
        source_operation_id: str | None,
        requested_quote: float,
        requested_amount: float,
        maximum_price: float | None,
        reserved_quote: float,
        deal_id: str | None,
        request_json: str,
    ) -> None:
        """Reject accidental reuse of an operation identity for another effect."""
        original_scope = deserialize_placement_payload(intent.request_json).get(
            "_execution_scope"
        )
        if (
            original_scope is not None
            and original_scope
            != deserialize_placement_payload(request_json).get("_execution_scope")
        ):
            raise ValueError(
                "Placement identity belongs to another account/environment."
            )
        expected = (
            exchange_name,
            symbol,
            action,
            side,
            order_type,
            source_operation_id,
            requested_quote,
            requested_amount,
            maximum_price,
            reserved_quote,
            deal_id,
            _placement_identity_payload(request_json),
        )
        actual = (
            str(intent.exchange_name),
            str(intent.symbol),
            str(intent.action),
            str(intent.side),
            str(intent.order_type),
            (
                str(intent.source_operation_id)
                if intent.source_operation_id is not None
                else None
            ),
            float(intent.requested_quote or 0.0),
            float(intent.requested_amount or 0.0),
            float(intent.maximum_price) if intent.maximum_price is not None else None,
            float(intent.reserved_quote or 0.0),
            str(intent.deal_id) if intent.deal_id is not None else None,
            _placement_identity_payload(intent.request_json),
        )
        if actual != expected:
            raise ValueError(
                "Placement operation id was reused with a different request: "
                f"expected={actual} received={expected}"
            )


async def mark_placement_persisted_in_transaction(
    operation_id: str | None,
    connection: Any,
    *,
    resolution: QuarantineResolution | None = None,
) -> None:
    """Atomically mark local business persistence in its owning transaction."""
    await mark_placements_persisted_in_transaction(
        [operation_id], connection, resolution=resolution
    )


async def is_verified_compensation_cancel(
    connection: Any,
    *,
    operation_id: str,
    symbol: str,
    exchange_order_id: str,
    deal_id: str | None,
) -> bool:
    """Verify a cancel compensating a limit arm that never persisted metadata.

    Arming-failure compensation creates a CANCEL child whose durable
    request carries ``source_operation_id`` naming the LIMIT_SELL parent.
    Because the arming write failed, the open trade has no
    ``tp_limit_order_id`` for the cancel to match. Recovery may therefore
    proceed only when the child, its quarantined parent, the deal, and the
    exchange order identity all agree inside one transaction.
    """
    if not operation_id or not exchange_order_id:
        return False
    child = (
        await model.PlacementIntent.filter(operation_id=operation_id)
        .using_db(connection)
        .first()
    )
    if child is None or str(child.action) != PlacementAction.CANCEL.value:
        return False
    if (
        str(child.symbol) != symbol
        or str(child.exchange_order_id or "") != exchange_order_id
    ):
        return False
    if deal_id and str(child.deal_id or "") != str(deal_id):
        return False
    source_id = str(getattr(child, "source_operation_id", None) or "").strip()
    if not source_id:
        try:
            request = deserialize_placement_payload(child.request_json)
        except Exception:  # diff-guard-ok: unreadable durable evidence is not verified; broad except intentional  # noqa: BLE001 - unreadable durable evidence is not verified.
            return False
        source_id = str(request.get("source_operation_id") or "").strip()
    if not source_id:
        return False
    parent = (
        await model.PlacementIntent.filter(operation_id=source_id)
        .using_db(connection)
        .first()
    )
    if parent is None:
        return False
    parent_reason = str(parent.reason_code or "")
    parent_disposition = (
        (
            str(parent.state) == PlacementIntentState.QUARANTINED.value
            and parent_reason
            in {
                # Production emission after a completed compensation
                # (DcaOrderLifecycle._cancel_unpersisted_tp_limit_order).
                "limit_metadata_persistence_failed_compensated",
                # Legacy spelling kept for rows quarantined before the rename.
                "limit_persistence_failed_compensated",
                "limit_persistence_failed_cancellation_unpersisted",
                # Startup reconciliation quarantines a canceled LIMIT_SELL with a
                # positive fill as sell_fill_unconfirmed when compensation was
                # interrupted after the child quarantined but before the parent
                # transition landed; the child's source linkage still proves
                # compensation ownership.
                "sell_fill_unconfirmed",
                # Compensation left the child indeterminate/pending (lost or
                # unconfirmed cancel response, or a still-open order) and the
                # caller quarantined the parent with the matching reason; the
                # child's source linkage still proves compensation ownership.
                "limit_persistence_and_cancel_uncertain",
                "limit_persistence_and_cancel_pending",
                # Startup reconciliation quarantines an acknowledged TP
                # limit sell on a lookup miss (tp_limit_sell_guard_evidence)
                # before the parent compensation transition lands; the
                # child's source linkage still proves compensation
                # ownership.
                "tp_limit_sell_unconfirmed",
            }
        )
        or (
            # Zero-fill crash window: startup reconciliation rejects a
            # canceled LIMIT_SELL (exchange_order_canceled/expired/...) before
            # the parent quarantine lands; the child's durable source linkage
            # still proves this cancel compensates that parent.
            str(parent.state) == PlacementIntentState.REJECTED.value
            and (
                parent_reason.startswith("exchange_order_")
                or parent_reason.startswith("operator_repair_exchange_order_")
            )
        )
        or (
            # Crash between cancel_spot_order and the child's ACCEPTED
            # transition: the parent has not been dispositioned yet, but the
            # child's durable source linkage plus the identity checks below
            # prove this cancel compensates that parent.
            str(parent.state) == PlacementIntentState.ACCEPTED.value
        )
    )
    return bool(
        str(parent.action) == PlacementAction.LIMIT_SELL.value
        and str(parent.symbol) == symbol
        and str(parent.exchange_order_id or "") == exchange_order_id
        and parent_disposition
        and (not deal_id or str(parent.deal_id or "") == str(deal_id))
    )


async def validate_repair_target_in_transaction(
    resolution: QuarantineResolution | None,
    connection: Any,
    *,
    symbol: str,
    recovery_target: RecoveryTarget | None = None,
) -> None:
    """Ensure a recovery cannot mutate a different durable placement or deal."""
    if resolution is not None and recovery_target is not None:
        raise ValueError("Recovery target cannot combine startup and operator repair.")
    if recovery_target is not None:
        if not recovery_target.exchange_order_id:
            raise ValueError("Startup recovery lacks exchange order identity.")
        durable = (
            await model.PlacementIntent.filter(
                operation_id=recovery_target.operation_id,
                state__in=[
                    PlacementIntentState.ACCEPTED.value,
                    PlacementIntentState.FILLED.value,
                ],
                request_json=recovery_target.request_json,
                symbol=recovery_target.symbol,
                action=recovery_target.action,
                deal_id=recovery_target.deal_id,
                exchange_order_id=recovery_target.exchange_order_id,
                client_order_id=recovery_target.client_order_id,
            )
            .using_db(connection)
            .exists()
        )
        if not durable:
            raise ValueError("Startup recovery placement identity changed.")
    target = resolution or recovery_target
    if target is None:
        return
    if symbol != target.symbol:
        raise ValueError("Repair target symbol does not match its placement.")
    trade = (
        await model.OpenTrades.filter(symbol=target.symbol).using_db(connection).first()
    )
    if target.base_buy:
        if trade is not None or (
            recovery_target is not None
            and await model.Trades.filter(symbol=symbol).using_db(connection).exists()
        ):
            raise ValueError("Cannot recover a base buy over existing trade data.")
        return
    if not target.deal_id or trade is None or trade.deal_id != target.deal_id:
        raise ValueError("Repair cannot verify the original open deal identity.")
    if target.action == PlacementAction.BUY.value and trade.tp_limit_order_id:
        raise ValueError("Repair cannot add to a deal with an active TP order.")
    if target.action == PlacementAction.SELL.value and trade.tp_limit_order_id:
        raise ValueError("Repair cannot close a deal with an active TP order.")
    if target.action == PlacementAction.CANCEL.value:
        if not target.exchange_order_id or trade.tp_limit_order_id not in (
            None,
            target.exchange_order_id,
        ):
            raise ValueError("Repair cannot verify the canceled TP order identity.")
        if trade.tp_limit_order_id != target.exchange_order_id and not (
            await is_verified_compensation_cancel(
                connection,
                operation_id=target.operation_id,
                symbol=target.symbol,
                exchange_order_id=target.exchange_order_id,
                deal_id=target.deal_id,
            )
        ):
            raise ValueError("Repair cannot verify the canceled TP order identity.")
    if target.action == PlacementAction.LIMIT_SELL.value:
        if trade.tp_limit_order_id and (
            trade.tp_limit_order_id != target.exchange_order_id
        ):
            raise ValueError("Repair would overwrite a different TP order.")


async def mark_placements_persisted_in_transaction(
    operation_ids: list[str | None],
    connection: Any,
    *,
    resolution: QuarantineResolution | None = None,
) -> None:
    """Atomically mark every placement represented by one business write."""
    normalized_ids = list(
        dict.fromkeys(
            str(operation_id).strip()
            for operation_id in operation_ids
            if str(operation_id or "").strip()
        )
    )
    if resolution is not None and normalized_ids != [resolution.operation_id]:
        raise ValueError("Repair resolution must match exactly one placement.")
    for operation_id in normalized_ids:
        if resolution is not None:
            if (
                exchange_execution_scope(resolution.config_provider())
                != resolution.execution_scope
            ):
                raise ValueError(
                    "Exchange account scope changed during placement repair."
                )
            updated = (
                await model.PlacementIntent.filter(
                    operation_id=operation_id,
                    state__in=[
                        PlacementIntentState.QUARANTINED.value,
                        PlacementIntentState.RESTORED_QUARANTINED.value,
                    ],
                    request_json=resolution.request_json,
                    symbol=resolution.symbol,
                    action=resolution.action,
                    exchange_name=resolution.exchange_name,
                    deal_id=resolution.deal_id,
                    exchange_order_id=resolution.expected_exchange_order_id,
                    client_order_id=resolution.client_order_id,
                )
                .using_db(connection)
                .update(
                    state=PlacementIntentState.COMPLETED.value,
                    reason_code=resolution.reason_code,
                    result_json=serialize_placement_payload(resolution.result),
                    exchange_order_id=resolution.exchange_order_id,
                    completed_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )
            if updated != 1:
                raise ValueError(
                    "Quarantined placement changed before repair committed."
                )
            continue
        updated = (
            await model.PlacementIntent.filter(
                operation_id=operation_id,
                state__in=[
                    PlacementIntentState.ACCEPTED.value,
                    PlacementIntentState.FILLED.value,
                ],
            )
            .using_db(connection)
            .update(state=PlacementIntentState.PERSISTED.value)
        )
        if updated == 1:
            continue
        intent = (
            await model.PlacementIntent.filter(operation_id=operation_id)
            .using_db(connection)
            .first()
        )
        state = str(intent.state) if intent is not None else "missing"
        raise ValueError(
            f"Cannot mark placement {operation_id} persisted from state {state}"
        )


def is_terminal_placement_state(value: Any) -> bool:
    """Return whether a persisted intent is safe as portable audit history."""
    return str(value or "").strip() in TERMINAL_PLACEMENT_STATES


# -- Manual-order notice feed (the t7 frontend contract) ---------------------
#
# Journal-derived ManualOrderNotice records for the operator banner. The
# placement-recovery listing does not surface these: a successful engine
# cancel retires its journal row, and an aborted engine cancel leaves an
# unlisted INDETERMINATE/RECONCILING row.

# The frozen notice kind vocabulary.
MANUAL_ORDER_NOTICE_KIND_ENGINE_CANCEL = "engine_cancel"
MANUAL_ORDER_NOTICE_KIND_FAILURE = "failure"

# The frontend's frozen engine-sell-context vocabulary, rendered verbatim in
# the banner text. The engine's raw sell_reason maps onto it; the raw value
# never reaches a notice record. The mapped vocabulary values map to
# themselves so the mapping is idempotent for pre-mapped durable values.
_ENGINE_SELL_CONTEXT_BY_REASON: dict[str, str] = {
    "take_profit": "TP",
    "trailing_take_profit": "TP",
    "stop_loss": "SL",
    "autopilot_timeout": "autopilot",
    "tp": "TP",
    "sl": "SL",
    "autopilot": "autopilot",
}

# Fail-closed manual-limit cancel dispositions (the aborted-cancel window:
# the cancel outcome is unresolved, so the armed order may still be live)
# and the durable quarantine dispositions of a manual-limit placement.
_MANUAL_ORDER_NOTICE_CANCEL_UNRESOLVED_STATES = frozenset(
    {
        PlacementIntentState.INDETERMINATE.value,
        PlacementIntentState.RECONCILING.value,
    }
)
_MANUAL_ORDER_NOTICE_QUARANTINE_STATES = frozenset(
    {
        PlacementIntentState.QUARANTINED.value,
        PlacementIntentState.RESTORED_QUARANTINED.value,
    }
)

# Operator-facing condition text per fail-closed reason code the journal
# durably records. Unknown codes fall back to a generic condition naming
# the code.
_MANUAL_ORDER_NOTICE_CONDITIONS: dict[str, str] = {
    "cancel_response_lost": (
        "The exchange cancel response was lost; the armed manual limit "
        "may still be live."
    ),
    "cancel_not_confirmed": "The exchange did not confirm the manual limit cancel.",
    "cancel_status_still_open": (
        "The exchange still reports the manual limit order as open."
    ),
    "buy_fill_evidence_missing": "Terminal order evidence proved no fill quantity.",
    "manual_limit_arming_unconfirmed": (
        "The manual limit order was placed on the exchange, but its armed "
        "monitor could not be persisted."
    ),
}
_ENGINE_CANCEL_CONDITION = (
    "An engine-driven sell canceled the armed manual limit order."
)
_MANUAL_ORDER_CANCEL_UNBLOCK_LABEL = "Reconcile the unresolved manual limit cancel"
_MANUAL_ORDER_QUARANTINE_UNBLOCK_LABEL = (
    "Review and repair the quarantined manual limit placement"
)


def map_engine_sell_context(raw: Any) -> str | None:
    """Map one engine sell reason onto the frontend's context vocabulary.

    Args:
        raw: The engine's raw sell_reason (or an already-mapped frontend
            vocabulary value, which maps to itself).

    Returns:
        'TP', 'SL', or 'autopilot', or None when the reason does not map.
    """
    normalized = str(raw or "").strip().lower()
    if not normalized:
        return None
    return _ENGINE_SELL_CONTEXT_BY_REASON.get(normalized)


def _manual_limit_cancel_metadata(row: Any) -> dict[str, Any] | None:
    """Return one journal row's manual-limit cancel metadata, or None.

    The derived CANCEL journal write carries the metadata under the request
    payload's ``metadata_json``; the operator replay record carries the
    marker at the request payload's top level. Both shapes are recognized.
    """
    request = deserialize_placement_payload(row.request_json)
    if request.get("manual_limit_cancel") is True:
        return request
    metadata: Any = request.get("metadata_json")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except json.JSONDecodeError:
            metadata = None
    if (
        not isinstance(metadata, dict)
        or metadata.get("manual_limit_cancel") is not True
    ):
        return None
    return metadata


def _is_accumulation_placement(row: Any) -> bool:
    """Return whether one journal row belongs to the accumulation route.

    Accumulation limit entries share the buy/limit journal shape but belong
    to the accumulation surface, never the manual-order banner.
    """
    request = deserialize_placement_payload(row.request_json)
    if request.get("accumulation_operation_id"):
        return True
    metadata: Any = request.get("metadata_json")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except json.JSONDecodeError:
            metadata = None
    return isinstance(metadata, dict) and "accumulation" in metadata


def _manual_order_notice_condition(reason_code: Any) -> str:
    """Return the operator-facing condition text for one fail-closed row."""
    code = str(reason_code or "").strip()
    text = _MANUAL_ORDER_NOTICE_CONDITIONS.get(code)
    if text is not None:
        return text
    if code:
        return f"The manual limit placement ended unresolved ({code})."
    return "The manual limit placement ended unresolved."


def _manual_order_notice_timestamp(row: Any) -> str:
    """Return the ISO-8601 moment one journal row became a notice."""
    moment = row.completed_at or row.updated_at or row.created_at
    if moment is None:
        return datetime.now(timezone.utc).isoformat()
    return moment.isoformat()


def _manual_order_notice_record(
    row: Any,
    *,
    kind: str,
    engine_sell_context: str | None,
    condition: str,
    unblock_label: str | None,
) -> dict[str, Any]:
    """Assemble one frozen ManualOrderNotice record from a journal row."""
    return {
        "id": str(row.operation_id),
        "symbol": str(row.symbol),
        "kind": kind,
        "engine_sell_context": engine_sell_context,
        "condition": condition,
        "unblock_label": unblock_label,
        "exchange_order_id": (
            str(row.exchange_order_id) if row.exchange_order_id else None
        ),
        "created_at": _manual_order_notice_timestamp(row),
    }


def _manual_order_notice_from_row(row: Any) -> dict[str, Any] | None:
    """Project one journal row onto a ManualOrderNotice record, or None.

    A confirmed engine cancel (a COMPLETED CANCEL row carrying the
    manual-limit cancel metadata) becomes an 'engine_cancel' record naming
    the mapped engine-sell context. An unresolved manual-limit cancel
    (INDETERMINATE/RECONCILING CANCEL row) and a quarantined manual-limit
    placement (QUARANTINED/RESTORED_QUARANTINED buy/limit row) each become
    a 'failure' record naming its condition and unblock action. Every other
    row surfaces nothing.
    """
    state = str(row.state or "")
    action = str(row.action or "")
    if action == PlacementAction.CANCEL.value:
        metadata = _manual_limit_cancel_metadata(row)
        if metadata is None:
            return None
        engine_sell_context = map_engine_sell_context(
            metadata.get("engine_sell_reason")
        )
        if (
            str(metadata.get("canceled_by") or "") == "engine"
            and state == PlacementIntentState.COMPLETED.value
        ):
            return _manual_order_notice_record(
                row,
                kind=MANUAL_ORDER_NOTICE_KIND_ENGINE_CANCEL,
                engine_sell_context=engine_sell_context,
                condition=_ENGINE_CANCEL_CONDITION,
                unblock_label=None,
            )
        if state in _MANUAL_ORDER_NOTICE_CANCEL_UNRESOLVED_STATES:
            return _manual_order_notice_record(
                row,
                kind=MANUAL_ORDER_NOTICE_KIND_FAILURE,
                engine_sell_context=engine_sell_context,
                condition=_manual_order_notice_condition(row.reason_code),
                unblock_label=_MANUAL_ORDER_CANCEL_UNBLOCK_LABEL,
            )
        return None
    if (
        action == PlacementAction.BUY.value
        and str(row.side or "") == "buy"
        and str(row.order_type or "") == "limit"
        and state in _MANUAL_ORDER_NOTICE_QUARANTINE_STATES
        and not _is_accumulation_placement(row)
    ):
        return _manual_order_notice_record(
            row,
            kind=MANUAL_ORDER_NOTICE_KIND_FAILURE,
            engine_sell_context=None,
            condition=_manual_order_notice_condition(row.reason_code),
            unblock_label=_MANUAL_ORDER_QUARANTINE_UNBLOCK_LABEL,
        )
    return None


class ManualOrderNoticeReadError(Exception):
    """The placement journal could not be read for one symbol's notice feed.

    Scoped re-verification #5 P2 (T47): a journal read failure must be
    distinguishable from 'no notices' — a 200 + empty list would let the
    client cache an erroneous empty result as a successful read (and the
    banner feed's retention would stick to it while a quarantine may
    still be active). The controller maps this error to a distinguishable
    HTTP failure; the client retains its last successful banner and
    retries.
    """


async def list_manual_order_notices(symbol: str) -> list[dict[str, Any]]:
    """Return the journal-derived ManualOrderNotice records for one symbol.

    Args:
        symbol: Trading pair symbol to scope the feed to; rows of other
            symbols never leak into the result.

    Returns:
        The notice records (newest first), each carrying the frozen
        ManualOrderNotice shape (id, symbol, kind, engine_sell_context,
        condition, unblock_label, exchange_order_id, created_at). Empty
        when the symbol has no surfaced manual-order journal state.

    Raises:
        ManualOrderNoticeReadError: the placement journal could not be
            read (scoped re-verification #5 P2: a read failure must be
            distinguishable from 'no notices' — a silent empty list would
            let the client cache an erroneous empty as a successful read).
    """
    normalized = str(symbol or "").strip()
    if not normalized:
        return []
    try:
        rows = await model.PlacementIntent.filter(symbol=normalized).order_by(
            "created_at", "id"
        )
    except (BaseORMException, RuntimeError, ConfigurationError) as exc:
        logging.error(
            "Manual order notice feed for %s could not read the placement journal.",
            normalized,
            exc_info=True,
        )
        raise ManualOrderNoticeReadError(normalized) from exc
    notices: list[dict[str, Any]] = []
    for row in rows:
        notice = _manual_order_notice_from_row(row)
        if notice is not None:
            notices.append(notice)
    notices.sort(key=lambda record: (record["created_at"], record["id"]), reverse=True)
    return notices


def quarantine_restored_intent(row: dict[str, Any]) -> dict[str, Any]:
    """Invalidate external identity and quarantine a restored nonterminal intent."""
    source_operation_id = str(row.get("operation_id") or "").strip()
    restored = dict(row)
    restored.pop("id", None)
    restored["operation_id"] = f"restored-{uuid4()}"
    restored["source_operation_id"] = source_operation_id or None
    restored["client_order_id"] = None
    restored["exchange_order_id"] = None
    restored["state"] = PlacementIntentState.RESTORED_QUARANTINED.value
    restored["result_json"] = None
    restored["reason_code"] = "portable_restore_quarantine"
    restored["error_message"] = (
        "The source placement was nonterminal. It will not be submitted from "
        "this restored installation; reconcile it manually."
    )
    restored["reconciliation_attempts"] = 0
    restored["submitted_at"] = None
    restored["completed_at"] = None
    restored.pop("created_at", None)
    restored.pop("updated_at", None)
    return restored
