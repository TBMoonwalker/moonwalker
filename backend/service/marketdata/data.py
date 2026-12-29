"""Data access, OHLCV transformation and history synchronization helpers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import ccxt.async_support as ccxt
import helper
import model
import pandas as pd
from cachetools import TTLCache
from service.config import resolve_timeframe
from service.infra import (
    build_normalized_text_timestamp_sql,
    run_sqlite_write_with_retry,
)
from service.marketdata import get_live_candle_snapshot
from service.marketdata.data_timeframes import (
    calculate_min_candle_date,
    resolve_required_history_window,
    timeframe_bucket_origin_milliseconds,
)
from service.orders.exchange.transport import Exchange
from tortoise import Tortoise
from tortoise.exceptions import BaseORMException

logging = helper.LoggerFactory.get_logger("logs/data.log", "data")

_TIME_SERIES_QUERY_SPECS: dict[str, tuple[str, tuple[str, ...]]] = {
    "tickers": (
        "symbol",
        ("id", "timestamp", "symbol", "open", "high", "low", "close", "volume"),
    ),
    "tradereplaycandles": (
        "deal_id",
        (
            "id",
            "deal_id",
            "symbol",
            "timestamp",
            "open",
            "high",
            "low",
            "close",
            "volume",
        ),
    ),
}
_NORMALIZED_ROW_TIMESTAMP_SQL = build_normalized_text_timestamp_sql()


@dataclass(frozen=True)
class HistorySyncWindow:
    """Normalized required OHLCV window for one history sync request."""

    required_since: int
    required_until: int
    timeframe_ms: int
    required_timestamps: set[int]

    @classmethod
    def build(
        cls,
        *,
        required_since: int,
        required_until: int,
        timeframe_ms: int,
    ) -> "HistorySyncWindow":
        """Build a normalized history sync window."""
        return cls(
            required_since=required_since,
            required_until=required_until,
            timeframe_ms=timeframe_ms,
            required_timestamps=build_required_timestamps(
                required_since=required_since,
                required_until=required_until,
                timeframe_ms=timeframe_ms,
            ),
        )


@dataclass
class HistorySyncState:
    """Mutable progress for one history sync attempt."""

    stored_timestamps: set[int]
    earliest_available_timestamp: int | None = None

    def is_required_complete(self, window: HistorySyncWindow) -> bool:
        """Return True when all required candle timestamps are present."""
        return window.required_timestamps.issubset(self.stored_timestamps)

    def is_complete_from_first_available(self, window: HistorySyncWindow) -> bool:
        """Return True when history is complete from the first exchange candle onward."""
        return is_complete_since_first_available_candle(
            stored_timestamps=self.stored_timestamps,
            available_since=self.earliest_available_timestamp,
            required_until=window.required_until,
            timeframe_ms=window.timeframe_ms,
        )

    def record_fetch(
        self,
        *,
        fetched_timestamps: set[int],
        inserted_timestamps: set[int],
    ) -> None:
        """Record one fetch attempt into the current history sync state."""
        if fetched_timestamps:
            fetched_earliest = min(fetched_timestamps)
            if self.earliest_available_timestamp is None:
                self.earliest_available_timestamp = fetched_earliest
            else:
                self.earliest_available_timestamp = min(
                    self.earliest_available_timestamp,
                    fetched_earliest,
                )

        self.stored_timestamps.update(inserted_timestamps)

    def missing_count(self, window: HistorySyncWindow) -> int:
        """Return the remaining number of missing required timestamps."""
        return len(window.required_timestamps - self.stored_timestamps)


def build_required_timestamps(
    required_since: int,
    required_until: int,
    timeframe_ms: int,
) -> set[int]:
    """Build the exact timestamp set required for a history window."""
    if timeframe_ms <= 0 or required_until < required_since:
        return set()
    return set(range(required_since, required_until + 1, timeframe_ms))


def is_complete_since_first_available_candle(
    *,
    stored_timestamps: set[int],
    available_since: int | None,
    required_until: int,
    timeframe_ms: int,
) -> bool:
    """Return True when history is complete from the first exchange candle onward."""
    if available_since is None or timeframe_ms <= 0 or required_until < available_since:
        return False

    effective_required = build_required_timestamps(
        required_since=available_since,
        required_until=required_until,
        timeframe_ms=timeframe_ms,
    )
    return bool(effective_required) and effective_required.issubset(stored_timestamps)


def plan_boundary_fetch_starts(
    *,
    window: HistorySyncWindow,
    stored_timestamps: set[int],
) -> list[int]:
    """Plan fetch start timestamps for missing boundary segments."""
    if not stored_timestamps:
        return [window.required_since]

    fetch_starts: list[int] = []
    earliest_stored = min(stored_timestamps)
    latest_stored = max(stored_timestamps)

    if earliest_stored > window.required_since:
        fetch_starts.append(window.required_since)
    if latest_stored < window.required_until:
        fetch_starts.append(latest_stored + window.timeframe_ms)

    if not fetch_starts:
        return [window.required_since]

    return list(dict.fromkeys(fetch_starts))


class CompletedHistoryWindows:
    """Coalesce source-qualified windows without sharing authenticated clients.

    Only complete windows are cached. A cancelled fetch owns no detached task;
    the next waiter retries through its own client's existing lifecycle.
    """

    def __init__(self) -> None:
        self._rows: TTLCache[str, tuple[tuple[Any, ...], ...]] = TTLCache(
            maxsize=20000, ttl=60, getsizeof=len
        )
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    async def read(
        self,
        *,
        config: dict[str, Any],
        symbol: str,
        timeframe: str,
        window: HistorySyncWindow,
        fetch: Callable[[], Awaitable[list[list[Any]]]],
    ) -> list[list[Any]]:
        """Return defensive rows for one exact completed window.

        All configuration participates in invalidation, including venue, market,
        sandbox and credential changes. The digest never exposes credentials.
        Legacy unqualified ticker rows are deliberately not a cache input.
        """
        if not window.required_timestamps or len(window.required_timestamps) > 20000:
            return await fetch()
        key = hashlib.sha256(
            json.dumps(
                [
                    config,
                    symbol,
                    timeframe,
                    window.required_since,
                    window.required_until,
                    window.timeframe_ms,
                ],
                sort_keys=True,
                default=str,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        lock, users = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = (lock, users + 1)
        try:
            async with lock:
                cached = self._rows.get(key)
                if cached is not None:
                    return [list(row) for row in cached]
                rows = [
                    row
                    for row in await fetch()
                    if not (
                        isinstance(row, (list, tuple))
                        and row
                        and isinstance(row[0], (int, float))
                        and not window.required_since <= row[0] <= window.required_until
                    )
                ]
                # Do not normalize malformed evidence into valid market data.
                valid = all(
                    isinstance(row, (list, tuple))
                    and len(row) >= 6
                    and isinstance(row[0], (int, float))
                    and row[0] in window.required_timestamps
                    for row in rows
                )
                timestamps = {row[0] for row in rows} if valid else set()
                if (
                    valid
                    and timestamps == window.required_timestamps
                    and len(rows) == len(timestamps)
                ):
                    self._rows[key] = tuple(tuple(row) for row in rows)
                return [
                    list(row) if isinstance(row, (list, tuple)) else row for row in rows
                ]
        finally:
            _, users = self._locks[key]
            if users == 1:
                del self._locks[key]
            else:
                self._locks[key] = (lock, users - 1)


_completed_windows: WeakKeyDictionary[
    asyncio.AbstractEventLoop, CompletedHistoryWindows
] = WeakKeyDictionary()


async def completed_history_window(
    *,
    config: dict[str, Any],
    symbol: str,
    timeframe: str,
    window: HistorySyncWindow,
    fetch: Callable[[], Awaitable[list[list[Any]]]],
) -> list[list[Any]]:
    """Share bounded history windows within the current application event loop."""
    loop = asyncio.get_running_loop()
    windows = _completed_windows.get(loop)
    if windows is None:
        windows = CompletedHistoryWindows()
        _completed_windows[loop] = windows
    return await windows.read(
        config=config, symbol=symbol, timeframe=timeframe, window=window, fetch=fetch
    )


def rows_to_dataframe(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Create and sanitize a DataFrame from database rows."""
    df = pd.DataFrame(rows)
    df = df.dropna()
    return df


