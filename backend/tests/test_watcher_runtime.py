import asyncio
import types

import helper
import pytest
import service.orchestration.engine as watcher_module
import service.orchestration.runtime as watcher_runtime
from service.orchestration import Watcher


def test_normalize_symbols_flattens_and_deduplicates() -> None:
    result = watcher_runtime.normalize_symbols(
        ["BTC/USDC", ["ETH/USDC", "BTC/USDC"], "invalid", 1, "SOL/USDC"]
    )

    assert result == ["BTC/USDC", "ETH/USDC", "SOL/USDC"]


def test_get_mandatory_symbols_uses_currency_only_when_enabled() -> None:
    assert watcher_runtime.get_mandatory_symbols({"btc_pulse": False}) == set()
    assert watcher_runtime.get_mandatory_symbols(
        {"btc_pulse": True, "currency": "usdt"}
    ) == {"BTC/USDT"}


def test_compose_ticker_symbols_merges_sources_and_converts_when_ohlcv() -> None:
    utils = helper.Utils()

    result = watcher_runtime.compose_ticker_symbols(
        utils,
        base_symbols=["ETH/USDC"],
        signal_symbols={"BTC/USDC"},
        mandatory_symbols={"BTC/USDC", "SOL/USDC"},
        exchange_watcher_ohlcv=True,
        timeframe="1m",
    )

    assert result == [
        ["ETH/USDC", "1m"],
        ["BTC/USDC", "1m"],
        ["SOL/USDC", "1m"],
    ]


def test_prepare_ohlcv_write_rolls_closed_candle_forward() -> None:
    candles: dict[str, list[float]] = {}
    symbol = "BTC/USDC"

    assert (
        watcher_runtime.prepare_ohlcv_write(
            candles, symbol, [[1_000, 10, 10, 10, 10, 1]]
        )
        is None
    )
    assert (
        watcher_runtime.prepare_ohlcv_write(
            candles, symbol, [[1_000, 10, 12, 9, 11, 0.5]]
        )
        is None
    )

    payload = watcher_runtime.prepare_ohlcv_write(
        candles, symbol, [[2_000, 11, 13, 10, 12, 2]]
    )

    assert payload == {
        "timestamp": 1000.0,
        "symbol": symbol,
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "volume": 1.5,
    }
    assert candles[symbol] == [2_000, 11, 13, 10, 12, 2]


def test_refresh_symbol_targets_from_current_state_recomposes_and_notifies() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.signal_symbols = {"BTC/USDC"}
    watcher.runtime_state.mandatory_symbols = {"SOL/USDC"}
    watcher.runtime_state.ticker_symbols = [["ETH/USDC", "1m"]]

    ticker_symbols = watcher._refresh_symbol_targets_from_current_state()

    assert ticker_symbols == ["ETH/USDC", "BTC/USDC", "SOL/USDC"]
    assert watcher.runtime_state.ticker_symbols == [
        "ETH/USDC",
        "BTC/USDC",
        "SOL/USDC",
    ]
    assert watcher.runtime_state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_refresh_symbol_targets_from_trades_updates_signal_symbols() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False

    async def fake_get_symbols() -> list[str]:
        return ["ETH/USDC"]

    watcher.trades.get_symbols = fake_get_symbols

    ticker_symbols = await watcher._refresh_symbol_targets_from_trades(
        signal_symbols=["BTC/USDC"]
    )

    assert watcher.runtime_state.signal_symbols == {"BTC/USDC"}
    assert ticker_symbols == ["ETH/USDC", "BTC/USDC"]
    assert watcher.runtime_state.ticker_symbols == ["ETH/USDC", "BTC/USDC"]
    assert watcher.runtime_state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_warmup_active_trade_strategy_history_backfills_insufficient_symbols(
    monkeypatch,
) -> None:
    watcher = Watcher()
    watcher.config = {
        "market": "spot",
        "timeframe": "4h",
    }
    history_checks: list[str] = []
    history_adds: list[tuple[str, int]] = []
    close_calls: list[str] = []

    async def fake_get_symbols() -> list[str]:
        return ["BTC/USDC", "ETH/USDC"]

    class FakeData:
        async def has_sufficient_resampled_history(
            self,
            symbol: str,
            timerange: str,
            minimum_candles: int,
        ) -> bool:
            assert timerange == "4h"
            assert minimum_candles == 200
            history_checks.append(symbol)
            if symbol == "BTC/USDC" and history_checks.count(symbol) == 1:
                return False
            return True

        async def add_history_data_for_symbol(
            self,
            symbol: str,
            history_data: int,
            config: dict[str, object],
            **_kwargs,
        ) -> bool:
            history_adds.append((symbol, history_data))
            return True

        async def close(self) -> None:
            close_calls.append("closed")

    watcher.trades.get_symbols = fake_get_symbols
    monkeypatch.setattr(watcher_module, "Data", FakeData)

    await watcher._warmup_active_trade_strategy_history(
        watcher.config,
        timeframe="4h",
        required_candles=200,
        required_history_days=67,
    )

    assert history_adds == [("BTC/USDC", 67), ("ETH/USDC", 67)]
    assert history_checks == ["BTC/USDC", "BTC/USDC", "ETH/USDC", "ETH/USDC"]
    assert close_calls == ["closed"]


