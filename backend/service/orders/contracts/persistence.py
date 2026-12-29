"""Typed persistence records and transactional persistence helpers.

The records define the row shapes accepted by the transactional
persistence boundary; the helpers below own the SQLite retry wrappers,
transaction boundaries, placement marking and post-commit effects for
buy, close, partial-sale, TP-limit and unsellable-remainder writes.

Note: this module deliberately omits ``from __future__ import
annotations``. With postponed evaluation, ``NotRequired`` fields in the
``TypedDict`` records are not recognised, which changes
``__required_keys__``/``__optional_keys__`` for
``TradePersistenceRecord``, ``ClosedTradeSummaryRecord`` and
``ClosedTradePersistenceRecord``.
"""

import json
import math
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from typing import Any, NotRequired, TypedDict
from uuid import uuid4

import helper
import model
from service.analytics import (
    Analytics,
    archive_replay_candles_for_deal,
    replay_repair_queue,
)
from service.autopilot import (
    AiTrustEntryGate,
    has_prediction_for_deal,
    is_entry_observation_enabled,
    persist_entry_evaluation,
    schedule_entry_observation,
    schedule_outcome_attribution,
)
from service.infra import run_sqlite_write_with_retry
from service.orders.exchange.evidence_types import TradeExecutionPayload
from service.orders.placement.intents import (
    PlacementIntentState,
    QuarantineResolution,
    RecoveryTarget,
    is_verified_compensation_cancel,
    mark_placement_persisted_in_transaction,
    mark_placements_persisted_in_transaction,
    validate_repair_target_in_transaction,
)
from service.trading import (
    LEGACY_SIZING_MODE,
    RecoverySizingPolicy,
    TradeExposureState,
    TradeLifecycleMode,
    decimal_error_tolerance,
    format_trade_datetime,
    normalize_recovery_sizing_mode,
    operand_ulp,
    parse_date_to_ms,
    positive_finite_number,
    trade_datetime_from_ms,
)
from tortoise.exceptions import BaseORMException
from tortoise.expressions import F
from tortoise.functions import Sum
from tortoise.transactions import in_transaction

logging = helper.LoggerFactory.get_logger(
    "logs/order_persistence.log", "order_persistence"
)


class TradePersistenceRecord(TypedDict):
    """Filled buy row plus metadata used to create its execution ledger row."""

    timestamp: str | int
    ordersize: float
    fee: float
    cost_includes_fees: NotRequired[bool | None]
    precision: int | None
    amount: float
    amount_fee: float
    price: float
    symbol: str
    orderid: str
    bot: str
    ordertype: str
    baseorder: bool | None
    safetyorder: bool | None
    order_count: int | None
    so_percentage: float | None
    direction: str
    side: str
    deal_id: NotRequired[str | None]
    signal_name: NotRequired[str | None]
    strategy_name: NotRequired[str | None]
    strategy_slug: NotRequired[str | None]
    strategy_version: NotRequired[int | None]
    timeframe: NotRequired[str | None]
    metadata_json: NotRequired[str | dict[str, Any] | None]
    total_amount: NotRequired[float]
    order_id: NotRequired[str | None]
    order_type: NotRequired[str | None]
    # The frozen t2 marking contract: real manual buys carry the exchange
    # order type as the top-level marker; strategy/ledger buys omit it.
    manual_order_type: NotRequired[str | None]


class TradeExecutionRecord(TypedDict):
    """Canonical row written to the append-only execution ledger."""

    deal_id: str
    symbol: str
    side: str
    role: str
    timestamp: str
    price: float
    amount: float
    ordersize: float
    fee: float
    order_id: str | None
    order_type: str | None
    order_count: int | None
    so_percentage: float | None
    signal_name: str | None
    strategy_name: str | None
    strategy_slug: str | None
    strategy_version: int | None
    timeframe: str | None
    metadata_json: str | None


class OpenTradeDcaDefaults(TypedDict):
    """DCA policy fields required when an open trade is created."""

    dca_sizing_mode: str
    dca_policy_json: str | None
    dca_reference_price: float
    dca_reference_atr_percent: float
    dca_next_trigger_price: float
    dca_last_decision_json: str | None


class OpenTradeLifecycleDefaults(TypedDict):
    """Lifecycle fields required when an open trade is created."""

    deal_id: str | None
    lifecycle_mode: str
    exposure_state: str


class OpenTradeBuyDefaults(OpenTradeDcaDefaults):
    """Buy-derived summary fields required when an open trade is created."""

    so_count: int
    profit: float
    profit_percent: float
    amount: float
    cost: float
    current_price: float
    tp_price: float
    avg_price: float
    open_date: str | None


class OpenTradeCreateRecord(OpenTradeLifecycleDefaults, OpenTradeBuyDefaults):
    """Complete row required when creating a new active trade."""

    symbol: str
    execution_history_complete: bool


class OpenTradeUpdateRecord(TypedDict, total=False):
    """Intentionally partial fields for updating an existing active trade."""

    deal_id: str | None
    lifecycle_mode: str
    exposure_state: str
    execution_history_complete: bool
    so_count: int
    profit: float
    profit_percent: float
    amount: float
    cost: float
    current_price: float
    tp_price: float
    avg_price: float
    open_date: str | None
    sold_amount: float
    sold_proceeds: float
    unsellable_amount: float
    unsellable_reason: str | None
    unsellable_min_notional: float | None
    unsellable_estimated_notional: float | None
    unsellable_since: str | None
    unsellable_notice_sent: bool
    tp_limit_order_id: str | None
    tp_limit_order_price: float | None
    tp_limit_order_amount: float | None
    tp_limit_order_armed_at: str | None
    dca_sizing_mode: str
    dca_policy_json: str | None
    dca_reference_price: float
    dca_reference_atr_percent: float
    dca_next_trigger_price: float
    dca_last_decision_json: str | None
    automation_paused: bool
    automation_paused_at: str | None


class ClosedTradeSummaryRecord(TypedDict):
    """Required closed-trade summary fields written to persistence."""

    symbol: str
    so_count: int | None
    profit: float | None
    profit_percent: float | None
    amount: float | None
    cost: float | None
    tp_price: float | None
    avg_price: float | None
    open_date: str | None
    close_date: str | None
    duration: str | None
    deal_id: NotRequired[str | None]
    execution_history_complete: NotRequired[bool]
    close_reason: NotRequired[str | None]
    valuation_quantity: NotRequired[float | None]
    valuation_price: NotRequired[float | None]


class ClosedTradePersistenceRecord(ClosedTradeSummaryRecord):
    """Closed-deal summary plus the final execution rows."""

    sell_executions: list[TradeExecutionPayload]


class UnsellableTradePersistenceRecord(TypedDict):
    """Archived remainder removed from active bot management."""

    symbol: str
    deal_id: str | None
    execution_history_complete: bool
    so_count: int
    profit: float
    profit_percent: float
    amount: float
    cost: float
    current_price: float
    avg_price: float
    open_date: str | None
    unsellable_reason: str | None
    unsellable_min_notional: float | None
    unsellable_estimated_notional: float | None
    reference_price: float | None
    unsellable_since: str | None


class ClosedTradePayloadBundle(TypedDict):
    """Persistence and notification projections for one completed sell."""

    payload: ClosedTradePersistenceRecord
    monitor_payload: dict[str, Any]


SUMMARY_TRADE_KEYS = {
    "symbol",
    "deal_id",
    "execution_history_complete",
    "so_count",
    "profit",
    "profit_percent",
    "amount",
    "cost",
    "tp_price",
    "avg_price",
    "open_date",
    "close_date",
    "duration",
    "close_reason",
    "valuation_quantity",
    "valuation_price",
}

TRADE_ROW_KEYS = {
    "timestamp",
    "ordersize",
    "fee",
    "cost_includes_fees",
    "precision",
    "amount",
    "amount_fee",
    "price",
    "symbol",
    "deal_id",
    "orderid",
    "bot",
    "ordertype",
    "baseorder",
    "safetyorder",
    "order_count",
    "so_percentage",
    "direction",
    "side",
}

# The frozen manual-order marking contract: a real manual buy payload carries
# the top-level manual_order_type marker with the exchange order type. Ledger
# Record-buy adds and strategy safety buys never carry it.
MANUAL_ORDER_TYPES = frozenset({"market", "limit"})


def _placement_operation_ids(
    placement_operation_id: str | None,
    placement_operation_ids: Iterable[str] | None,
) -> list[str | None]:
    """Combine the compatibility singular id with composite placement ids."""
    return [
        placement_operation_id,
        *(placement_operation_ids or ()),
    ]


def _normalized_audit_only_operation_ids(
    audit_only_operation_ids: Iterable[str] | None,
) -> list[str]:
    """Return deduplicated, non-empty audit-only placement ids."""
    return list(
        dict.fromkeys(
            str(operation_id).strip()
            for operation_id in (audit_only_operation_ids or ())
            if str(operation_id or "").strip()
        )
    )


