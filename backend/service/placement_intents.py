"""Durable state and portability rules for exchange placement intents."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4

import model
from service.database import run_sqlite_write_with_retry
from service.exchange_capabilities import (
    build_client_order_id,
    exchange_execution_scope,
)
from tortoise.exceptions import IntegrityError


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
    LIMIT_BUY = "limit_buy"
    CANCEL = "cancel"


def is_monitored_manual_limit(intent: Any) -> bool:
    """Return whether one intent is an armed manual limit resting on the exchange.

    A reconciled manual limit buy stays intentionally non-terminal while it
    rests (design D4): it is monitored, not unresolved state, so the startup
    readiness gate must not halt the instance for it.
    """
    return str(
        getattr(intent, "action", "") or ""
    ) == PlacementAction.LIMIT_BUY.value and str(
        getattr(intent, "state", "") or ""
    ) in {PlacementIntentState.ACCEPTED.value, PlacementIntentState.RECONCILING.value}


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
        # Manual-order markers: the ledger role (manual_order) and the
        # buy-side cancel interpretation (manual_limit_buy) must survive
        # request serialization so recovery never re-infers them.
        "manual_order",
        "manual_limit_buy",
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
    async def list_latest_engine_manual_cancel(symbol: str) -> dict[str, Any] | None:
        """Return the newest engine-triggered manual limit cancel evidence.

        Used to announce engine cancels to the operator: the armed manual
        limit never disappears silently (committed lifecycle).
        """
        rows = await model.PlacementIntent.filter(
            symbol=symbol,
            action=PlacementAction.CANCEL.value,
            side="buy",
        ).order_by("-updated_at")[:20]
        for row in rows:
            request = deserialize_placement_payload(row.request_json)
            if not request.get("manual_limit_buy"):
                continue
            result = deserialize_placement_payload(row.result_json)
            if str(result.get("canceled_by") or "") != "engine":
                continue
            return {
                "operation_id": str(row.operation_id),
                "exchange_order_id": str(row.exchange_order_id or "") or None,
                "state": str(row.state),
                "canceled_at": (
                    row.updated_at.isoformat() if row.updated_at is not None else None
                ),
            }
        return None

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
        if not target.exchange_order_id or (
            trade.tp_limit_order_id != target.exchange_order_id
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
