"""External enrichment: market-rank snapshots, ATH caching, and volume parsing.

The three enrichment concerns stay independent: rank lookup owns one HTTP
client and a bounded-stale snapshot, ATH owns per-instance caches backed by
``AthCache``, and volume parsing is a pure normalization function. The two
loggers keep their original destinations (``coin_market_cap.log`` for rank
warnings, ``ath.log`` for ATH failures) under distinct module globals so a
merged module never conflates them.
"""

from __future__ import annotations

import asyncio
import math
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

import ccxt.async_support as ccxt
import helper
import httpx
import model
from service.config import resolve_history_lookback_days
from service.orders.exchange.transport import Exchange

coin_market_cap_logging = helper.LoggerFactory.get_logger(
    "logs/coin_market_cap.log",
    "coin_market_cap",
)
ath_logging = helper.LoggerFactory.get_logger("logs/ath.log", "ath")

CMC_MAP_URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/map"
SNAPSHOT_REFRESH_SECONDS = 24 * 60 * 60
SNAPSHOT_MAX_STALE_SECONDS = 7 * 24 * 60 * 60
REQUEST_TIMEOUT_SECONDS = 10.0
REQUEST_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 0.25


@dataclass(frozen=True)
class MarketCapRankSnapshot:
    """One immutable symbol-to-rank provider snapshot."""

    ranks: Mapping[str, int]
    fetched_at: float


@dataclass(frozen=True)
class MarketCapRankLookup:
    """Explain the rank data available for one admission decision."""

    rank: int | None
    available: bool
    reason_code: str
    snapshot_age_seconds: float | None = None
    stale: bool = False


