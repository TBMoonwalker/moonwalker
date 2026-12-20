"""Shared trade-lifecycle state constants and helpers."""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class TradeLifecycleMode(StrEnum):
    """Stable persistence values for mutually exclusive trade lifecycles."""

    CLASSIC_DCA = "classic_dca"
    ACCUMULATION = "accumulation"


def parse_lifecycle_mode(value: Any) -> TradeLifecycleMode:
    """Preserve legacy DCA defaults and reject unknown explicit modes."""
    if value is None or value == "":
        return TradeLifecycleMode.CLASSIC_DCA
    return TradeLifecycleMode(value)


class TradeExposureState(StrEnum):
    """Stable persistence values for active trade exposure state."""

    LONG_EXPOSED = "long_exposed"


class TradeCloseReason(StrEnum):
    """Stable persistence values for closed-trade semantics."""

    TAKE_PROFIT = "take_profit"
    TRAILING_TAKE_PROFIT = "trailing_take_profit"
    STOP_LOSS = "stop_loss"
    AUTOPILOT_TIMEOUT = "autopilot_timeout"
    MANUAL_SELL = "manual_sell"
    MANUAL_STOP = "manual_stop"


def normalize_close_reason(value: Any) -> str:
    """Return a stable close-reason persistence value.

    Any unrecognized value falls back to take profit, the terminal default for a
    completed sell leg.
    """
    normalized = str(value or "").strip().lower()
    for reason in TradeCloseReason:
        if normalized == reason.value:
            return reason.value
    return TradeCloseReason.TAKE_PROFIT.value


def resolve_mission_pause_fields(
    *,
    open_trade: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return normalized mission pause fields from existing persistence truth."""
    return {
        "automation_paused": bool((open_trade or {}).get("automation_paused", False)),
        "automation_paused_at": (
            str((open_trade or {}).get("automation_paused_at") or "").strip() or None
        ),
        "automation_pause_source": "open_trade" if open_trade else None,
    }
