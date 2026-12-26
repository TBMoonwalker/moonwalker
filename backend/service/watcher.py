"""Exchange watcher and ticker event processing."""

import asyncio
import time
from typing import Any

import ccxt.pro as ccxtpro
import helper
import model
from service.accumulation.notifications import accumulation_input_notifications
from service.config import (
    Config,
    DcaRuntimeConfigView,
    ExchangeConnectionConfigView,
    WatcherRuntimeConfigView,
    resolve_history_lookback_days,
    resolve_timeframe,
)
from service.data import Data
from service.data_timeframes import timeframe_to_seconds
from service.database import run_sqlite_write_with_retry
from service.dca import Dca
from service.strategy_capability import (
    get_configured_strategy_history_lookback_days,
    get_configured_strategy_min_history_candles,
)
from service.strategy_runtime import run_strategy_health_check
from service.trades import Trades
from service.watcher_queue import (
    pop_pending_dca_payload,
    queue_bounded_payload,
    queue_dca_payload,
)
from service.watcher_runtime import (
    WatcherRuntimeState,
    compose_ticker_symbols,
    get_active_runtime_state,
    get_mandatory_symbols,
    normalize_symbols,
    prepare_ohlcv_write,
    set_active_runtime_state,
)
from service.watcher_tasks import (
    ensure_worker_tasks,
    start_worker_tasks,
    sync_symbol_tasks,
)
from tortoise import BaseDBAsyncClient
from tortoise.signals import post_save

logging = helper.LoggerFactory.get_logger("logs/watcher.log", "watcher")
utils = helper.Utils()


class ExchangeNotConfiguredError(RuntimeError):
    """A watch cycle ran before the exchange was configured.

    The pre-configuration startup race is not an operational failure: the
    reconnect loop defers it at warning level with a parameterized message
    instead of a traceback and error noise until the configuration lands.
    """