class CoinMarketCapRankService:
    """Own one HTTP client and one bounded-stale market-rank snapshot."""

    def __init__(
        self,
        *,
        client_factory: Callable[..., httpx.AsyncClient] = httpx.AsyncClient,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize an inactive service.

        Args:
            client_factory: Factory used to create the lifespan-owned HTTP client.
            clock: Monotonic clock used to age snapshots.
        """
        self._client_factory = client_factory
        self._clock = clock
        self._client: httpx.AsyncClient | None = None
        self._snapshot: MarketCapRankSnapshot | None = None
        self._snapshot_owner: bytearray | None = None
        self._refresh_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[MarketCapRankSnapshot | None] | None = None

    async def start(self) -> None:
        """Create the pooled HTTP client for the current application lifespan."""
        if self._client is None:
            self._client = self._client_factory(timeout=REQUEST_TIMEOUT_SECONDS)

    async def shutdown(self) -> None:
        """Stop background refresh work and close the pooled HTTP client."""
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)
        self._refresh_task = None

        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self._clear_snapshot_owner()
        self._snapshot = None

    async def lookup(self, api_key: str, symbol: str) -> MarketCapRankLookup:
        """Return a rank using fresh data or a bounded-stale snapshot."""
        normalized_key = api_key.strip()
        normalized_symbol = symbol.strip().upper()
        if not normalized_key:
            return MarketCapRankLookup(
                rank=None,
                available=False,
                reason_code="cmc_api_key_missing",
            )
        if not normalized_symbol:
            return MarketCapRankLookup(
                rank=None,
                available=False,
                reason_code="cmc_symbol_missing",
            )
        if self._client is None:
            return MarketCapRankLookup(
                rank=None,
                available=False,
                reason_code="cmc_service_not_started",
            )

        snapshot = self._matching_snapshot(normalized_key)
        if snapshot is not None:
            age = max(0.0, self._clock() - snapshot.fetched_at)
            if age <= SNAPSHOT_REFRESH_SECONDS:
                return self._lookup_snapshot(
                    snapshot,
                    normalized_symbol,
                    age=age,
                    stale=False,
                )
            if age <= SNAPSHOT_MAX_STALE_SECONDS:
                self._schedule_refresh(normalized_key)
                return self._lookup_snapshot(
                    snapshot,
                    normalized_symbol,
                    age=age,
                    stale=True,
                )

        snapshot = await self._refresh(normalized_key)
        if snapshot is None:
            return MarketCapRankLookup(
                rank=None,
                available=False,
                reason_code="cmc_snapshot_unavailable",
            )
        return self._lookup_snapshot(
            snapshot,
            normalized_symbol,
            age=max(0.0, self._clock() - snapshot.fetched_at),
            stale=False,
        )

    def _matching_snapshot(self, api_key: str) -> MarketCapRankSnapshot | None:
        """Return the snapshot only when it belongs to the current credential."""
        if (
            self._snapshot is not None
            and self._snapshot_owner is not None
            and secrets.compare_digest(
                self._snapshot_owner,
                api_key.encode("utf-8"),
            )
        ):
            return self._snapshot
        return None

    def _replace_snapshot(
        self,
        snapshot: MarketCapRankSnapshot,
        api_key: str,
    ) -> None:
        """Install a snapshot while keeping its credential outside its repr."""
        self._clear_snapshot_owner()
        self._snapshot_owner = bytearray(api_key.encode("utf-8"))
        self._snapshot = snapshot

    def _clear_snapshot_owner(self) -> None:
        """Best-effort clear the private in-memory snapshot credential."""
        if self._snapshot_owner is None:
            return
        self._snapshot_owner[:] = bytes(len(self._snapshot_owner))
        self._snapshot_owner = None

    @staticmethod
    def _lookup_snapshot(
        snapshot: MarketCapRankSnapshot,
        symbol: str,
        *,
        age: float,
        stale: bool,
    ) -> MarketCapRankLookup:
        """Resolve one symbol from a validated snapshot."""
        rank = snapshot.ranks.get(symbol)
        if rank is None:
            return MarketCapRankLookup(
                rank=None,
                available=False,
                reason_code="cmc_symbol_not_ranked",
                snapshot_age_seconds=age,
                stale=stale,
            )
        return MarketCapRankLookup(
            rank=rank,
            available=True,
            reason_code="cmc_snapshot_stale" if stale else "cmc_snapshot_fresh",
            snapshot_age_seconds=age,
            stale=stale,
        )

    def _schedule_refresh(self, api_key: str) -> None:
        """Start at most one stale-while-revalidate refresh."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.create_task(
            self._refresh(api_key, force=True),
            name="moonwalker:cmc-rank-refresh",
        )

    async def _refresh(
        self,
        api_key: str,
        *,
        force: bool = False,
    ) -> MarketCapRankSnapshot | None:
        """Refresh once under a single-flight lock."""
        async with self._refresh_lock:
            existing = self._matching_snapshot(api_key)
            if existing is not None and not force:
                age = max(0.0, self._clock() - existing.fetched_at)
                if age <= SNAPSHOT_REFRESH_SECONDS:
                    return existing

            if self._client is None:
                return None

            for attempt in range(1, REQUEST_ATTEMPTS + 1):
                try:
                    response = await self._client.get(
                        CMC_MAP_URL,
                        headers={"X-CMC_PRO_API_KEY": api_key},
                        params={"start": 1, "limit": 5000, "sort": "cmc_rank"},
                    )
                    response.raise_for_status()
                    ranks = self._parse_ranks(response.json())
                    snapshot = MarketCapRankSnapshot(
                        ranks=MappingProxyType(ranks),
                        fetched_at=self._clock(),
                    )
                    self._replace_snapshot(snapshot, api_key)
                    return snapshot
                except (httpx.HTTPError, TypeError, ValueError, KeyError) as exc:
                    coin_market_cap_logging.warning(
                        "CMC rank snapshot refresh attempt %s/%s failed: %s",
                        attempt,
                        REQUEST_ATTEMPTS,
                        exc,
                    )
                    if attempt < REQUEST_ATTEMPTS:
                        await asyncio.sleep(RETRY_DELAY_SECONDS * attempt)

            return None

    @staticmethod
    def _parse_ranks(payload: Any) -> dict[str, int]:
        """Validate a provider response into a normalized rank mapping."""
        if not isinstance(payload, dict):
            raise ValueError("CMC payload is not an object")
        status = payload.get("status")
        if not isinstance(status, dict) or status.get("error_code") != 0:
            raise ValueError("CMC payload reports an error")
        entries = payload.get("data")
        if not isinstance(entries, list):
            raise ValueError("CMC payload data is not a list")

        ranks: dict[str, int] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            symbol = str(entry.get("symbol") or "").strip().upper()
            rank = entry.get("rank")
            if (
                symbol
                and isinstance(rank, int)
                and not isinstance(rank, bool)
                and rank > 0
            ):
                ranks.setdefault(symbol, rank)
        if not ranks:
            raise ValueError("CMC payload contains no valid ranks")
        return ranks