async def _validate_audit_only_placements_in_transaction(
    audit_only_operation_ids: Iterable[str] | None,
    connection: Any,
    *,
    symbol: str,
) -> list[str]:
    """Verify audit-only ids name terminal rejections for this symbol.

    Audit-only ids are the journal record of a definitively rejected
    submission (for example a zero-fill minimum-notional fallback). The
    archive must leave them untouched: only ids representing executed
    orders go through ``mark_placements_persisted_in_transaction``.
    """
    normalized_ids = _normalized_audit_only_operation_ids(audit_only_operation_ids)
    for operation_id in normalized_ids:
        intent = (
            await model.PlacementIntent.filter(operation_id=operation_id)
            .using_db(connection)
            .first()
        )
        if intent is None:
            raise ValueError(
                f"Cannot archive audit-only placement {operation_id}: missing."
            )
        if str(intent.state) != PlacementIntentState.REJECTED.value:
            raise ValueError(
                f"Cannot archive audit-only placement {operation_id} "
                f"from state {intent.state}"
            )
        if str(intent.symbol) != symbol:
            raise ValueError(
                f"Audit-only placement {operation_id} belongs to a different symbol."
            )
    return normalized_ids


def _create_deal_id() -> str:
    """Return a fresh stable deal identifier."""
    return str(uuid4())


def _parse_order_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return structured metadata attached to an order payload."""
    raw_metadata = payload.get("metadata_json")
    if isinstance(raw_metadata, dict):
        return dict(raw_metadata)
    if not isinstance(raw_metadata, str) or not raw_metadata.strip():
        return {}
    try:
        parsed = json.loads(raw_metadata)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _build_open_trade_dca_defaults(
    payload: Mapping[str, Any],
) -> OpenTradeDcaDefaults:
    """Extract snapshotted DCA policy state for a newly opened deal."""
    metadata = _parse_order_metadata(payload)
    raw_policy = metadata.get("dca_policy")
    policy = RecoverySizingPolicy.from_dict(
        raw_policy if isinstance(raw_policy, dict) else None
    )
    return {
        "dca_sizing_mode": policy.mode,
        "dca_policy_json": json.dumps(policy.to_dict(), sort_keys=True),
        "dca_reference_price": float(payload.get("price") or 0.0),
        "dca_reference_atr_percent": 0.0,
        "dca_next_trigger_price": 0.0,
        "dca_last_decision_json": None,
    }


def _build_safety_order_dca_updates(
    payload: Mapping[str, Any],
) -> OpenTradeUpdateRecord:
    """Extract recovery decision state from a filled safety order."""
    metadata = _parse_order_metadata(payload)
    raw_decision = metadata.get("recovery_so")
    if not isinstance(raw_decision, dict):
        return {}
    mode = normalize_recovery_sizing_mode(raw_decision.get("mode"))
    if mode == LEGACY_SIZING_MODE:
        return {}
    return {
        "dca_reference_price": float(payload.get("price") or 0.0),
        "dca_reference_atr_percent": float(raw_decision.get("atr_percent") or 0.0),
        "dca_next_trigger_price": 0.0,
        "dca_last_decision_json": json.dumps(raw_decision, sort_keys=True),
    }


def _resolve_buy_execution_role(payload: Mapping[str, Any]) -> str:
    """Return the ledger role for a persisted buy row.

    Real manual market/limit buys record as safety-order rows but carry the
    top-level ``manual_order_type`` marking contract (market|limit), so they
    resolve to the dedicated ``manual_order`` role and the order type rides
    on the execution row for the history suffix. Ledger Record-buy adds keep
    the ``manual-add-`` orderid identity and strategy safety buys stay
    ``safety_order``; neither carries the marker.
    """
    if bool(payload.get("baseorder")):
        return "base_order"
    if str(payload.get("orderid") or "").startswith("manual-add-"):
        return "manual_buy"
    if payload.get("manual_order_type") in MANUAL_ORDER_TYPES:
        return "manual_order"
    if bool(payload.get("safetyorder")):
        return "safety_order"
    return "buy"


async def _resolve_strategy_identity(
    payload: Mapping[str, Any],
    conn: Any,
) -> tuple[str | None, int | None]:
    """Resolve the immutable Strategy Builder identity for an execution."""
    strategy_slug = str(
        payload.get("strategy_slug") or payload.get("strategy_name") or ""
    ).strip()
    if not strategy_slug:
        return None, None

    raw_version = payload.get("strategy_version")
    if raw_version is not None:
        try:
            return strategy_slug, int(raw_version)
        except (TypeError, ValueError):
            pass

    definition = (
        await model.StrategyDefinition.filter(slug=strategy_slug).using_db(conn).first()
    )
    if definition is None or definition.active_version is None:
        return strategy_slug, None
    return strategy_slug, int(definition.active_version)


def _resolve_execution_order_type(payload: Mapping[str, Any]) -> str | None:
    """Return the order type a persisted execution row must carry.

    The exchange order type wins; a real manual buy whose payload lacks it
    still carries its type through the ``manual_order_type`` marking
    contract, so the persisted row always holds both role and type.
    """
    order_type = payload.get("order_type")
    ordertype = payload.get("ordertype")
    manual_order_type = payload.get("manual_order_type")
    if order_type is None and ordertype is None and manual_order_type is None:
        return None
    return str(order_type or ordertype or manual_order_type)


async def _build_trade_execution_payload(
    deal_id: str,
    payload: Mapping[str, Any],
    *,
    role: str,
    conn: Any,
) -> TradeExecutionRecord:
    """Normalize a trade-row payload into a TradeExecutions insert payload."""
    strategy_slug, strategy_version = await _resolve_strategy_identity(payload, conn)
    return {
        "deal_id": deal_id,
        "symbol": str(payload.get("symbol") or ""),
        "side": str(payload.get("side") or "buy"),
        "role": role,
        "timestamp": str(payload.get("timestamp") or ""),
        "price": float(payload.get("price") or 0.0),
        "amount": float(payload.get("amount") or payload.get("total_amount") or 0.0),
        "ordersize": float(payload.get("ordersize") or 0.0),
        "fee": float(payload.get("fee") or 0.0),
        "order_id": (
            str(payload.get("order_id") or payload.get("orderid"))
            if payload.get("order_id") is not None or payload.get("orderid") is not None
            else None
        ),
        "order_type": _resolve_execution_order_type(payload),
        "order_count": payload.get("order_count"),
        "so_percentage": (
            float(payload["so_percentage"])
            if payload.get("so_percentage") is not None
            else None
        ),
        "signal_name": (
            str(payload.get("signal_name"))
            if payload.get("signal_name") is not None
            else None
        ),
        "strategy_name": (
            str(payload.get("strategy_name"))
            if payload.get("strategy_name") is not None
            else None
        ),
        "strategy_slug": strategy_slug,
        "strategy_version": strategy_version,
        "timeframe": (
            str(payload.get("timeframe"))
            if payload.get("timeframe") is not None
            else None
        ),
        "metadata_json": (
            str(payload.get("metadata_json"))
            if payload.get("metadata_json") is not None
            else None
        ),
    }


def _build_trade_row_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Project persistence metadata onto columns owned by the trades table."""
    row = {key: value for key, value in payload.items() if key in TRADE_ROW_KEYS}
    row.setdefault("cost_includes_fees", False)
    return row


async def _resolve_open_deal_state(symbol: str, conn: Any) -> tuple[str, bool]:
    """Return the open deal id and replay completeness flag for a symbol."""
    open_trade = await model.OpenTrades.filter(symbol=symbol).using_db(conn).first()
    if open_trade is None:
        return _create_deal_id(), True

    deal_id = open_trade.deal_id or _create_deal_id()
    if open_trade.deal_id != deal_id:
        await (
            model.OpenTrades.filter(symbol=symbol)
            .using_db(conn)
            .update(
                deal_id=deal_id,
            )
        )
    return deal_id, bool(open_trade.execution_history_complete)


def _build_open_trade_lifecycle_defaults(
    *,
    current_deal_id: str,
) -> OpenTradeLifecycleDefaults:
    """Return the canonical live open-trade lifecycle fields for a buy leg."""
    return {
        "deal_id": current_deal_id,
        "lifecycle_mode": TradeLifecycleMode.CLASSIC_DCA.value,
        "exposure_state": TradeExposureState.LONG_EXPOSED.value,
    }


def _normalize_preserved_open_date(value: Any) -> str | None:
    """Return a stored open date only when it is already parseable."""
    normalized = str(value or "").strip()
    if not normalized:
        return None
    return normalized if parse_date_to_ms(normalized) is not None else None


def _resolve_open_trade_buy_open_date(
    payload: Mapping[str, Any],
    *,
    existing_open_trade: Any | None,
) -> str | None:
    """Return the stable original open date for a buy-backed open trade row."""
    existing_open_date = _normalize_preserved_open_date(
        getattr(existing_open_trade, "open_date", None)
    )

    if existing_open_date:
        return existing_open_date

    timestamp_raw = payload.get("timestamp")
    if timestamp_raw is None:
        return None
    try:
        return format_trade_datetime(trade_datetime_from_ms(float(timestamp_raw)))
    except (TypeError, ValueError):
        normalized_timestamp = str(timestamp_raw).strip()
        return normalized_timestamp or None