@pytest.mark.asyncio
async def test_strategy_history_warmup_timeout_leaves_task_running(
    monkeypatch,
) -> None:
    watcher = Watcher()
    original_wait_for = asyncio.wait_for

    async def slow_warmup() -> None:
        await asyncio.sleep(3600)

    async def fast_wait_for(awaitable, timeout):
        assert timeout == 25
        return await original_wait_for(awaitable, timeout=0.01)

    warmup_task = asyncio.create_task(
        slow_warmup(),
        name="watcher:strategy_history_warmup",
    )
    watcher._strategy_history_warmup_task = warmup_task
    monkeypatch.setattr(watcher_module.asyncio, "wait_for", fast_wait_for)

    await watcher._await_strategy_history_warmup_if_needed()

    assert warmup_task.done() is False
    assert warmup_task.cancelled() is False

    warmup_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await warmup_task


@pytest.mark.asyncio
async def test_active_trade_strategy_health_check_runs_for_dynamic_dca(
    monkeypatch,
) -> None:
    watcher = Watcher()
    calls: list[tuple[str, str, list[str], str]] = []

    async def fake_run_strategy_health_check(
        slug: str,
        timeframe: str,
        symbols: list[str],
        *,
        side: str = "buy",
    ) -> None:
        calls.append((slug, timeframe, symbols, side))

    monkeypatch.setattr(
        watcher_module,
        "run_strategy_health_check",
        fake_run_strategy_health_check,
    )

    await watcher._run_active_trade_strategy_health_check(
        {
            "trade_mode": "dynamic_dca",
            "dca_strategy": "ema_swing",
            "dca": True,
        },
        timeframe="4h",
        symbols=["BARD/USDC", "BREV/USDC"],
    )

    assert calls == [
        ("ema_swing", "4h", ["BARD/USDC", "BREV/USDC"], "buy"),
    ]


@pytest.mark.asyncio
async def test_active_trade_strategy_health_check_skips_without_dynamic_strategy(
    monkeypatch,
) -> None:
    watcher = Watcher()
    calls: list[str] = []

    async def fake_run_strategy_health_check(*_args, **_kwargs) -> None:
        calls.append("called")

    monkeypatch.setattr(
        watcher_module,
        "run_strategy_health_check",
        fake_run_strategy_health_check,
    )

    await watcher._run_active_trade_strategy_health_check(
        {
            "trade_mode": "dynamic_dca",
            "dca": True,
        },
        timeframe="4h",
        symbols=["BARD/USDC"],
    )

    assert calls == []


