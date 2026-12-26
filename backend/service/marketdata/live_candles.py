"""Market-data access to the watcher's live (still-forming) candle.

Only the watcher owns live candles. This module is the market-data side
of the D5 seam (docs/designs/backend-target-architecture.md): the
composition root binds the watcher's snapshot callable here at startup
and unbinds it on shutdown, and chart and replay readers call
``get_live_candle_snapshot`` without importing orchestration.

Only the callback is stored. No watcher state is copied into a second
cache and importing this module creates no watcher, so a reader always
resolves whatever runtime state is active at call time — including
after the active state is replaced without rebinding.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

LiveCandleReader = Callable[[str], "list[Any] | None"]

_reader: LiveCandleReader | None = None


def bind_live_candle_reader(reader: LiveCandleReader) -> None:
    """Bind the synchronous live-candle reader owned by the watcher.

    Args:
        reader: Callable returning a candle list for a symbol, or
            ``None`` when the symbol has no live candle.
    """
    global _reader
    _reader = reader


def unbind_live_candle_reader() -> None:
    """Clear any bound live-candle reader.

    After this call, ``get_live_candle_snapshot`` returns ``None`` until
    a reader is bound again.
    """
    global _reader
    _reader = None


def get_live_candle_snapshot(symbol: str) -> list[Any] | None:
    """Return an independent copy of the live candle for a symbol.

    Args:
        symbol: Trading pair to look up.

    Returns:
        A new list holding the current candle, or ``None`` when no
        reader is bound or the symbol has no live candle.
    """
    if _reader is None:
        return None
    snapshot = _reader(symbol)
    if snapshot is None:
        return None
    return list(snapshot)