def _build_open_trade_buy_defaults(
    payload: Mapping[str, Any],
    *,
    existing_open_trade: Any | None,
) -> OpenTradeBuyDefaults:
    """Return immediate open-trade summary fields for a newly filled buy leg."""
    amount = float(payload.get("amount") or 0.0)
    cost = float(payload.get("ordersize") or 0.0)
    avg_price = (
        (cost / amount)
        if amount > 0 and cost > 0
        else float(payload.get("price") or 0.0)
    )
    current_price = float(payload.get("price") or 0.0)
    open_date_value = _resolve_open_trade_buy_open_date(
        payload,
        existing_open_trade=existing_open_trade,
    )

    return {
        "so_count": 0,
        "profit": 0.0,
        "profit_percent": 0.0,
        "amount": amount,
        "cost": cost,
        "current_price": current_price,
        "tp_price": 0.0,
        "avg_price": avg_price,
        "open_date": open_date_value,
        **_build_open_trade_dca_defaults(payload),
    }


async def persist_buy_trade(
    symbol: str,
    payload: TradePersistenceRecord,
    *,
    create_open_trade: bool,
    entry_evaluation: AiTrustEntryGate | None = None,
    placement_operation_id: str | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_target: RecoveryTarget | None = None,
) -> None:
    """Persist a filled buy trade and create the open-trade row when needed."""

    async def _persist_buy() -> None:
        async with in_transaction() as conn:
            await validate_repair_target_in_transaction(
                resolution, conn, symbol=symbol, recovery_target=recovery_target
            )
            if (
                recovery_target is not None
                and create_open_trade != recovery_target.base_buy
            ):
                raise ValueError(
                    "Recovered buy type does not match its original placement."
                )
            existing_open_trade = (
                await model.OpenTrades.filter(symbol=symbol).using_db(conn).first()
            )
            if create_open_trade:
                deal_id = str(payload.get("deal_id") or _create_deal_id())
                history_complete = True
            else:
                deal_id, history_complete = await _resolve_open_deal_state(symbol, conn)

            payload["deal_id"] = deal_id
            await model.Trades.create(
                **_build_trade_row_payload(payload),
                using_db=conn,
            )
            await model.TradeExecutions.create(
                **(
                    await _build_trade_execution_payload(
                        deal_id,
                        payload,
                        role=_resolve_buy_execution_role(payload),
                        conn=conn,
                    )
                ),
                using_db=conn,
            )
            if create_open_trade:
                lifecycle_defaults = _build_open_trade_lifecycle_defaults(
                    current_deal_id=deal_id,
                )
                buy_defaults = _build_open_trade_buy_defaults(
                    payload,
                    existing_open_trade=existing_open_trade,
                )
                open_trade_defaults: OpenTradeCreateRecord = {
                    "symbol": symbol,
                    "execution_history_complete": history_complete,
                    **buy_defaults,
                    **lifecycle_defaults,
                }
                if existing_open_trade is None:
                    await model.OpenTrades.create(
                        **open_trade_defaults,
                        using_db=conn,
                    )
                else:
                    update_defaults: OpenTradeUpdateRecord = {
                        **buy_defaults,
                        **lifecycle_defaults,
                    }
                    await (
                        model.OpenTrades.filter(symbol=symbol)
                        .using_db(conn)
                        .update(
                            execution_history_complete=history_complete,
                            sold_amount=0.0,
                            sold_proceeds=0.0,
                            unsellable_amount=0.0,
                            unsellable_reason=None,
                            unsellable_min_notional=None,
                            unsellable_estimated_notional=None,
                            unsellable_since=None,
                            unsellable_notice_sent=False,
                            tp_limit_order_id=None,
                            tp_limit_order_price=None,
                            tp_limit_order_amount=None,
                            tp_limit_order_armed_at=None,
                            **update_defaults,
                        )
                    )
            if not create_open_trade:
                dca_updates = _build_safety_order_dca_updates(payload)
                if dca_updates:
                    await (
                        model.OpenTrades.filter(symbol=symbol)
                        .using_db(conn)
                        .update(
                            **dca_updates,
                        )
                    )
            await mark_placement_persisted_in_transaction(
                placement_operation_id,
                conn,
                **({"resolution": resolution} if resolution else {}),
            )

    await run_sqlite_write_with_retry(
        _persist_buy, f"persisting buy order for {symbol}"
    )
    try:
        if entry_evaluation is not None and entry_evaluation.evaluated:
            await persist_entry_evaluation(entry_evaluation, payload)
        elif create_open_trade and await is_entry_observation_enabled():
            await schedule_entry_observation(symbol, payload)
    except Exception:
        logging.error(
            "Buy for %s was persisted, but its optional AI trust follow-up failed.",
            symbol,
            exc_info=True,
        )


async def invalidate_analytics_overview_cache() -> None:
    """Drop the /analytics/overview TTL cache after a trade reached ClosedTrades.

    The 60s TTL is an accepted staleness window, but a committed close should
    not lag the statistics page by up to a minute when freshness is cheap.
    Mirrors the statistics read-cache invalidation precedent: callers invoke
    this right after the persistence transaction commits.
    """
    cache_clear = getattr(Analytics.get_overview, "cache_clear", None)
    if cache_clear is not None:
        await cache_clear()


async def persist_closed_trade(
    symbol: str,
    payload: ClosedTradePersistenceRecord,
    *,
    placement_operation_id: str | None = None,
    placement_operation_ids: Iterable[str] | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_target: RecoveryTarget | None = None,
) -> None:
    """Persist a closed trade and remove its open-trade rows."""

    closed_deal_id: str | None = None
    closed_open_date: Any = payload.get("open_date")
    closed_close_date: Any = payload.get("close_date")

    async def _persist_sell() -> None:
        nonlocal closed_close_date, closed_deal_id, closed_open_date
        async with in_transaction() as conn:
            await validate_repair_target_in_transaction(
                resolution, conn, symbol=symbol, recovery_target=recovery_target
            )
            deal_id, history_complete = await _resolve_open_deal_state(symbol, conn)
            closed_deal_id = deal_id
            summary_payload = {
                key: value
                for key, value in payload.items()
                if key in SUMMARY_TRADE_KEYS
            }
            summary_payload["deal_id"] = deal_id
            source_holding = (
                await model.OpenTrades.filter(symbol=symbol).using_db(conn).first()
            )
            if resolution is not None and source_holding is None:
                raise ValueError("Cannot repair a sell without an open trade.")
            if resolution is not None or recovery_target is not None:
                ledger = (
                    await model.Trades.filter(symbol=symbol)
                    .using_db(conn)
                    .annotate(amount_total=Sum("amount"), cost_total=Sum("ordersize"))
                    .values("amount_total", "cost_total")
                )
                if source_holding is None or not ledger:
                    raise ValueError("Recovered sell has no current position ledger.")
                expected_amount = ledger[0]["amount_total"]
                expected_cost = ledger[0]["cost_total"]
                if source_holding.unsellable_reason:
                    expected_amount = source_holding.amount
                    expected_cost = source_holding.cost
                if (
                    expected_amount is None
                    or expected_cost is None
                    or any(
                        not math.isclose(
                            float(actual), float(expected), rel_tol=1e-8, abs_tol=1e-12
                        )
                        for actual, expected in (
                            (payload.get("amount"), expected_amount),
                            (payload.get("cost"), expected_cost),
                        )
                    )
                ):
                    raise ValueError(
                        "Recovered sell no longer covers the current position."
                    )
            summary_payload["lifecycle_mode"] = (
                source_holding.lifecycle_mode if source_holding is not None else None
            )
            summary_payload["execution_history_complete"] = history_complete
            closed_open_date = summary_payload.get("open_date")
            closed_close_date = summary_payload.get("close_date")
            await model.ClosedTrades.create(**summary_payload, using_db=conn)

            for sell_execution in payload.get("sell_executions") or []:
                if not isinstance(sell_execution, dict):
                    continue
                if float(sell_execution.get("amount") or 0.0) <= 0:
                    continue
                await model.TradeExecutions.create(
                    **(
                        await _build_trade_execution_payload(
                            deal_id,
                            sell_execution,
                            role=str(sell_execution.get("role") or "final_sell"),
                            conn=conn,
                        )
                    ),
                    using_db=conn,
                )
            await archive_replay_candles_for_deal(
                deal_id,
                symbol,
                open_date=summary_payload.get("open_date"),
                close_date=summary_payload.get("close_date"),
                conn=conn,
            )
            await model.Trades.filter(symbol=symbol).using_db(conn).delete()
            await model.OpenTrades.filter(symbol=symbol).using_db(conn).delete()
            await mark_placements_persisted_in_transaction(
                _placement_operation_ids(
                    placement_operation_id,
                    placement_operation_ids,
                ),
                conn,
                **({"resolution": resolution} if resolution else {}),
            )

    await run_sqlite_write_with_retry(
        _persist_sell, f"persisting sell order for {symbol}"
    )
    await invalidate_analytics_overview_cache()
    await _repair_replay_archive_after_commit(
        closed_deal_id,
        symbol,
        open_date=closed_open_date,
        close_date=closed_close_date,
    )
    if payload.get("close_reason") != "manual_stop" and await has_prediction_for_deal(
        closed_deal_id
    ):
        await schedule_outcome_attribution(closed_deal_id)