@pytest.mark.asyncio
async def test_shutdown_cleans_up_internal_tasks_and_is_idempotent() -> None:
    watcher = Watcher()
    close_calls: list[str] = []

    async def sleep_forever() -> None:
        await asyncio.sleep(3600)

    class FakeExchange:
        async def close(self) -> None:
            close_calls.append("closed")

    consumer_task = asyncio.create_task(sleep_forever(), name="watcher:event_consumer")
    worker_task = asyncio.create_task(
        sleep_forever(), name=watcher.DCA_WORKER_TASK_NAME
    )
    symbol_task = asyncio.create_task(sleep_forever(), name="watch:BTC/USDC")
    reload_task = asyncio.create_task(sleep_forever(), name="watcher:reload")
    btc_warmup_task = asyncio.create_task(sleep_forever(), name="watcher:btc_warmup")
    strategy_history_warmup_task = asyncio.create_task(
        sleep_forever(),
        name="watcher:strategy_history_warmup",
    )

    watcher._consumer_task = consumer_task
    watcher._worker_tasks = [worker_task]
    watcher.symbol_tasks = {"BTC/USDC": symbol_task}
    watcher._reload_task = reload_task
    watcher._btc_warmup_task = btc_warmup_task
    watcher._strategy_history_warmup_task = strategy_history_warmup_task
    watcher.exchange = FakeExchange()

    await watcher.shutdown()
    await watcher.shutdown()

    assert close_calls == ["closed"]
    assert watcher._consumer_task is None
    assert watcher._worker_tasks == []
    assert watcher.symbol_tasks == {}
    assert watcher._reload_task is None
    assert watcher._btc_warmup_task is None
    assert watcher._strategy_history_warmup_task is None
    assert watcher.exchange is None
    assert consumer_task.cancelled()
    assert worker_task.cancelled()
    assert symbol_task.cancelled()
    assert reload_task.cancelled()
    assert btc_warmup_task.cancelled()
    assert strategy_history_warmup_task.cancelled()


@pytest.mark.asyncio
async def test_watch_tickers_cancellation_uses_shared_cleanup() -> None:
    watcher = Watcher()
    close_calls: list[str] = []

    class FakeExchange:
        async def close(self) -> None:
            close_calls.append("closed")

    async def fake_await_btc_warmup_if_needed(self) -> None:
        return None

    async def fake_refresh_symbol_targets_from_trades(
        self,
        *,
        signal_symbols=None,
        notify: bool = True,
    ) -> list[str]:
        return []

    async def fake_sync_symbol_tasks(self) -> None:
        return None

    async def fake_wait_for_updates(self) -> None:
        await asyncio.sleep(3600)

    async def fake_process_events(self) -> None:
        await asyncio.sleep(3600)

    async def fake_worker() -> None:
        await asyncio.sleep(3600)

    def fake_create_worker_task(self, task_name: str):
        return asyncio.create_task(fake_worker(), name=task_name)

    watcher.exchange = FakeExchange()
    watcher._await_btc_warmup_if_needed = types.MethodType(
        fake_await_btc_warmup_if_needed, watcher
    )
    watcher._refresh_symbol_targets_from_trades = types.MethodType(
        fake_refresh_symbol_targets_from_trades, watcher
    )
    watcher._Watcher__sync_symbol_tasks = types.MethodType(
        fake_sync_symbol_tasks, watcher
    )
    watcher._Watcher__wait_for_updates = types.MethodType(
        fake_wait_for_updates, watcher
    )
    watcher.process_events = types.MethodType(fake_process_events, watcher)
    watcher._create_worker_task = types.MethodType(fake_create_worker_task, watcher)

    task = asyncio.create_task(watcher.watch_tickers())
    await asyncio.sleep(0)
    task.cancel()

    result = await asyncio.gather(task, return_exceptions=True)

    assert isinstance(result[0], asyncio.CancelledError)
    assert close_calls == ["closed"]
    assert watcher._consumer_task is None
    assert watcher._worker_tasks == []
    assert watcher.symbol_tasks == {}
    assert watcher.exchange is None


@pytest.mark.asyncio
async def test_watch_symbol_processes_one_ohlcv_cycle() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = True
    watcher.runtime_state.timeframe = "15m"

    class FakeExchange:
        async def watch_ohlcv(self, symbol: str, timeframe: str):
            assert symbol == "BTC/USDC"
            assert timeframe == "15m"
            return [[1_000, 10.0, 12.0, 9.0, 11.0, 1.5]]

    watcher.exchange = FakeExchange()

    await watcher.watch_symbol("BTC/USDC")

    event = await asyncio.wait_for(watcher.event_queue.get(), timeout=1)
    assert event == {
        "symbol": "BTC/USDC",
        "price": 11.0,
        "ohlcv": [[1_000, 10.0, 12.0, 9.0, 11.0, 1.5]],
    }