def append_live_candle(
    df_source: pd.DataFrame, live_candle: dict[str, float | str]
) -> pd.DataFrame:
    """Append in-memory live candle data to database candles."""
    return pd.concat([df_source, pd.DataFrame([live_candle])], ignore_index=True)


def build_resampled_ohlcv_payload(
    df_source: pd.DataFrame,
    timerange: str,
    offset: float,
) -> str | dict[str, Any]:
    """Resample and serialize OHLCV rows into the frontend payload shape."""
    if df_source.empty:
        return {}

    resampled = resample_ohlcv_data(df_source, timerange)
    if resampled is None or resampled.empty:
        return {}
    return serialize_ohlcv_dataframe(resampled, offset)


def build_pair_ohlcv_payload(
    df_source: pd.DataFrame | None,
    timerange: str,
    offset: float,
    *,
    live_candle: dict[str, float | str] | None = None,
) -> str | dict[str, Any]:
    """Build the chart payload for live/stored pair OHLCV data."""
    source = df_source.copy() if df_source is not None else pd.DataFrame()
    if live_candle is not None:
        source = append_live_candle(source, live_candle)
    return build_resampled_ohlcv_payload(source, timerange, offset)


def build_archived_ohlcv_payload(
    df_source: pd.DataFrame | None,
    timerange: str,
    offset: float,
) -> str | dict[str, Any]:
    """Build the chart payload for archived replay OHLCV data."""
    source = df_source.copy() if df_source is not None else pd.DataFrame()
    return build_resampled_ohlcv_payload(source, timerange, offset)