async def _repair_replay_archive_after_commit(
    deal_id: str | None,
    symbol: str,
    *,
    open_date: Any,
    close_date: Any,
) -> None:
    """Schedule terminal replay repair outside the persistence transaction."""
    if deal_id is None:
        return

    async def repair() -> None:
        await archive_replay_candles_for_deal(
            deal_id,
            symbol,
            open_date=open_date,
            close_date=close_date,
            allow_missing_archive_exchange_repair=True,
            allow_live_snapshot_exchange_repair=True,
        )

    try:
        await replay_repair_queue.submit_or_run_inline(
            f"replay-repair:{deal_id}",
            repair,
        )
    except Exception:
        logging.error(
            "Trade %s (%s) was persisted, but replay archive repair failed.",
            symbol,
            deal_id,
            exc_info=True,
        )


async def persist_manual_buy_add(
    symbol: str,
    trade_payload: TradePersistenceRecord,
    open_trade_payload: OpenTradeUpdateRecord,
) -> None:
    """Persist a manual buy add and update the matching open trade."""

    async def _persist_manual_buy() -> None:
        async with in_transaction() as conn:
            deal_id, history_complete = await _resolve_open_deal_state(symbol, conn)
            trade_payload["deal_id"] = deal_id
            await model.Trades.create(
                **_build_trade_row_payload(trade_payload),
                using_db=conn,
            )
            await model.TradeExecutions.create(
                **(
                    await _build_trade_execution_payload(
                        deal_id,
                        trade_payload,
                        role=_resolve_buy_execution_role(trade_payload),
                        conn=conn,
                    )
                ),
                using_db=conn,
            )
            open_trade_payload["deal_id"] = deal_id
            open_trade_payload["execution_history_complete"] = history_complete
            updated = (
                await model.OpenTrades.filter(symbol=symbol)
                .using_db(conn)
                .update(**open_trade_payload)
            )
            if updated == 0:
                raise ValueError(f"No open trade found for {symbol}.")

    await run_sqlite_write_with_retry(
        _persist_manual_buy, f"persisting manual buy add for {symbol}"
    )


async def _validate_recovered_partial_sell(
    *,
    conn: Any,
    open_trade: Any,
    symbol: str,
    recovery_deal_id: str,
    order_ids: list[str],
    sold_amount: float,
    sold_proceeds: float,
) -> None:
    """Require nonoverlapping executions and reliable remaining exposure."""
    if not order_ids or any(not order_id for order_id in order_ids):
        raise ValueError("Partial sell recovery requires execution identity.")
    if len(set(order_ids)) != len(order_ids):
        raise ValueError("Partial sell recovery has duplicate execution identity.")
    if await (
        model.TradeExecutions.filter(
            deal_id=recovery_deal_id,
            side="sell",
            order_id__in=order_ids,
        )
        .using_db(conn)
        .exists()
    ):
        raise ValueError("Partial sell recovery order was already recorded.")
    totals = await (
        model.Trades.filter(symbol=symbol)
        .using_db(conn)
        .annotate(total_amount=Sum(F("amount")))
        .values_list("total_amount", flat=True)
    )
    total_amount = float(totals[0] or 0.0) if totals else 0.0
    already_sold = float(open_trade.sold_amount or 0.0)
    recovered_amount = float(sold_amount)
    already_realized = float(open_trade.sold_proceeds or 0.0)
    recovered_proceeds = float(sold_proceeds)
    if (
        not math.isfinite(already_realized)
        or already_realized < 0
        or not math.isfinite(recovered_proceeds)
        or recovered_proceeds < 0
        or not math.isfinite(already_realized + recovered_proceeds)
    ):
        raise ValueError("Partial sell recovery has invalid total proceeds.")
    prior_sales = (
        await model.TradeExecutions.filter(deal_id=recovery_deal_id, side="sell")
        .using_db(conn)
        .values("order_id", "amount", "ordersize")
    )
    prior_total = 0.0
    prior_proceeds = 0.0
    for prior in prior_sales:
        order_id = str(prior.get("order_id") or "").strip()
        prior_amount = float(prior.get("amount") or 0.0)
        prior_cost = float(prior.get("ordersize") or 0.0)
        if (
            not order_id
            or not math.isfinite(prior_amount)
            or prior_amount <= 0
            or not math.isfinite(prior_cost)
            or prior_cost <= 0
        ):
            raise ValueError("Prior sell execution identity is incomplete.")
        prior_total += prior_amount
        prior_proceeds += prior_cost
    if not math.isclose(prior_total, already_sold, rel_tol=1e-12, abs_tol=0.0):
        raise ValueError("Prior sell executions do not reconcile with sold amount.")
    if not math.isclose(prior_proceeds, already_realized, rel_tol=1e-12, abs_tol=0.0):
        raise ValueError("Prior sell executions do not reconcile with sold proceeds.")
    if (
        not all(
            math.isfinite(value)
            for value in (total_amount, already_sold, recovered_amount)
        )
        or total_amount <= 0
        or already_sold < 0
        or recovered_amount <= 0
        or (
            already_sold + recovered_amount >= total_amount
            or math.isclose(
                already_sold + recovered_amount,
                total_amount,
                rel_tol=1e-12,
            )
        )
    ):
        raise ValueError("Partial sell recovery exceeds available exposure.")


async def persist_partial_sell_execution(
    symbol: str,
    sold_amount: float,
    sold_proceeds: float,
    sell_executions: Iterable[Mapping[str, Any]] | None = None,
    *,
    placement_operation_id: str | None = None,
    placement_operation_ids: Iterable[str] | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_deal_id: str | None = None,
    recovery_tp_order_id: str | None = None,
    tp_order_id_to_clear: str | None = None,
) -> None:
    """Accumulate partial sell totals and append execution rows.

    When ``tp_order_id_to_clear`` names the armed TP order this fill
    consumes, the TP metadata clears in the same transaction as the
    booking, so a crash or failed write between the two steps cannot
    re-book the same exchange fill. The named order must be the one
    currently armed; clearing a different or already-cleared order raises
    ``ValueError`` and rolls the booking back.
    """
    execution_rows = [
        execution
        for execution in (sell_executions or [])
        if isinstance(execution, Mapping)
    ]

    async def _persist_partial_sell_execution() -> None:
        async with in_transaction() as conn:
            await validate_repair_target_in_transaction(resolution, conn, symbol=symbol)
            open_trade = (
                await model.OpenTrades.filter(symbol=symbol).using_db(conn).first()
            )
            if open_trade is None:
                if (
                    resolution is not None
                    or recovery_deal_id is not None
                    or tp_order_id_to_clear
                ):
                    raise ValueError(
                        "Cannot record a partial sell without an open trade."
                    )
                return
            if tp_order_id_to_clear:
                if not str(tp_order_id_to_clear).strip():
                    raise ValueError("Partial sell TP clearing requires an order id.")
                if open_trade.tp_limit_order_id != tp_order_id_to_clear:
                    raise ValueError(
                        "Partial sell cannot clear a different or already-cleared "
                        "TP order."
                    )

            # A confirmed fill can never exceed the inventory bought,
            # on every booking and not only recovery: an inventory
            # refusal in the unsellable branch falls back here, and
            # the fallback must not persist an impossible sale.
            # Derive bought symbol-wide from the ledger, falling back
            # to the open-trade amount for no-ledger positions.
            bought_rows = await (
                model.Trades.filter(symbol=symbol)
                .using_db(conn)
                .values_list("amount", flat=True)
            )
            bought_total_decimal = sum(
                (Decimal(str(amount or 0.0)) for amount in bought_rows),
                Decimal(0),
            )
            if bought_total_decimal > 0:
                bought_total = bought_total_decimal
            else:
                bought_total = Decimal(str(open_trade.amount or 0.0))
            # Prior sold is the larger of bookkeeping and the execution
            # ledger: bookkeeping can lag booked executions, and the
            # unsellable guard refuses inconsistent histories, so the
            # fallback booking must not accept what the guard would
            # have rejected.
            execution_sold_decimal = Decimal(0)
            execution_proceeds_decimal = Decimal(0)
            if open_trade.deal_id:
                execution_rows_for_totals = (
                    await model.TradeExecutions.filter(
                        deal_id=str(open_trade.deal_id),
                        side="sell",
                    )
                    .using_db(conn)
                    .values_list("amount", "ordersize")
                )
                execution_sold_decimal = sum(
                    (
                        Decimal(str(amount or 0.0))
                        for amount, _ in execution_rows_for_totals
                    ),
                    Decimal(0),
                )
                execution_proceeds_decimal = sum(
                    (
                        Decimal(str(proceeds or 0.0))
                        for _, proceeds in execution_rows_for_totals
                    ),
                    Decimal(0),
                )
            prior_sold = max(
                Decimal(str(open_trade.sold_amount or 0.0)), execution_sold_decimal
            )
            prior_proceeds = max(
                Decimal(str(open_trade.sold_proceeds or 0.0)),
                execution_proceeds_decimal,
            )
            # The ceiling tolerance is bounded by floating-point
            # representation error: a 1e-9 relative band allows a
            # 1000-unit overshoot at 1e12 bought inventory.
            if prior_sold + Decimal(
                str(sold_amount)
            ) > bought_total + decimal_error_tolerance(Decimal(str(bought_total))):
                raise ValueError(
                    "Cannot record a partial sell exceeding the bought "
                    f"inventory for {symbol}."
                )

            if recovery_deal_id is not None or recovery_tp_order_id is not None:
                if not recovery_deal_id or open_trade.deal_id != recovery_deal_id:
                    raise ValueError("Partial sell recovery cannot verify its deal.")
                active_tp = open_trade.tp_limit_order_id
                if active_tp and active_tp != recovery_tp_order_id:
                    raise ValueError(
                        "Partial sell recovery cannot clear a different TP order."
                    )
                order_ids = [
                    str(execution.get("order_id") or "").strip()
                    for execution in execution_rows
                ]
                await _validate_recovered_partial_sell(
                    conn=conn,
                    open_trade=open_trade,
                    symbol=symbol,
                    recovery_deal_id=recovery_deal_id,
                    order_ids=order_ids,
                    sold_amount=sold_amount,
                    sold_proceeds=sold_proceeds,
                )

            deal_id = open_trade.deal_id or _create_deal_id()
            history_complete = (
                bool(open_trade.execution_history_complete)
                and bool(execution_rows)
                and recovery_deal_id is None
            )
            await (
                model.OpenTrades.filter(symbol=symbol)
                .using_db(conn)
                .update(
                    deal_id=deal_id,
                    execution_history_complete=history_complete,
                    # Reconcile from the larger of bookkeeping and
                    # execution ledger, not the stale booked totals:
                    # incrementing bookkeeping alone would leave the
                    # lagging gap in place for the next sell.
                    sold_amount=float(prior_sold) + float(sold_amount),
                    sold_proceeds=float(prior_proceeds) + float(sold_proceeds),
                    **(
                        {
                            "tp_limit_order_id": None,
                            "tp_limit_order_price": None,
                            "tp_limit_order_amount": None,
                            "tp_limit_order_armed_at": None,
                        }
                        if (
                            recovery_tp_order_id
                            and open_trade.tp_limit_order_id == recovery_tp_order_id
                        )
                        or (
                            tp_order_id_to_clear
                            and open_trade.tp_limit_order_id == tp_order_id_to_clear
                        )
                        else {}
                    ),
                )
            )

            ledger_rows = execution_rows or [
                {
                    "symbol": symbol,
                    "side": "sell",
                    "role": "partial_sell",
                    "timestamp": "",
                    "price": (
                        float(sold_proceeds) / float(sold_amount)
                        if float(sold_amount) > 0
                        else 0.0
                    ),
                    "amount": float(sold_amount),
                    "ordersize": float(sold_proceeds),
                    "fee": 0.0,
                }
            ]
            for execution in ledger_rows:
                if float(execution.get("amount") or 0.0) <= 0:
                    continue
                await model.TradeExecutions.create(
                    **(
                        await _build_trade_execution_payload(
                            deal_id,
                            execution,
                            role=str(execution.get("role") or "partial_sell"),
                            conn=conn,
                        )
                    ),
                    using_db=conn,
                )
            await mark_placements_persisted_in_transaction(
                _placement_operation_ids(
                    placement_operation_id,
                    placement_operation_ids,
                ),
                conn,
                **({"resolution": resolution} if resolution else {}),
            )

    await run_sqlite_write_with_retry(
        _persist_partial_sell_execution,
        f"updating partial sell execution for {symbol}",
    )


