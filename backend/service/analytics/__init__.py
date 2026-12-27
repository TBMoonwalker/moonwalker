"""Analytics public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches analytics through this
public surface (backend/tests/test_analytics_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.analytics.backtest import Backtest as Backtest
    from service.analytics.backtest import BacktestData as BacktestData
    from service.analytics.backtest import BacktestTrade as BacktestTrade
    from service.analytics.backtest import (
        BacktestValidationError as BacktestValidationError,
    )
    from service.analytics.backtest import DcaSimulator as DcaSimulator
    from service.analytics.backtest import OhlcvCandle as OhlcvCandle
    from service.analytics.backtest import (
        calculate_atr_percent_series as calculate_atr_percent_series,
    )
    from service.analytics.backtest import candles_to_dataframe as candles_to_dataframe
    from service.analytics.backtest import (
        estimate_candle_count as estimate_candle_count,
    )
    from service.analytics.backtest import fetch_ohlcv as fetch_ohlcv
    from service.analytics.backtest import (
        validate_backtest_range as validate_backtest_range,
    )
    from service.analytics.overview import (
        ANALYTICS_CACHE_TTL_SECONDS as ANALYTICS_CACHE_TTL_SECONDS,
    )
    from service.analytics.overview import (
        ANALYTICS_LOOKBACK_YEARS as ANALYTICS_LOOKBACK_YEARS,
    )
    from service.analytics.overview import Analytics as Analytics
    from service.analytics.overview import (
        compute_stats_from_trades as compute_stats_from_trades,
    )
    from service.analytics.performance import (
        PROFIT_TIMELINE_HORIZON as PROFIT_TIMELINE_HORIZON,
    )
    from service.analytics.performance import (
        TIMELINE_CACHE_TTL_SECONDS as TIMELINE_CACHE_TTL_SECONDS,
    )
    from service.analytics.performance import (
        AccumulationPerformanceReader as AccumulationPerformanceReader,
    )
    from service.analytics.performance import (
        AccumulationPerformanceSnapshot as AccumulationPerformanceSnapshot,
    )
    from service.analytics.performance import Statistic as Statistic
    from service.analytics.performance import (
        bind_accumulation_performance_reader as bind_accumulation_performance_reader,
    )
    from service.analytics.performance import (
        read_accumulation_performance as read_accumulation_performance,
    )
    from service.analytics.performance import (
        unbind_accumulation_performance_reader as unbind_accumulation_performance_reader,
    )
    from service.analytics.repair_queue import (
        replay_repair_queue as replay_repair_queue,
    )
    from service.analytics.replay import (
        archive_replay_candles_for_deal as archive_replay_candles_for_deal,
    )
    from service.analytics.replay import (
        resolve_replay_archive_window_ms as resolve_replay_archive_window_ms,
    )
    from service.analytics.replay_indicators import (
        ReplayIndicatorCandle as ReplayIndicatorCandle,
    )
    from service.analytics.replay_indicators import (
        ReplayIndicatorData as ReplayIndicatorData,
    )
    from service.analytics.replay_indicators import (
        TradeReplayIndicatorService as TradeReplayIndicatorService,
    )

__all__ = [
    "ANALYTICS_CACHE_TTL_SECONDS",
    "ANALYTICS_LOOKBACK_YEARS",
    "AccumulationPerformanceReader",
    "AccumulationPerformanceSnapshot",
    "Analytics",
    "Backtest",
    "BacktestData",
    "BacktestTrade",
    "BacktestValidationError",
    "DcaSimulator",
    "OhlcvCandle",
    "PROFIT_TIMELINE_HORIZON",
    "ReplayIndicatorCandle",
    "ReplayIndicatorData",
    "Statistic",
    "TIMELINE_CACHE_TTL_SECONDS",
    "TradeReplayIndicatorService",
    "archive_replay_candles_for_deal",
    "bind_accumulation_performance_reader",
    "calculate_atr_percent_series",
    "candles_to_dataframe",
    "compute_stats_from_trades",
    "estimate_candle_count",
    "fetch_ohlcv",
    "read_accumulation_performance",
    "replay_repair_queue",
    "resolve_replay_archive_window_ms",
    "unbind_accumulation_performance_reader",
    "validate_backtest_range",
]

_LAZY_EXPORTS = {
    "ANALYTICS_CACHE_TTL_SECONDS": "service.analytics.overview",
    "ANALYTICS_LOOKBACK_YEARS": "service.analytics.overview",
    "AccumulationPerformanceReader": "service.analytics.performance",
    "AccumulationPerformanceSnapshot": "service.analytics.performance",
    "Analytics": "service.analytics.overview",
    "Backtest": "service.analytics.backtest",
    "BacktestData": "service.analytics.backtest",
    "BacktestTrade": "service.analytics.backtest",
    "BacktestValidationError": "service.analytics.backtest",
    "DcaSimulator": "service.analytics.backtest",
    "OhlcvCandle": "service.analytics.backtest",
    "PROFIT_TIMELINE_HORIZON": "service.analytics.performance",
    "ReplayIndicatorCandle": "service.analytics.replay_indicators",
    "ReplayIndicatorData": "service.analytics.replay_indicators",
    "Statistic": "service.analytics.performance",
    "TIMELINE_CACHE_TTL_SECONDS": "service.analytics.performance",
    "TradeReplayIndicatorService": "service.analytics.replay_indicators",
    "archive_replay_candles_for_deal": "service.analytics.replay",
    "bind_accumulation_performance_reader": "service.analytics.performance",
    "calculate_atr_percent_series": "service.analytics.backtest",
    "candles_to_dataframe": "service.analytics.backtest",
    "compute_stats_from_trades": "service.analytics.overview",
    "estimate_candle_count": "service.analytics.backtest",
    "fetch_ohlcv": "service.analytics.backtest",
    "read_accumulation_performance": "service.analytics.performance",
    "replay_repair_queue": "service.analytics.repair_queue",
    "resolve_replay_archive_window_ms": "service.analytics.replay",
    "unbind_accumulation_performance_reader": "service.analytics.performance",
    "validate_backtest_range": "service.analytics.backtest",
}


def __getattr__(name: str) -> object:
    """Load a curated analytics export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