def _fresh_iana_zone(tzinfo: Any) -> ZoneInfo | None:
    """Resolve a binary TZif tzinfo to a fresh IANA-backed ``ZoneInfo``.

    ``dateutil``'s ``gettz`` and ``pytz`` hand back tzinfo objects whose
    transition tables are baked into the OS-shipped ``TZif`` binary, which
    stops at ~2037 on most systems. For any instant past that boundary the
    stale offset is reused, producing off-by-an-hour DST answers. The
    stdlib ``zoneinfo`` database resolves the same IANA name through a
    separately-updated data source, which has current far-future rules.
    """
    key = getattr(tzinfo, "key", None)
    if key:
        try:
            return ZoneInfo(str(key))
        except (ValueError, ZoneInfoNotFoundError):
            return None
    path = getattr(tzinfo, "_filename", None)
    if path is None:
        return None
    path_str = str(path)
    match = re.search(r"zoneinfo/", path_str, re.IGNORECASE)
    if match is not None:
        name = path_str[match.end() :].strip(os.sep)
        try:
            return ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            return None
    return None


def _reanchor_stale_tz(value: Any) -> Any:
    """Re-resolve a tz-aware value through a fresh IANA zone when available.

    No-op for naive timestamps and for any tzinfo we cannot resolve to a
    ``ZoneInfo``. Wall-clock and ``fold`` are preserved (Python's
    ``datetime.replace`` keeps both); only the ``tzinfo`` changes.
    """
    tzinfo = getattr(value, "tzinfo", None)
    if tzinfo is None:
        return value
    zone = _fresh_iana_zone(tzinfo)
    if zone is None:
        return value
    try:
        return value.replace(tzinfo=zone)
    except (TypeError, ValueError):
        return value


def _column_should_reanchor(series: pd.Series) -> bool:
    """Whether to re-anchor far-future tz-aware timestamps in this column.

    Numeric columns keep the original pandas unit inference untouched;
    tz-aware ``datetime64[<tz>]`` dtypes are re-anchored as a whole, and
    object-dtype columns are scanned lazily so a single tz-aware element
    among naive ones still triggers the re-anchoring pass.
    """
    dtype = series.dtype
    unit_kind = dtype.kind
    if unit_kind in ("i", "u", "f", "b"):
        return False
    if unit_kind == "M" and getattr(dtype, "tz", None) is not None:
        return True
    # object dtype: only scan until we hit the first aware element.
    for value in series:
        if getattr(value, "tzinfo", None) is not None:
            return True
    return False


def timestamp_to_unix_seconds(timestamp: Any) -> float | None:
    """Convert arbitrary timestamp-like values to UTC unix seconds."""
    if pd.isna(timestamp):
        return None
    try:
        return pd.Timestamp(timestamp).timestamp()
    except (TypeError, ValueError):
        return None


def serialize_ohlcv_dataframe(df_source: pd.DataFrame, offset: float) -> str:
    """Convert an OHLCV DataFrame into the frontend payload JSON."""
    df = df_source.copy()
    offset_minutes = int(offset)
    offset_seconds = offset_minutes * 60
    # dateutil/pytz tzinfos carry a stale binary TZif whose transitions
    # stop at ~2037; re-anchor tz-aware inputs through the IANA zoneinfo
    # database so far-future instants resolve with current rules.
    column = df.get("timestamp")
    if column is not None and _column_should_reanchor(column):
        # The per-value re-anchor boxes each element, which on pandas >= 3.1
        # raises while materialising a dateutil/pytz tzfile column (get_dst_info
        # calls .total_seconds() on a None offset). That release ships a fresh
        # tz database, so its native UTC conversion is already correct; fall back
        # to it instead of letting the boxing error escape.
        try:
            df["timestamp"] = column.map(_reanchor_stale_tz)
        except AttributeError:
            pass
    timestamp_series = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df["time"] = timestamp_series.map(timestamp_to_unix_seconds)
    df = df.dropna(subset=["time"])
    df["time"] = df["time"].astype(float) + float(offset_seconds)
    df = df.drop_duplicates(subset=["time"])
    df = df.drop("volume", axis=1)
    df = df.drop("timestamp", axis=1)
    return df.to_json(orient="records")


def build_live_candle_payload(
    snapshot: list[Any] | tuple[Any, ...] | None,
    symbol: str,
    start_timestamp: float,
) -> dict[str, float | str] | None:
    """Normalize a watcher live-candle snapshot into a DataFrame-ready row."""
    if not snapshot or len(snapshot) < 6:
        return None

    try:
        timestamp = float(snapshot[0])
        if timestamp <= float(start_timestamp):
            return None

        return {
            "timestamp": timestamp,
            "symbol": symbol,
            "open": float(snapshot[1]),
            "high": float(snapshot[2]),
            "low": float(snapshot[3]),
            "close": float(snapshot[4]),
            "volume": float(snapshot[5]),
        }
    except (TypeError, ValueError):
        return None