async def persist_tp_limit_arming(
    symbol: str,
    *,
    order_id: str,
    price: float,
    amount: float,
    placement_operation_id: str | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_target: RecoveryTarget | None = None,
    trades: Any | None = None,
) -> bool:
    """Atomically persist the armed proactive TP limit order for a symbol.

    Orders owns both TP-limit writes (design doc violation #7): the one
    transaction keeps repair-eligibility validation, the trade-row update and
    the placement-persisted marking atomic, so a failed write never leaves a
    marked intent without its trade row, nor a trade row marked without the
    intent marking. When the write fails, the caller compensates by cancelling
    the exchange order; that compensation is not part of this guarantee.
    ``ValueError`` from a repair-target mismatch propagates;
    database failures return ``False`` after one incident log. ``trades`` is
    the optional ledger collaborator whose cached trade reads are invalidated
    after a committed write.
    """

    async def _persist_tp_limit_arming() -> int:
        async with in_transaction() as conn:
            await validate_repair_target_in_transaction(
                resolution, conn, symbol=symbol, recovery_target=recovery_target
            )
            updated_count = (
                await model.OpenTrades.filter(symbol=symbol)
                .using_db(conn)
                .update(
                    tp_limit_order_id=order_id,
                    tp_limit_order_price=float(price),
                    tp_limit_order_amount=float(amount),
                    tp_limit_order_armed_at=datetime.now(timezone.utc).isoformat(),
                )
            )
            if updated_count <= 0:
                return updated_count
            await mark_placement_persisted_in_transaction(
                placement_operation_id,
                conn,
                **({"resolution": resolution} if resolution else {}),
            )
            return updated_count

    try:
        updated_count = await run_sqlite_write_with_retry(
            _persist_tp_limit_arming,
            f"setting proactive TP limit order for {symbol}",
        )
    except BaseORMException as exc:
        logging.error(
            "Error setting proactive TP limit order for %s. Cause: %s",
            symbol,
            exc,
        )
        return False
    if updated_count <= 0:
        logging.error(
            "Could not persist proactive TP limit order for %s: open trade missing.",
            symbol,
        )
        return False
    if trades is not None:
        await trades.invalidate_trade_caches()
    return True


def _parse_tp_cancellation_evidence(
    exchange_status: dict[str, Any] | None,
) -> tuple[float, float, float]:
    """Validate cancel evidence before any TP accounting is written.

    Returns ``(filled_amount, average_price, proceeds)``. A ``None`` status
    is a zero-fill clear. Present evidence must carry a finite, non-negative
    ``filled`` amount; a positive fill must carry usable proceeds (a
    positive ``cost`` or a positive ``average``). Missing,
    negative, or otherwise unusable evidence raises ``ValueError`` so the
    caller can keep the intent recoverable instead of clearing TP metadata
    without recording a sale or booking a fill at zero proceeds.
    """
    if exchange_status is None:
        return 0.0, 0.0, 0.0
    if not isinstance(exchange_status, Mapping):
        raise ValueError("TP cancellation evidence must be an order status mapping.")
    if (
        "filled" not in exchange_status
        or exchange_status.get("filled") is None
        or isinstance(exchange_status.get("filled"), bool)
    ):
        raise ValueError("TP cancellation evidence is missing a fill amount.")
    try:
        filled_amount = float(exchange_status["filled"])
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "TP cancellation evidence has an invalid fill amount."
        ) from exc
    if not math.isfinite(filled_amount) or filled_amount < 0:
        raise ValueError("TP cancellation evidence has an invalid fill amount.")
    if filled_amount == 0.0:
        # A zero fill with a positive (or non-numeric) cost is contradictory
        # evidence; reject it instead of clearing TP metadata on a fill
        # claim the exchange did not make.
        raw_zero_cost = exchange_status.get("cost")
        if raw_zero_cost is not None:
            if isinstance(raw_zero_cost, bool):
                raise ValueError("TP cancellation evidence has an invalid cost.")
            try:
                zero_cost = float(raw_zero_cost)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "TP cancellation evidence has an invalid cost."
                ) from exc
            if not math.isfinite(zero_cost) or zero_cost < 0:
                raise ValueError("TP cancellation evidence has an invalid cost.")
            if zero_cost > 0:
                raise ValueError(
                    "TP cancellation evidence reports a zero fill with positive cost."
                )
        return 0.0, 0.0, 0.0
    raw_cost = exchange_status.get("cost")
    if raw_cost is not None:
        if isinstance(raw_cost, bool):
            raise ValueError("TP cancellation evidence has an invalid cost.")
        try:
            cost = float(raw_cost)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("TP cancellation evidence has an invalid cost.") from exc
        if not math.isfinite(cost) or cost < 0:
            raise ValueError("TP cancellation evidence has an invalid cost.")
        if cost > 0:
            average_price = cost / filled_amount
            if not math.isfinite(average_price) or average_price <= 0:
                raise ValueError("TP cancellation evidence has unusable proceeds.")
            return filled_amount, average_price, cost
    # Recovery (has_reliable_cancel_evidence) requires confirmed
    # proceeds from cost or average; the live path must agree, so the
    # limit ``price`` alone is never used as execution evidence.
    for key in ("average",):
        raw_price = exchange_status.get(key)
        if raw_price is None:
            continue
        if isinstance(raw_price, bool):
            raise ValueError("TP cancellation evidence has an invalid execution price.")
        try:
            average_price = float(raw_price)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                "TP cancellation evidence has an invalid execution price."
            ) from exc
        if not math.isfinite(average_price) or average_price <= 0:
            raise ValueError("TP cancellation evidence has an invalid execution price.")
        proceeds = filled_amount * average_price
        if not math.isfinite(proceeds) or proceeds <= 0:
            raise ValueError("TP cancellation evidence has unusable proceeds.")
        return filled_amount, average_price, proceeds
    raise ValueError(
        "TP cancellation evidence reports a positive fill without usable proceeds."
    )


