"""Market-data public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Production code outside this context reaches
market data through this public surface only.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.marketdata.ath import AthService as AthService
    from service.marketdata.coin_market_cap import CMC_MAP_URL as CMC_MAP_URL
    from service.marketdata.coin_market_cap import REQUEST_ATTEMPTS as REQUEST_ATTEMPTS
    from service.marketdata.coin_market_cap import (
        REQUEST_TIMEOUT_SECONDS as REQUEST_TIMEOUT_SECONDS,
    )
    from service.marketdata.coin_market_cap import (
        RETRY_DELAY_SECONDS as RETRY_DELAY_SECONDS,
    )
    from service.marketdata.coin_market_cap import (
        SNAPSHOT_MAX_STALE_SECONDS as SNAPSHOT_MAX_STALE_SECONDS,
    )
    from service.marketdata.coin_market_cap import (
        SNAPSHOT_REFRESH_SECONDS as SNAPSHOT_REFRESH_SECONDS,
    )
    from service.marketdata.coin_market_cap import (
        CoinMarketCapRankService as CoinMarketCapRankService,
    )
    from service.marketdata.coin_market_cap import (
        MarketCapRankLookup as MarketCapRankLookup,
    )
    from service.marketdata.coin_market_cap import (
        MarketCapRankSnapshot as MarketCapRankSnapshot,
    )
    from service.marketdata.coin_market_cap import (
        coin_market_cap_rank_service as coin_market_cap_rank_service,
    )
    from service.marketdata.data import Data as Data
    from service.marketdata.data_history_sync import (
        CompletedHistoryWindows as CompletedHistoryWindows,
    )
    from service.marketdata.data_history_sync import (
        HistorySyncState as HistorySyncState,
    )
    from service.marketdata.data_history_sync import (
        HistorySyncWindow as HistorySyncWindow,
    )
    from service.marketdata.data_history_sync import (
        build_required_timestamps as build_required_timestamps,
    )
    from service.marketdata.data_history_sync import (
        completed_history_window as completed_history_window,
    )
    from service.marketdata.data_history_sync import (
        is_complete_since_first_available_candle as is_complete_since_first_available_candle,
    )
    from service.marketdata.data_history_sync import (
        plan_boundary_fetch_starts as plan_boundary_fetch_starts,
    )
    from service.marketdata.data_ohlcv import append_live_candle as append_live_candle
    from service.marketdata.data_ohlcv import (
        build_archived_ohlcv_payload as build_archived_ohlcv_payload,
    )
    from service.marketdata.data_ohlcv import (
        build_live_candle_payload as build_live_candle_payload,
    )
    from service.marketdata.data_ohlcv import (
        build_pair_ohlcv_payload as build_pair_ohlcv_payload,
    )
    from service.marketdata.data_ohlcv import (
        build_resampled_ohlcv_payload as build_resampled_ohlcv_payload,
    )
    from service.marketdata.data_ohlcv import resample_ohlcv_data as resample_ohlcv_data
    from service.marketdata.data_ohlcv import rows_to_dataframe as rows_to_dataframe
    from service.marketdata.data_ohlcv import (
        serialize_ohlcv_dataframe as serialize_ohlcv_dataframe,
    )
    from service.marketdata.data_ohlcv import (
        timestamp_to_unix_seconds as timestamp_to_unix_seconds,
    )
    from service.marketdata.data_timeframes import (
        align_timestamp_to_bucket_ceil as align_timestamp_to_bucket_ceil,
    )
    from service.marketdata.data_timeframes import (
        align_timestamp_to_bucket_floor as align_timestamp_to_bucket_floor,
    )
    from service.marketdata.data_timeframes import (
        calculate_min_candle_date as calculate_min_candle_date,
    )
    from service.marketdata.data_timeframes import (
        resolve_required_history_window as resolve_required_history_window,
    )
    from service.marketdata.data_timeframes import (
        timeframe_bucket_origin_milliseconds as timeframe_bucket_origin_milliseconds,
    )
    from service.marketdata.data_timeframes import (
        timeframe_to_milliseconds as timeframe_to_milliseconds,
    )
    from service.marketdata.data_timeframes import (
        timeframe_to_seconds as timeframe_to_seconds,
    )
    from service.marketdata.external_volume import ExternalVolume as ExternalVolume
    from service.marketdata.external_volume import (
        ExternalVolumeParseResult as ExternalVolumeParseResult,
    )
    from service.marketdata.external_volume import (
        parse_external_volume as parse_external_volume,
    )
    from service.marketdata.housekeeper import (
        NORMALIZED_TICKER_TIMESTAMP_SQL as NORMALIZED_TICKER_TIMESTAMP_SQL,
    )
    from service.marketdata.housekeeper import (
        RECOVERABLE_HOUSEKEEPER_EXCEPTIONS as RECOVERABLE_HOUSEKEEPER_EXCEPTIONS,
    )
    from service.marketdata.housekeeper import Housekeeper as Housekeeper
    from service.marketdata.indicators import (
        INDICATOR_CALCULATION_EXCEPTIONS as INDICATOR_CALCULATION_EXCEPTIONS,
    )
    from service.marketdata.indicators import Indicators as Indicators
    from service.marketdata.live_candles import LiveCandleReader as LiveCandleReader
    from service.marketdata.live_candles import (
        bind_live_candle_reader as bind_live_candle_reader,
    )
    from service.marketdata.live_candles import (
        get_live_candle_snapshot as get_live_candle_snapshot,
    )
    from service.marketdata.live_candles import (
        unbind_live_candle_reader as unbind_live_candle_reader,
    )

__all__ = [
    "AthService",
    "CMC_MAP_URL",
    "CoinMarketCapRankService",
    "CompletedHistoryWindows",
    "Data",
    "ExternalVolume",
    "ExternalVolumeParseResult",
    "HistorySyncState",
    "HistorySyncWindow",
    "Housekeeper",
    "INDICATOR_CALCULATION_EXCEPTIONS",
    "Indicators",
    "LiveCandleReader",
    "MarketCapRankLookup",
    "MarketCapRankSnapshot",
    "NORMALIZED_TICKER_TIMESTAMP_SQL",
    "RECOVERABLE_HOUSEKEEPER_EXCEPTIONS",
    "REQUEST_ATTEMPTS",
    "REQUEST_TIMEOUT_SECONDS",
    "RETRY_DELAY_SECONDS",
    "SNAPSHOT_MAX_STALE_SECONDS",
    "SNAPSHOT_REFRESH_SECONDS",
    "align_timestamp_to_bucket_ceil",
    "align_timestamp_to_bucket_floor",
    "append_live_candle",
    "bind_live_candle_reader",
    "build_archived_ohlcv_payload",
    "build_live_candle_payload",
    "build_pair_ohlcv_payload",
    "build_required_timestamps",
    "build_resampled_ohlcv_payload",
    "calculate_min_candle_date",
    "coin_market_cap_rank_service",
    "completed_history_window",
    "get_live_candle_snapshot",
    "is_complete_since_first_available_candle",
    "parse_external_volume",
    "plan_boundary_fetch_starts",
    "resample_ohlcv_data",
    "resolve_required_history_window",
    "rows_to_dataframe",
    "serialize_ohlcv_dataframe",
    "timeframe_bucket_origin_milliseconds",
    "timeframe_to_milliseconds",
    "timeframe_to_seconds",
    "timestamp_to_unix_seconds",
    "unbind_live_candle_reader",
]

_LAZY_EXPORTS = {
    "AthService": "service.marketdata.ath",
    "CMC_MAP_URL": "service.marketdata.coin_market_cap",
    "CoinMarketCapRankService": "service.marketdata.coin_market_cap",
    "CompletedHistoryWindows": "service.marketdata.data_history_sync",
    "Data": "service.marketdata.data",
    "ExternalVolume": "service.marketdata.external_volume",
    "ExternalVolumeParseResult": "service.marketdata.external_volume",
    "HistorySyncState": "service.marketdata.data_history_sync",
    "HistorySyncWindow": "service.marketdata.data_history_sync",
    "Housekeeper": "service.marketdata.housekeeper",
    "INDICATOR_CALCULATION_EXCEPTIONS": "service.marketdata.indicators",
    "Indicators": "service.marketdata.indicators",
    "LiveCandleReader": "service.marketdata.live_candles",
    "MarketCapRankLookup": "service.marketdata.coin_market_cap",
    "MarketCapRankSnapshot": "service.marketdata.coin_market_cap",
    "NORMALIZED_TICKER_TIMESTAMP_SQL": "service.marketdata.housekeeper",
    "RECOVERABLE_HOUSEKEEPER_EXCEPTIONS": "service.marketdata.housekeeper",
    "REQUEST_ATTEMPTS": "service.marketdata.coin_market_cap",
    "REQUEST_TIMEOUT_SECONDS": "service.marketdata.coin_market_cap",
    "RETRY_DELAY_SECONDS": "service.marketdata.coin_market_cap",
    "SNAPSHOT_MAX_STALE_SECONDS": "service.marketdata.coin_market_cap",
    "SNAPSHOT_REFRESH_SECONDS": "service.marketdata.coin_market_cap",
    "align_timestamp_to_bucket_ceil": "service.marketdata.data_timeframes",
    "align_timestamp_to_bucket_floor": "service.marketdata.data_timeframes",
    "append_live_candle": "service.marketdata.data_ohlcv",
    "bind_live_candle_reader": "service.marketdata.live_candles",
    "build_archived_ohlcv_payload": "service.marketdata.data_ohlcv",
    "build_live_candle_payload": "service.marketdata.data_ohlcv",
    "build_pair_ohlcv_payload": "service.marketdata.data_ohlcv",
    "build_required_timestamps": "service.marketdata.data_history_sync",
    "build_resampled_ohlcv_payload": "service.marketdata.data_ohlcv",
    "calculate_min_candle_date": "service.marketdata.data_timeframes",
    "coin_market_cap_rank_service": "service.marketdata.coin_market_cap",
    "completed_history_window": "service.marketdata.data_history_sync",
    "get_live_candle_snapshot": "service.marketdata.live_candles",
    "is_complete_since_first_available_candle": "service.marketdata.data_history_sync",
    "parse_external_volume": "service.marketdata.external_volume",
    "plan_boundary_fetch_starts": "service.marketdata.data_history_sync",
    "resample_ohlcv_data": "service.marketdata.data_ohlcv",
    "resolve_required_history_window": "service.marketdata.data_timeframes",
    "rows_to_dataframe": "service.marketdata.data_ohlcv",
    "serialize_ohlcv_dataframe": "service.marketdata.data_ohlcv",
    "timeframe_bucket_origin_milliseconds": "service.marketdata.data_timeframes",
    "timeframe_to_milliseconds": "service.marketdata.data_timeframes",
    "timeframe_to_seconds": "service.marketdata.data_timeframes",
    "timestamp_to_unix_seconds": "service.marketdata.data_ohlcv",
    "unbind_live_candle_reader": "service.marketdata.live_candles",
}


def __getattr__(name: str) -> object:
    """Load a curated market-data export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