coin_market_cap_rank_service = CoinMarketCapRankService()


class AthService:
    """Fetch and cache ATH values for configurable lookback windows."""

    SUPPORTED_TIMEFRAMES = {"4h", "1d", "1w"}

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        """Initialize ATH service resources.

        Args:
            clock: Epoch-seconds clock used to age caches; defaults to
                ``time.time`` looked up at call time.
        """
        self._clock = clock
        self.exchange = Exchange()
        self._cache: dict[tuple[str, str], tuple[float, float]] = {}

    def _now(self) -> float:
        """Return the current epoch time from the injected or system clock."""
        if self._clock is not None:
            return self._clock()
        return time.time()

    async def close(self) -> None:
        """Close exchange resources owned by this ATH service."""
        await self.exchange.close()

    def _to_utc_aware(self, value: datetime) -> datetime:
        """Normalize datetime values to UTC-aware for safe comparisons."""
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def normalize_lookback(self, config: dict[str, Any]) -> tuple[str, int, str]:
        """Normalize configurable lookback and timeframe settings.

        Returns:
            (timeframe, lookback_days, cache_window_key)
        """
        timeframe = (
            str(config.get("dynamic_dca_ath_timeframe", "4h") or "4h").strip().lower()
        )

        if timeframe not in self.SUPPORTED_TIMEFRAMES:
            timeframe = "4h"

        lookback_days = resolve_history_lookback_days(config, timeframe=timeframe)
        cache_window_key = f"{lookback_days}d@{timeframe}"
        return timeframe, lookback_days, cache_window_key

    async def get_recent_ath(
        self,
        symbol: str,
        config: dict[str, Any],
        cache_ttl_seconds: int = 60,
    ) -> tuple[float, str]:
        """Get recent ATH for symbol from cache or exchange.

        Args:
            symbol: Trading pair symbol (e.g. BTC/USDT).
            config: Runtime configuration used by Exchange.
            cache_ttl_seconds: TTL for in-memory and DB cache freshness.

        Returns:
            Tuple of (ath_value, normalized_cache_window_key).
        """
        timeframe, lookback_days, window = self.normalize_lookback(config)
        ttl = max(int(cache_ttl_seconds), 5)
        cache_lookup = (symbol, window)
        now = self._now()

        in_memory = self._cache.get(cache_lookup)
        if in_memory and in_memory[0] > now:
            return in_memory[1], window

        fresh_after = datetime.fromtimestamp(now, tz=UTC) - timedelta(seconds=ttl)
        persisted = await model.AthCache.get_or_none(symbol=symbol, window=window)
        if persisted and self._to_utc_aware(persisted.updated_at) >= fresh_after:
            ath = float(persisted.ath)
            self._cache[cache_lookup] = (now + ttl, ath)
            return ath, window

        ath = await self._fetch_ath_from_exchange(
            symbol=symbol,
            config=config,
            timeframe=timeframe,
            lookback_days=lookback_days,
        )
        if ath <= 0 and persisted:
            ath = float(persisted.ath)

        if ath > 0:
            await model.AthCache.update_or_create(
                symbol=symbol,
                window=window,
                defaults={
                    "ath": ath,
                    "source_timeframe": timeframe,
                    "window_days": lookback_days,
                },
            )

        self._cache[cache_lookup] = (now + ttl, ath)
        return ath, window

    async def _fetch_ath_from_exchange(
        self,
        symbol: str,
        config: dict[str, Any],
        timeframe: str,
        lookback_days: int,
    ) -> float:
        """Fetch ATH from exchange OHLCV data for a configured window."""
        # Preserve the pre-consolidation calendar-day subtraction in local
        # wall time: fixed 86400-second intervals shift the query boundary
        # by an hour across daylight-saving transitions.
        since = int(
            (
                datetime.fromtimestamp(self._now()) - timedelta(days=lookback_days)
            ).timestamp()
            * 1000
        )

        try:
            candles = await self.exchange.get_history_for_symbol(
                config=config,
                symbol=symbol,
                timeframe=timeframe,
                limit=500,
                since=since,
            )
        except (ccxt.BaseError, OSError, RuntimeError) as exc:
            ath_logging.error("Failed to fetch ATH candles for %s: %s", symbol, exc)
            return 0.0

        highs = [
            float(candle[2])
            for candle in candles
            if isinstance(candle, list) and len(candle) >= 3
        ]
        if not highs:
            return 0.0
        return max(highs)


