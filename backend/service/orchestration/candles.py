"""Live forming-candle operations for the Watcher.

Each active runtime keeps one forming candle per symbol in the
``WatcherRuntimeState.candles`` mapping; this module owns only the
operations on that mapping. ``prepare_ohlcv_write`` seeds a symbol's
first row, merges same-timestamp updates, and emits the previous
merged row exactly once when a strictly newer timestamp arrives, so
only the closed candle reaches the OHLCV queue while the newest row
stays in memory. Snapshot reads return an independent copy and
discard helpers evict dropped symbols so a re-added symbol starts
fresh.

State allocation and active-runtime lookup stay in ``runtime``: the
helpers take the candle mapping explicitly, cache no active state,
and import no watcher, database or engine code.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def snapshot_live_candle(
    candle_store: dict[str, list[Any]], symbol: str
) -> list[Any] | None:
    """Return a copy of the current in-memory candle for a symbol."""
    candle = candle_store.get(symbol)
    if candle is None:
        return None
    return list(candle)


def discard_live_candle(candle_store: dict[str, list[Any]], symbol: str) -> None:
    """Evict one symbol's forming candle, if present."""
    candle_store.pop(symbol, None)


def discard_live_candles(
    candle_store: dict[str, list[Any]], symbols: Iterable[str]
) -> None:
    """Evict the forming candles of every dropped symbol."""
    for symbol in symbols:
        candle_store.pop(symbol, None)


def merge_candle(last: list[Any], current: list[Any]) -> list[float]:
    """Merge two candles for the same timestamp into one OHLCV candle."""
    timestamp = float(last[0])
    open_price = float(last[1])
    high_price = max(float(last[2]), float(current[2]))
    low_price = min(float(last[3]), float(current[3]))
    close_price = float(current[4])

    last_volume = float(last[5])
    current_volume = float(current[5])
    volume = (
        current_volume
        if current_volume >= last_volume
        else last_volume + current_volume
    )

    return [timestamp, open_price, high_price, low_price, close_price, volume]


def prepare_ohlcv_write(
    candle_store: dict[str, list[Any]],
    symbol: str,
    ticker: Any,
) -> dict[str, Any] | None:
    """Prepare a closed candle payload while keeping the latest live candle in memory."""
    current_candle = ticker[-1]
    timestamp = current_candle[0]

    last = candle_store.get(symbol)
    if not last or last[0] < timestamp:
        if last:
            t, open_price, high_price, low_price, close_price, volume = last[:6]
            payload = {
                "timestamp": t,
                "symbol": symbol,
                "open": open_price,
                "high": high_price,
                "low": low_price,
                "close": close_price,
                "volume": volume,
            }
        else:
            payload = None
        candle_store[symbol] = current_candle
        return payload

    if last[0] == timestamp:
        candle_store[symbol] = merge_candle(last, current_candle)
    return None