@pytest.mark.asyncio
async def test_watch_symbol_processes_one_trade_cycle() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.timeframe = "1h"

    class FakeExchange:
        async def watch_trades(self, symbol: str):
            assert symbol == "ETH/USDC"
            return [{"price": 12.5}]

        def build_ohlcvc(self, trades: list[dict[str, float]], timeframe: str):
            assert timeframe == "1h"
            return [[2_000, 12.5, 12.5, 12.5, 12.5, 1.0]]

    watcher.exchange = FakeExchange()

    await watcher.watch_symbol("ETH/USDC")

    event = await asyncio.wait_for(watcher.event_queue.get(), timeout=1)
    assert event == {
        "symbol": "ETH/USDC",
        "price": 12.5,
        "ohlcv": [[2_000, 12.5, 12.5, 12.5, 12.5, 1.0]],
    }


@pytest.mark.asyncio
async def test_watch_symbol_allows_idle_trade_stream_without_local_timeout() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False

    class FakeExchange:
        async def watch_trades(self, symbol: str):
            assert symbol == "BTC/USDC"
            await asyncio.sleep(1)

    watcher.exchange = FakeExchange()

    task = asyncio.create_task(watcher.watch_symbol("BTC/USDC"))
    await asyncio.sleep(0.02)

    assert not task.done()

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_watch_symbol_with_reconnect_uses_shared_backoff(monkeypatch) -> None:
    watcher = Watcher()
    attempts: list[str] = []
    sleep_calls: list[int] = []

    monkeypatch.setattr(Watcher, "RECONNECT_DELAY", 1)
    monkeypatch.setattr(Watcher, "MAX_RECONNECT_DELAY", 2)

    async def fake_sleep(delay: int) -> None:
        sleep_calls.append(delay)

    async def fake_watch_symbol(symbol: str) -> None:
        attempts.append(symbol)
        if len(attempts) < 3:
            raise watcher_module.ccxtpro.NetworkError("boom")
        watcher.status = False

    monkeypatch.setattr(watcher_module.asyncio, "sleep", fake_sleep)
    watcher.watch_symbol = fake_watch_symbol

    await watcher.watch_symbol_with_reconnect("BTC/USDC")

    assert attempts == ["BTC/USDC", "BTC/USDC", "BTC/USDC"]
    assert sleep_calls == [1, 2]


