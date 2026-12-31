"""Strategy Builder public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches strategy services through
this public surface (backend/tests/test_strategy_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.strategies.capability import (
        REQUIRED_INDICATOR_METHODS as REQUIRED_INDICATOR_METHODS,
    )
    from service.strategies.capability import (
        filter_supported_strategies as filter_supported_strategies,
    )
    from service.strategies.capability import (
        get_accumulation_strategy_support_error as get_accumulation_strategy_support_error,
    )
    from service.strategies.capability import (
        get_configured_strategy_history_lookback_days as get_configured_strategy_history_lookback_days,
    )
    from service.strategies.capability import (
        get_configured_strategy_min_history_candles as get_configured_strategy_min_history_candles,
    )
    from service.strategies.capability import (
        get_strategy_min_history_candles as get_strategy_min_history_candles,
    )
    from service.strategies.capability import (
        get_strategy_support_error as get_strategy_support_error,
    )
    from service.strategies.capability import (
        get_supported_public_builtin_strategies as get_supported_public_builtin_strategies,
    )
    from service.strategies.catalog import BUILTIN_STRATEGIES as BUILTIN_STRATEGIES
    from service.strategies.catalog import (
        BUILTIN_STRATEGY_BY_SLUG as BUILTIN_STRATEGY_BY_SLUG,
    )
    from service.strategies.catalog import NODE_PALETTE as NODE_PALETTE
    from service.strategies.catalog import PUBLIC_BUILTIN_SLUGS as PUBLIC_BUILTIN_SLUGS
    from service.strategies.catalog import (
        STRATEGY_IR_SCHEMA_VERSION as STRATEGY_IR_SCHEMA_VERSION,
    )
    from service.strategies.catalog import SUPPORTED_INDICATORS as SUPPORTED_INDICATORS
    from service.strategies.catalog import BuiltinStrategySpec as BuiltinStrategySpec
    from service.strategies.charts import (
        StrategyChartIndicatorBuilder as StrategyChartIndicatorBuilder,
    )
    from service.strategies.conditions import candle_frame as candle_frame
    from service.strategies.conditions import evaluate_conditions as evaluate_conditions
    from service.strategies.conditions import graph_history as graph_history
    from service.strategies.conditions import indicator_history as indicator_history
    from service.strategies.conditions import indicator_series as indicator_series
    from service.strategies.ir import (
        validate_strategy_ir_document as validate_strategy_ir_document,
    )
    from service.strategies.persistence import build_builtin_ir as build_builtin_ir
    from service.strategies.persistence import (
        build_strategy_explanation as build_strategy_explanation,
    )
    from service.strategies.persistence import (
        create_blank_strategy as create_blank_strategy,
    )
    from service.strategies.persistence import (
        delete_custom_strategy as delete_custom_strategy,
    )
    from service.strategies.persistence import duplicate_strategy as duplicate_strategy
    from service.strategies.persistence import (
        get_strategy_detail as get_strategy_detail,
    )
    from service.strategies.persistence import (
        list_strategy_options as list_strategy_options,
    )
    from service.strategies.persistence import (
        list_strategy_summaries as list_strategy_summaries,
    )
    from service.strategies.persistence import (
        normalize_strategy_slug as normalize_strategy_slug,
    )
    from service.strategies.persistence import (
        promote_strategy_version as promote_strategy_version,
    )
    from service.strategies.persistence import (
        seed_builtin_strategies as seed_builtin_strategies,
    )
    from service.strategies.persistence import (
        validate_strategy_ir as validate_strategy_ir,
    )
    from service.strategies.presets import (
        regime_accumulation_graph as regime_accumulation_graph,
    )
    from service.strategies.runtime import (
        evaluate_strategy_graph as evaluate_strategy_graph,
    )
    from service.strategies.runtime import get_strategy_adapter as get_strategy_adapter
    from service.strategies.runtime import (
        load_accumulation_strategy_version as load_accumulation_strategy_version,
    )
    from service.strategies.runtime import (
        run_strategy_health_check as run_strategy_health_check,
    )

__all__ = [
    "BUILTIN_STRATEGIES",
    "BUILTIN_STRATEGY_BY_SLUG",
    "NODE_PALETTE",
    "PUBLIC_BUILTIN_SLUGS",
    "REQUIRED_INDICATOR_METHODS",
    "STRATEGY_IR_SCHEMA_VERSION",
    "SUPPORTED_INDICATORS",
    "BuiltinStrategySpec",
    "StrategyChartIndicatorBuilder",
    "build_builtin_ir",
    "build_strategy_explanation",
    "candle_frame",
    "create_blank_strategy",
    "delete_custom_strategy",
    "duplicate_strategy",
    "evaluate_conditions",
    "evaluate_strategy_graph",
    "filter_supported_strategies",
    "get_accumulation_strategy_support_error",
    "get_configured_strategy_history_lookback_days",
    "get_configured_strategy_min_history_candles",
    "get_strategy_adapter",
    "get_strategy_detail",
    "get_strategy_min_history_candles",
    "get_strategy_support_error",
    "get_supported_public_builtin_strategies",
    "graph_history",
    "indicator_history",
    "indicator_series",
    "list_strategy_options",
    "list_strategy_summaries",
    "load_accumulation_strategy_version",
    "normalize_strategy_slug",
    "promote_strategy_version",
    "regime_accumulation_graph",
    "run_strategy_health_check",
    "seed_builtin_strategies",
    "validate_strategy_ir",
    "validate_strategy_ir_document",
]

_LAZY_EXPORTS = {
    "BUILTIN_STRATEGIES": "service.strategies.catalog",
    "BUILTIN_STRATEGY_BY_SLUG": "service.strategies.catalog",
    "NODE_PALETTE": "service.strategies.catalog",
    "PUBLIC_BUILTIN_SLUGS": "service.strategies.catalog",
    "REQUIRED_INDICATOR_METHODS": "service.strategies.capability",
    "STRATEGY_IR_SCHEMA_VERSION": "service.strategies.catalog",
    "SUPPORTED_INDICATORS": "service.strategies.catalog",
    "BuiltinStrategySpec": "service.strategies.catalog",
    "StrategyChartIndicatorBuilder": "service.strategies.charts",
    "build_builtin_ir": "service.strategies.persistence",
    "build_strategy_explanation": "service.strategies.persistence",
    "candle_frame": "service.strategies.conditions",
    "create_blank_strategy": "service.strategies.persistence",
    "delete_custom_strategy": "service.strategies.persistence",
    "duplicate_strategy": "service.strategies.persistence",
    "evaluate_conditions": "service.strategies.conditions",
    "evaluate_strategy_graph": "service.strategies.runtime",
    "filter_supported_strategies": "service.strategies.capability",
    "get_accumulation_strategy_support_error": "service.strategies.capability",
    "get_configured_strategy_history_lookback_days": "service.strategies.capability",
    "get_configured_strategy_min_history_candles": "service.strategies.capability",
    "get_strategy_adapter": "service.strategies.runtime",
    "get_strategy_detail": "service.strategies.persistence",
    "get_strategy_min_history_candles": "service.strategies.capability",
    "get_strategy_support_error": "service.strategies.capability",
    "get_supported_public_builtin_strategies": "service.strategies.capability",
    "graph_history": "service.strategies.conditions",
    "indicator_history": "service.strategies.conditions",
    "indicator_series": "service.strategies.conditions",
    "list_strategy_options": "service.strategies.persistence",
    "list_strategy_summaries": "service.strategies.persistence",
    "load_accumulation_strategy_version": "service.strategies.runtime",
    "normalize_strategy_slug": "service.strategies.persistence",
    "promote_strategy_version": "service.strategies.persistence",
    "regime_accumulation_graph": "service.strategies.presets",
    "run_strategy_health_check": "service.strategies.runtime",
    "seed_builtin_strategies": "service.strategies.persistence",
    "validate_strategy_ir": "service.strategies.persistence",
    "validate_strategy_ir_document": "service.strategies.ir",
}


def __getattr__(name: str) -> object:
    """Load a curated strategy export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