class Watcher:
    """Watch exchange tickers and process trading signals."""

    TICKER_PRICE_TYPE = "ticker_price"
    RECONNECT_DELAY = 5
    MAX_RECONNECT_DELAY = 60
    REFRESH_TIMEOUT = 30
    OHLCV_FLUSH_INTERVAL = 1.0
    OHLCV_BATCH_SIZE = 200
    DCA_QUEUE_MAXSIZE = 1000
    OHLCV_QUEUE_MAXSIZE = 5000
    BTC_HISTORY_MIN_ROWS = 120
    DCA_WORKER_TASK_NAME = "watcher:dca_worker"
    OHLCV_WORKER_TASK_NAME = "watcher:ohlcv_worker"
    STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 60.0
    STREAM_SILENCE_TIMEOUT_SECONDS = 1800.0
    _runtime_state: WatcherRuntimeState | None = None

    @classmethod
    def _get_runtime_state(cls) -> WatcherRuntimeState:
        """Return the active watcher runtime state for this process."""
        if cls._runtime_state is None:
            cls._runtime_state = get_active_runtime_state()
        else:
            set_active_runtime_state(cls._runtime_state)
        return cls._runtime_state

    @classmethod
    def get_live_candle_snapshot(cls, symbol: str) -> list[Any] | None:
        """Return the latest in-memory candle snapshot for a symbol.

        The active runtime state is resolved on every read, so replacing
        the active state (for example by constructing a new watcher)
        takes effect without rebinding the market-data reader.
        """
        return get_active_runtime_state().get_live_candle(symbol)

    @property
    def runtime_state(self) -> WatcherRuntimeState:
        """Return the active runtime state bound to this watcher instance."""
        return self._get_runtime_state()

    def __init__(self) -> None:
        Watcher._runtime_state = WatcherRuntimeState()
        set_active_runtime_state(Watcher._runtime_state)
        self.trades = Trades()
        self.dca = Dca(balance_notifier=accumulation_input_notifications)
        self.config = None
        self.exchange = None
        self.status = True
        self.symbol_tasks: dict[str, asyncio.Task] = {}
        self.event_queue = asyncio.Queue()
        self.dca_queue: asyncio.Queue[str] = asyncio.Queue(
            maxsize=self.DCA_QUEUE_MAXSIZE
        )
        self.ohlcv_queue = asyncio.Queue(maxsize=self.OHLCV_QUEUE_MAXSIZE)
        self.last_price = {}
        self._last_symbol_data_at: dict[str, float] = {}
        self._pending_dca_payloads: dict[str, dict[str, Any]] = {}
        self._queued_dca_symbols: set[str] = set()
        self._consumer_task: asyncio.Task | None = None
        self._worker_tasks: list[asyncio.Task] = []
        self._reload_lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()
        self._reload_task: asyncio.Task | None = None
        self._pending_reload_config: dict[str, Any] | None = None
        self._btc_warmup_task: asyncio.Task | None = None
        self._btc_warmup_key: tuple[Any, ...] | None = None
        self._strategy_history_warmup_task: asyncio.Task | None = None
        self._stream_watchdog_task: asyncio.Task | None = None
        self._reclaim_stream_requested = False
        self._last_stream_event_at = time.monotonic()

    async def init(self) -> None:
        """Initialize the watcher from current configuration."""
        config = await Config.instance()
        config.subscribe(self.on_config_change)
        self.on_config_change(config.snapshot())

    def on_config_change(self, config: dict[str, Any]) -> None:
        """Reload watcher configuration and exchange client."""
        logging.info("Reload watcher")
        runtime_state = self.runtime_state
        watcher_config = WatcherRuntimeConfigView.from_config(config)
        self.config = config
        self._pending_reload_config = dict(config)
        if self._reload_task is None or self._reload_task.done():
            self._reload_task = asyncio.create_task(self._drain_exchange_reloads())

        runtime_state.exchange_watcher_ohlcv = watcher_config.watcher_ohlcv
        runtime_state.timeframe = watcher_config.timeframe
        runtime_state.mandatory_symbols = self.__get_mandatory_symbols(config)
        self._refresh_symbol_targets_from_current_state()
        self._schedule_btc_pulse_history_warmup(config, watcher_config)
        self._schedule_active_trade_strategy_history_warmup(config)

    async def _drain_exchange_reloads(self) -> None:
        """Serialize watcher exchange reloads and coalesce rapid config bursts."""
        while self._pending_reload_config is not None:
            config = self._pending_reload_config
            self._pending_reload_config = None

            try:
                await self._reload_exchange_client(config)
            except asyncio.CancelledError:
                raise
            except (
                AttributeError,
                RuntimeError,
                TypeError,
                ValueError,
                ccxtpro.BaseError,
                OSError,
            ) as exc:
                logging.error(
                    "Failed to reload watcher exchange client: %s",
                    exc,
                    exc_info=True,
                )

    @staticmethod
    def __get_mandatory_symbols(config: dict[str, Any]) -> set[str]:
        """Return symbols that must always be watched regardless of plugin queues."""
        return get_mandatory_symbols(config)

    @classmethod
    def _compose_ticker_symbols(cls, base_symbols: list[str]) -> list[Any]:
        """Merge trades, signal symbols, and mandatory symbols into watch targets."""
        runtime_state = cls._get_runtime_state()
        return compose_ticker_symbols(
            utils,
            base_symbols=base_symbols,
            signal_symbols=runtime_state.signal_symbols,
            mandatory_symbols=runtime_state.mandatory_symbols,
            exchange_watcher_ohlcv=runtime_state.exchange_watcher_ohlcv,
            timeframe=runtime_state.timeframe,
        )

    @classmethod
    def _apply_symbol_targets(
        cls,
        base_symbols: list[str],
        *,
        notify: bool = True,
    ) -> list[Any]:
        """Store recomputed watch targets and optionally wake the refresh loop."""
        runtime_state = cls._get_runtime_state()
        runtime_state.ticker_symbols = cls._compose_ticker_symbols(base_symbols)
        if notify:
            runtime_state.notify_symbol_update()
        return list(runtime_state.ticker_symbols)

    async def _refresh_symbol_targets_from_trades(
        self,
        *,
        signal_symbols: list[Any] | None = None,
        notify: bool = True,
    ) -> list[Any]:
        """Refresh watch targets from persisted trades and optional signal symbols."""
        if signal_symbols is not None:
            self.runtime_state.signal_symbols = set(
                self.__normalize_symbols(signal_symbols)
            )
        trade_symbols = await self.trades.get_symbols()
        return self._apply_symbol_targets(trade_symbols, notify=notify)

    @classmethod
    async def _refresh_symbol_targets_for_trade_change(cls) -> list[Any]:
        """Refresh watch targets after trades changed in the database."""
        trade_symbols = await Trades().get_symbols()
        return cls._apply_symbol_targets(trade_symbols)

    def _refresh_symbol_targets_from_current_state(self) -> list[Any]:
        """Recompose current watch targets after config-only runtime changes."""
        current_symbols = self.__normalize_symbols(self.runtime_state.ticker_symbols)
        return self._apply_symbol_targets(current_symbols)

    async def _reload_exchange_client(self, config: dict[str, Any]) -> None:
        """Close any existing client and recreate it from latest config."""
        async with self._reload_lock:
            old_exchange = self.exchange
            self.exchange = None
            exchange_config = ExchangeConnectionConfigView.from_config(config)

            if old_exchange:
                try:
                    await old_exchange.close()
                except (ccxtpro.BaseError, OSError, RuntimeError) as exc:
                    logging.warning("Error closing previous CCXT Pro client: %s", exc)

            if not exchange_config.exchange:
                return

            options: dict[str, Any] = {"defaultType": exchange_config.market}
            hostname = exchange_config.exchange_hostname
            if hostname:
                options["hostname"] = hostname

            exchange_class = getattr(ccxtpro, exchange_config.exchange)
            new_exchange = exchange_class(
                {
                    "apiKey": exchange_config.key,
                    "secret": exchange_config.secret,
                    "options": options,
                }
            )
            if hostname:
                logging.info(
                    "Using custom exchange hostname '%s' for watcher exchange '%s'.",
                    options["hostname"],
                    exchange_config.exchange,
                )
            if exchange_config.dry_run:
                try:
                    new_exchange.enableDemoTrading(True)
                    logging.info(
                        "Enabled CCXT Pro demo trading for exchange '%s'.",
                        exchange_config.exchange,
                    )
                except (AttributeError, NotImplementedError, ccxtpro.BaseError) as exc:
                    raise ValueError(
                        "Dry run requires CCXT Pro enableDemoTrading support, but "
                        f"'{exchange_config.exchange}' could not enable demo trading."
                    ) from exc
            elif exchange_config.sandbox:
                new_exchange.set_sandbox_mode(True)
            self.exchange = new_exchange

    def _schedule_btc_pulse_history_warmup(
        self,
        config: dict[str, Any],
        watcher_config: WatcherRuntimeConfigView | None = None,
    ) -> None:
        """Schedule BTC history prefill to stabilize BTC pulse calculations."""
        watcher_config = watcher_config or WatcherRuntimeConfigView.from_config(config)
        if not watcher_config.btc_pulse_enabled:
            return

        mandatory_symbols = self.__get_mandatory_symbols(config)
        if not mandatory_symbols:
            return
        btc_symbol = next(iter(mandatory_symbols))

        try:
            history_days = resolve_history_lookback_days(
                config, timeframe=self.runtime_state.timeframe
            )
        except (TypeError, ValueError):
            history_days = 90

        warmup_key = (
            btc_symbol,
            history_days,
            watcher_config.exchange_connection.exchange,
            watcher_config.exchange_connection.market,
            watcher_config.exchange_connection.exchange_hostname,
            watcher_config.exchange_connection.dry_run,
        )
        if warmup_key == self._btc_warmup_key and self._btc_warmup_task:
            if not self._btc_warmup_task.done():
                return

        if self._btc_warmup_task and not self._btc_warmup_task.done():
            self._btc_warmup_task.cancel()

        self._btc_warmup_key = warmup_key
        self._btc_warmup_task = asyncio.create_task(
            self._warmup_btc_pulse_history(btc_symbol, history_days)
        )

    async def _warmup_btc_pulse_history(self, symbol: str, history_days: int) -> None:
        """Backfill BTC history once when required for BTC pulse."""
        data = Data()
        try:
            count = await data.count_history_data_for_symbol(symbol)
            history_rows = 0 if count is False else int(count)
            if history_rows >= self.BTC_HISTORY_MIN_ROWS:
                logging.info(
                    "BTC pulse history warmup skipped for %s, %s rows already present.",
                    symbol,
                    history_rows,
                )
                return

            success = await data.add_history_data_for_symbol(
                symbol, history_days, self.config
            )
            if success:
                logging.info(
                    "BTC pulse history warmup completed for %s (%s days).",
                    symbol,
                    history_days,
                )
            else:
                logging.warning("BTC pulse history warmup failed for %s.", symbol)
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError) as exc:
            logging.error(
                "BTC pulse history warmup error for %s: %s", symbol, exc, exc_info=True
            )
        finally:
            await data.close()

    async def _await_btc_warmup_if_needed(self) -> None:
        """Await warmup briefly so startup has BTC history before pulse checks."""
        if not WatcherRuntimeConfigView.from_config(
            self.config or {}
        ).btc_pulse_enabled:
            return
        if not self._btc_warmup_task:
            return
        warmup_task = self._btc_warmup_task
        try:
            await asyncio.wait_for(warmup_task, timeout=25)
        except asyncio.TimeoutError:
            logging.warning("BTC pulse warmup timed out; continuing startup.")
        except asyncio.CancelledError:
            if asyncio.current_task() and asyncio.current_task().cancelling():
                raise
            logging.warning(
                "BTC pulse warmup was replaced during watcher startup; "
                "continuing startup."
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            logging.warning("BTC pulse warmup completed with warning: %s", exc)

    async def _await_strategy_history_warmup_if_needed(self) -> None:
        """Await active-trade history warmup briefly before watcher startup."""
        if not self._strategy_history_warmup_task:
            return
        warmup_task = self._strategy_history_warmup_task
        try:
            await asyncio.wait_for(
                asyncio.shield(warmup_task),
                timeout=25,
            )
        except asyncio.TimeoutError:
            logging.warning(
                "Strategy history warmup timed out after 25s; continuing "
                "startup while warmup runs in the background."
            )
        except asyncio.CancelledError:
            if asyncio.current_task() and asyncio.current_task().cancelling():
                raise
            logging.warning(
                "Strategy history warmup was replaced during watcher startup; "
                "continuing startup."
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            logging.warning(
                "Strategy history warmup completed with warning: %s",
                exc,
            )

    def _schedule_active_trade_strategy_history_warmup(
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
            self._warmup_active_trade_strategy_history(
                config_snapshot,
                timeframe=timeframe,
                required_candles=required_candles,
                required_history_days=required_history_days,
            ),
            name="watcher:strategy_history_warmup",
        )

    async def _warmup_active_trade_strategy_history(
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
            trade_symbols = await self.trades.get_symbols()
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
                logging.info(
                    "Strategy history warmup completed for %s active symbol(s) "
                    "(timeframe=%s, required_candles=%s, lookback_days=%s).",
                    warmed_symbols,
                    timeframe,
                    required_candles,
                    required_history_days,
                )
            if refreshed_symbols:
                logging.info(
                    "Strategy history startup check refreshed %s active "
                    "symbol(s) (timeframe=%s, required_candles=%s).",
                    refreshed_symbols,
                    timeframe,
                    required_candles,
                )
            if still_short_symbols:
                logging.warning(
                    "Strategy history warmup remains insufficient for %s "
                    "(timeframe=%s, required_candles=%s).",
                    still_short_symbols,
                    timeframe,
                    required_candles,
                )
            await self._run_active_trade_strategy_health_check(
                config,
                timeframe=timeframe,
                symbols=strategy_ready_symbols,
            )
        except asyncio.CancelledError:
            raise
        except (RuntimeError, TypeError, ValueError) as exc:
            logging.error(
                "Active trade strategy history warmup failed: %s",
                exc,
                exc_info=True,
            )
        finally:
            await data.close()

    async def _run_active_trade_strategy_health_check(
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

    # ------------------------------------------------------------------- #
    #                Queue-based symbol updates from app.py               #
    # ------------------------------------------------------------------- #

    async def watch_incoming_symbols(self, watcher_queue: asyncio.Queue) -> None:
        """Watch for new symbol lists pushed from the configured signal plugin."""
        logging.info("Started watching incoming symbol updates...")
        while self.status:
            try:
                new_symbol_list = await watcher_queue.get()
                ticker_symbols = await self._refresh_symbol_targets_from_trades(
                    signal_symbols=new_symbol_list
                )
                logging.info("Updated symbol list via queue: %s", ticker_symbols)
                watcher_queue.task_done()
            except asyncio.CancelledError:
                break
            except (RuntimeError, TypeError, ValueError) as e:
                # Broad catch keeps the watcher queue alive on unexpected errors.
                logging.error("Error in watch_incoming_symbols: %s", e, exc_info=True)
                await asyncio.sleep(2)

    # ------------------------------------------------------------------- #
    #                    ORM post_save hooks (DB updates)                 #
    # ------------------------------------------------------------------- #

    @post_save(model.Trades)
    async def watch_trade_symbols(
        sender: type[model.Trades],
        instance: model.Trades,
        created: bool,
        using_db: BaseDBAsyncClient | None,
        update_fields: list[str],
    ) -> None:
        """Refresh watched symbols when a new open trade is created."""
        del sender  # Tortoise supplies the model through the post-save contract.
        if created:
            try:
                ticker_symbols = (
                    await Watcher._refresh_symbol_targets_for_trade_change()
                )
                logging.debug("Added symbols. New list: %s", ticker_symbols)
            except (RuntimeError, TypeError, ValueError) as e:
                # Broad catch keeps post-save hooks from crashing the process.
                logging.error("Error adding trade symbols: %s", e, exc_info=True)

    @post_save(model.ClosedTrades)
    async def watch_closedtrade_symbols(
        sender: type[model.ClosedTrades],
        instance: model.ClosedTrades,
        created: bool,
        using_db: BaseDBAsyncClient | None,
        update_fields: list[str],
    ) -> None:
        """Refresh watched symbols when a trade is moved to closed trades."""
        del sender  # Tortoise supplies the model through the post-save contract.
        if created:
            try:
                ticker_symbols = (
                    await Watcher._refresh_symbol_targets_for_trade_change()
                )
                logging.debug("Removed symbols. New list: %s", ticker_symbols)
            except (RuntimeError, TypeError, ValueError) as e:
                # Broad catch keeps post-save hooks from crashing the process.
                logging.error("Error removing trade symbols: %s", e, exc_info=True)

    # ------------------------------------------------------------------- #
    #                           Main Watch Loop                           #
    # ------------------------------------------------------------------- #

    async def __wait_for_updates(self) -> None:
        runtime_state = self.runtime_state
        try:
            await asyncio.wait_for(
                runtime_state.symbol_update_event.wait(), timeout=self.REFRESH_TIMEOUT
            )
        except asyncio.TimeoutError:
            # Timeout reached, continue loop
            pass
        finally:
            runtime_state.clear_symbol_update()

    async def _cancel_optional_task(self, task: asyncio.Task | None) -> None:
        """Cancel an optional task and wait for it to finish."""
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _cancel_symbol_tasks(self) -> None:
        """Cancel active per-symbol watcher tasks."""
        tasks = list(self.symbol_tasks.values())
        self.symbol_tasks.clear()
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _cancel_worker_tasks(self) -> None:
        """Cancel active worker tasks and clear the registry."""
        tasks = list(self._worker_tasks)
        self._worker_tasks = []
        if not tasks:
            return
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _close_exchange(self) -> None:
        """Close the active exchange client once and clear the reference."""
        exchange = self.exchange
        self.exchange = None
        if exchange is None:
            return
        try:
            await exchange.close()
        except (
            AttributeError,
            RuntimeError,
            TypeError,
            ValueError,
            ccxtpro.BaseError,
            OSError,
        ) as exc:
            logging.warning("Error closing watcher exchange client: %s", exc)

    async def _shutdown_runtime_tasks(self) -> None:
        """Idempotently stop internal watcher tasks and close the exchange."""
        async with self._shutdown_lock:
            reload_task = self._reload_task
            self._reload_task = None
            await self._cancel_optional_task(reload_task)

            btc_warmup_task = self._btc_warmup_task
            self._btc_warmup_task = None
            await self._cancel_optional_task(btc_warmup_task)

            strategy_history_warmup_task = self._strategy_history_warmup_task
            self._strategy_history_warmup_task = None
            await self._cancel_optional_task(strategy_history_warmup_task)

            consumer_task = self._consumer_task
            self._consumer_task = None
            await self._cancel_optional_task(consumer_task)

            watchdog_task = self._stream_watchdog_task
            self._stream_watchdog_task = None
            await self._cancel_optional_task(watchdog_task)

            await self._cancel_symbol_tasks()
            await self._cancel_worker_tasks()
            await self._close_exchange()

    def _create_worker_task(self, task_name: str) -> asyncio.Task | None:
        if task_name == self.DCA_WORKER_TASK_NAME:
            return asyncio.create_task(
                self._process_dca_queue(), name=self.DCA_WORKER_TASK_NAME
            )
        if task_name == self.OHLCV_WORKER_TASK_NAME:
            return asyncio.create_task(
                self._process_ohlcv_queue(), name=self.OHLCV_WORKER_TASK_NAME
            )
        return None

    def _start_worker_tasks(self) -> None:
        self._worker_tasks = start_worker_tasks(
            [self.DCA_WORKER_TASK_NAME, self.OHLCV_WORKER_TASK_NAME],
            self._create_worker_task,
        )

    def _ensure_worker_tasks(self) -> None:
        ensure_worker_tasks(self._worker_tasks, self._create_worker_task, logging)

    async def _stream_watchdog(self) -> None:
        """Request a client reclaim when the ticker stream goes silent.

        With watcher_ohlcv off the per-symbol stream is trade-driven, so one
        quiet pair is normal. A stall is collective silence across every watched
        symbol, which means the shared ccxt-pro websocket died without raising.
        Recovery runs in the main loop, the single writer of symbol_tasks.
        """
        while self.status:
            try:
                await asyncio.sleep(self.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                break
            if not self.symbol_tasks or self._reclaim_stream_requested:
                continue
            self._detect_stalled_symbol()
            silence = time.monotonic() - self._last_stream_event_at
            if silence < self.STREAM_SILENCE_TIMEOUT_SECONDS:
                continue
            logging.warning(
                "Watcher stream silent for %ss across %s active symbol(s); "
                "requesting exchange client reclaim.",
                int(silence),
                len(self.symbol_tasks),
            )
            self._reclaim_stream_requested = True
            self.runtime_state.notify_symbol_update()

    def _mark_symbol_active(self, symbol: str) -> None:
        """Record that a symbol's exchange feed produced a read.

        Stamped on every successful ``watch_ohlcv``/``watch_trades`` return so the
        stream watchdog can tell a single hung feed apart from a healthy one even
        while other symbols keep trading.
        """
        self._last_symbol_data_at[symbol] = time.monotonic()

    def _per_symbol_stale_timeout(self) -> float:
        """Return the per-symbol silence budget in seconds.

        The budget is one configured candle interval so a quiet large-timeframe
        feed is not reclaimed between two candle closes, floored at the collective
        stream-silence timeout so a dead shared websocket still recovers. Capping
        at the max timeframe keeps detection bounded on any timeframe instead of
        opening a multi-day blind window for a hung daily or weekly feed.

        Returns:
            Seconds a live symbol may go without a read before it is stalled.
        """
        timeframe_seconds = timeframe_to_seconds(self.runtime_state.timeframe)
        return max(self.STREAM_SILENCE_TIMEOUT_SECONDS, timeframe_seconds)

    def _detect_stalled_symbol(self) -> bool:
        """Request a reclaim when a live symbol has not produced a read.

        A per-symbol heartbeat catches one feed that hangs silently while the
        aggregate stream keeps moving, the blind spot behind F3. Crashed (done)
        tasks are left to the symbol-sync loop, so only live tasks are scanned.

        Returns:
            True if a stale symbol was detected and a reclaim requested.
        """
        now = time.monotonic()
        threshold = self._per_symbol_stale_timeout()
        for symbol, task in list(self.symbol_tasks.items()):
            if task.done():
                continue
            last = self._last_symbol_data_at.get(symbol)
            if last is None or now - last <= threshold:
                continue
            logging.warning(
                "Watcher stream for %s silent for %ss; requesting "
                "exchange client reclaim.",
                symbol,
                int(now - last),
            )
            self._reclaim_stream_requested = True
            self.runtime_state.notify_symbol_update()
            return True
        return False

    def _reconcile_symbol_heartbeats(self) -> None:
        """Align per-symbol heartbeats with the live symbol task set."""
        live = set(self.symbol_tasks)
        for symbol in [s for s in self._last_symbol_data_at if s not in live]:
            del self._last_symbol_data_at[symbol]
        now = time.monotonic()
        for symbol in live:
            self._last_symbol_data_at.setdefault(symbol, now)

    async def _drain_reclaim_request(self) -> None:
        """Run a pending stale-stream reclaim inside the main loop cycle."""
        if not self._reclaim_stream_requested:
            return
        self._reclaim_stream_requested = False
        try:
            await self._reclaim_stalled_stream()
        except asyncio.CancelledError:
            raise
        except (
            AttributeError,
            RuntimeError,
            TypeError,
            ValueError,
            ccxtpro.BaseError,
            OSError,
        ) as exc:
            logging.error(
                "Failed to reclaim stalled watcher stream: %s",
                exc,
                exc_info=True,
            )

    async def _reclaim_stalled_stream(self) -> None:
        """Rebuild the exchange client and respawn symbol tasks after a stall.

        Canceling the hung per-symbol tasks and rebuilding the client forces
        every coroutine onto a fresh websocket, recovering a stream that stopped
        without raising. symbol_tasks is mutated only here, in the main loop.
        """
        logging.warning(
            "Reclaiming stalled watcher stream: rebuilding exchange client and "
            "restarting %s symbol task(s).",
            len(self.symbol_tasks),
        )
        await self._reload_exchange_client(self.config or {})
        await self._cancel_symbol_tasks()
        self._last_symbol_data_at.clear()
        await self.__sync_symbol_tasks()
        self._last_stream_event_at = time.monotonic()

    async def _unwatch_dropped_symbols(self, dropped_symbols: set[str]) -> None:
        """Unsubscribe dropped symbols to free their per-symbol state.

        Stopping the ccxt-pro subscription and popping the cached candle/price
        keeps the in-process footprint bounded to the active watcher set.
        """
        if not dropped_symbols:
            return
        for symbol in dropped_symbols:
            self.runtime_state.candles.pop(symbol, None)
            self.last_price.pop(symbol, None)
        exchange = self.exchange
        if exchange is None:
            return
        un_watch_ohlcv = getattr(exchange, "un_watch_ohlcv", None)
        un_watch_trades = getattr(exchange, "un_watch_trades", None)
        if un_watch_ohlcv is None and un_watch_trades is None:
            return
        use_ohlcv = un_watch_ohlcv is not None
        use_trades = un_watch_trades is not None and not (
            self.runtime_state.exchange_watcher_ohlcv
        )
        if not use_ohlcv and not use_trades:
            return
        for symbol in dropped_symbols:
            if use_ohlcv:
                try:
                    await un_watch_ohlcv(symbol, self.runtime_state.timeframe)
                except (
                    AttributeError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                    OSError,
                    ccxtpro.BaseError,
                ):
                    logging.warning(
                        "Failed to unsubscribe %s; continuing.",
                        symbol,
                        exc_info=True,
                    )
            if use_trades:
                try:
                    await un_watch_trades(symbol)
                except (
                    AttributeError,
                    RuntimeError,
                    TypeError,
                    ValueError,
                    OSError,
                    ccxtpro.BaseError,
                ):
                    logging.warning(
                        "Failed to unsubscribe trades for %s; continuing.",
                        symbol,
                        exc_info=True,
                    )

    async def watch_tickers(self) -> None:
        """Main loop that syncs symbol watchers and restarts them if needed."""
        logging.info("Starting Watcher...")
        await self._await_btc_warmup_if_needed()
        await self._await_strategy_history_warmup_if_needed()

        await self._refresh_symbol_targets_from_trades(notify=False)

        self._consumer_task = asyncio.create_task(
            self.process_events(), name="watcher:event_consumer"
        )
        self._start_worker_tasks()
        self._stream_watchdog_task = asyncio.create_task(
            self._stream_watchdog(), name="watcher:stream_watchdog"
        )

        try:
            while self.status:
                try:
                    await self.__sync_symbol_tasks()
                    self._ensure_worker_tasks()
                    await self._drain_reclaim_request()

                    # Wait for event or periodically refresh
                    await self.__wait_for_updates()

                except asyncio.TimeoutError:
                    # Regular refresh to detect crashed tasks
                    await self.__sync_symbol_tasks()
                    self._ensure_worker_tasks()
                    await self._drain_reclaim_request()
                except (RuntimeError, TypeError, ValueError) as e:
                    # Broad catch ensures the watcher loop continues.
                    logging.error("Error in watch_tickers: %s", e, exc_info=True)
                    await asyncio.sleep(5)
        finally:
            await asyncio.shield(self._shutdown_runtime_tasks())

    @staticmethod
    def __normalize_symbols(symbols: list[Any] | None) -> list[str]:
        """
        Flatten nested symbol lists, filter out invalid entries,
        and always return a valid list of trading pair strings.
        """
        return normalize_symbols(symbols)

    async def __sync_symbol_tasks(self) -> None:
        # Normalize and sanitize ticker symbols
        runtime_state = self.runtime_state
        flat_symbols = self.__normalize_symbols(runtime_state.ticker_symbols)
        runtime_state.ticker_symbols = flat_symbols
        desired_symbols = set(flat_symbols)
        previous_symbols = set(self.symbol_tasks.keys())
        await sync_symbol_tasks(
            self.symbol_tasks,
            desired_symbols,
            lambda symbol: asyncio.create_task(
                self.watch_symbol_with_reconnect(symbol)
            ),
            logging,
        )
        self._reconcile_symbol_heartbeats()
        await self._unwatch_dropped_symbols(previous_symbols - desired_symbols)

    # ------------------------------------------------------------------- #
    #                    Symbol watcher with reconnection                 #
    # ------------------------------------------------------------------- #

    def _next_reconnect_delay(self, delay: int) -> int:
        """Return the next reconnect delay with the configured ceiling."""
        return min(delay * 2, self.MAX_RECONNECT_DELAY)

    async def _wait_for_symbol_retry(
        self,
        symbol: str,
        category: str,
        error: Exception,
        delay: int,
        *,
        log_level: str = "warning",
        exc_info: bool = False,
    ) -> int:
        """Log a stream failure, wait, and return the next reconnect delay."""
        log_method = logging.error if log_level == "error" else logging.warning
        log_method(
            "%s %s: %s — reconnecting in %ss",
            symbol,
            category,
            error,
            delay,
            exc_info=exc_info,
        )
        await asyncio.sleep(delay)
        return self._next_reconnect_delay(delay)

    async def watch_symbol_with_reconnect(self, symbol: str) -> None:
        """Wrapper that restarts the watcher on connection failures."""
        logging.info("Started websocket stream for %s", symbol)
        delay = self.RECONNECT_DELAY
        had_failure = False
        while self.status:
            try:
                await self.watch_symbol(symbol)
                if not self.status:
                    break
                if had_failure:
                    logging.info("Recovered websocket stream for %s", symbol)
                    had_failure = False
                delay = self.RECONNECT_DELAY
            except asyncio.CancelledError:
                logging.info("Watcher cancelled for %s", symbol)
                break
            except ccxtpro.NetworkError as e:
                had_failure = True
                delay = await self._wait_for_symbol_retry(
                    symbol,
                    "network error",
                    e,
                    delay,
                )
            except ccxtpro.ExchangeError as e:
                had_failure = True
                delay = await self._wait_for_symbol_retry(
                    symbol,
                    "exchange error",
                    e,
                    delay,
                )
            except asyncio.TimeoutError as e:
                had_failure = True
                delay = await self._wait_for_symbol_retry(
                    symbol,
                    "timeout error",
                    e,
                    delay,
                )
            except ExchangeNotConfiguredError as e:
                # Pre-configuration startup race: defer quietly (warning,
                # no traceback) until the exchange configuration lands.
                had_failure = True
                delay = await self._wait_for_symbol_retry(
                    symbol,
                    "exchange not configured yet",
                    e,
                    delay,
                )
            except (
                IndexError,
                KeyError,
                RuntimeError,
                TypeError,
                ValueError,
                OSError,
            ) as e:
                # Broad catch to keep reconnection loop alive.
                had_failure = True
                delay = await self._wait_for_symbol_retry(
                    symbol,
                    "unexpected error",
                    e,
                    delay,
                    exc_info=True,
                    log_level="error",
                )

    async def __process_ohlcv_data(self, symbol: str, ohlcv) -> None:
        price = float(ohlcv[-1][4])
        await self.push_event(symbol, price, ohlcv)

    async def __process_trade_data(self, symbol: str, trades, exchange: Any) -> None:
        trade = trades[-1]
        price = float(trade["price"])
        ohlcvc = exchange.build_ohlcvc([trade], self.runtime_state.timeframe)
        await self.push_event(symbol, price, ohlcvc)

    async def watch_symbol(self, symbol: str) -> None:
        """Process exactly one websocket read cycle for a symbol."""
        exchange = self.exchange
        if exchange is None:
            raise ExchangeNotConfiguredError(
                "No exchange has been configured yet. Please finalize your configuration."
            )

        if self.runtime_state.exchange_watcher_ohlcv:
            ohlcv = await exchange.watch_ohlcv(symbol, self.runtime_state.timeframe)
            self._mark_symbol_active(symbol)
            await self.__process_ohlcv_data(symbol, ohlcv)
            return

        trades = await exchange.watch_trades(symbol)
        self._mark_symbol_active(symbol)
        if trades:
            await self.__process_trade_data(symbol, trades, exchange)

    # ------------------------------------------------------------------- #
    #                         Event processing                            #
    # ------------------------------------------------------------------- #

    async def push_event(self, symbol: str, price: float, ohlcv: Any) -> None:
        """Push ticker event when the latest observed price changed."""
        last = self.last_price.get(symbol)
        if last != price:
            self.last_price[symbol] = price
            accumulation_input_notifications.publish(symbol)
            await self.event_queue.put(
                {"symbol": symbol, "price": price, "ohlcv": ohlcv}
            )

    async def process_events(self) -> None:
        """Consumer that handles all incoming ticker events."""
        while self.status:
            try:
                event = await self.event_queue.get()
                self._last_stream_event_at = time.monotonic()
                symbol, price, ohlcv = event["symbol"], event["price"], event["ohlcv"]
                ticker_price = {
                    "type": self.TICKER_PRICE_TYPE,
                    "ticker": {"symbol": symbol, "price": price},
                }
                self._queue_dca_payload(ticker_price)
                payload = self.__prepare_ohlcv_write(symbol, ohlcv)
                if payload:
                    self._queue_put(self.ohlcv_queue, payload, "ohlcv")
            except asyncio.CancelledError:
                break
            except (KeyError, RuntimeError, TypeError, ValueError) as e:
                # Broad catch keeps consumer running despite occasional bad events.
                logging.error("Error processing event: %s", e, exc_info=True)

    def _queue_dca_payload(self, payload: dict[str, Any]) -> None:
        """Keep at most one queued DCA job per symbol and overwrite stale payloads."""
        queue_dca_payload(
            payload,
            queue=self.dca_queue,
            pending_payloads=self._pending_dca_payloads,
            queued_symbols=self._queued_dca_symbols,
            worker_tasks=self._worker_tasks,
            logger=logging,
        )

    def _queue_put(self, queue: asyncio.Queue, payload: Any, name: str) -> None:
        queue_bounded_payload(
            queue,
            payload,
            name=name,
            worker_tasks=self._worker_tasks,
            logger=logging,
        )

    async def _process_dca_queue(self) -> None:
        while self.status:
            symbol = None
            try:
                symbol = await self.dca_queue.get()
                ticker_price = pop_pending_dca_payload(
                    symbol,
                    pending_payloads=self._pending_dca_payloads,
                    queued_symbols=self._queued_dca_symbols,
                )
                if ticker_price is None:
                    continue
                await self.dca.process_ticker_data(ticker_price, self.config)
            except asyncio.CancelledError:
                break
            except (RuntimeError, TypeError, ValueError, OSError) as e:
                # Known runtime failures are logged and the worker keeps going.
                logging.error("Error processing DCA queue: %s", e, exc_info=True)
            finally:
                if symbol is not None:
                    self.dca_queue.task_done()

    async def _process_ohlcv_queue(self) -> None:
        buffer = []
        while self.status:
            try:
                item = await asyncio.wait_for(
                    self.ohlcv_queue.get(), timeout=self.OHLCV_FLUSH_INTERVAL
                )
                buffer.append(item)
                if len(buffer) >= self.OHLCV_BATCH_SIZE:
                    await self._flush_ohlcv_buffer(buffer)
            except asyncio.TimeoutError:
                if buffer:
                    await self._flush_ohlcv_buffer(buffer)
            except asyncio.CancelledError:
                break
            except (RuntimeError, TypeError, ValueError) as e:
                # Broad catch keeps OHLCV writer alive.
                logging.error("Error processing OHLCV queue: %s", e, exc_info=True)

        if buffer:
            await self._flush_ohlcv_buffer(buffer)

    async def _flush_ohlcv_buffer(self, buffer: list[dict]) -> None:
        if not buffer:
            return
        payloads = list(buffer)
        buffer.clear()
        try:
            rows = [model.Tickers(**payload) for payload in payloads]
            await run_sqlite_write_with_retry(
                lambda: model.Tickers.bulk_create(rows),
                f"bulk write OHLCV batch ({len(rows)} rows)",
            )
        except (RuntimeError, TypeError, ValueError) as e:
            # Broad catch prevents write failures from crashing the worker.
            logging.error("Error writing OHLCV batch: %s", e, exc_info=True)

    def __prepare_ohlcv_write(self, symbol: str, ticker) -> dict | None:
        return prepare_ohlcv_write(self.runtime_state.candles, symbol, ticker)

    # ------------------------------------------------------------------- #
    #                              Shutdown                               #
    # ------------------------------------------------------------------- #

    async def shutdown(self) -> None:
        """Stop watchers and close exchange resources."""
        self.status = False
        self._pending_reload_config = None
        self.runtime_state.notify_symbol_update()
        await self._shutdown_runtime_tasks()
        await self.dca.shutdown()
        logging.info("Watcher shutdown complete.")
