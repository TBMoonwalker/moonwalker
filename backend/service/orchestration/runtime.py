"""Shared state and candle helpers for the watcher.

Symbol selection (mandatory symbols, normalization and target
composition) lives in ``symbol_targets``; this module keeps only the
mutable runtime state and the OHLCV candle helpers.
"""

import asyncio
from dataclasses import dataclass, field
from typing import Any


@dataclass
class WatcherRuntimeState:
    """Shared in-process watcher state for the active Moonwalker runtime."""

    ticker_symbols: list[Any] = field(default_factory=list)
    candles: dict[str, list[Any]] = field(default_factory=dict)
    signal_symbols: set[str] = field(default_factory=set)
    mandatory_symbols: set[str] = field(default_factory=set)
    timeframe: str = "1m"
    symbol_update_event: asyncio.Event = field(default_factory=asyncio.Event)
    exchange_watcher_ohlcv: bool = True

    def get_live_candle(self, symbol: str) -> list[Any] | None:
        """Return a copy of the current in-memory candle for a symbol."""
        candle = self.candles.get(symbol)
        if candle is None:
            return None
        return list(candle)

    def notify_symbol_update(self) -> None:
        """Wake the watcher refresh loop after symbol inputs changed."""
        self.symbol_update_event.set()

    def clear_symbol_update(self) -> None:
        """Clear the symbol update event after the refresh loop handled it."""
        self.symbol_update_event.clear()


_active_runtime_state: WatcherRuntimeState | None = None


def set_active_runtime_state(state: WatcherRuntimeState) -> None:
    """Register the active watcher runtime state for this process."""
    global _active_runtime_state
    _active_runtime_state = state


def get_active_runtime_state() -> WatcherRuntimeState:
    """Return the active watcher runtime state for this process."""
    global _active_runtime_state
    if _active_runtime_state is None:
        _active_runtime_state = WatcherRuntimeState()
    return _active_runtime_state


def get_live_candle_snapshot(symbol: str) -> list[Any] | None:
    """Return the latest in-memory candle snapshot for a symbol."""
    return get_active_runtime_state().get_live_candle(symbol)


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