async def persist_tp_limit_cancellation(
    symbol: str,
    exchange_status: dict[str, Any] | None,
    *,
    placement_operation_id: str | None = None,
    resolution: QuarantineResolution | None = None,
    recovery: bool = False,
    recovery_deal_id: str | None = None,
    recovery_tp_order_id: str | None = None,
    trades: Any | None = None,
) -> bool:
    """Atomically record a cancel fill, clear TP metadata, and persist intent.

    The orders-side twin of :func:`persist_tp_limit_arming` (design doc
    violation #7): cancellation accounting applies exactly once inside the
    placement-intent state machine. ``ValueError`` from invalid evidence or
    invalid recovery totals propagates before any write; database failures
    return ``False`` after one incident log. ``trades`` is the optional
    ledger collaborator whose cached trade reads are invalidated after a
    committed write.
    """
    status = exchange_status or {}
    filled_amount, average_price, proceeds = _parse_tp_cancellation_evidence(
        exchange_status
    )

    async def _persist_tp_limit_cancellation() -> bool:
        async with in_transaction() as conn:
            await validate_repair_target_in_transaction(resolution, conn, symbol=symbol)
            open_trade = (
                await model.OpenTrades.filter(symbol=symbol).using_db(conn).first()
            )
            # Amount consistency, matching recovery's
            # has_reliable_cancel_evidence: a fill cannot exceed the
            # governing request (the owning intent, else the armed TP
            # amount on the open trade), whether or not the evidence
            # carries a submitted amount.
            requested: float | None = None
            intent: Any = None
            if placement_operation_id:
                intent = (
                    await model.PlacementIntent.filter(
                        operation_id=placement_operation_id
                    )
                    .using_db(conn)
                    .first()
                )
                if intent is not None and intent.requested_amount:
                    requested = float(intent.requested_amount)
            if requested is None and open_trade is not None:
                armed_amount = getattr(open_trade, "tp_limit_order_amount", None)
                if armed_amount:
                    requested = float(armed_amount)
            if requested is not None and filled_amount > requested:
                raise ValueError(
                    "TP cancellation evidence fill exceeds the requested amount."
                )
            raw_amount = status.get("amount")
            if raw_amount is not None:
                if isinstance(raw_amount, bool):
                    raise ValueError("TP cancellation evidence has an invalid amount.")
                try:
                    submitted_amount = float(raw_amount)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(
                        "TP cancellation evidence has an invalid amount."
                    ) from exc
                if (
                    not math.isfinite(submitted_amount)
                    or submitted_amount <= 0
                    or filled_amount > submitted_amount
                ):
                    raise ValueError(
                        "TP cancellation evidence fill exceeds the submitted amount."
                    )
                if requested is not None and (
                    submitted_amount > requested
                    or requested - submitted_amount > max(0.01, 0.01 * requested)
                ):
                    raise ValueError(
                        "TP cancellation evidence amount conflicts with "
                        "the requested amount."
                    )
            # Identity: evidence for a different order must never book
            # against or clear the armed TP order on this trade. The
            # owning intent's exchange_order_id is the governing identity
            # even when arming never persisted TP metadata (compensation),
            # where tp_limit_order_id is None by definition.
            governing_order_id = (
                open_trade.tp_limit_order_id
                if open_trade is not None and open_trade.tp_limit_order_id
                else (intent.exchange_order_id if intent is not None else None)
            )
            evidence_symbol = str(status.get("symbol") or "").strip()
            if evidence_symbol and evidence_symbol != symbol:
                raise ValueError("TP cancellation evidence is for a different symbol.")
            evidence_side = str(status.get("side") or "").strip().lower()
            if evidence_side and evidence_side != "sell":
                raise ValueError("TP cancellation evidence is not a sell order.")
            if governing_order_id:
                evidence_id = str(status.get("id") or "").strip()
                if evidence_id and evidence_id != governing_order_id:
                    raise ValueError(
                        "TP cancellation evidence is for a different order."
                    )
                if (
                    intent is not None
                    and intent.exchange_order_id
                    and intent.exchange_order_id != governing_order_id
                ):
                    raise ValueError("TP cancellation intent is for a different order.")
            if open_trade is None:
                if resolution is not None or recovery:
                    raise ValueError(
                        "Cannot recover a cancellation without an open trade."
                    )
                if filled_amount > 0:
                    # A confirmed partial fill with no owning trade cannot be
                    # booked or cleared; keep the intent recoverable instead
                    # of completing a cancellation that records no sale.
                    raise ValueError(
                        "Cannot record a TP cancellation fill without an open trade."
                    )
                await mark_placement_persisted_in_transaction(
                    placement_operation_id,
                    conn,
                )
                return placement_operation_id is not None

            if recovery:
                if (
                    not recovery_deal_id
                    or open_trade.deal_id != recovery_deal_id
                    or not recovery_tp_order_id
                    or open_trade.tp_limit_order_id not in (None, recovery_tp_order_id)
                ):
                    raise ValueError(
                        "Cancellation recovery cannot verify its deal and TP order."
                    )
                if open_trade.tp_limit_order_id is None and not (
                    await is_verified_compensation_cancel(
                        conn,
                        operation_id=str(placement_operation_id or ""),
                        symbol=symbol,
                        exchange_order_id=recovery_tp_order_id,
                        deal_id=recovery_deal_id,
                    )
                ):
                    raise ValueError(
                        "Cancellation recovery cannot verify its deal and TP order."
                    )
                if filled_amount > 0:
                    await _validate_recovered_partial_sell(
                        conn=conn,
                        open_trade=open_trade,
                        symbol=symbol,
                        recovery_deal_id=recovery_deal_id,
                        order_ids=[recovery_tp_order_id],
                        sold_amount=filled_amount,
                        sold_proceeds=proceeds,
                    )
            if recovery or resolution is not None:
                already_sold = float(open_trade.sold_amount or 0.0)
                already_realized = float(open_trade.sold_proceeds or 0.0)
                values = (filled_amount, proceeds, already_sold, already_realized)
                if (
                    not all(math.isfinite(value) and value >= 0 for value in values)
                    or not math.isfinite(already_sold + filled_amount)
                    or not math.isfinite(already_realized + proceeds)
                    or (
                        filled_amount > 0
                        and (
                            not math.isfinite(average_price)
                            or average_price <= 0
                            or proceeds <= 0
                        )
                    )
                ):
                    raise ValueError("Cancellation recovery has invalid fill totals.")
            deal_id = open_trade.deal_id or _create_deal_id()
            updates: dict[str, Any] = {
                "deal_id": deal_id,
                "tp_limit_order_id": None,
                "tp_limit_order_price": None,
                "tp_limit_order_amount": None,
                "tp_limit_order_armed_at": None,
            }
            if filled_amount > 0:
                updates.update(
                    {
                        "sold_amount": F("sold_amount") + filled_amount,
                        "sold_proceeds": F("sold_proceeds") + proceeds,
                    }
                )
                timestamp = status.get("timestamp")
                await model.TradeExecutions.create(
                    **(
                        await _build_trade_execution_payload(
                            deal_id,
                            {
                                "symbol": str(status.get("symbol") or symbol),
                                "side": str(status.get("side") or "sell"),
                                "role": "partial_sell",
                                "timestamp": (
                                    str(int(timestamp)) if timestamp is not None else ""
                                ),
                                "price": average_price,
                                "amount": filled_amount,
                                "ordersize": proceeds,
                                "fee": 0.0,
                                "order_id": (
                                    str(status.get("id"))
                                    if status.get("id") is not None
                                    else None
                                ),
                                "order_type": "limit",
                            },
                            role="partial_sell",
                            conn=conn,
                        )
                    ),
                    using_db=conn,
                )
            await (
                model.OpenTrades.filter(symbol=symbol).using_db(conn).update(**updates)
            )
            await mark_placement_persisted_in_transaction(
                placement_operation_id,
                conn,
                **({"resolution": resolution} if resolution else {}),
            )
            return True

    try:
        persisted = bool(
            await run_sqlite_write_with_retry(
                _persist_tp_limit_cancellation,
                f"persisting proactive TP cancellation for {symbol}",
            )
        )
    except BaseORMException as exc:
        logging.error(
            "Error clearing proactive TP limit order for %s. Cause: %s",
            symbol,
            exc,
        )
        return False
    if persisted and trades is not None:
        await trades.invalidate_trade_caches()
    return persisted


