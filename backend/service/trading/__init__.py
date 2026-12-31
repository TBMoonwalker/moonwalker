"""Shared trading definitions and calculations with the surface kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the shared vocabulary
resolves on first attribute access, while deep paths serve internal
arrows, tests, and guards. The package is a leaf — its members use only
the standard library and it imports no other first-party context — and
``model`` may import only this context within the service layer
(backend/tests/test_context_dependency_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.trading.accumulation_identity import (
        AccumulationIdentity as AccumulationIdentity,
    )
    from service.trading.accumulation_identity import (
        AccumulationLifecycle as AccumulationLifecycle,
    )
    from service.trading.accumulation_identity import (
        AccumulationStateError as AccumulationStateError,
    )
    from service.trading.bounded_decimal import canonical_decimal as canonical_decimal
    from service.trading.lifecycle_types import TradeCloseReason as TradeCloseReason
    from service.trading.lifecycle_types import TradeExposureState as TradeExposureState
    from service.trading.lifecycle_types import TradeLifecycleMode as TradeLifecycleMode
    from service.trading.lifecycle_types import (
        normalize_close_reason as normalize_close_reason,
    )
    from service.trading.lifecycle_types import (
        parse_lifecycle_mode as parse_lifecycle_mode,
    )
    from service.trading.lifecycle_types import (
        resolve_mission_pause_fields as resolve_mission_pause_fields,
    )
    from service.trading.numeric import coerce_finite_number as coerce_finite_number
    from service.trading.numeric import (
        decimal_error_tolerance as decimal_error_tolerance,
    )
    from service.trading.numeric import float_error_tolerance as float_error_tolerance
    from service.trading.numeric import is_finite_number as is_finite_number
    from service.trading.numeric import operand_ulp as operand_ulp
    from service.trading.numeric import positive_finite_number as positive_finite_number
    from service.trading.recovery_sizing import (
        DEFAULT_EXECUTION_DRIFT_ATR_FRACTION as DEFAULT_EXECUTION_DRIFT_ATR_FRACTION,
    )
    from service.trading.recovery_sizing import (
        DEFAULT_EXECUTION_DRIFT_MAX_PERCENT as DEFAULT_EXECUTION_DRIFT_MAX_PERCENT,
    )
    from service.trading.recovery_sizing import (
        DEFAULT_EXECUTION_DRIFT_MIN_PERCENT as DEFAULT_EXECUTION_DRIFT_MIN_PERCENT,
    )
    from service.trading.recovery_sizing import (
        DEFAULT_RECOVERY_MAX_DEAL_QUOTE as DEFAULT_RECOVERY_MAX_DEAL_QUOTE,
    )
    from service.trading.recovery_sizing import LEGACY_SIZING_MODE as LEGACY_SIZING_MODE
    from service.trading.recovery_sizing import (
        RECOVERY_SHADOW_MODE as RECOVERY_SHADOW_MODE,
    )
    from service.trading.recovery_sizing import (
        RECOVERY_SIZING_MODES as RECOVERY_SIZING_MODES,
    )
    from service.trading.recovery_sizing import (
        RECOVERY_TARGET_MODE as RECOVERY_TARGET_MODE,
    )
    from service.trading.recovery_sizing import (
        TRADING_ATR_TIMEFRAME as TRADING_ATR_TIMEFRAME,
    )
    from service.trading.recovery_sizing import (
        RecoverySizingPolicy as RecoverySizingPolicy,
    )
    from service.trading.recovery_sizing import (
        normalize_recovery_sizing_mode as normalize_recovery_sizing_mode,
    )
    from service.trading.recovery_sizing import (
        resolve_recovery_atr_timeframe as resolve_recovery_atr_timeframe,
    )
    from service.trading.trade_lifecycle_config import (
        TradeModeConfigError as TradeModeConfigError,
    )
    from service.trading.trade_lifecycle_config import (
        TradeModeConfigErrorCode as TradeModeConfigErrorCode,
    )
    from service.trading.trade_lifecycle_config import (
        TradeModeErrorPayload as TradeModeErrorPayload,
    )
    from service.trading.trade_lifecycle_config import (
        build_invalid_backup_shape_error as build_invalid_backup_shape_error,
    )
    from service.trading.trade_math import calculate_order_size as calculate_order_size
    from service.trading.trade_math import (
        calculate_so_percentage as calculate_so_percentage,
    )
    from service.trading.trade_math import count_decimal_places as count_decimal_places
    from service.trading.trade_math import (
        format_trade_datetime as format_trade_datetime,
    )
    from service.trading.trade_math import (
        has_fee_inclusive_cost as has_fee_inclusive_cost,
    )
    from service.trading.trade_math import (
        normalize_trade_datetime as normalize_trade_datetime,
    )
    from service.trading.trade_math import parse_date_to_ms as parse_date_to_ms
    from service.trading.trade_math import (
        trade_datetime_from_ms as trade_datetime_from_ms,
    )
    from service.trading.trading_contracts import BuyIntent as BuyIntent
    from service.trading.trading_contracts import SellIntent as SellIntent

__all__ = [
    "AccumulationIdentity",
    "AccumulationLifecycle",
    "AccumulationStateError",
    "BuyIntent",
    "DEFAULT_EXECUTION_DRIFT_ATR_FRACTION",
    "DEFAULT_EXECUTION_DRIFT_MAX_PERCENT",
    "DEFAULT_EXECUTION_DRIFT_MIN_PERCENT",
    "DEFAULT_RECOVERY_MAX_DEAL_QUOTE",
    "LEGACY_SIZING_MODE",
    "RECOVERY_SHADOW_MODE",
    "RECOVERY_SIZING_MODES",
    "RECOVERY_TARGET_MODE",
    "RecoverySizingPolicy",
    "SellIntent",
    "TRADING_ATR_TIMEFRAME",
    "TradeCloseReason",
    "TradeExposureState",
    "TradeLifecycleMode",
    "TradeModeConfigError",
    "TradeModeConfigErrorCode",
    "TradeModeErrorPayload",
    "build_invalid_backup_shape_error",
    "calculate_order_size",
    "calculate_so_percentage",
    "canonical_decimal",
    "coerce_finite_number",
    "count_decimal_places",
    "decimal_error_tolerance",
    "float_error_tolerance",
    "format_trade_datetime",
    "has_fee_inclusive_cost",
    "is_finite_number",
    "normalize_close_reason",
    "operand_ulp",
    "positive_finite_number",
    "normalize_recovery_sizing_mode",
    "normalize_trade_datetime",
    "parse_date_to_ms",
    "parse_lifecycle_mode",
    "resolve_mission_pause_fields",
    "resolve_recovery_atr_timeframe",
    "trade_datetime_from_ms",
]

_LAZY_EXPORTS = {
    "AccumulationIdentity": "service.trading.accumulation_identity",
    "AccumulationLifecycle": "service.trading.accumulation_identity",
    "AccumulationStateError": "service.trading.accumulation_identity",
    "BuyIntent": "service.trading.trading_contracts",
    "DEFAULT_EXECUTION_DRIFT_ATR_FRACTION": "service.trading.recovery_sizing",
    "DEFAULT_EXECUTION_DRIFT_MAX_PERCENT": "service.trading.recovery_sizing",
    "DEFAULT_EXECUTION_DRIFT_MIN_PERCENT": "service.trading.recovery_sizing",
    "DEFAULT_RECOVERY_MAX_DEAL_QUOTE": "service.trading.recovery_sizing",
    "LEGACY_SIZING_MODE": "service.trading.recovery_sizing",
    "RECOVERY_SHADOW_MODE": "service.trading.recovery_sizing",
    "RECOVERY_SIZING_MODES": "service.trading.recovery_sizing",
    "RECOVERY_TARGET_MODE": "service.trading.recovery_sizing",
    "RecoverySizingPolicy": "service.trading.recovery_sizing",
    "SellIntent": "service.trading.trading_contracts",
    "TRADING_ATR_TIMEFRAME": "service.trading.recovery_sizing",
    "TradeCloseReason": "service.trading.lifecycle_types",
    "TradeExposureState": "service.trading.lifecycle_types",
    "TradeLifecycleMode": "service.trading.lifecycle_types",
    "TradeModeConfigError": "service.trading.trade_lifecycle_config",
    "TradeModeConfigErrorCode": "service.trading.trade_lifecycle_config",
    "TradeModeErrorPayload": "service.trading.trade_lifecycle_config",
    "build_invalid_backup_shape_error": "service.trading.trade_lifecycle_config",
    "calculate_order_size": "service.trading.trade_math",
    "calculate_so_percentage": "service.trading.trade_math",
    "canonical_decimal": "service.trading.bounded_decimal",
    "count_decimal_places": "service.trading.trade_math",
    "format_trade_datetime": "service.trading.trade_math",
    "coerce_finite_number": "service.trading.numeric",
    "decimal_error_tolerance": "service.trading.numeric",
    "float_error_tolerance": "service.trading.numeric",
    "has_fee_inclusive_cost": "service.trading.trade_math",
    "is_finite_number": "service.trading.numeric",
    "operand_ulp": "service.trading.numeric",
    "positive_finite_number": "service.trading.numeric",
    "normalize_close_reason": "service.trading.lifecycle_types",
    "normalize_recovery_sizing_mode": "service.trading.recovery_sizing",
    "normalize_trade_datetime": "service.trading.trade_math",
    "parse_date_to_ms": "service.trading.trade_math",
    "parse_lifecycle_mode": "service.trading.lifecycle_types",
    "resolve_mission_pause_fields": "service.trading.lifecycle_types",
    "resolve_recovery_atr_timeframe": "service.trading.recovery_sizing",
    "trade_datetime_from_ms": "service.trading.trade_math",
}


def __getattr__(name: str) -> object:
    """Load a curated shared definition only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
