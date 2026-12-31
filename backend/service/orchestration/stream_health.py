"""Per-instance heartbeat state and stall detection for the Watcher stream."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol

from service.marketdata import timeframe_to_seconds


class _TaskLike(Protocol):
    """The task surface stall detection needs: liveness only."""

    def done(self) -> bool:
        """Return whether the task has finished."""


@dataclass(frozen=True)
class StalledSymbol:
    """Evidence that one live symbol feed stopped producing reads."""

    symbol: str
    silence_seconds: float
    threshold_seconds: float


class StreamHealth:
    """Own the heartbeat clocks used to detect a stalled ticker stream.

    One instance is held by each ``Watcher``. It stores only monotonic
    timestamps: the last successful read per symbol and the last dequeued
    stream event. Thresholds, the candle timeframe and task liveness are
    supplied at evaluation time, so runtime configuration changes apply
    without rebuilding the tracker. It imports no watcher code, owns no
    exchange client and never mutates the task map it is handed; recovery
    (rebuilding the client and restarting tasks) stays in the main loop.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock = clock or time.monotonic
        self._last_symbol_data_at: dict[str, float] = {}
        self._last_stream_event_at = self._clock()

    @property
    def last_stream_event_at(self) -> float:
        """Return the monotonic stamp of the last dequeued stream event."""
        return self._last_stream_event_at

    def last_seen_at(self, symbol: str) -> float | None:
        """Return the last successful read stamp for ``symbol``, if any."""
        return self._last_symbol_data_at.get(symbol)

    def symbol_heartbeats(self) -> dict[str, float]:
        """Return a copy of the per-symbol heartbeat stamps."""
        return dict(self._last_symbol_data_at)

    def _resolve_now(self, now: float | None) -> float:
        return self._clock() if now is None else now

    def record_symbol_activity(self, symbol: str, *, now: float | None = None) -> None:
        """Stamp a successful exchange read for ``symbol``."""
        self._last_symbol_data_at[symbol] = self._resolve_now(now)

    def record_stream_event(self, *, now: float | None = None) -> None:
        """Stamp collective activity when a stream event is dequeued."""
        self._last_stream_event_at = self._resolve_now(now)

    def clear_symbol_heartbeats(self) -> None:
        """Drop every per-symbol stamp, for example after a stream reclaim."""
        self._last_symbol_data_at.clear()

    def reconcile(
        self, live_symbols: Iterable[str], *, now: float | None = None
    ) -> None:
        """Align per-symbol heartbeats with the live symbol set.

        Stamps for dropped symbols are pruned, new symbols are seeded with
        ``now`` (the injected clock when omitted), and retained symbols
        keep their existing stamp.
        """
        live = set(live_symbols)
        for symbol in [s for s in self._last_symbol_data_at if s not in live]:
            del self._last_symbol_data_at[symbol]
        stamp = self._resolve_now(now)
        for symbol in live:
            self._last_symbol_data_at.setdefault(symbol, stamp)

    def stale_timeout(self, *, timeframe: str, silence_timeout: float) -> float:
        """Return the per-symbol silence budget in seconds.

        The budget is one configured candle interval, floored at the
        collective stream-silence timeout, so a quiet large-timeframe feed
        is not reclaimed between two candle closes while a dead shared
        websocket still recovers.
        """
        return float(max(silence_timeout, timeframe_to_seconds(timeframe)))

    def silence_seconds(self, *, now: float | None = None) -> float:
        """Return how long the stream has been collectively silent."""
        return self._resolve_now(now) - self._last_stream_event_at

    def find_stalled_symbol(
        self,
        symbol_tasks: Mapping[str, _TaskLike],
        *,
        timeframe: str,
        silence_timeout: float,
        now: float | None = None,
    ) -> StalledSymbol | None:
        """Return the first live symbol whose feed has gone stale, if any.

        Completed tasks are left to the symbol-sync loop and symbols with
        no stamp yet are skipped; a symbol is stalled only when its age
        strictly exceeds the stale threshold. The task map is read through
        a snapshot and never mutated.
        """
        current = self._resolve_now(now)
        threshold = self.stale_timeout(
            timeframe=timeframe, silence_timeout=silence_timeout
        )
        for symbol, task in list(symbol_tasks.items()):
            if task.done():
                continue
            last = self._last_symbol_data_at.get(symbol)
            if last is None or current - last <= threshold:
                continue
            return StalledSymbol(
                symbol=symbol,
                silence_seconds=current - last,
                threshold_seconds=threshold,
            )
        return None
