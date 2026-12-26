"""Market-data public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. The nine pre-existing market-data modules still live
flat under ``service/`` until the Phase 5b package move; this package
currently carries only the live-candle snapshot seam.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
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
    "LiveCandleReader",
    "bind_live_candle_reader",
    "get_live_candle_snapshot",
    "unbind_live_candle_reader",
]

_LAZY_EXPORTS = {
    "LiveCandleReader": "service.marketdata.live_candles",
    "bind_live_candle_reader": "service.marketdata.live_candles",
    "get_live_candle_snapshot": "service.marketdata.live_candles",
    "unbind_live_candle_reader": "service.marketdata.live_candles",
}


def __getattr__(name: str) -> object:
    """Load a curated market-data export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
