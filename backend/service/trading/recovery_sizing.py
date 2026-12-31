"""Pure recovery-target safety-order sizing policy definitions."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

LEGACY_SIZING_MODE = "legacy_factors"
RECOVERY_SHADOW_MODE = "recovery_shadow"
RECOVERY_TARGET_MODE = "recovery_target"
TRADING_ATR_TIMEFRAME = "trading"
DEFAULT_RECOVERY_MAX_DEAL_QUOTE = 250.0
DEFAULT_EXECUTION_DRIFT_ATR_FRACTION = 0.25
DEFAULT_EXECUTION_DRIFT_MIN_PERCENT = 0.15
DEFAULT_EXECUTION_DRIFT_MAX_PERCENT = 0.5
RECOVERY_SIZING_MODES = frozenset(
    {
        LEGACY_SIZING_MODE,
        RECOVERY_SHADOW_MODE,
        RECOVERY_TARGET_MODE,
    }
)


def _float_value(value: Any, default: float) -> float:
    """Return a finite float or the supplied default."""
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if parsed != parsed or parsed in (float("inf"), float("-inf")):
        return default
    return parsed


def _bool_value(value: Any, default: bool) -> bool:
    """Return a normalized bool for typed config and persisted JSON values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes", "on"}:
            return True
        if normalized in {"false", "0", "no", "off"}:
            return False
    if value is None:
        return default
    return bool(value)


@dataclass(frozen=True)
class RecoverySizingPolicy:
    """Immutable recovery-target DCA policy snapshotted for one deal."""

    mode: str = LEGACY_SIZING_MODE
    atr_timeframe: str = "1h"
    atr_length: int = 14
    spacing_atr_multiplier: float = 3.0
    minimum_spacing_percent: float = 5.0
    spacing_step_scale: float = 1.6
    recovery_atr_multiplier: float = 5.5
    minimum_recovery_percent: float = 12.0
    maximum_recovery_percent: float = 30.0
    maximum_deal_quote: float = DEFAULT_RECOVERY_MAX_DEAL_QUOTE
    minimum_tp_improvement_percent: float = 5.0
    execution_guard_enabled: bool = True
    execution_drift_atr_fraction: float = DEFAULT_EXECUTION_DRIFT_ATR_FRACTION
    execution_drift_min_percent: float = DEFAULT_EXECUTION_DRIFT_MIN_PERCENT
    execution_drift_max_percent: float = DEFAULT_EXECUTION_DRIFT_MAX_PERCENT

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible policy snapshot."""
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "RecoverySizingPolicy":
        """Build a normalized policy from persisted JSON data."""
        values = payload or {}
        normalized_mode = normalize_recovery_sizing_mode(values.get("mode"))
        try:
            atr_length = max(2, int(values.get("atr_length", 14)))
        except (TypeError, ValueError):
            atr_length = 14
        minimum_recovery = max(
            0.0,
            _float_value(values.get("minimum_recovery_percent"), 12.0),
        )
        maximum_recovery = max(
            minimum_recovery,
            _float_value(values.get("maximum_recovery_percent"), 30.0),
        )
        execution_drift_min = max(
            0.0,
            _float_value(
                values.get("execution_drift_min_percent"),
                DEFAULT_EXECUTION_DRIFT_MIN_PERCENT,
            ),
        )
        execution_drift_max = max(
            execution_drift_min,
            _float_value(
                values.get("execution_drift_max_percent"),
                DEFAULT_EXECUTION_DRIFT_MAX_PERCENT,
            ),
        )
        return cls(
            mode=normalized_mode,
            atr_timeframe=str(values.get("atr_timeframe") or "1h").strip() or "1h",
            atr_length=atr_length,
            spacing_atr_multiplier=max(
                0.0,
                _float_value(values.get("spacing_atr_multiplier"), 3.0),
            ),
            minimum_spacing_percent=max(
                0.0,
                _float_value(values.get("minimum_spacing_percent"), 5.0),
            ),
            spacing_step_scale=max(
                1.0,
                _float_value(values.get("spacing_step_scale"), 1.6),
            ),
            recovery_atr_multiplier=max(
                0.0,
                _float_value(values.get("recovery_atr_multiplier"), 5.5),
            ),
            minimum_recovery_percent=minimum_recovery,
            maximum_recovery_percent=maximum_recovery,
            maximum_deal_quote=max(
                0.0,
                _float_value(
                    values.get("maximum_deal_quote"),
                    DEFAULT_RECOVERY_MAX_DEAL_QUOTE,
                ),
            ),
            minimum_tp_improvement_percent=max(
                0.0,
                _float_value(
                    values.get("minimum_tp_improvement_percent"),
                    5.0,
                ),
            ),
            execution_guard_enabled=_bool_value(
                values.get("execution_guard_enabled"),
                True,
            ),
            execution_drift_atr_fraction=max(
                0.0,
                _float_value(
                    values.get("execution_drift_atr_fraction"),
                    DEFAULT_EXECUTION_DRIFT_ATR_FRACTION,
                ),
            ),
            execution_drift_min_percent=execution_drift_min,
            execution_drift_max_percent=execution_drift_max,
        )


def normalize_recovery_sizing_mode(value: Any) -> str:
    """Return a supported recovery-sizing mode, defaulting to legacy."""
    normalized = str(value or "").strip().lower()
    if normalized in RECOVERY_SIZING_MODES:
        return normalized
    return LEGACY_SIZING_MODE


def resolve_recovery_atr_timeframe(
    config: dict[str, Any],
    *,
    trading_timeframe: str | None = None,
) -> str:
    """Resolve the ATR candle interval, inheriting the trading interval by default."""
    configured = str(
        config.get("dynamic_so_atr_timeframe", TRADING_ATR_TIMEFRAME) or ""
    ).strip()
    if configured.lower() not in {
        "",
        TRADING_ATR_TIMEFRAME,
        "inherit",
        "same_as_trading",
    }:
        return configured

    inherited = str(trading_timeframe or config.get("timeframe") or "1h").strip()
    return inherited or "1h"