# Resampling only ever uses minute/hour/day/week rules (see
# data_timeframes.timeframe_to_seconds). Rejecting everything else matters:
# lowercasing a case-sensitive pandas rule such as "1MS" yields "1ms", and
# passing an unmatched rule verbatim to pandas materialises one bin per
# unit over the whole loaded span, which exhausts memory for long spans.
_MAX_RESAMPLE_BINS = 5_000_000
_MAX_RESAMPLE_INTERVAL_MS = 365_250 * 86_400_000  # 1000 years
_INTERVAL_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}


def resample_ohlcv_data(ohlcv: pd.DataFrame, timerange: str) -> pd.DataFrame | None:
    """Resample OHLCV data to the requested timerange.

    Only minute/hour/day/week rules are supported; anything else, an
    interval beyond 1000 years, or a span whose estimated bin count
    exceeds the cap returns None (callers map that to an empty payload).
    """
    df = pd.DataFrame(ohlcv)
    if df.empty:
        return None

    normalized_timerange = str(timerange or "").strip().lower().replace("min", "m")
    match = re.fullmatch(r"(\d+)\s*([mhdw])", normalized_timerange)
    digits = match.group(1).lstrip("0") or "0" if match else ""
    if not match or len(digits) > 9:
        # >9 significant digits always exceeds the interval cap below,
        # and a longer digit string would raise ValueError on int().
        return None
    interval_ms = max(1, int(digits)) * _INTERVAL_MS[match.group(2)]
    if interval_ms > _MAX_RESAMPLE_INTERVAL_MS:
        return None

    df["timestamp"] = pd.to_datetime(
        df["timestamp"].astype(float), utc=True, origin="unix", unit="ms"
    )
    df = df.set_index("timestamp")

    if len(df) > 1:
        span_ms = (df.index.max() - df.index.min()).total_seconds() * 1000
        if span_ms / interval_ms > _MAX_RESAMPLE_BINS:
            return None

    resample_kwargs: dict[str, Any] = {}
    if match.group(2) == "w":
        # Use fixed-duration 7-day windows anchored to Monday 00:00 UTC so
        # weekly charts align with exchange weekly candle timestamps and the
        # history sync window math.
        resample_kwargs["origin"] = pd.Timestamp(
            timeframe_bucket_origin_milliseconds(normalized_timerange),
            unit="ms",
            tz="UTC",
        )
    else:
        resample_kwargs["origin"] = "epoch"

    df_resample = df.resample(
        pd.Timedelta(milliseconds=interval_ms), **resample_kwargs
    ).agg(
        {
            "open": "first",
            "high": "max",
            "close": "last",
            "low": "min",
            "volume": "sum",
        }
    )
    df_resample = df_resample.reset_index()
    df_resample = df_resample.dropna()
    return df_resample


