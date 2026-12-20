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
    "BuyIntent",
    "SellIntent",
    "TradeCloseReason",
    "TradeExposureState",
    "TradeLifecycleMode",
    "TradeModeConfigError",
    "TradeModeConfigErrorCode",
    "TradeModeErrorPayload",
    "build_invalid_backup_shape_error",
    "calculate_order_size",
    "calculate_so_percentage",
    "count_decimal_places",
    "format_trade_datetime",
    "has_fee_inclusive_cost",
    "normalize_close_reason",
    "normalize_trade_datetime",
    "parse_date_to_ms",
    "parse_lifecycle_mode",
    "resolve_mission_pause_fields",
    "trade_datetime_from_ms",
]

_LAZY_EXPORTS = {
    "BuyIntent": "service.trading.trading_contracts",
    "SellIntent": "service.trading.trading_contracts",
    "TradeCloseReason": "service.trading.lifecycle_types",
    "TradeExposureState": "service.trading.lifecycle_types",
    "TradeLifecycleMode": "service.trading.lifecycle_types",
    "TradeModeConfigError": "service.trading.trade_lifecycle_config",
    "TradeModeConfigErrorCode": "service.trading.trade_lifecycle_config",
    "TradeModeErrorPayload": "service.trading.trade_lifecycle_config",
    "build_invalid_backup_shape_error": "service.trading.trade_lifecycle_config",
    "calculate_order_size": "service.trading.trade_math",
    "calculate_so_percentage": "service.trading.trade_math",
    "count_decimal_places": "service.trading.trade_math",
    "format_trade_datetime": "service.trading.trade_math",
    "has_fee_inclusive_cost": "service.trading.trade_math",
    "normalize_close_reason": "service.trading.lifecycle_types",
    "normalize_trade_datetime": "service.trading.trade_math",
    "parse_date_to_ms": "service.trading.trade_math",
    "parse_lifecycle_mode": "service.trading.lifecycle_types",
    "resolve_mission_pause_fields": "service.trading.lifecycle_types",
    "trade_datetime_from_ms": "service.trading.trade_math",
}


def __getattr__(name: str) -> object:
    """Load a curated shared definition only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
