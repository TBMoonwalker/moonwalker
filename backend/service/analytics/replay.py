"""Closed-trade replay candle archive, repair queue, and indicator overlays.

The module-level surface stays light on purpose: resolving
``replay_repair_queue`` loads only this module, the infra work queue and
the stdlib-only timestamp helpers, with neither pandas nor ccxt. Heavy
collaborators (model, config, exchange transport, market-data chart
helpers, strategies and the ledger) are imported inside the functions
that use them, which also keeps the ledger -> infra -> analytics
backfill cycle from re-entering this module while it initializes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

import helper
from service.infra import (
    BoundedWorkQueue,
    build_normalized_text_timestamp_sql,
    coerce_timestamp_like_to_ms,
)
from service.marketdata import get_live_candle_snapshot, timeframe_to_milliseconds

if TYPE_CHECKING:
    import pandas as pd
    from service.ledger import Trades

replay_candles_logging = helper.LoggerFactory.get_logger(
    "logs/replay_candles.log", "replay_candles"
)
order_persistence_logging = helper.LoggerFactory.get_logger(
    "logs/order_persistence.log",
    "order_persistence",
)
trades_logging = helper.LoggerFactory.get_logger(
    "logs/trades.log",
    "trades",
)

REPLAY_ARCHIVE_PRE_ROLL_MS = 2 * 24 * 60 * 60 * 1000
REPLAY_ARCHIVE_POST_ROLL_MS = 4 * 24 * 60 * 60 * 1000
NORMALIZED_TICKER_TIMESTAMP_SQL = build_normalized_text_timestamp_sql()
NORMALIZED_TIMESTAMP_SQL = build_normalized_text_timestamp_sql()

replay_repair_queue = BoundedWorkQueue(
    name="Replay archive repair",
    task_prefix="replay-repair",
    logger=order_persistence_logging,
    capacity=128,
    worker_count=1,
)


def _parse_optional_ms(value: Any) -> int | None:
    """Convert an arbitrary timestamp-like value into Unix milliseconds."""
    return coerce_timestamp_like_to_ms(value)


def _build_archive_row(
    *,
    timestamp: Any,
    open_price: Any,
    high_price: Any,
    low_price: Any,
    close_price: Any,
    volume: Any,
) -> dict[str, float | str] | None:
    """Normalize one candle-like payload into an archive-ready row."""
    timestamp_ms = _parse_optional_ms(timestamp)
    if timestamp_ms is None:
        return None

    try:
        return {
            "timestamp": str(timestamp_ms),
            "open": float(open_price),
            "high": float(high_price),
            "low": float(low_price),
            "close": float(close_price),
            "volume": float(volume),
        }
    except (TypeError, ValueError):
        return None


def _get_live_archive_row(
    symbol: str,
    *,
    start_ms: int,
    end_ms: int,
) -> dict[str, float | str] | None:
    """Return the current in-memory candle when it belongs in the archive."""
    snapshot = get_live_candle_snapshot(symbol)
    if not snapshot or len(snapshot) < 6:
        return None

    timestamp_ms = _parse_optional_ms(snapshot[0])
    if timestamp_ms is None or timestamp_ms < start_ms or timestamp_ms > end_ms:
        return None

    return _build_archive_row(
        timestamp=timestamp_ms,
        open_price=snapshot[1],
        high_price=snapshot[2],
        low_price=snapshot[3],
        close_price=snapshot[4],
        volume=snapshot[5],
    )


def _merge_archive_source_rows(
    ticker_rows: list[dict[str, Any]],
    live_row: dict[str, float | str] | None,
) -> list[dict[str, float | str]]:
    """Merge persisted ticker rows with the latest live candle snapshot."""
    rows_by_timestamp: dict[int, dict[str, float | str]] = {}

    for row in ticker_rows:
        normalized_row = _build_archive_row(
            timestamp=row.get("timestamp"),
            open_price=row.get("open"),
            high_price=row.get("high"),
            low_price=row.get("low"),
            close_price=row.get("close"),
            volume=row.get("volume"),
        )
        if normalized_row is None:
            continue
        timestamp_ms = _parse_optional_ms(normalized_row["timestamp"])
        if timestamp_ms is None:
            continue
        rows_by_timestamp[timestamp_ms] = normalized_row

    if live_row is not None:
        live_timestamp_ms = _parse_optional_ms(live_row["timestamp"])
        if live_timestamp_ms is not None:
            rows_by_timestamp[live_timestamp_ms] = live_row

    return [rows_by_timestamp[timestamp] for timestamp in sorted(rows_by_timestamp)]


def _extract_archive_timestamps_ms(
    rows: list[dict[str, float | str]] | list[dict[str, Any]],
) -> set[int]:
    """Return normalized archive-row timestamps as Unix milliseconds."""
    timestamps: set[int] = set()
    for row in rows:
        timestamp_ms = _parse_optional_ms(row.get("timestamp"))
        if timestamp_ms is not None:
            timestamps.add(timestamp_ms)
    return timestamps


def _score_archive_timestamps(
    timestamps: set[int],
    *,
    start_ms: int,
    end_ms: int,
    timeframe_ms: int,
) -> tuple[int, int, int]:
    """Score archive coverage by completeness, density, and recency."""
    if not timestamps:
        return (0, 0, -1)

    normalized_start = max(
        0, ((start_ms + timeframe_ms - 1) // timeframe_ms) * timeframe_ms
    )
    normalized_end = (end_ms // timeframe_ms) * timeframe_ms
    if normalized_end < normalized_start:
        return (0, len(timestamps), max(timestamps))

    expected_timestamps = set(
        range(normalized_start, normalized_end + timeframe_ms, timeframe_ms)
    )
    is_complete = int(expected_timestamps.issubset(timestamps))
    return (is_complete, len(timestamps), max(timestamps))


async def _get_archived_timestamps_ms(
    deal_id: str,
    *,
    conn: Any | None = None,
) -> set[int]:
    """Return archived replay-candle timestamps for one deal."""
    import model

    query = model.TradeReplayCandles.filter(deal_id=deal_id)
    if conn is not None:
        query = query.using_db(conn)
    rows = await query.values("timestamp")
    return _extract_archive_timestamps_ms(rows)


async def resolve_replay_archive_window_ms(
    deal_id: str,
    *,
    open_date: Any,
    close_date: Any,
    conn: Any | None = None,
) -> tuple[int | None, int | None]:
    """Resolve the archived replay window for one deal in milliseconds."""
    import model

    query = model.TradeExecutions.filter(deal_id=deal_id)
    if conn is not None:
        query = query.using_db(conn)
    executions = await query.values("side", "timestamp")

    buy_timestamps = sorted(
        timestamp
        for timestamp in (
            _parse_optional_ms(execution.get("timestamp"))
            for execution in executions
            if str(execution.get("side") or "") == "buy"
        )
        if timestamp is not None
    )
    sell_timestamps = sorted(
        timestamp
        for timestamp in (
            _parse_optional_ms(execution.get("timestamp"))
            for execution in executions
            if str(execution.get("side") or "") == "sell"
        )
        if timestamp is not None
    )

    start_ms = buy_timestamps[0] if buy_timestamps else _parse_optional_ms(open_date)
    end_ms = sell_timestamps[-1] if sell_timestamps else _parse_optional_ms(close_date)
    if start_ms is None or end_ms is None or end_ms < start_ms:
        return None, None

    return (
        max(0, start_ms - REPLAY_ARCHIVE_PRE_ROLL_MS),
        end_ms + REPLAY_ARCHIVE_POST_ROLL_MS,
    )


async def _fetch_exchange_archive_rows(
    symbol: str,
    *,
    start_ms: int,
    end_ms: int,
) -> list[dict[str, float | str]]:
    """Fetch replay-archive candles directly from the exchange for repair."""
    import ccxt.async_support as ccxt
    from service.config import Config, resolve_timeframe
    from service.orders.exchange.transport import Exchange

    config = await Config.instance()
    snapshot = config.snapshot()
    exchange_name = str(snapshot.get("exchange") or "").strip()
    if not exchange_name:
        return []

    timeframe = resolve_timeframe(snapshot)
    exchange = Exchange()
    try:
        candles = await exchange.get_history_for_symbol(
            snapshot,
            symbol,
            timeframe,
            limit=1000,
            since=start_ms,
            until=end_ms,
        )
    except (
        ccxt.BaseError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
    ) as exc:
        replay_candles_logging.warning(
            "Replay archive exchange repair failed for %s (%s-%s): %s",
            symbol,
            start_ms,
            end_ms,
            exc,
        )
        return []
    finally:
        await exchange.close()

    exchange_rows: list[dict[str, float | str]] = []
    for candle in candles:
        if not isinstance(candle, (list, tuple)) or len(candle) < 6:
            continue
        timestamp_ms = _parse_optional_ms(candle[0])
        if timestamp_ms is None or timestamp_ms < start_ms or timestamp_ms > end_ms:
            continue
        archive_row = _build_archive_row(
            timestamp=timestamp_ms,
            open_price=candle[1],
            high_price=candle[2],
            low_price=candle[3],
            close_price=candle[4],
            volume=candle[5],
        )
        if archive_row is not None:
            exchange_rows.append(archive_row)

    return _merge_archive_source_rows(exchange_rows, None)


async def archive_replay_candles_for_deal(
    deal_id: str,
    symbol: str,
    *,
    open_date: Any,
    close_date: Any,
    conn: Any | None = None,
    allow_missing_archive_exchange_repair: bool = False,
    allow_live_snapshot_exchange_repair: bool = False,
) -> int:
    """Copy the bounded replay candle window into the per-deal archive table."""
    import model
    from service.config import Config, resolve_timeframe
    from tortoise import Tortoise

    normalized_deal_id = str(deal_id or "").strip()
    normalized_symbol = str(symbol or "").strip()
    if not normalized_deal_id or not normalized_symbol:
        return 0

    start_ms, end_ms = await resolve_replay_archive_window_ms(
        normalized_deal_id,
        open_date=open_date,
        close_date=close_date,
        conn=conn,
    )
    if start_ms is None or end_ms is None:
        return 0

    connection = conn or Tortoise.get_connection("default")
    live_row = _get_live_archive_row(
        normalized_symbol,
        start_ms=start_ms,
        end_ms=end_ms,
    )
    archived_timestamps = await _get_archived_timestamps_ms(
        normalized_deal_id,
        conn=conn,
    )

    ticker_rows = await connection.execute_query_dict(
        "SELECT timestamp, open, high, low, close, volume "
        "FROM tickers "
        "WHERE symbol = ? "
        f"AND {NORMALIZED_TICKER_TIMESTAMP_SQL} >= ? "
        f"AND {NORMALIZED_TICKER_TIMESTAMP_SQL} <= ? "
        f"ORDER BY {NORMALIZED_TICKER_TIMESTAMP_SQL}, timestamp",
        [normalized_symbol, start_ms, end_ms],
    )
    source_rows = _merge_archive_source_rows(
        ticker_rows,
        live_row,
    )
    timeframe_ms = max(
        1,
        timeframe_to_milliseconds(
            resolve_timeframe((await Config.instance()).snapshot())
        ),
    )
    source_timestamps = _extract_archive_timestamps_ms(source_rows)
    best_source_rows = source_rows
    best_score = _score_archive_timestamps(
        source_timestamps,
        start_ms=start_ms,
        end_ms=end_ms,
        timeframe_ms=timeframe_ms,
    )
    archived_score = _score_archive_timestamps(
        archived_timestamps,
        start_ms=start_ms,
        end_ms=end_ms,
        timeframe_ms=timeframe_ms,
    )

    should_try_exchange_repair = (
        live_row is None or allow_live_snapshot_exchange_repair
    ) and (
        (bool(archived_timestamps) and archived_score[0] == 0)
        or (
            allow_missing_archive_exchange_repair
            and not archived_timestamps
            and len(source_rows) <= 2
        )
    )
    if should_try_exchange_repair:
        exchange_rows = await _fetch_exchange_archive_rows(
            normalized_symbol,
            start_ms=start_ms,
            end_ms=end_ms,
        )
        exchange_timestamps = _extract_archive_timestamps_ms(exchange_rows)
        exchange_score = _score_archive_timestamps(
            exchange_timestamps,
            start_ms=start_ms,
            end_ms=end_ms,
            timeframe_ms=timeframe_ms,
        )
        if exchange_score > best_score:
            best_source_rows = exchange_rows
            best_score = exchange_score
            source_timestamps = exchange_timestamps

    if not best_source_rows:
        return 0

    if archived_timestamps:
        if best_score <= archived_score:
            return 0
        if source_timestamps == archived_timestamps:
            return 0

    if archived_timestamps:
        if conn is not None:
            await (
                model.TradeReplayCandles.filter(deal_id=normalized_deal_id)
                .using_db(conn)
                .delete()
            )
        else:
            await model.TradeReplayCandles.filter(deal_id=normalized_deal_id).delete()

    archive_rows = [
        model.TradeReplayCandles(
            deal_id=normalized_deal_id,
            symbol=normalized_symbol,
            timestamp=str(row["timestamp"]),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            close=float(row["close"]),
            volume=float(row["volume"]),
        )
        for row in best_source_rows
    ]
    if conn is not None:
        await model.TradeReplayCandles.bulk_create(archive_rows, using_db=conn)
    else:
        await model.TradeReplayCandles.bulk_create(archive_rows)
    return len(archive_rows)


@dataclass(frozen=True)
class ReplayIndicatorCandle:
    """Single candle used to align replay indicator points."""

    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float


class ReplayIndicatorData:
    """In-memory indicator data source for one replay chart window."""

    def __init__(self, df: pd.DataFrame) -> None:
        self._df = df

    async def get_data_for_pair(
        self, pair: str, timerange: str, length: int
    ) -> pd.DataFrame | None:
        """Return the replay chart candle frame."""
        return self._df

    async def get_data_for_pair_by_days(
        self, pair: str, lookback_days: int
    ) -> pd.DataFrame | None:
        """Return the replay chart candle frame."""
        return self._df

    async def get_latest_timestamp_for_pair(self, pair: str) -> float | None:
        """Return the latest timestamp in the replay candle frame."""
        if self._df.empty:
            return None
        return float(self._df["timestamp"].max())

    def resample_data(self, ohlcv: pd.DataFrame, timerange: str) -> pd.DataFrame | None:
        """Resample OHLCV data to the requested timerange."""
        from service.marketdata import resample_ohlcv_data

        return resample_ohlcv_data(ohlcv, timerange)


class TradeReplayIndicatorService:
    """Build strategy indicator payloads for trade replay charts."""

    def __init__(
        self,
        trades: Trades | None = None,
        config_snapshot_provider: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        if trades is None:
            # Resolve the ledger default at construction: a module-level
            # import would pull infra.database, whose backfill imports
            # this module's archive function, re-entering a half-initialized
            # replay module. Injected collaborators never trigger this.
            from service.ledger import Trades as DefaultTrades

            trades = DefaultTrades()
        self.trades = trades
        self._config_snapshot_provider = (
            config_snapshot_provider or self._load_config_snapshot
        )

    async def get_indicators(
        self,
        deal_id: str,
        timerange: str,
        timestamp_start: str | int | float,
        timestamp_end: str | int | float,
    ) -> dict[str, Any]:
        """Return strategy indicator overlays for a replay deal."""
        from service.marketdata import Indicators
        from service.strategies import StrategyChartIndicatorBuilder

        try:
            normalized_deal_id = str(UUID(str(deal_id)))
            start_ms = int(float(timestamp_start))
            end_ms = int(float(timestamp_end))
        except (TypeError, ValueError):
            return self._empty(timerange)

        if end_ms <= start_ms:
            return self._empty(timerange)

        executions = await self.trades.get_trade_executions(normalized_deal_id)
        strategy_references = self._execution_strategy_references(executions)
        strategies = self._strategy_names(strategy_references)
        source = "execution_ledger"
        if await self.trades.is_open_deal(normalized_deal_id):
            active_dca_strategy = await self._active_dca_strategy()
            if active_dca_strategy:
                active_reference = (active_dca_strategy, None)
                if active_reference not in strategy_references:
                    strategy_references.append(active_reference)
                if active_dca_strategy not in strategies:
                    strategies.append(active_dca_strategy)
                if source == "execution_ledger":
                    source = "execution_ledger_and_active_dca"
        symbol = self._execution_symbol(executions)
        if not symbol or not strategies:
            return self._empty(timerange)

        builder = StrategyChartIndicatorBuilder(symbol, str(timerange))
        versioned_collector = getattr(
            builder,
            "collect_versioned_strategy_requirements",
            None,
        )
        if callable(versioned_collector):
            loaded_strategies = await versioned_collector(strategy_references)
        else:
            loaded_strategies = await builder.collect_strategy_requirements(*strategies)
        if not loaded_strategies:
            return self._payload([], strategies, timerange, source)

        warmup_candles = builder.required_warmup_candles()
        timeframe_ms = timeframe_to_milliseconds(str(timerange))
        warmup_start_ms = max(0, start_ms - warmup_candles * timeframe_ms)
        candles = await self._load_candles(
            normalized_deal_id,
            symbol,
            str(timerange),
            warmup_start_ms,
            end_ms,
            visible_start_ms=start_ms,
        )
        if not candles:
            return self._payload([], strategies, timerange, source)

        data = ReplayIndicatorData(self._candles_to_dataframe(candles))
        indicators = Indicators(data=data)
        replay_start_index = self._first_visible_candle_index(candles, start_ms)
        return self._payload(
            await builder.build(indicators, candles, replay_start_index),
            loaded_strategies,
            timerange,
            source,
        )

    @staticmethod
    async def _load_config_snapshot() -> dict[str, Any]:
        """Return the current runtime config snapshot."""
        from service.config import Config

        return (await Config.instance()).snapshot()

    async def _active_dca_strategy(self) -> str:
        """Return the current recovery strategy without hiding ledger overlays."""
        from tortoise.exceptions import BaseORMException

        try:
            config = await self._config_snapshot_provider()
        except (RuntimeError, TypeError, ValueError, BaseORMException) as exc:
            trades_logging.warning("Failed loading active replay strategy: %s", exc)
            return ""
        return str(config.get("dca_strategy") or "").strip()

    @staticmethod
    def _execution_strategy_references(
        executions: list[dict[str, Any]],
    ) -> list[tuple[str, int | None]]:
        """Return unique strategy-version references in ledger order."""
        references: list[tuple[str, int | None]] = []
        seen: set[tuple[str, int | None]] = set()
        for execution in executions:
            strategy = str(
                execution.get("strategy_slug") or execution.get("strategy_name") or ""
            ).strip()
            raw_version = execution.get("strategy_version")
            try:
                version = int(raw_version) if raw_version is not None else None
            except (TypeError, ValueError):
                version = None
            reference = (strategy, version)
            if not strategy or reference in seen:
                continue
            seen.add(reference)
            references.append(reference)
        return references

    @staticmethod
    def _strategy_names(references: list[tuple[str, int | None]]) -> list[str]:
        """Return unique strategy slugs while preserving ledger order."""
        return list(dict.fromkeys(slug for slug, _version in references))

    @staticmethod
    def _execution_symbol(executions: list[dict[str, Any]]) -> str | None:
        """Return the first non-empty execution symbol."""
        for execution in executions:
            symbol = str(execution.get("symbol") or "").strip()
            if symbol:
                return symbol
        return None

    async def _load_candles(
        self,
        deal_id: str,
        symbol: str,
        timerange: str,
        start_ms: int,
        end_ms: int,
        visible_start_ms: int | None = None,
    ) -> list[ReplayIndicatorCandle]:
        """Load archived candles first, then fall back to ticker history."""
        archived = await self._query_rows(
            table_name="tradereplaycandles",
            identity_column="deal_id",
            identity_value=deal_id,
            start_ms=start_ms,
            end_ms=end_ms,
            start_operator=">=",
        )
        if archived:
            warmup_end_ms = (
                visible_start_ms if visible_start_ms is not None else start_ms
            )
            ticker_warmup = await self._query_rows(
                table_name="tickers",
                identity_column="symbol",
                identity_value=symbol,
                start_ms=start_ms - 60_000,
                end_ms=warmup_end_ms,
                start_operator=">",
            )
            return await asyncio.to_thread(
                self._rows_to_candles,
                [*ticker_warmup, *archived],
                timerange,
            )

        ticker_rows = await self._query_rows(
            table_name="tickers",
            identity_column="symbol",
            identity_value=symbol,
            start_ms=start_ms - 60_000,
            end_ms=end_ms,
            start_operator=">",
        )
        return await asyncio.to_thread(self._rows_to_candles, ticker_rows, timerange)

    @staticmethod
    def _first_visible_candle_index(
        candles: list[ReplayIndicatorCandle],
        visible_start_ms: int,
    ) -> int:
        """Return the candle index where visible replay output begins."""
        for index, candle in enumerate(candles):
            if candle.timestamp >= visible_start_ms:
                return index
        return len(candles)

    async def _query_rows(
        self,
        *,
        table_name: str,
        identity_column: str,
        identity_value: str,
        start_ms: int,
        end_ms: int,
        start_operator: str,
    ) -> list[dict[str, Any]]:
        """Return raw OHLCV rows from an approved time-series table."""
        from tortoise import Tortoise
        from tortoise.exceptions import BaseORMException

        if table_name not in {"tickers", "tradereplaycandles"}:
            return []
        if identity_column not in {"symbol", "deal_id"}:
            return []
        try:
            return await Tortoise.get_connection("default").execute_query_dict(
                "SELECT timestamp, open, high, low, close, volume "
                f"FROM {table_name} "
                f"WHERE {identity_column} = ? "
                f"AND {NORMALIZED_TIMESTAMP_SQL} {start_operator} ? "
                f"AND {NORMALIZED_TIMESTAMP_SQL} <= ? "
                f"ORDER BY {NORMALIZED_TIMESTAMP_SQL}, timestamp",
                [identity_value, start_ms, end_ms],
            )
        except BaseORMException as exc:
            trades_logging.warning(
                "Failed loading replay indicator candles for %s=%s: %s",
                identity_column,
                identity_value,
                exc,
            )
            return []

    @staticmethod
    def _rows_to_candles(
        rows: list[dict[str, Any]],
        timerange: str,
    ) -> list[ReplayIndicatorCandle]:
        """Convert raw DB rows into resampled replay candles."""
        import pandas as pd
        from service.marketdata import resample_ohlcv_data, rows_to_dataframe

        if not rows:
            return []
        df = rows_to_dataframe(rows)
        resampled = resample_ohlcv_data(df, timerange)
        if resampled is None or resampled.empty:
            return []
        return [
            ReplayIndicatorCandle(
                timestamp=int(pd.Timestamp(row["timestamp"]).timestamp() * 1000),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
            )
            for row in resampled.to_dict(orient="records")
        ]

    @staticmethod
    def _candles_to_dataframe(candles: list[ReplayIndicatorCandle]) -> pd.DataFrame:
        """Convert replay candles to the DataFrame shape expected by indicators."""
        import pandas as pd

        return pd.DataFrame(
            [
                {
                    "timestamp": candle.timestamp,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                    "volume": candle.volume,
                }
                for candle in candles
            ]
        )

    @staticmethod
    def _payload(
        indicators: list[dict[str, Any]],
        strategies: list[str],
        timerange: str,
        source: str = "execution_ledger",
    ) -> dict[str, Any]:
        """Return the public replay indicator response payload."""
        return {
            "indicators": indicators,
            "strategies": strategies,
            "timeframe": str(timerange),
            "source": source,
        }

    def _empty(self, timerange: str) -> dict[str, Any]:
        """Return an empty replay indicator payload."""
        return self._payload([], [], timerange)