async def persist_unsellable_remainder(
    symbol: str,
    payload: UnsellableTradePersistenceRecord,
    *,
    partial_amount: float = 0.0,
    partial_proceeds: float = 0.0,
    lot_step: float | None = None,
    sell_executions: Iterable[Mapping[str, Any]] | None = None,
    closed_trade_payload: ClosedTradeSummaryRecord | None = None,
    placement_operation_id: str | None = None,
    placement_operation_ids: Iterable[str] | None = None,
    audit_only_operation_ids: Iterable[str] | None = None,
    resolution: QuarantineResolution | None = None,
    recovery_deal_id: str | None = None,
    recovery_tp_order_id: str | None = None,
) -> float | None:
    """Atomically persist a partial close, remainder, and placement state.

    ``placement_operation_id``/``placement_operation_ids`` name executed
    orders whose intents are marked persisted in this transaction.
    ``audit_only_operation_ids`` name terminal ``REJECTED`` intents that
    must stay untouched (their rejection is the audit record); they are
    validated in-transaction and never marked persisted.
    ``recovery_deal_id``/``recovery_tp_order_id`` bind a recovered
    unsellable fill to the deal and armed TP it belongs to; the archive
    refuses to close a different deal for the same symbol.
    """
    # Materialize once: callers may pass one-shot iterables, and the
    # overlap check, in-transaction validation, and PERSISTED marking
    # (including SQLite retries) must all see the same ids.
    materialized_placement_operation_ids = list(placement_operation_ids or ())
    materialized_audit_only_operation_ids = list(audit_only_operation_ids or ())
    if resolution is not None and materialized_audit_only_operation_ids:
        raise ValueError("Repair resolution cannot combine with audit-only placements.")
    executed_ids = {
        str(operation_id).strip()
        for operation_id in _placement_operation_ids(
            placement_operation_id, materialized_placement_operation_ids
        )
        if str(operation_id or "").strip()
    }
    if executed_ids & set(
        _normalized_audit_only_operation_ids(materialized_audit_only_operation_ids)
    ):
        raise ValueError("Audit-only placements cannot also be marked as executed.")
    execution_rows = [
        execution
        for execution in (sell_executions or [])
        if isinstance(execution, Mapping)
    ]

    async def _persist_unsellable_remainder() -> float | None:
        nonlocal payload, closed_trade_payload, lot_step
        async with in_transaction() as conn:
            await validate_repair_target_in_transaction(resolution, conn, symbol=symbol)
            await _validate_audit_only_placements_in_transaction(
                materialized_audit_only_operation_ids, conn, symbol=symbol
            )
            deal_id, history_complete = await _resolve_open_deal_state(symbol, conn)
            open_trade = (
                await model.OpenTrades.filter(symbol=symbol).using_db(conn).first()
            )
            if resolution is not None and open_trade is None:
                raise ValueError("Cannot repair a sell without an open trade.")
            if open_trade is None:
                # A remainder is archived against its open deal; with no
                # open trade the deal was already archived or closed, and
                # inventing a new deal id would duplicate the archive.
                raise ValueError(
                    "Cannot archive an unsellable remainder without an open trade."
                )
            if recovery_deal_id is not None or recovery_tp_order_id is not None:
                if not recovery_deal_id or open_trade.deal_id != recovery_deal_id:
                    raise ValueError(
                        "Unsellable remainder recovery cannot verify its deal."
                    )
                # Market-sell recovery supplies no TP id: an armed TP on
                # the open trade is a different, still-live order, and
                # archiving would delete its tracking. Mirror the
                # ordinary partial-recovery guard.
                active_tp = open_trade.tp_limit_order_id
                if active_tp and active_tp != recovery_tp_order_id:
                    raise ValueError(
                        "Unsellable remainder recovery cannot clear a different "
                        "TP order."
                    )

            # The archive deletes every trade row, so the remainder must
            # account for the whole sellable inventory. Derive bought
            # symbol-wide from the Trades ledger (OpenTrades lags safety
            # buys; CSV rows have no deal_id). Prior sold is the larger
            # of bookkeeping and booked executions; no-ledger positions
            # fall back to the open-trade amount. Sum per row in Decimal:
            # a database float SUM drifts (0.1 + 0.2 is 0.30000000000000004).
            bought_rows = await (
                model.Trades.filter(symbol=symbol)
                .using_db(conn)
                .values_list("amount", "ordersize")
            )
            bought_total_decimal = sum(
                (Decimal(str(amount or 0.0)) for amount, _ in bought_rows),
                Decimal(0),
            )
            bought_cost_decimal = sum(
                (Decimal(str(ordersize or 0.0)) for _, ordersize in bought_rows),
                Decimal(0),
            )
            # Only the exact exchange lot step threaded from the sell
            # path is authoritative. Stored precision is decimal places
            # of historical amounts (a CSV "1.2" is precision 1), which
            # says nothing about the exchange's current lot size, so no
            # rounded discrepancy is accepted without a threaded step;
            # the guard then requires an exact remainder.
            if positive_finite_number(lot_step):
                step_decimal = Decimal(str(lot_step))
            else:
                step_decimal = None
            bought_total = float(bought_total_decimal)
            bought_cost = float(bought_cost_decimal)
            if bought_total_decimal > 0:
                base_total_decimal = bought_total_decimal
            else:
                base_total_decimal = Decimal(str(open_trade.amount or 0.0))
            execution_totals_rows = await (
                model.TradeExecutions.filter(deal_id=deal_id, side="sell")
                .using_db(conn)
                .values_list("amount", "ordersize")
            )
            execution_sold_decimal = sum(
                (Decimal(str(amount or 0.0)) for amount, _ in execution_totals_rows),
                Decimal(0),
            )
            execution_sold = float(execution_sold_decimal)
            execution_proceeds = float(
                sum(
                    (
                        Decimal(str(ordersize or 0.0))
                        for _, ordersize in execution_totals_rows
                    ),
                    Decimal(0),
                )
            )
            booked_sold = float(open_trade.sold_amount or 0.0)
            # Booked executions and open-trade bookkeeping must agree;
            # archiving on a stale sold total would drop realized sales
            # from the closed-trade summary.
            if execution_sold - booked_sold > max(1e-9, abs(booked_sold) * 0.02):
                raise ValueError(
                    "Cannot archive an unsellable remainder: booked sell "
                    f"executions ({execution_sold}) exceed the open trade's "
                    f"sold amount ({booked_sold})."
                )
            prior_sold = float(max(Decimal(str(booked_sold)), execution_sold_decimal))
            # Snap only float-representation drift: a 1e-9 relative
            # band discards 0.5 units of booked sales at 1e9 scale.
            if execution_totals_rows and abs(
                Decimal(str(booked_sold)) - execution_sold_decimal
            ) <= decimal_error_tolerance(execution_sold_decimal):
                # Booked totals accumulate in float and drift by
                # ~1e-16 relative (0.1 + 0.2 is
                # 0.30000000000000004); snap insignificant drift to
                # the exact decimal execution total.
                prior_sold = execution_sold
            # Subtract in decimal arithmetic: float subtraction lands
            # just below exact lot boundaries (0.7 - 0.2 is
            # 0.49999999999999994) and would floor one step too low.
            expected_decimal = (
                base_total_decimal
                - Decimal(str(prior_sold))
                - Decimal(str(partial_amount))
            )
            expected_remaining = float(expected_decimal)
            actual_remaining = float(payload.get("amount") or 0.0)
            if step_decimal is not None:
                # Accept an exact remainder, or the expected remainder
                # as the exchange would round it (floored or nearest
                # lot step); a cap even one step below is not rounding.
                # Decimal arithmetic avoids float landing just below an
                # exact boundary (1000.0 / 1e-5 is 99999999.99999999);
                # snap remainders within float-drift scale of a boundary
                # (e.g. fee-subtraction drift) onto it first.
                units = expected_decimal / step_decimal
                nearest_unit = units.quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
                # Snap only within operand float error, scaled by
                # 1/step: drift comes from the purchase/sold
                # operands (~0.3), amplified by a fine lot step
                # (1e-5) into ~3e-12 of a lot, while ulp(units)
                # alone (~9e-16) would miss it and let the floor
                # candidate accept a balance-capped report. A
                # relative band would erase a real fractional lot
                # at large lot counts.
                snap_tolerance = max(
                    Decimal("1e-12"),
                    decimal_error_tolerance(units),
                    Decimal(
                        str(
                            operand_ulp(
                                float(base_total_decimal),
                                float(prior_sold),
                                float(partial_amount),
                            )
                        )
                    )
                    * 8
                    / step_decimal,
                )
                if abs(units - nearest_unit) <= snap_tolerance:
                    expected_decimal = nearest_unit * step_decimal
                    expected_remaining = float(expected_decimal)
                rounded_candidates = (
                    float(
                        (expected_decimal / step_decimal).to_integral_value(
                            rounding=ROUND_FLOOR
                        )
                        * step_decimal
                    ),
                    float(
                        (expected_decimal / step_decimal).quantize(
                            Decimal(1), rounding=ROUND_HALF_EVEN
                        )
                        * step_decimal
                    ),
                )
                # Keep the acceptance tolerance below one lot step:
                # a fixed 1e-9 band spans several steps for sub-nanounit
                # lot steps and would accept a capped report.
                lot_tolerance = min(1e-9, float(step_decimal) / 10.0)
                within = abs(
                    actual_remaining - expected_remaining
                ) <= lot_tolerance or any(
                    abs(actual_remaining - candidate) <= lot_tolerance
                    for candidate in rounded_candidates
                )
            else:
                # No lot-step evidence: only an exact remainder
                # distinguishes archival from a balance-capped
                # attempt, so fail closed on any discrepancy.
                # Tolerance is eight ULPs of the expected value:
                # a fixed or relative band would swallow real
                # sub-nanounit inventory or a whole-unit cap.
                exact_tolerance = decimal_error_tolerance(expected_decimal)
                within = (
                    abs(expected_decimal - Decimal(str(actual_remaining)))
                    <= exact_tolerance
                )
            if (
                not math.isfinite(expected_remaining)
                or not math.isfinite(actual_remaining)
                or expected_remaining < 0
                or actual_remaining < 0
                or not within
            ):
                raise ValueError(
                    "Cannot archive an unsellable remainder that does not "
                    "account for the whole sellable inventory: "
                    f"expected {expected_remaining}, got {actual_remaining}."
                )
            # Restore the complete remainder so precision rounding or a
            # stale snapshot is not archived permanently. The amount is
            # restored even when the buy ledger is absent (positions
            # backed solely by OpenTrades); only the cost derivation
            # needs the ledger. A restored remainder that is itself
            # sellable at the current price was misclassified by
            # upstream float truncation and must not be archived.
            payload = dict(payload)
            min_notional = payload.get("unsellable_min_notional")
            if min_notional is not None and not positive_finite_number(min_notional):
                # A present-but-invalid minimum is malformed
                # classification evidence, not an absent one.
                raise ValueError(
                    "Cannot archive an unsellable remainder with an "
                    "invalid minimum notional."
                )
            if (
                min_notional is None
                and payload.get("unsellable_reason") != "amount_precision"
            ):
                # Non-precision classifications need a positive
                # finite minimum to verify against; a missing
                # minimum (e.g. a filter-failure unsellable flag)
                # is not evidence the remainder cannot be sold.
                raise ValueError(
                    "Cannot archive an unsellable remainder without a minimum notional."
                )
            if (
                min_notional is None
                and payload.get("unsellable_reason") == "amount_precision"
                and (step_decimal is None or expected_decimal >= step_decimal)
            ):
                # Precision classifications carry no minimum; the
                # remainder must still be below one lot step, or
                # the executable quantity could be sellable.
                raise ValueError(
                    "Cannot archive an amount-precision remainder "
                    f"without a sub-lot-step proof: {expected_decimal} "
                    f"(lot step {step_decimal})."
                )
            if isinstance(min_notional, (int, float)):
                # Gate on the sell-time reference price, never the
                # stale entry price in current_price. Without a
                # sell-time price the classification cannot be
                # verified, so fail closed and let the partial book
                # and the remainder retry.
                reference_price = payload.get("reference_price")
                if not positive_finite_number(reference_price):
                    raise ValueError(
                        "Cannot archive an unsellable remainder without a "
                        "sell-time reference price."
                    )
                # Value only the exchange-executable quantity, in
                # decimal arithmetic: the full restored inventory
                # includes fractions the exchange cannot sell, and
                # a float notional (28.999999999999996 for an exact
                # 29.0) would archive a position at the minimum.
                executable_decimal = (
                    (expected_decimal / step_decimal).to_integral_value(
                        rounding=ROUND_FLOOR
                    )
                    * step_decimal
                    if step_decimal is not None
                    else expected_decimal
                )
                if executable_decimal * Decimal(str(reference_price)) >= Decimal(
                    str(min_notional)
                ):
                    raise ValueError(
                        "Cannot archive a remainder that is sellable at "
                        f"the reference price: {executable_decimal} "
                        f"executable units worth "
                        f"{executable_decimal * Decimal(str(reference_price))} "
                        f"(minimum notional {min_notional})."
                    )
            payload["amount"] = expected_remaining
            if bought_total > 0 and bought_cost > 0:
                summary_payload_cost = bought_cost * expected_remaining / bought_total
                payload["cost"] = summary_payload_cost
            else:
                # No ledger: re-derive the remainder cost from the
                # open-trade average and the reconciled expected
                # remainder. The caller's cost was derived from the
                # booked sold amount, which can lag the execution
                # ledger that the guard just reconciled against;
                # keeping it would misallocate realized cost.
                open_cost = float(open_trade.cost or 0.0)
                open_amount = float(open_trade.amount or 0.0)
                if open_cost > 0 and open_amount > 0:
                    summary_payload_cost = open_cost * expected_remaining / open_amount
                else:
                    summary_payload_cost = float(payload.get("cost") or 0.0)
                payload["cost"] = summary_payload_cost
            payload["avg_price"] = (
                summary_payload_cost / expected_remaining
                if expected_remaining > 0
                else 0.0
            )
            current_price = float(payload.get("current_price") or 0.0)
            payload["profit"] = (
                current_price * expected_remaining - summary_payload_cost
            )
            payload["profit_percent"] = (
                ((current_price - payload["avg_price"]) / payload["avg_price"]) * 100
                if payload["avg_price"]
                else 0.0
            )
            # Reconcile the closed summary independently of buy-ledger
            # availability: positions backed solely by OpenTrades still
            # carry realized sales that must reach the summary before
            # the open trade is deleted. Without a ledger, the open
            # trade's own totals are the only cost source.
            total_cost = bought_cost
            total_amount = bought_total
            if not (total_cost > 0 and total_amount > 0):
                total_cost = float(open_trade.cost or 0.0)
                total_amount = float(open_trade.amount or 0.0)
            if closed_trade_payload is not None and total_cost > 0 and total_amount > 0:
                closed_trade_payload = dict(closed_trade_payload)
                sold_cost = total_cost - summary_payload_cost
                closed_trade_payload["cost"] = sold_cost
                closed_trade_payload["avg_price"] = total_cost / total_amount
                # Recompute profit only from authoritative proceeds:
                # booked executions plus this partial, or the open
                # trade's booked proceeds when executions do not
                # cover booked sold. Without a price source, keep
                # the upstream profit intact.
                if (
                    execution_proceeds > 0
                    or float(closed_trade_payload.get("tp_price") or 0.0) > 0
                ):
                    prior_proceeds = (
                        execution_proceeds
                        if execution_sold >= booked_sold
                        else float(open_trade.sold_proceeds or 0.0)
                    )
                    proceeds = prior_proceeds + float(partial_proceeds or 0.0)
                    if proceeds <= 0:
                        proceeds = float(
                            closed_trade_payload.get("tp_price") or 0.0
                        ) * float(closed_trade_payload.get("amount") or 0.0)
                    # Keep the closed summary on the same
                    # authoritative totals as the cost/profit
                    # rewrite, so a stale booked sold amount does
                    # not leave the record understating what sold.
                    sold_total = prior_sold + float(partial_amount or 0.0)
                    closed_trade_payload["amount"] = sold_total
                    closed_trade_payload["tp_price"] = (
                        proceeds / sold_total if sold_total > 0 else 0.0
                    )
                    closed_trade_payload["profit"] = proceeds - sold_cost
                    closed_trade_payload["profit_percent"] = (
                        ((proceeds - sold_cost) / sold_cost) * 100 if sold_cost else 0.0
                    )
            if partial_amount > 0:
                history_complete = history_complete and bool(execution_rows)
                ledger_rows = execution_rows or [
                    {
                        "symbol": symbol,
                        "side": "sell",
                        "role": "partial_sell",
                        "timestamp": "",
                        "price": (
                            float(partial_proceeds) / float(partial_amount)
                            if float(partial_amount) > 0
                            else 0.0
                        ),
                        "amount": float(partial_amount),
                        "ordersize": float(partial_proceeds),
                        "fee": 0.0,
                    }
                ]
                for execution in ledger_rows:
                    if float(execution.get("amount") or 0.0) <= 0:
                        continue
                    await model.TradeExecutions.create(
                        **(
                            await _build_trade_execution_payload(
                                deal_id,
                                execution,
                                role=str(execution.get("role") or "partial_sell"),
                                conn=conn,
                            )
                        ),
                        using_db=conn,
                    )

            if closed_trade_payload is not None:
                summary_payload = dict(closed_trade_payload)
                summary_payload["deal_id"] = deal_id
                summary_payload["lifecycle_mode"] = (
                    open_trade.lifecycle_mode if open_trade is not None else None
                )
                summary_payload["execution_history_complete"] = history_complete
                await model.ClosedTrades.create(
                    **summary_payload,
                    using_db=conn,
                )
                # This path also terminates the managed deal after a sell, even
                # when precision/minimum-notional dust remains in the archive.

            summary_payload = dict(payload)
            summary_payload["deal_id"] = deal_id
            summary_payload["execution_history_complete"] = history_complete
            await model.UnsellableTrades.create(**summary_payload, using_db=conn)
            await model.Trades.filter(symbol=symbol).using_db(conn).delete()
            await model.OpenTrades.filter(symbol=symbol).using_db(conn).delete()
            await mark_placements_persisted_in_transaction(
                _placement_operation_ids(
                    placement_operation_id,
                    materialized_placement_operation_ids,
                ),
                conn,
                **({"resolution": resolution} if resolution else {}),
            )
        return float(payload.get("amount") or 0.0)

    committed_amount = await run_sqlite_write_with_retry(
        _persist_unsellable_remainder,
        f"persisting unsellable remainder for {symbol}",
    )
    await invalidate_analytics_overview_cache()
    return committed_amount
