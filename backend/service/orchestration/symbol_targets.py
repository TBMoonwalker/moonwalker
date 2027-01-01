"""Watcher target selection: which symbols are watched, and in what shape.

One ``SymbolTargets`` instance is held by each ``Watcher``. It owns no
mutable state of its own: ``WatcherRuntimeState`` remains the single source
of mutable target state, read fresh through the injected accessor on every
call and again after every awaited ledger read, so a runtime replaced
while a read was in flight is never written through a stale reference.
The symbol converter and the trade reader are supplied explicitly; this
module imports no watcher code. Composition, application and the three
refresh paths moved out of ``engine.py`` together: startup and incoming
plugin lists refresh from the trade reader, the ``post_save`` hooks
refresh from a fresh reader, and config-only changes recompose from the
current targets without a database read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from service.orchestration.runtime import WatcherRuntimeState


class _TradeReader(Protocol):
    """The trade surface target selection needs: the active symbol list."""

    async def get_symbols(self) -> list[str]:
        """Return the symbols with active trades."""


class _SymbolConverter(Protocol):
    """The converter surface target selection needs: OHLCV pair conversion."""

    def convert_symbols(self, symbols: list[str], timeframe: str = "1m") -> list[Any]:
        """Return ``[symbol, timeframe]`` pairs for the given symbols."""


def get_mandatory_symbols(config: dict[str, Any]) -> set[str]:
    """Return symbols that must always be watched regardless of plugin queues."""
    if not config.get("btc_pulse", False):
        return set()
    currency = str(config.get("currency", "USDC")).upper().strip()
    if not currency:
        return set()
    return {f"BTC/{currency}"}


def normalize_symbols(symbols: list[Any] | None) -> list[str]:
    """Flatten nested symbol lists and return unique trading pairs."""
    if not symbols:
        return []

    flat: list[str] = []
    for symbol in symbols:
        if isinstance(symbol, list):
            flat.extend(entry for entry in symbol if isinstance(entry, str))
        elif isinstance(symbol, str):
            flat.append(symbol)

    valid = [symbol for symbol in flat if "/" in symbol]
    return list(dict.fromkeys(valid))


def compose_ticker_symbols(
    converter: _SymbolConverter,
    *,
    base_symbols: list[str],
    signal_symbols: set[str],
    mandatory_symbols: set[str],
    exchange_watcher_ohlcv: bool,
    timeframe: str,
) -> list[Any]:
    """Merge trades, signal symbols, and mandatory symbols into watch targets."""
    merged_symbols = list(
        dict.fromkeys(base_symbols + sorted(signal_symbols) + sorted(mandatory_symbols))
    )
    if exchange_watcher_ohlcv:
        return converter.convert_symbols(merged_symbols, timeframe)
    return merged_symbols


class SymbolTargets:
    """Own watcher target selection for one ``Watcher``.

    Args:
        converter: Converts merged symbols to ``[symbol, timeframe]``
            pairs when OHLCV watching is enabled.
        trades: Reader of active trade symbols, used by the startup and
            incoming-list refresh paths.
        get_runtime_state: Returns the active ``WatcherRuntimeState``,
            resolved at call time rather than captured at construction.
    """

    def __init__(
        self,
        *,
        converter: _SymbolConverter,
        trades: _TradeReader,
        get_runtime_state: Callable[[], WatcherRuntimeState],
    ) -> None:
        self._converter = converter
        self._trades = trades
        self._get_runtime_state = get_runtime_state

    def _compose_for_state(
        self, runtime_state: WatcherRuntimeState, base_symbols: list[str]
    ) -> list[Any]:
        return compose_ticker_symbols(
            self._converter,
            base_symbols=base_symbols,
            signal_symbols=runtime_state.signal_symbols,
            mandatory_symbols=runtime_state.mandatory_symbols,
            exchange_watcher_ohlcv=runtime_state.exchange_watcher_ohlcv,
            timeframe=runtime_state.timeframe,
        )

    def apply(self, base_symbols: list[str], *, notify: bool = True) -> list[Any]:
        """Store recomputed watch targets and optionally wake the refresh loop.

        The state assignment happens before any notification, and the
        returned list is a separate outer copy of the stored targets.
        """
        runtime_state = self._get_runtime_state()
        runtime_state.ticker_symbols = self._compose_for_state(
            runtime_state, base_symbols
        )
        if notify:
            runtime_state.notify_symbol_update()
        return list(runtime_state.ticker_symbols)

    async def refresh_from_trades(
        self,
        *,
        signal_symbols: list[Any] | None = None,
        notify: bool = True,
    ) -> list[Any]:
        """Refresh watch targets from persisted trades and optional signals.

        An omitted ``signal_symbols`` leaves the current signal state
        untouched; a supplied list (including an empty one) replaces it
        before the ledger read.
        """
        if signal_symbols is not None:
            self._get_runtime_state().signal_symbols = set(
                normalize_symbols(signal_symbols)
            )
        trade_symbols = await self._trades.get_symbols()
        return self.apply(trade_symbols, notify=notify)

    def refresh_from_current_state(self) -> list[Any]:
        """Recompose current watch targets after config-only runtime changes."""
        current_symbols = normalize_symbols(self._get_runtime_state().ticker_symbols)
        return self.apply(current_symbols)

    @classmethod
    async def refresh_for_trade_change(
        cls,
        *,
        converter: _SymbolConverter,
        get_runtime_state: Callable[[], WatcherRuntimeState],
        trade_reader_factory: Callable[[], _TradeReader],
    ) -> list[Any]:
        """Refresh watch targets after a trade was created in the database.

        A fresh reader is created for every call and the active runtime
        state is resolved only after its awaited read, so a runtime
        replaced while the read was in flight receives the new targets.
        """
        reader = trade_reader_factory()
        trade_symbols = await reader.get_symbols()
        targets = cls(
            converter=converter,
            trades=reader,
            get_runtime_state=get_runtime_state,
        )
        return targets.apply(trade_symbols)