class Data:
    """Data retrieval and transformation utilities."""

    SYMBOLS_CACHE_TTL_SECONDS = 300
    LOOKBACK_BUFFER_MULTIPLIER = 2

    def __init__(self, persist_exchange: bool = False) -> None:
        utils = helper.Utils()
        self.exchange = Exchange()
        self.utils = utils
        self.persist_exchange = persist_exchange
        self._symbols_cache: TTLCache[str, list[str]] = TTLCache(
            maxsize=64, ttl=self.SYMBOLS_CACHE_TTL_SECONDS
        )

    async def close(self) -> None:
        """Close the underlying exchange client."""
        await self.exchange.close()

    async def get_listing_date(
        self, config: dict[str, Any], symbol: str
    ) -> datetime | None:
        """Return cached or historical evidence that a pair meets the age gate.

        Recent cached dates are rechecked: exchanges that return newest-first
        candles may have previously cached the latest candle as the listing date.
        An old candle proves sufficient age without needing the exact listing date.
        """
        threshold_date = datetime.now(timezone.utc) - timedelta(
            days=config.get("pair_age", 30)
        )
        listing = await model.Listings.get_or_none(symbol=symbol)
        if listing and listing.listing_date <= threshold_date:
            return listing.listing_date

        try:
            ohlcv = await self.exchange.get_history_for_symbol(
                config,
                symbol,
                timeframe="1d",
                limit=1000,
                until=int(threshold_date.timestamp() * 1000),
            )
            if not ohlcv:
                logging.error("No OHLCV data available for %s", symbol)
            else:
                first_timestamp = ohlcv[0][0]
                listing_date = datetime.fromtimestamp(
                    first_timestamp / 1000, tz=timezone.utc
                )

                # Save to DB cache
                await run_sqlite_write_with_retry(
                    lambda: model.Listings.update_or_create(
                        symbol=symbol, defaults={"listing_date": listing_date}
                    ),
                    f"storing listing date for {symbol}",
                )
                return listing_date
        except (
            BaseORMException,
            ccxt.ExchangeError,
            ccxt.NetworkError,
            ccxt.BaseError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as e:
            logging.error("Error fetching OHLCV for %s: %s", symbol, e)
        finally:
            if not self.persist_exchange:
                await self.exchange.close()

        return None

    async def is_token_old_enough(self, config: dict[str, Any], symbol: str) -> bool:
        """Return False if token is newer than threshold_days, True otherwise."""
        threshold_days = config.get("pair_age", 30)
        listing_date = await self.get_listing_date(config, symbol)
        if listing_date:
            threshold_date = datetime.now(timezone.utc) - timedelta(days=threshold_days)
            return listing_date <= threshold_date
        else:
            return False

    async def get_ticker_symbol_list(self) -> list[str]:
        """Return distinct ticker symbols."""
        symbols = await model.Tickers.all().distinct().values_list("symbol", flat=True)
        return symbols

    async def get_latest_timestamp_for_pair(self, pair: str) -> float | None:
        """Return the latest stored ticker timestamp for a pair."""
        symbol = self.utils.split_symbol(pair)
        rows = await Tortoise.get_connection("default").execute_query_dict(
            "SELECT timestamp FROM tickers "
            "WHERE symbol = ? "
            f"ORDER BY {_NORMALIZED_ROW_TIMESTAMP_SQL} DESC, timestamp DESC "
            "LIMIT 1",
            [symbol],
        )
        if not rows:
            return None
        return float(rows[0]["timestamp"])

    async def get_exchange_symbols_for_currency(
        self, config: dict[str, Any], currency: str
    ) -> list[str]:
        """Return exchange symbols for the given quote currency."""
        cache_key = (
            f"{config.get('exchange', '')}:"
            f"{config.get('market', 'spot')}:"
            f"{bool(config.get('dry_run', True))}:"
            f"{currency.upper()}"
        )
        if cache_key in self._symbols_cache:
            return self._symbols_cache[cache_key]

        try:
            symbols = await self.exchange.get_symbols_for_quote_currency(
                config, currency
            )
            self._symbols_cache[cache_key] = symbols
            return symbols
        except (
            ccxt.ExchangeError,
            ccxt.NetworkError,
            ccxt.BaseError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as e:
            logging.error("Error fetching exchange symbols for %s: %s", currency, e)
            return []
        finally:
            if not self.persist_exchange:
                await self.exchange.close()

    async def __get_stored_timestamps(
        self, symbol: str, since_ms: int, until_ms: int
    ) -> set[int]:
        """Return stored timestamps for a symbol within the required window."""
        rows = await self.__query_rows_with_numeric_timestamp(
            table_name="tickers",
            identity_value=symbol,
            start_timestamp=since_ms,
            end_timestamp=until_ms,
            fields=("timestamp",),
            start_operator=">=",
        )
        timestamps: set[int] = set()
        for row in rows:
            try:
                timestamps.add(int(float(row["timestamp"])))
            except (TypeError, ValueError):
                continue
        return timestamps

    async def __query_rows_with_numeric_timestamp(
        self,
        *,
        table_name: str,
        identity_value: str,
        start_timestamp: int | float | None = None,
        end_timestamp: int | float | None = None,
        fields: tuple[str, ...] | None = None,
        start_operator: str = ">=",
    ) -> list[dict[str, Any]]:
        """Query rows using numeric timestamp ordering against text-backed columns."""
        if start_operator not in {">", ">="}:
            raise ValueError(f"Unsupported start operator: {start_operator}")

        identity_column, allowed_fields = _TIME_SERIES_QUERY_SPECS[table_name]
        selected_fields = fields or allowed_fields
        invalid_fields = [
            field for field in selected_fields if field not in allowed_fields
        ]
        if invalid_fields:
            raise ValueError(
                f"Unsupported fields for {table_name}: {', '.join(invalid_fields)}"
            )

        where_clauses = [f"{identity_column} = ?"]
        params: list[Any] = [identity_value]
        if start_timestamp is not None:
            where_clauses.append(f"{_NORMALIZED_ROW_TIMESTAMP_SQL} {start_operator} ?")
            params.append(int(float(start_timestamp)))
        if end_timestamp is not None:
            where_clauses.append(f"{_NORMALIZED_ROW_TIMESTAMP_SQL} <= ?")
            params.append(int(float(end_timestamp)))

        query = (
            f"SELECT {', '.join(selected_fields)} "
            f"FROM {table_name} "
            f"WHERE {' AND '.join(where_clauses)} "
            f"ORDER BY {_NORMALIZED_ROW_TIMESTAMP_SQL}, timestamp"
        )
        return await Tortoise.get_connection("default").execute_query_dict(
            query, params
        )

    async def __fetch_and_store_history_range(
        self,
        symbol: str,
        config: dict[str, Any],
        fetch_since_ms: int,
        required_since: int,
        required_until: int,
        required_timestamps: set[int],
        existing_timestamps: set[int],
        refresh_existing: bool = False,
    ) -> tuple[set[int], set[int]]:
        """Fetch OHLCV from exchange and return fetched and inserted candle timestamps."""
        timeframe = resolve_timeframe(config)
        ohlcv_data = await completed_history_window(
            config=config,
            symbol=symbol,
            timeframe=timeframe,
            window=HistorySyncWindow.build(
                required_since=fetch_since_ms,
                required_until=required_until,
                timeframe_ms=int(ccxt.Exchange.parse_timeframe(timeframe) * 1000),
            ),
            fetch=lambda: self.exchange.get_history_for_symbol(
                config, symbol, timeframe, limit=1000, since=fetch_since_ms
            ),
        )
        if not ohlcv_data:
            logging.warning(
                "No historical OHLCV candles returned for %s (since=%s).",
                symbol,
                fetch_since_ms,
            )
            return set(), set()

        normalized_symbol = self.utils.split_symbol(symbol)
        rows_to_insert: list[model.Tickers] = []
        fetched_timestamps: set[int] = set()
        inserted_timestamps: set[int] = set()

        for candle in ohlcv_data:
            timestamp = int(candle[0])
            if timestamp < required_since or timestamp > required_until:
                continue
            if timestamp not in required_timestamps:
                continue
            fetched_timestamps.add(timestamp)
            if timestamp in existing_timestamps or timestamp in inserted_timestamps:
                if refresh_existing and timestamp in existing_timestamps:
                    await self.__refresh_existing_history_candle(
                        normalized_symbol=normalized_symbol,
                        timestamp=timestamp,
                        candle=candle,
                    )
                continue

            rows_to_insert.append(
                model.Tickers(
                    timestamp=timestamp,
                    symbol=normalized_symbol,
                    open=candle[1],
                    high=candle[2],
                    low=candle[3],
                    close=candle[4],
                    volume=candle[5],
                )
            )
            inserted_timestamps.add(timestamp)

        if rows_to_insert:
            await run_sqlite_write_with_retry(
                lambda: model.Tickers.bulk_create(rows_to_insert),
                f"bulk insert history for {normalized_symbol}",
            )

        return fetched_timestamps, inserted_timestamps

    async def __refresh_existing_history_candle(
        self,
        *,
        normalized_symbol: str,
        timestamp: int,
        candle: list[Any],
    ) -> None:
        """Replace an existing closed history candle with exchange OHLCV values."""

        async def update_existing_candle() -> None:
            await Tortoise.get_connection("default").execute_query(
                "UPDATE tickers "
                "SET open = ?, high = ?, low = ?, close = ?, volume = ? "
                "WHERE symbol = ? "
                f"AND {_NORMALIZED_ROW_TIMESTAMP_SQL} = ?",
                [
                    float(candle[1]),
                    float(candle[2]),
                    float(candle[3]),
                    float(candle[4]),
                    float(candle[5]),
                    normalized_symbol,
                    int(timestamp),
                ],
            )

        await run_sqlite_write_with_retry(
            update_existing_candle,
            f"refresh history candle for {normalized_symbol} at {timestamp}",
        )

    async def __refresh_latest_required_history_candle(
        self,
        *,
        symbol: str,
        config: dict[str, Any],
        window: HistorySyncWindow,
        existing_timestamps: set[int],
    ) -> bool:
        """Refresh the latest closed candle when the required window is present."""
        latest_timestamp = window.required_until
        if latest_timestamp not in existing_timestamps:
            return False

        (
            fetched_timestamps,
            _inserted_timestamps,
        ) = await self.__fetch_and_store_history_range(
            symbol=symbol,
            config=config,
            fetch_since_ms=latest_timestamp,
            required_since=latest_timestamp,
            required_until=latest_timestamp,
            required_timestamps={latest_timestamp},
            existing_timestamps=existing_timestamps,
            refresh_existing=True,
        )
        return latest_timestamp in fetched_timestamps

    async def count_history_data_for_symbol(self, symbol: str) -> int | bool:
        """Count history data rows for a symbol."""
        try:
            query = await model.Tickers.filter(symbol=f"{symbol}").count()
            logging.debug("Counted %s entries for symbol %s", query, symbol)
            return query
        except BaseORMException as e:
            logging.error("Error counting history data for symbol %s: %s", symbol, e)

        return False

    async def get_resampled_history_candle_count(
        self, symbol: str, timerange: str, minimum_candles: int
    ) -> int:
        """Return the number of stored closed candles available after resampling."""
        if minimum_candles <= 0:
            return 0

        try:
            df_raw = await self.get_data_for_pair(symbol, timerange, minimum_candles)
            if df_raw is None or df_raw.empty:
                return 0

            df = await asyncio.to_thread(self.resample_data, df_raw, timerange)
            if df is None or df.empty:
                return 0

            return int(len(df.index))
        except (
            BaseORMException,
            RuntimeError,
            TypeError,
            ValueError,
        ) as e:
            logging.error(
                "Error counting resampled history candles for %s (%s): %s",
                symbol,
                timerange,
                e,
            )
            return 0

    async def has_sufficient_resampled_history(
        self, symbol: str, timerange: str, minimum_candles: int
    ) -> bool:
        """Return True when enough closed candles exist for the requested timeframe."""
        if minimum_candles <= 0:
            return True

        available_candles = await self.get_resampled_history_candle_count(
            symbol,
            timerange,
            minimum_candles,
        )
        return available_candles >= int(minimum_candles)

    async def add_history_data_for_symbol(
        self,
        symbol: str,
        history_data: int,
        config: dict[str, Any],
        since_ms: int | None = None,
        success_timeframe: str | None = None,
        success_minimum_candles: int = 0,
    ) -> bool:
        """Ensure required history exists for a symbol without deleting stored data.

        Args:
            symbol: Trading pair to backfill
            history_data: Day-based history window to request
            config: Runtime config snapshot
            since_ms: Optional explicit lower bound for the history request
            success_timeframe: Optional timeframe for partial-success validation
            success_minimum_candles: Minimum closed candles required for partial success
        """
        try:
            required_since, required_until, timeframe_ms = (
                resolve_required_history_window(
                    history_data=history_data,
                    timeframe=resolve_timeframe(config),
                    since_ms=since_ms,
                )
            )
            window = HistorySyncWindow.build(
                required_since=required_since,
                required_until=required_until,
                timeframe_ms=timeframe_ms,
            )
            if not window.required_timestamps:
                logging.warning("No closed candle window available yet for %s.", symbol)
                return False

            sync_state = HistorySyncState(
                stored_timestamps=await self.__get_stored_timestamps(
                    symbol,
                    window.required_since,
                    window.required_until,
                )
            )
            if sync_state.is_required_complete(window):
                if await self.__refresh_latest_required_history_candle(
                    symbol=symbol,
                    config=config,
                    window=window,
                    existing_timestamps=sync_state.stored_timestamps,
                ):
                    logging.info(
                        "History already complete for %s; refreshed latest "
                        "closed candle.",
                        symbol,
                    )
                else:
                    logging.info("History already complete for %s", symbol)
                return True

            for fetch_since in plan_boundary_fetch_starts(
                window=window,
                stored_timestamps=sync_state.stored_timestamps,
            ):
                (
                    fetched_timestamps,
                    inserted_timestamps,
                ) = await self.__fetch_and_store_history_range(
                    symbol=symbol,
                    config=config,
                    fetch_since_ms=fetch_since,
                    required_since=window.required_since,
                    required_until=window.required_until,
                    required_timestamps=window.required_timestamps,
                    existing_timestamps=sync_state.stored_timestamps,
                )
                sync_state.record_fetch(
                    fetched_timestamps=fetched_timestamps,
                    inserted_timestamps=inserted_timestamps,
                )

            if sync_state.is_required_complete(window):
                logging.info("Added missing history boundaries for %s", symbol)
                return True

            if sync_state.is_complete_from_first_available(window):
                logging.info(
                    "Added history for %s from first available exchange candle at %s",
                    symbol,
                    sync_state.earliest_available_timestamp,
                )
                return True

            if success_timeframe and success_minimum_candles > 0:
                available_candles = await self.get_resampled_history_candle_count(
                    symbol,
                    success_timeframe,
                    success_minimum_candles,
                )
                if available_candles >= success_minimum_candles:
                    logging.info(
                        "History for %s remains incomplete for the requested "
                        "window, but strategy warmup is satisfied with %s/%s %s "
                        "candle(s) after boundary sync.",
                        symbol,
                        available_candles,
                        success_minimum_candles,
                        success_timeframe,
                    )
                    return True

            logging.info(
                "History for %s is still incomplete after boundary sync. "
                "Retrying full-window refill without deleting local candles.",
                symbol,
            )
            (
                refill_fetched_timestamps,
                refill_inserted_timestamps,
            ) = await self.__fetch_and_store_history_range(
                symbol=symbol,
                config=config,
                fetch_since_ms=window.required_since,
                required_since=window.required_since,
                required_until=window.required_until,
                required_timestamps=window.required_timestamps,
                existing_timestamps=sync_state.stored_timestamps,
            )
            sync_state.record_fetch(
                fetched_timestamps=refill_fetched_timestamps,
                inserted_timestamps=refill_inserted_timestamps,
            )

            if sync_state.is_required_complete(window):
                logging.info("Added history for %s", symbol)
                return True

            if sync_state.is_complete_from_first_available(window):
                logging.info(
                    "Added history for %s from first available exchange candle at %s",
                    symbol,
                    sync_state.earliest_available_timestamp,
                )
                return True

            if success_timeframe and success_minimum_candles > 0:
                available_candles = await self.get_resampled_history_candle_count(
                    symbol,
                    success_timeframe,
                    success_minimum_candles,
                )
                if available_candles >= success_minimum_candles:
                    logging.info(
                        "History for %s remains incomplete for the requested "
                        "window, but strategy warmup is satisfied with %s/%s %s "
                        "candle(s) after refill.",
                        symbol,
                        available_candles,
                        success_minimum_candles,
                        success_timeframe,
                    )
                    return True

            missing_count = sync_state.missing_count(window)
            logging.error(
                "History for %s remains incomplete after refill attempt. "
                "missing_candles=%s",
                symbol,
                missing_count,
            )
        except (
            BaseORMException,
            ccxt.ExchangeError,
            ccxt.NetworkError,
            ccxt.BaseError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as e:
            logging.error("Error adding history for %s. Cause: %s", symbol, e)
        finally:
            if not self.persist_exchange:
                await self.exchange.close()
        return False

    async def __get_dataframe_for_symbol_since(
        self,
        symbol: str,
        start_timestamp: int | float,
        end_timestamp: int | float | None = None,
        fields: tuple[str, ...] | None = None,
    ) -> pd.DataFrame | None:
        """Return ticker rows for a symbol since a timestamp as a DataFrame."""
        rows = await self.__query_rows_with_numeric_timestamp(
            table_name="tickers",
            identity_value=symbol,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            fields=fields,
            start_operator=">",
        )
        if not rows:
            return None
        return await asyncio.to_thread(rows_to_dataframe, rows)

    async def __get_dataframe_for_replay_deal(
        self,
        deal_id: str,
        start_timestamp: int | float | None = None,
        end_timestamp: int | float | None = None,
        fields: tuple[str, ...] | None = None,
    ) -> pd.DataFrame | None:
        """Return archived replay candles for a deal as a DataFrame."""
        rows = await self.__query_rows_with_numeric_timestamp(
            table_name="tradereplaycandles",
            identity_value=deal_id,
            start_timestamp=start_timestamp,
            end_timestamp=end_timestamp,
            fields=fields,
            start_operator=">=",
        )
        if not rows:
            return None
        return await asyncio.to_thread(rows_to_dataframe, rows)

    async def get_ohlcv_for_pair(
        self,
        pair: str,
        timerange: str,
        timestamp_start: float,
        offset: float,
        timestamp_end: float | None = None,
    ) -> str | dict[str, Any]:
        """Return OHLCV data for a pair and timerange."""
        symbol = self.utils.split_symbol(pair)
        start_timestamp = float(timestamp_start) - 60000
        df_source = await self.__get_dataframe_for_symbol_since(
            symbol,
            start_timestamp,
            end_timestamp=timestamp_end,
            fields=("timestamp", "open", "high", "low", "close", "volume"),
        )
        if df_source is None:
            df_source = pd.DataFrame()
        live_candle = self.__get_live_candle_for_symbol(
            symbol,
            start_timestamp,
            end_timestamp=timestamp_end,
        )
        return await asyncio.to_thread(
            build_pair_ohlcv_payload,
            df_source,
            timerange,
            offset,
            live_candle=live_candle,
        )

    async def get_archived_ohlcv_for_deal(
        self,
        deal_id: str,
        timerange: str,
        timestamp_start: float | None,
        timestamp_end: float | None,
        offset: float,
    ) -> str | dict[str, Any]:
        """Return archived replay OHLCV data for one closed deal."""
        try:
            normalized_deal_id = str(UUID(str(deal_id)))
        except (TypeError, ValueError):
            return {}

        df_source = await self.__get_dataframe_for_replay_deal(
            normalized_deal_id,
            start_timestamp=timestamp_start,
            end_timestamp=timestamp_end,
            fields=("timestamp", "open", "high", "low", "close", "volume"),
        )
        return await asyncio.to_thread(
            build_archived_ohlcv_payload,
            df_source,
            timerange,
            offset,
        )

    def __get_live_candle_for_symbol(
        self,
        symbol: str,
        start_timestamp: float,
        end_timestamp: float | None = None,
    ) -> dict[str, float | str] | None:
        """Return current in-memory watcher candle for symbol if it is in range."""
        if end_timestamp is not None:
            return None
        try:
            live = get_live_candle_snapshot(symbol)
            return build_live_candle_payload(live, symbol, start_timestamp)
        except (
            KeyError,
            IndexError,
            TypeError,
            ValueError,
        ):
            return None

    async def get_data_for_pair(
        self, pair: str, timerange: str, length: int
    ) -> pd.DataFrame | None:
        """Return raw OHLCV rows for a pair."""
        symbol = self.utils.split_symbol(pair)
        start_date = calculate_min_candle_date(
            timerange=timerange,
            length=length,
            lookback_buffer_multiplier=self.LOOKBACK_BUFFER_MULTIPLIER,
        )
        return await self.__get_dataframe_for_symbol_since(symbol, start_date)

    async def get_data_for_pair_by_days(
        self, pair: str, lookback_days: int
    ) -> pd.DataFrame | None:
        """Return raw OHLCV rows for a pair using day-based lookback."""
        symbol = self.utils.split_symbol(pair)
        start_date = int(
            (
                datetime.now(timezone.utc) - timedelta(days=max(1, int(lookback_days)))
            ).timestamp()
            * 1000
        )
        return await self.__get_dataframe_for_symbol_since(symbol, start_date)

    def resample_data(self, ohlcv: pd.DataFrame, timerange: str) -> pd.DataFrame | None:
        """Resample OHLCV data to the requested timerange."""
        df_resample = resample_ohlcv_data(ohlcv, timerange)
        if df_resample is None:
            logging.error("No historic data available yet for symbol")
            return None
        return df_resample