_ABBREVIATED_VOLUME = re.compile(
    r"^(?P<size>(?:\d+(?:\.\d*)?|\.\d+))(?P<unit>[kKmMbB])$"
)
_PLAIN_VOLUME_NUMBER = re.compile(r"^(?:\d+(?:\.\d*)?|\.\d+)$")
_NUMERIC_UNITS = (
    ("B", 1_000_000_000.0),
    ("M", 1_000_000.0),
    ("K", 1_000.0),
)


@dataclass(frozen=True)
class ExternalVolume:
    """Normalized volume compatible with Moonwalker's volume filter."""

    unit: str
    size: float


@dataclass(frozen=True)
class ExternalVolumeParseResult:
    """Parsed volume or a stable source-specific rejection reason."""

    volume: ExternalVolume | None
    reason_code: str | None


def parse_external_volume(value: Any) -> ExternalVolumeParseResult:
    """Normalize numeric base-unit volumes or explicit K/M/B abbreviations."""
    if isinstance(value, bool) or value is None:
        return ExternalVolumeParseResult(None, "symsignals_volume_invalid_type")

    if isinstance(value, (int, float)):
        numeric = float(value)
        if not math.isfinite(numeric):
            return ExternalVolumeParseResult(None, "symsignals_volume_nonfinite")
        if numeric < 0:
            return ExternalVolumeParseResult(None, "symsignals_volume_negative")
        for unit, divisor in _NUMERIC_UNITS:
            if numeric >= divisor:
                return ExternalVolumeParseResult(
                    ExternalVolume(unit=unit, size=numeric / divisor),
                    None,
                )
        return ExternalVolumeParseResult(None, "symsignals_volume_missing_unit")

    if not isinstance(value, str):
        return ExternalVolumeParseResult(None, "symsignals_volume_invalid_type")

    normalized = value.strip()
    match = _ABBREVIATED_VOLUME.fullmatch(normalized)
    if match is None:
        if _PLAIN_VOLUME_NUMBER.fullmatch(normalized):
            return ExternalVolumeParseResult(None, "symsignals_volume_missing_unit")
        return ExternalVolumeParseResult(None, "symsignals_volume_malformed")

    size = float(match.group("size"))
    if not math.isfinite(size):
        return ExternalVolumeParseResult(None, "symsignals_volume_nonfinite")
    return ExternalVolumeParseResult(
        ExternalVolume(unit=match.group("unit").upper(), size=size),
        None,
    )
