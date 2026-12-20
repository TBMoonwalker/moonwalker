"""Required service-boundary contracts for trading intents and fills."""

from __future__ import annotations

from typing import Any, NotRequired, TypedDict


class BuyIntent(TypedDict):
    """Normalized buy request accepted by order orchestration."""

    ordersize: float
    symbol: str
    direction: str
    botname: str
    baseorder: bool
    safetyorder: bool
    order_count: int
    ordertype: str
    so_percentage: float | None
    side: str
    signal_name: NotRequired[str | None]
    strategy_name: NotRequired[str | None]
    strategy_slug: NotRequired[str | None]
    strategy_version: NotRequired[int | None]
    timeframe: NotRequired[str | None]
    metadata_json: NotRequired[str | None]
    baseline_order_size: NotRequired[float]
    entry_size_applied: NotRequired[bool]
    entry_size_reason_code: NotRequired[str | None]
    entry_size_fallback_applied: NotRequired[bool]
    entry_size_fallback_reason: NotRequired[str | None]
    operation_id: NotRequired[str]
    client_order_id: NotRequired[str]
    lifecycle_snapshot: NotRequired[dict[str, Any]]
    # The frozen t2 marking contract: real manual buys carry the exchange
    # order type as the top-level marker; strategy buys omit it.
    manual_order_type: NotRequired[str | None]
    _ai_entry_evaluation: NotRequired[Any]


class SellIntent(TypedDict):
    """Normalized sell request accepted by order orchestration."""

    symbol: str
    direction: str
    side: str
    type_sell: str
    actual_pnl: float
    total_cost: float
    current_price: float
    sell_reason: str
    strategy_name: NotRequired[str | None]
    strategy_slug: NotRequired[str | None]
    strategy_version: NotRequired[int | None]
    timeframe: NotRequired[str | None]
    operation_id: NotRequired[str]
    client_order_id: NotRequired[str]
    lifecycle_snapshot: NotRequired[dict[str, Any]]
    skip_tp_limit_cancel: NotRequired[bool]
    _exit_guard_canceled_zero_fill: NotRequired[bool]
    # Operator-exit close-while-armed guard markers (internal): the entry
    # requests the under-lock guard, the guard records a typed refusal.
    _operator_exit_guard: NotRequired[bool]
    _operator_close_block: NotRequired[tuple[str, str]]
    total_amount: NotRequired[float]
    requested_total_amount: NotRequired[float]
