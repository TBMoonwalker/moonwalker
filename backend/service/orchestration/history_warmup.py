"""BTC pulse and active-trade strategy history warmup for the Watcher.

One ``HistoryWarmup`` instance is held by each ``Watcher``. It owns the
BTC deduplication key and both warmup task references, and moves
scheduling, backfill, startup waits and the strategy health check
together out of the engine. The trade reader, current-config access,
current-timeframe access and watcher logger are supplied explicitly;
this module imports no watcher code and creates no runtime state.
Scheduling order, data requests, reload behavior and cancellation are
preserved: the BTC startup wait cancels its task on timeout while the
strategy wait is shielded so the warmup keeps running in the background.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol

from service.config import (
    DcaRuntimeConfigView,
    WatcherRuntimeConfigView,
    resolve_history_lookback_days,
    resolve_timeframe,
)
from service.marketdata import Data
from service.orchestration.symbol_targets import get_mandatory_symbols
from service.strategies import (
    get_configured_strategy_history_lookback_days,
    get_configured_strategy_min_history_candles,
    run_strategy_health_check,
)


class _TradeReader(Protocol):
    """The trade surface warmup needs: the active symbol list."""

    async def get_symbols(self) -> list[str]:
        """Return the symbols with active trades."""


class HistoryWarmup:
    """Own BTC pulse and active-trade strategy history warmup tasks."""

    BTC_HISTORY_MIN_ROWS = 120
    STRATEGY_HISTORY_WARMUP_TASK_NAME = "watcher:strategy_history_warmup"
    STARTUP_WAIT_TIMEOUT_SECONDS = 25

    def __init__(
        self,
        *,
        trades: _TradeReader,
        get_config: Callable[[], dict[str, Any] | None],
        get_timeframe: Callable[[], str],
        logger: Any,
    ) -> None:
        """Bind warmup to the watcher's trade reader, config and logger.

        Args:
            trades: Reader of active trade symbols.
            get_config: Returns the watcher's current config, read at
                backfill and startup-wait time rather than at schedule
                time.
            get_timeframe: Returns the watcher's current runtime
                timeframe, used for the BTC lookback calculation.
            logger: The watcher logger used for warmup messages.
        """
        self._trades = trades
        self._get_config = get_config
        self._get_timeframe = get_timeframe
        self._logger = logger
        self._btc_warmup_task: asyncio.Task | None = None
        # Deduplication signature for the running BTC warmup (not a secret).
        self._btc_warmup_signature: tuple[Any, ...] | None = None
        self._strategy_history_warmup_task: asyncio.Task | None = None

    def schedule_btc_pulse_history_warmup(
        self,
        config: dict[str, Any],
        watcher_config: WatcherRuntimeConfigView | None = None,
    ) -> None:
        """Schedule BTC history prefill to stabilize BTC pulse calculations."""
        watcher_config = watcher_config or WatcherRuntimeConfigView.from_config(config)
        if not watcher_config.btc_pulse_enabled:
            return

        mandatory_symbols = get_mandatory_symbols(config)
        if not mandatory_symbols:
            return
        btc_symbol = next(iter(mandatory_symbols))

        try:
            history_days = resolve_history_lookback_days(
                config, timeframe=self._get_timeframe()
            )
        except (TypeError, ValueError):
            history_days = 90

        warmup_signature = (
            btc_symbol,
            history_days,
            watcher_config.exchange_connection.exchange,
            watcher_config.exchange_connection.market,
            watcher_config.exchange_connection.exchange_hostname,
            watcher_config.exchange_connection.dry_run,
        )
        if warmup_signature == self._btc_warmup_signature and self._btc_warmup_task:
            if not self._btc_warmup_task.done():
                return

        if self._btc_warmup_task and not self._btc_warmup_task.done():
            self._btc_warmup_task.cancel()

        self._btc_warmup_signature = warmup_signature
        self._btc_warmup_task = asyncio.create_task(
            self.warmup_btc_pulse_history(btc_symbol, history_days)
        )

    async def warmup_btc_pulse_history(self, symbol: str, history_days: int) -> None:
        """Backfill BTC history once when required for BTC pulse."""
        data = Data()
        try:
            count = await data.count_history_data_for_symbol(symbol)
            history_rows = 0 if count is False else int(count)
            if history_rows >= self.BTC_HISTORY_MIN_ROWS:
                self._logger.info(
                    "BTC pulse history warmup skipped for %s, %s rows already present.",
                    symbol,
                    history_rows,
                )
                return

            success = await data.add_history_data_for_symbol(
                symbol, history_days, self._get_config()
            )
            if success:
                self._logger.info(
                    "BTC pulse history warmup completed for %s (%s days).",
                    symbol,
                    history_days,
                )
            else:
                self._logger.warning("BTC pulse history warmup failed for %s.", symbol)
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError) as exc:
            self._logger.error(
                "BTC pulse history warmup error for %s: %s", symbol, exc, exc_info=True
            )
        finally:
            await data.close()

    async def await_btc_warmup_if_needed(self) -> None:
        """Await warmup briefly so startup has BTC history before pulse checks."""
        if not WatcherRuntimeConfigView.from_config(
            self._get_config() or {}
        ).btc_pulse_enabled:
            return
        if not self._btc_warmup_task:
            return
        warmup_task = self._btc_warmup_task
        try:
            await asyncio.wait_for(
                warmup_task, timeout=self.STARTUP_WAIT_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            self._logger.warning("BTC pulse warmup timed out; continuing startup.")
        except asyncio.CancelledError:
            if asyncio.current_task() and asyncio.current_task().cancelling():
                raise
            self._logger.warning(
                "BTC pulse warmup was replaced during watcher startup; "
                "continuing startup."
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            self._logger.warning("BTC pulse warmup completed with warning: %s", exc)

    async def await_strategy_history_warmup_if_needed(self) -> None:
        """Await active-trade history warmup briefly before watcher startup."""
        if not self._strategy_history_warmup_task:
            return
        warmup_task = self._strategy_history_warmup_task
        try:
            await asyncio.wait_for(
                asyncio.shield(warmup_task),
                timeout=self.STARTUP_WAIT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            self._logger.warning(
                "Strategy history warmup timed out after 25s; continuing "
                "startup while warmup runs in the background."
            )
        except asyncio.CancelledError:
            if asyncio.current_task() and asyncio.current_task().cancelling():
                raise
            self._logger.warning(
                "Strategy history warmup was replaced during watcher startup; "
                "continuing startup."
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            self._logger.warning(
                "Strategy history warmup completed with warning: %s",
                exc,
            )

    def schedule_active_trade_strategy_history_warmup(
        self,
        config: dict[str, Any],
    ) -> None:
        """Schedule history backfill for already-active trade symbols if needed."""
        timeframe = resolve_timeframe(config)
        required_candles = get_configured_strategy_min_history_candles(
            config,
            include_signal_strategy=False,
        )
        required_history_days = get_configured_strategy_history_lookback_days(
            config,
            timeframe,
            include_signal_strategy=False,
        )
        if required_candles <= 0 or required_history_days <= 0:
            return

        if (
            self._strategy_history_warmup_task
            and not self._strategy_history_warmup_task.done()
        ):
            self._strategy_history_warmup_task.cancel()

        config_snapshot = dict(config)
        self._strategy_history_warmup_task = asyncio.create_task(
            self.warmup_active_trade_strategy_history(
                config_snapshot,
                timeframe=timeframe,
                required_candles=required_candles,
                required_history_days=required_history_days,
            ),
            name=self.STRATEGY_HISTORY_WARMUP_TASK_NAME,
        )

    async def warmup_active_trade_strategy_history(
        self,
        config: dict[str, Any],
        *,
        timeframe: str,
        required_candles: int,
        required_history_days: int,
    ) -> None:
        """Ensure active-trade symbols have enough history for strategy evaluation."""
        data = Data()
        try:
            trade_symbols = await self._trades.get_symbols()
            if not trade_symbols:
                return

            warmed_symbols = 0
            refreshed_symbols = 0
            strategy_ready_symbols: list[str] = []
            still_short_symbols: list[str] = []
            for symbol in trade_symbols:
                had_history = await data.has_sufficient_resampled_history(
                    symbol,
                    timeframe,
                    required_candles,
                )

                success = await data.add_history_data_for_symbol(
                    symbol,
                    required_history_days,
                    config,
                    success_timeframe=timeframe,
                    success_minimum_candles=required_candles,
                )
                if success and await data.has_sufficient_resampled_history(
                    symbol,
                    timeframe,
                    required_candles,
                ):
                    if had_history:
                        refreshed_symbols += 1
                    else:
                        warmed_symbols += 1
                    strategy_ready_symbols.append(symbol)
                    continue

                still_short_symbols.append(symbol)

            if warmed_symbols:
                self._logger.info(
                    "Strategy history warmup completed for %s active symbol(s) "
                    "(timeframe=%s, required_candles=%s, lookback_days=%s).",
                    warmed_symbols,
                    timeframe,
                    required_candles,
                    required_history_days,
                )
            if refreshed_symbols:
                self._logger.info(
                    "Strategy history startup check refreshed %s active "
                    "symbol(s) (timeframe=%s, required_candles=%s).",
                    refreshed_symbols,
                    timeframe,
                    required_candles,
                )
            if still_short_symbols:
                self._logger.warning(
                    "Strategy history warmup remains insufficient for %s "
                    "(timeframe=%s, required_candles=%s).",
                    still_short_symbols,
                    timeframe,
                    required_candles,
                )
            await self.run_active_trade_strategy_health_check(
                config,
                timeframe=timeframe,
                symbols=strategy_ready_symbols,
            )
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError) as exc:
            self._logger.error(
                "Active trade strategy history warmup failed: %s",
                exc,
                exc_info=True,
            )
        finally:
            await data.close()

    async def run_active_trade_strategy_health_check(
        self,
        config: dict[str, Any],
        *,
        timeframe: str,
        symbols: list[str],
    ) -> None:
        """Log a startup health signal for active-trade strategy evaluation."""
        if not symbols:
            return
        runtime_config = DcaRuntimeConfigView.from_config(config)
        if not runtime_config.dynamic_dca or not runtime_config.dca_strategy:
            return
        await run_strategy_health_check(
            runtime_config.dca_strategy,
            timeframe,
            symbols,
            side="buy",
        )

    async def cancel_btc_warmup(self) -> None:
        """Clear, cancel and await the tracked BTC warmup task, if any."""
        task = self._btc_warmup_task
        self._btc_warmup_task = None
        await self._cancel_optional_task(task)

    async def cancel_strategy_history_warmup(self) -> None:
        """Clear, cancel and await the tracked strategy warmup task, if any."""
        task = self._strategy_history_warmup_task
        self._strategy_history_warmup_task = None
        await self._cancel_optional_task(task)

    @staticmethod
    async def _cancel_optional_task(task: asyncio.Task | None) -> None:
        """Cancel an optional task and wait for it to finish."""
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