@pytest.mark.asyncio
async def test_watch_symbol_with_reconnect_logs_recovery(monkeypatch) -> None:
    watcher = Watcher()
    attempts: list[str] = []
    sleep_calls: list[int] = []
    info_messages: list[tuple[str, tuple[object, ...]]] = []

    async def fake_sleep(delay: int) -> None:
        sleep_calls.append(delay)

    async def fake_watch_symbol(symbol: str) -> None:
        attempts.append(symbol)
        if len(attempts) == 1:
            raise watcher_module.ccxtpro.NetworkError("boom")
        if len(attempts) == 3:
            watcher.status = False

    def fake_info(message: str, *args: object) -> None:
        info_messages.append((message, args))

    monkeypatch.setattr(watcher_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(watcher_module.logging, "info", fake_info)
    watcher.watch_symbol = fake_watch_symbol

    await watcher.watch_symbol_with_reconnect("BTC/USDC")

    assert attempts == ["BTC/USDC", "BTC/USDC", "BTC/USDC"]
    assert sleep_calls == [watcher.RECONNECT_DELAY]
    assert ("Recovered websocket stream for %s", ("BTC/USDC",)) in info_messages


@pytest.mark.asyncio
async def test_watch_symbol_with_reconnect_defers_unconfigured_exchange_quietly(
    monkeypatch,
) -> None:
    """The pre-configuration race defers at warning level without a traceback.

    A startup poll that runs before the exchange is configured is not an
    operational failure: the reconnect loop must not emit error-level
    tracebacks until the configuration lands (QA 2026-12-09, ISSUE-003).
    """
    watcher = Watcher()
    warnings: list[tuple[str, tuple[object, ...], bool]] = []
    errors: list[tuple[str, tuple[object, ...], bool]] = []
    calls = {"n": 0}

    async def fake_sleep(delay: int) -> None:
        return None

    def fake_warning(message: str, *args: object, exc_info: bool = False) -> None:
        warnings.append((message, args, bool(exc_info)))

    def fake_error(message: str, *args: object, exc_info: bool = False) -> None:
        errors.append((message, args, bool(exc_info)))

    async def fake_watch_symbol(symbol: str) -> None:
        calls["n"] += 1
        if calls["n"] < 2:
            raise watcher_module.ExchangeNotConfiguredError(
                "No exchange has been configured yet."
            )
        watcher.status = False

    monkeypatch.setattr(watcher_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(watcher_module.logging, "warning", fake_warning)
    monkeypatch.setattr(watcher_module.logging, "error", fake_error)
    watcher.watch_symbol = fake_watch_symbol

    await watcher.watch_symbol_with_reconnect("BTC/USDC")

    assert errors == []
    assert any(
        "exchange not configured yet" in args and not exc_info
        for _message, args, exc_info in warnings
    )


@pytest.mark.asyncio
async def test_watch_symbol_with_reconnect_still_errors_on_generic_runtime_error(
    monkeypatch,
) -> None:
    """The quiet deferral must not swallow real unexpected errors."""
    watcher = Watcher()
    errors: list[tuple[str, tuple[object, ...], bool]] = []
    calls = {"n": 0}

    async def fake_sleep(delay: int) -> None:
        return None

    def fake_error(message: str, *args: object, exc_info: bool = False) -> None:
        errors.append((message, args, bool(exc_info)))

    async def fake_watch_symbol(symbol: str) -> None:
        calls["n"] += 1
        if calls["n"] < 2:
            raise RuntimeError("boom")
        watcher.status = False

    monkeypatch.setattr(watcher_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(watcher_module.logging, "error", fake_error)
    watcher.watch_symbol = fake_watch_symbol

    await watcher.watch_symbol_with_reconnect("BTC/USDC")

    assert len(errors) == 1
    assert "unexpected error" in errors[0][1]
    assert errors[0][2] is True


# Value: protects=the real watch_symbol raises ExchangeNotConfiguredError
# when no exchange is configured (the ISSUE-003 quiet-deferral contract);
# fails_when=the raise site reverts to a plain RuntimeError, which the
# reconnect loop's broad catch swallows at error level with a traceback;
# why_new=the two deferral tests above stub watch_symbol and cannot catch a
# reverted raise site; seam=none; no_claim=real-exchange startup timing
# (exchange is None here and the loop backoff is stubbed).
@pytest.mark.asyncio
async def test_watch_symbol_unconfigured_exchange_defers_from_the_real_raise_site(
    monkeypatch,
) -> None:
    """The real watch_symbol raises the typed pre-configuration error.

    The deferral tests above stub watch_symbol; this pins the other half of
    the ISSUE-003 fix: with no exchange configured, the real watch_symbol
    must raise ExchangeNotConfiguredError, not a plain RuntimeError. A plain
    RuntimeError falls into the reconnect loop's broad catch and floods the
    log with error-level tracebacks on every startup poll until the
    configuration lands.
    """
    watcher = Watcher()
    assert watcher.exchange is None
    warnings: list[tuple[str, tuple[object, ...], bool]] = []
    errors: list[tuple[str, tuple[object, ...], bool]] = []

    def fake_warning(message: str, *args: object, exc_info: bool = False) -> None:
        warnings.append((message, args, bool(exc_info)))

    def fake_error(message: str, *args: object, exc_info: bool = False) -> None:
        errors.append((message, args, bool(exc_info)))

    async def fake_sleep(delay: int) -> None:
        # One deferred attempt is enough: stop the reconnect loop.
        watcher.status = False

    monkeypatch.setattr(watcher_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(watcher_module.logging, "warning", fake_warning)
    monkeypatch.setattr(watcher_module.logging, "error", fake_error)

    await watcher.watch_symbol_with_reconnect("BTC/USDC")

    assert errors == []
    assert any(
        "exchange not configured yet" in args and not exc_info
        for _message, args, exc_info in warnings
    )
