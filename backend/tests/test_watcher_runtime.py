import asyncio
import types

import helper
import pytest
import service.orchestration.candles as watcher_candles
import service.orchestration.engine as watcher_module
import service.orchestration.history_warmup as history_warmup_module
import service.orchestration.runtime as watcher_runtime
import service.orchestration.symbol_targets as symbol_targets
from service.orchestration import Watcher
from service.orchestration.history_warmup import HistoryWarmup
from service.orchestration.symbol_targets import SymbolTargets


def test_normalize_symbols_flattens_and_deduplicates() -> None:
    # Value: protects=normalize_symbols' None/empty guard and its
    #     nested-entry string filter after the Phase 6o move;
    #     fails_when=the `if not symbols` guard is dropped (None raises)
    #     or nested non-string entries leak into the "/" filter;
    #     why_new=the pre-existing assertion covered only a non-empty
    #     list with string-only nesting; seam=none; no_claim=caller
    #     handling of the returned list.
    result = symbol_targets.normalize_symbols(
        ["BTC/USDC", ["ETH/USDC", "BTC/USDC"], "invalid", 1, "SOL/USDC"]
    )

    assert result == ["BTC/USDC", "ETH/USDC", "SOL/USDC"]
    assert symbol_targets.normalize_symbols(None) == []
    assert symbol_targets.normalize_symbols([]) == []
    assert symbol_targets.normalize_symbols(
        [["BTC/USDC", 1, None, "ETH/USDC"], "SOL/USDC"]
    ) == ["BTC/USDC", "ETH/USDC", "SOL/USDC"]


def test_get_mandatory_symbols_uses_currency_only_when_enabled() -> None:
    # Value: protects=get_mandatory_symbols' default-off when the
    #     `btc_pulse` key is absent entirely; fails_when=the
    #     `config.get("btc_pulse", False)` default flips to truthy;
    #     why_new=existing assertions covered explicit False/True only;
    #     seam=none; no_claim=currency handling below.
    assert symbol_targets.get_mandatory_symbols({}) == set()
    assert symbol_targets.get_mandatory_symbols({"btc_pulse": False}) == set()
    assert symbol_targets.get_mandatory_symbols({"btc_pulse": True}) == {"BTC/USDC"}
    assert symbol_targets.get_mandatory_symbols(
        {"btc_pulse": True, "currency": " usdt "}
    ) == {"BTC/USDT"}
    assert (
        symbol_targets.get_mandatory_symbols({"btc_pulse": True, "currency": " "})
        == set()
    )
    assert (
        symbol_targets.get_mandatory_symbols({"btc_pulse": True, "currency": ""})
        == set()
    )


def test_compose_ticker_symbols_merges_sources_and_converts_when_ohlcv() -> None:
    utils = helper.Utils()

    result = symbol_targets.compose_ticker_symbols(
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


def test_compose_ticker_symbols_trade_mode_keeps_ledger_order_and_first_occurrence() -> (
    None
):
    result = symbol_targets.compose_ticker_symbols(
        helper.Utils(),
        base_symbols=["ETH/USDC", "BTC/USDC"],
        signal_symbols={"SOL/USDC", "BTC/USDC"},
        mandatory_symbols={"BTC/USDC"},
        exchange_watcher_ohlcv=False,
        timeframe="1m",
    )

    assert result == ["ETH/USDC", "BTC/USDC", "SOL/USDC"]


def test_prepare_ohlcv_write_rolls_closed_candle_forward() -> None:
    candles: dict[str, list[float]] = {}
    symbol = "BTC/USDC"

    assert (
        watcher_candles.prepare_ohlcv_write(
            candles, symbol, [[1_000, 10, 10, 10, 10, 1]]
        )
        is None
    )
    assert (
        watcher_candles.prepare_ohlcv_write(
            candles, symbol, [[1_000, 10, 12, 9, 11, 0.5]]
        )
        is None
    )

    payload = watcher_candles.prepare_ohlcv_write(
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


def test_prepare_ohlcv_write_older_timestamp_and_multi_row_use_last_only() -> None:
    # Value: protects=prepare_ohlcv_write at the mapping level: only
    #     the last row of a multi-row update is considered and an
    #     older timestamp leaves the stored live candle intact;
    #     fails_when=earlier rows seed memory or older rows overwrite
    #     it; why_new=the rollover test fed single rows in order;
    #     seam=none; no_claim=engine queueing.
    candles: dict[str, list[float]] = {}
    symbol = "BTC/USDC"

    assert (
        watcher_candles.prepare_ohlcv_write(
            candles, symbol, [[500, 9, 9, 9, 9, 9], [1_000, 10, 10, 10, 10, 1]]
        )
        is None
    )
    assert candles[symbol] == [1_000, 10, 10, 10, 10, 1]

    assert (
        watcher_candles.prepare_ohlcv_write(candles, symbol, [[500, 9, 9, 9, 9, 9]])
        is None
    )
    assert candles[symbol] == [1_000, 10, 10, 10, 10, 1]


def test_refresh_symbol_targets_from_current_state_recomposes_and_notifies() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.signal_symbols = {"BTC/USDC"}
    watcher.runtime_state.mandatory_symbols = {"SOL/USDC"}
    watcher.runtime_state.ticker_symbols = [["ETH/USDC", "1m"]]

    ticker_symbols = watcher._symbol_targets.refresh_from_current_state()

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

    ticker_symbols = await watcher._symbol_targets.refresh_from_trades(
        signal_symbols=["BTC/USDC"]
    )

    assert watcher.runtime_state.signal_symbols == {"BTC/USDC"}
    assert ticker_symbols == ["ETH/USDC", "BTC/USDC"]
    assert watcher.runtime_state.ticker_symbols == ["ETH/USDC", "BTC/USDC"]
    assert watcher.runtime_state.symbol_update_event.is_set()


# Value: protects=the strategy warmup fetch passing success_timeframe/success_minimum_candles so Data can judge sufficiency; fails_when=the kwargs are dropped or misnamed (every other fake swallows **_kwargs); why_new=pre-extraction test recorded only symbol/days; seam=none; no_claim=health-check logging.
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
    history_adds: list[tuple[str, int, dict[str, object]]] = []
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
            history_adds.append((symbol, history_data, dict(_kwargs)))
            return True

        async def close(self) -> None:
            close_calls.append("closed")

    watcher.trades.get_symbols = fake_get_symbols
    monkeypatch.setattr(history_warmup_module, "Data", FakeData)

    await watcher._history_warmup.warmup_active_trade_strategy_history(
        watcher.config,
        timeframe="4h",
        required_candles=200,
        required_history_days=67,
    )

    assert history_adds == [
        (
            "BTC/USDC",
            67,
            {"success_timeframe": "4h", "success_minimum_candles": 200},
        ),
        (
            "ETH/USDC",
            67,
            {"success_timeframe": "4h", "success_minimum_candles": 200},
        ),
    ]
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
    watcher._history_warmup._strategy_history_warmup_task = warmup_task
    monkeypatch.setattr(history_warmup_module.asyncio, "wait_for", fast_wait_for)

    await watcher._history_warmup.await_strategy_history_warmup_if_needed()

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
        history_warmup_module,
        "run_strategy_health_check",
        fake_run_strategy_health_check,
    )

    await watcher._history_warmup.run_active_trade_strategy_health_check(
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


# Value: protects=health check running only for dynamic DCA with a strategy and ready symbols; fails_when=the not-dynamic or empty-symbols guard is dropped (health runs for accumulation mode or with no symbols); why_new=only the missing-strategy case was covered; seam=none; no_claim=health check internals.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config,symbols",
    [
        ({"trade_mode": "dynamic_dca", "dca": True}, ["BARD/USDC"]),
        (
            {"trade_mode": "accumulation", "dca_strategy": "ema_swing", "dca": True},
            ["BARD/USDC"],
        ),
        (
            {"trade_mode": "dynamic_dca", "dca_strategy": "ema_swing", "dca": True},
            [],
        ),
    ],
)
async def test_active_trade_strategy_health_check_skips_guarded_cases(
    monkeypatch, config: dict, symbols: list[str]
) -> None:
    watcher = Watcher()
    calls: list[str] = []

    async def fake_run_strategy_health_check(*_args, **_kwargs) -> None:
        calls.append("called")

    monkeypatch.setattr(
        history_warmup_module,
        "run_strategy_health_check",
        fake_run_strategy_health_check,
    )

    await watcher._history_warmup.run_active_trade_strategy_health_check(
        config,
        timeframe="4h",
        symbols=symbols,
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
    watcher._history_warmup._btc_warmup_task = btc_warmup_task
    watcher._history_warmup._strategy_history_warmup_task = strategy_history_warmup_task
    watcher.exchange = FakeExchange()

    await watcher.shutdown()
    await watcher.shutdown()

    assert close_calls == ["closed"]
    assert watcher._consumer_task is None
    assert watcher._worker_tasks == []
    assert watcher.symbol_tasks == {}
    assert watcher._reload_task is None
    assert watcher._history_warmup._btc_warmup_task is None
    assert watcher._history_warmup._strategy_history_warmup_task is None
    assert watcher.exchange is None
    assert consumer_task.cancelled()
    assert worker_task.cancelled()
    assert symbol_task.cancelled()
    assert reload_task.cancelled()
    assert btc_warmup_task.cancelled()
    assert strategy_history_warmup_task.cancelled()


# Value: protects=watch_tickers' initial refresh going through
#     SymbolTargets.refresh_from_trades(notify=False) after the Phase
#     6o extraction; fails_when=the initial call flips to notify=True
#     or stops using the extracted refresh; why_new=the fake accepted
#     the notify kwarg but never recorded it, so the call shape was
#     unasserted; seam=instance-level fake on watcher._symbol_targets;
#     no_claim=cleanup behavior beyond the recorded initial call.
@pytest.mark.asyncio
async def test_watch_tickers_cancellation_uses_shared_cleanup() -> None:
    watcher = Watcher()
    close_calls: list[str] = []
    initial_refresh_calls: list[tuple[object, bool]] = []

    class FakeExchange:
        async def close(self) -> None:
            close_calls.append("closed")

    async def fake_await_warmup(self) -> None:
        return None

    async def fake_refresh_symbol_targets_from_trades(
        self,
        *,
        signal_symbols=None,
        notify: bool = True,
    ) -> list[str]:
        initial_refresh_calls.append((signal_symbols, notify))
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
    watcher._history_warmup.await_btc_warmup_if_needed = types.MethodType(
        fake_await_warmup, watcher._history_warmup
    )
    watcher._history_warmup.await_strategy_history_warmup_if_needed = types.MethodType(
        fake_await_warmup, watcher._history_warmup
    )
    watcher._symbol_targets.refresh_from_trades = types.MethodType(
        fake_refresh_symbol_targets_from_trades, watcher._symbol_targets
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
    assert initial_refresh_calls == [(None, False)]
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


# --------------------------------------------------------------------- #
# HistoryWarmup (Phase 6n): BTC and active-trade strategy warmup,      #
# moved out of Watcher into orchestration/history_warmup.py.           #
# --------------------------------------------------------------------- #


class _RecordingLogger:
    """Logger stand-in recording each call for assertion."""

    def __init__(self) -> None:
        self.infos: list[tuple[str, tuple, dict]] = []
        self.warnings: list[tuple[str, tuple, dict]] = []
        self.errors: list[tuple[str, tuple, dict]] = []

    def info(self, message: str, *args: object, **kwargs: object) -> None:
        self.infos.append((message, args, kwargs))

    def warning(self, message: str, *args: object, **kwargs: object) -> None:
        self.warnings.append((message, args, kwargs))

    def error(self, message: str, *args: object, **kwargs: object) -> None:
        self.errors.append((message, args, kwargs))


class _FakeTrades:
    """Trade reader returning a fixed symbol list (or raising)."""

    def __init__(
        self, symbols: list[str] | None = None, error: Exception | None = None
    ):
        self.symbols = list(symbols or [])
        self.error = error

    async def get_symbols(self) -> list[str]:
        if self.error is not None:
            raise self.error
        return list(self.symbols)


def _make_warmup(
    *,
    symbols: list[str] | None = None,
    config: dict | None = None,
    timeframe: str = "1m",
    logger: _RecordingLogger | None = None,
    trades: _FakeTrades | None = None,
) -> tuple[HistoryWarmup, dict]:
    """Build a HistoryWarmup with fakes and a mutable current-config holder."""
    holder: dict = {"config": config}
    warmup = HistoryWarmup(
        trades=trades or _FakeTrades(symbols),
        get_config=lambda: holder["config"],
        get_timeframe=lambda: timeframe,
        logger=logger or _RecordingLogger(),
    )
    return warmup, holder


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_skips_when_disabled(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()

    def forbidden() -> object:
        raise AssertionError("no Data expected")

    monkeypatch.setattr(history_warmup_module, "Data", forbidden)
    warmup.schedule_btc_pulse_history_warmup({"btc_pulse": False, "currency": "USDC"})
    assert warmup._btc_warmup_task is None


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_skips_without_mandatory_symbol(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()

    def forbidden() -> object:
        raise AssertionError("no Data expected")

    monkeypatch.setattr(history_warmup_module, "Data", forbidden)
    # btc_pulse on but no currency: get_mandatory_symbols yields no symbol.
    warmup.schedule_btc_pulse_history_warmup({"btc_pulse": True, "currency": ""})
    assert warmup._btc_warmup_task is None


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_falls_back_to_90_days_on_lookback_error(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 200

        async def close(self) -> None:
            return None

    def bad_lookback(*_args, **_kwargs) -> int:
        raise ValueError("bad timeframe")

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(
        history_warmup_module, "resolve_history_lookback_days", bad_lookback
    )

    warmup.schedule_btc_pulse_history_warmup({"btc_pulse": True, "currency": "USDC"})

    assert warmup._btc_warmup_signature is not None
    assert warmup._btc_warmup_signature[1] == 90
    assert warmup._btc_warmup_task is not None
    await warmup._btc_warmup_task


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_uses_current_timeframe(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup(timeframe="4h")
    seen: dict[str, str] = {}

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 200

        async def close(self) -> None:
            return None

    def fake_lookback(_config, *, timeframe: str) -> int:
        seen["timeframe"] = timeframe
        return 67

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(
        history_warmup_module, "resolve_history_lookback_days", fake_lookback
    )

    warmup.schedule_btc_pulse_history_warmup({"btc_pulse": True, "currency": "USDC"})

    assert seen == {"timeframe": "4h"}
    assert warmup._btc_warmup_signature == ("BTC/USDC", 67, None, "spot", None, True)
    assert warmup._btc_warmup_task is not None
    await warmup._btc_warmup_task


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_deduplicates_running_task(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            started.set()
            await release.wait()
            return 200

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", BlockingData)
    config = {"btc_pulse": True, "currency": "USDC"}
    warmup.schedule_btc_pulse_history_warmup(config)
    first = warmup._btc_warmup_task
    await started.wait()

    warmup.schedule_btc_pulse_history_warmup(config)

    assert warmup._btc_warmup_task is first
    assert first is not None
    release.set()
    await first


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_replaces_task_on_changed_key(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()
    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            started.set()
            await release.wait()
            return 200

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", BlockingData)
    warmup.schedule_btc_pulse_history_warmup({"btc_pulse": True, "currency": "USDC"})
    first = warmup._btc_warmup_task
    await started.wait()

    warmup.schedule_btc_pulse_history_warmup({"btc_pulse": True, "currency": "USDT"})
    second = warmup._btc_warmup_task
    await asyncio.sleep(0)

    assert second is not first
    assert first.cancelled()
    assert warmup._btc_warmup_signature[0] == "BTC/USDT"
    assert second is not None
    release.set()
    await second


@pytest.mark.asyncio
async def test_schedule_btc_pulse_history_warmup_reruns_completed_key(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 200

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    config = {"btc_pulse": True, "currency": "USDC"}
    warmup.schedule_btc_pulse_history_warmup(config)
    first = warmup._btc_warmup_task
    assert first is not None
    await first

    warmup.schedule_btc_pulse_history_warmup(config)

    assert warmup._btc_warmup_task is not first
    assert warmup._btc_warmup_signature[0] == "BTC/USDC"
    assert warmup._btc_warmup_task is not None
    await warmup._btc_warmup_task


@pytest.mark.asyncio
async def test_warmup_btc_pulse_history_fetches_below_minimum_with_current_config(
    monkeypatch,
) -> None:
    logger = _RecordingLogger()
    warmup, holder = _make_warmup(config={"btc_pulse": True}, logger=logger)
    adds: list[tuple[str, int, object]] = []

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 119

        async def add_history_data_for_symbol(
            self, symbol: str, days: int, config: object
        ) -> bool:
            adds.append((symbol, days, config))
            return True

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    # Config changes between scheduling and backfill: the current value wins.
    holder["config"] = {"btc_pulse": True, "currency": "USDT"}

    await warmup.warmup_btc_pulse_history("BTC/USDT", 30)

    assert adds == [("BTC/USDT", 30, {"btc_pulse": True, "currency": "USDT"})]


@pytest.mark.asyncio
async def test_warmup_btc_pulse_history_treats_false_count_as_zero(monkeypatch) -> None:
    warmup, _holder = _make_warmup()
    adds: list[str] = []

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> bool:
            return False

        async def add_history_data_for_symbol(
            self, symbol: str, _days: int, _config: object
        ) -> bool:
            adds.append(symbol)
            return True

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)

    await warmup.warmup_btc_pulse_history("BTC/USDC", 30)

    assert adds == ["BTC/USDC"]


@pytest.mark.asyncio
async def test_warmup_btc_pulse_history_skips_at_minimum_rows(monkeypatch) -> None:
    warmup, _holder = _make_warmup()

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return HistoryWarmup.BTC_HISTORY_MIN_ROWS

        async def add_history_data_for_symbol(self, *_args, **_kwargs) -> bool:
            raise AssertionError("must not fetch at the minimum")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)

    await warmup.warmup_btc_pulse_history("BTC/USDC", 30)


@pytest.mark.asyncio
async def test_warmup_btc_pulse_history_closes_data_on_error(monkeypatch) -> None:
    logger = _RecordingLogger()
    warmup, _holder = _make_warmup(logger=logger)
    closed: list[str] = []

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 0

        async def add_history_data_for_symbol(self, *_args, **_kwargs) -> bool:
            raise RuntimeError("exchange down")

        async def close(self) -> None:
            closed.append("closed")

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)

    await warmup.warmup_btc_pulse_history("BTC/USDC", 30)

    assert closed == ["closed"]
    assert logger.errors and "BTC pulse history warmup error" in logger.errors[0][0]


@pytest.mark.asyncio
async def test_warmup_btc_pulse_history_closes_data_on_cancellation(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup()
    closed: list[str] = []

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            await asyncio.sleep(3600)
            return 0

        async def close(self) -> None:
            closed.append("closed")

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    task = asyncio.create_task(warmup.warmup_btc_pulse_history("BTC/USDC", 30))
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == ["closed"]


@pytest.mark.asyncio
async def test_await_btc_warmup_if_needed_skips_when_disabled_or_no_task() -> None:
    warmup, holder = _make_warmup(config={"btc_pulse": False})

    async def sleep_forever() -> None:
        await asyncio.sleep(3600)

    warmup._btc_warmup_task = asyncio.create_task(sleep_forever())
    await warmup.await_btc_warmup_if_needed()
    assert not warmup._btc_warmup_task.done()

    warmup._btc_warmup_task.cancel()
    await asyncio.gather(warmup._btc_warmup_task, return_exceptions=True)

    holder["config"] = {"btc_pulse": True}
    warmup._btc_warmup_task = None
    await warmup.await_btc_warmup_if_needed()


@pytest.mark.asyncio
async def test_btc_warmup_timeout_cancels_its_task(monkeypatch) -> None:
    warmup, _holder = _make_warmup(config={"btc_pulse": True})
    original_wait_for = asyncio.wait_for

    async def slow_warmup() -> None:
        await asyncio.sleep(3600)

    async def fast_wait_for(awaitable, timeout):
        assert timeout == 25
        return await original_wait_for(awaitable, timeout=0.01)

    task = asyncio.create_task(slow_warmup(), name="watcher:btc_warmup")
    warmup._btc_warmup_task = task
    monkeypatch.setattr(history_warmup_module.asyncio, "wait_for", fast_wait_for)

    await warmup.await_btc_warmup_if_needed()

    # Unlike the shielded strategy wait, the BTC timeout cancels its task.
    assert task.cancelled()


@pytest.mark.asyncio
async def test_btc_warmup_parent_cancellation_propagates_and_cancels_child() -> None:
    warmup, _holder = _make_warmup(config={"btc_pulse": True})

    async def slow_warmup() -> None:
        await asyncio.sleep(3600)

    child = asyncio.create_task(slow_warmup(), name="watcher:btc_warmup")
    warmup._btc_warmup_task = child
    waiter = asyncio.create_task(warmup.await_btc_warmup_if_needed())
    await asyncio.sleep(0)
    waiter.cancel()

    result = await asyncio.gather(waiter, return_exceptions=True)
    assert isinstance(result[0], asyncio.CancelledError)
    assert child.cancelled()


@pytest.mark.asyncio
async def test_strategy_warmup_parent_cancellation_propagates_child_keeps_running() -> (
    None
):
    warmup, _holder = _make_warmup()

    async def slow_warmup() -> None:
        await asyncio.sleep(3600)

    child = asyncio.create_task(slow_warmup(), name="watcher:strategy_history_warmup")
    warmup._strategy_history_warmup_task = child
    waiter = asyncio.create_task(warmup.await_strategy_history_warmup_if_needed())
    await asyncio.sleep(0)
    waiter.cancel()

    result = await asyncio.gather(waiter, return_exceptions=True)
    assert isinstance(result[0], asyncio.CancelledError)
    # Shielded: the child is not cancelled by the parent's cancellation.
    assert not child.done()
    child.cancel()
    await asyncio.gather(child, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("candles, days", [(0, 67), (200, 0), (200, -1), (-5, 67)])
async def test_schedule_strategy_history_warmup_skips_nonpositive_requirements(
    monkeypatch, candles: int, days: int
) -> None:
    warmup, _holder = _make_warmup()
    monkeypatch.setattr(
        history_warmup_module,
        "get_configured_strategy_min_history_candles",
        lambda *_a, **_k: candles,
    )
    monkeypatch.setattr(
        history_warmup_module,
        "get_configured_strategy_history_lookback_days",
        lambda *_a, **_k: days,
    )

    warmup.schedule_active_trade_strategy_history_warmup({})

    assert warmup._strategy_history_warmup_task is None


@pytest.mark.asyncio
async def test_schedule_strategy_history_warmup_excludes_signal_strategy_and_snapshots_config(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup(symbols=["BTC/USDC"])
    seen: list[tuple[str, dict]] = []
    adds: list[object] = []

    class FakeData:
        async def has_sufficient_resampled_history(self, *_args) -> bool:
            return True

        async def add_history_data_for_symbol(
            self, _symbol: str, _days: int, config: object, **_kwargs
        ) -> bool:
            adds.append(config)
            return True

        async def close(self) -> None:
            return None

    async def noop_health(*_args, **_kwargs) -> None:
        return None

    def fake_candles(_config, **kwargs) -> int:
        seen.append(("candles", kwargs))
        return 200

    def fake_days(_config, _timeframe, **kwargs) -> int:
        seen.append(("days", kwargs))
        return 67

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(
        history_warmup_module,
        "get_configured_strategy_min_history_candles",
        fake_candles,
    )
    monkeypatch.setattr(
        history_warmup_module,
        "get_configured_strategy_history_lookback_days",
        fake_days,
    )
    monkeypatch.setattr(history_warmup_module, "run_strategy_health_check", noop_health)

    config = {"timeframe": "1m", "marker": "before"}
    warmup.schedule_active_trade_strategy_history_warmup(config)
    task = warmup._strategy_history_warmup_task
    assert task is not None
    assert task.get_name() == "watcher:strategy_history_warmup"
    # Mutating the caller's dict after scheduling must not affect the snapshot.
    config["marker"] = "after"
    await task

    assert seen == [
        ("candles", {"include_signal_strategy": False}),
        ("days", {"include_signal_strategy": False}),
    ]
    assert adds == [{"timeframe": "1m", "marker": "before"}]


@pytest.mark.asyncio
async def test_schedule_strategy_history_warmup_replaces_active_task(
    monkeypatch,
) -> None:
    gate = asyncio.Event()

    class GatedTrades(_FakeTrades):
        async def get_symbols(self) -> list[str]:
            await gate.wait()
            return ["BTC/USDC"]

    class FakeData:
        async def has_sufficient_resampled_history(self, *_args) -> bool:
            return True

        async def add_history_data_for_symbol(self, *_args, **_kwargs) -> bool:
            return True

        async def close(self) -> None:
            return None

    async def noop_health(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(history_warmup_module, "run_strategy_health_check", noop_health)
    config = {"timeframe": "1m", "dca_strategy": "ema_swing"}
    warmup, _holder = _make_warmup(trades=GatedTrades())
    warmup.schedule_active_trade_strategy_history_warmup(config)
    first = warmup._strategy_history_warmup_task
    await asyncio.sleep(0)

    warmup.schedule_active_trade_strategy_history_warmup(config)
    second = warmup._strategy_history_warmup_task
    await asyncio.sleep(0)

    assert second is not first
    assert first.cancelled()
    assert second is not None
    gate.set()
    await second


@pytest.mark.asyncio
async def test_warmup_active_trade_strategy_history_only_ready_symbols_get_health_check(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup(
        symbols=["READY/USDC", "FETCH_FAIL/USDC", "STILL_SHORT/USDC"]
    )
    health_calls: list[list[str]] = []

    class FakeData:
        async def has_sufficient_resampled_history(self, symbol, *_args) -> bool:
            # READY becomes sufficient after fetch; STILL_SHORT never is.
            return symbol == "READY/USDC"

        async def add_history_data_for_symbol(self, symbol, *_args, **_kwargs) -> bool:
            return symbol != "FETCH_FAIL/USDC"

        async def close(self) -> None:
            return None

    async def fake_health(slug, timeframe, symbols, *, side="buy") -> None:
        health_calls.append(list(symbols))

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(history_warmup_module, "run_strategy_health_check", fake_health)

    await warmup.warmup_active_trade_strategy_history(
        {
            "trade_mode": "dynamic_dca",
            "dca_strategy": "ema_swing",
            "dca": True,
        },
        timeframe="1m",
        required_candles=10,
        required_history_days=7,
    )

    assert health_calls == [["READY/USDC"]]


@pytest.mark.asyncio
async def test_warmup_active_trade_strategy_history_no_trades_closes_and_skips_health_check(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup(symbols=[])
    closed: list[str] = []
    health_calls: list[str] = []

    class FakeData:
        async def close(self) -> None:
            closed.append("closed")

    async def fake_health(*_args, **_kwargs) -> None:
        health_calls.append("called")

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(history_warmup_module, "run_strategy_health_check", fake_health)

    await warmup.warmup_active_trade_strategy_history(
        {"trade_mode": "dynamic_dca", "dca_strategy": "ema_swing"},
        timeframe="1m",
        required_candles=10,
        required_history_days=7,
    )

    assert closed == ["closed"]
    assert health_calls == []


@pytest.mark.asyncio
async def test_warmup_active_trade_strategy_history_closes_data_on_error(
    monkeypatch,
) -> None:
    logger = _RecordingLogger()
    warmup, _holder = _make_warmup(
        trades=_FakeTrades(error=RuntimeError("db down")), logger=logger
    )
    closed: list[str] = []

    class FakeData:
        async def close(self) -> None:
            closed.append("closed")

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)

    await warmup.warmup_active_trade_strategy_history(
        {}, timeframe="1m", required_candles=10, required_history_days=7
    )

    assert closed == ["closed"]
    assert logger.errors


@pytest.mark.asyncio
async def test_history_warmup_cancel_helpers_clear_and_cancel_tasks() -> None:
    warmup, _holder = _make_warmup()

    async def sleep_forever() -> None:
        await asyncio.sleep(3600)

    btc_task = asyncio.create_task(sleep_forever(), name="watcher:btc_warmup")
    strategy_task = asyncio.create_task(
        sleep_forever(), name="watcher:strategy_history_warmup"
    )
    warmup._btc_warmup_task = btc_task
    warmup._strategy_history_warmup_task = strategy_task

    await warmup.cancel_btc_warmup()
    await warmup.cancel_strategy_history_warmup()

    assert warmup._btc_warmup_task is None
    assert warmup._strategy_history_warmup_task is None
    assert btc_task.cancelled()
    assert strategy_task.cancelled()
    # Idempotent when nothing is tracked.
    await warmup.cancel_btc_warmup()
    await warmup.cancel_strategy_history_warmup()


@pytest.mark.asyncio
async def test_on_config_change_schedules_btc_before_strategy_warmup() -> None:
    watcher = Watcher()
    order: list[str] = []

    async def fake_reload(_config: dict) -> None:
        return None

    def fake_schedule_btc(_config, _watcher_config=None) -> None:
        order.append("btc")

    def fake_schedule_strategy(_config) -> None:
        order.append("strategy")

    watcher._reload_exchange_client = types.MethodType(
        fake_reload, watcher
    )  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    watcher._history_warmup.schedule_btc_pulse_history_warmup = fake_schedule_btc
    watcher._history_warmup.schedule_active_trade_strategy_history_warmup = (
        fake_schedule_strategy
    )

    watcher.on_config_change({"btc_pulse": True, "currency": "USDC", "timeframe": "1m"})
    await asyncio.sleep(0)

    assert order == ["btc", "strategy"]
    await watcher._shutdown_runtime_tasks()


@pytest.mark.asyncio
async def test_warmup_btc_pulse_history_warns_on_failed_fetch(monkeypatch) -> None:
    logger = _RecordingLogger()
    warmup, _holder = _make_warmup(logger=logger)

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 0

        async def add_history_data_for_symbol(self, *_args, **_kwargs) -> bool:
            return False

        async def close(self) -> None:
            return None

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)

    await warmup.warmup_btc_pulse_history("BTC/USDC", 30)

    assert (
        logger.warnings and "BTC pulse history warmup failed" in logger.warnings[0][0]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method", ["await_btc_warmup_if_needed", "await_strategy_history_warmup_if_needed"]
)
async def test_startup_await_warns_when_warmup_task_raises(method: str) -> None:
    config = {"btc_pulse": True} if method.startswith("await_btc") else None
    warmup, _holder = _make_warmup(config=config)

    async def failing_warmup() -> None:
        raise RuntimeError("boom")

    task = asyncio.create_task(failing_warmup())
    if method.startswith("await_btc"):
        warmup._btc_warmup_task = task
    else:
        warmup._strategy_history_warmup_task = task

    await getattr(warmup, method)()
    assert task.done()


# Value: protects=Watcher wiring HistoryWarmup to live runtime_state.timeframe and watcher.config (not values captured at construction); fails_when=engine passes a static timeframe/config or drops the explicit watcher_config argument; why_new=unit tests build HistoryWarmup with their own lambdas and on_config_change tests mock the schedule methods; seam=none; no_claim=strategy warmup scheduling from on_config_change.
@pytest.mark.asyncio
async def test_watcher_history_warmup_uses_live_timeframe_and_config(
    monkeypatch,
) -> None:
    watcher = Watcher()
    seen_timeframes: list[str] = []
    adds: list[tuple[str, int, object]] = []

    class FakeData:
        async def count_history_data_for_symbol(self, _symbol: str) -> int:
            return 0

        async def add_history_data_for_symbol(
            self, symbol: str, days: int, config: object
        ) -> bool:
            adds.append((symbol, days, config))
            return True

        async def close(self) -> None:
            return None

    def fake_lookback(_config, *, timeframe: str) -> int:
        seen_timeframes.append(timeframe)
        return 30

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    monkeypatch.setattr(
        history_warmup_module, "resolve_history_lookback_days", fake_lookback
    )

    watcher.runtime_state.timeframe = "4h"
    config: dict[str, object] = {
        "btc_pulse": True,
        "currency": "USDC",
        "timeframe": "4h",
    }
    watcher.config = config
    watcher._history_warmup.schedule_btc_pulse_history_warmup(
        config,
        watcher_module.WatcherRuntimeConfigView.from_config(config),
    )
    task = watcher._history_warmup._btc_warmup_task
    assert task is not None
    # Config changes after scheduling: the backfill must read the live value.
    watcher.config = {"btc_pulse": True, "currency": "USDT", "timeframe": "4h"}
    await task

    assert seen_timeframes == ["4h"]
    assert adds == [("BTC/USDC", 30, watcher.config)]
    watcher.runtime_state.timeframe = "1h"
    assert watcher._history_warmup._get_timeframe() == "1h"


# Value: protects=strategy warmup propagating cancellation and closing Data instead of swallowing CancelledError; fails_when=the except clause broadens to CancelledError or finally drops close(); why_new=only the BTC warmup cancellation path was tested; seam=none; no_claim=Data fetch behavior after cancellation.
@pytest.mark.asyncio
async def test_warmup_active_trade_strategy_history_closes_data_on_cancellation(
    monkeypatch,
) -> None:
    warmup, _holder = _make_warmup(symbols=["BTC/USDC"])
    closed: list[str] = []

    class FakeData:
        async def has_sufficient_resampled_history(self, *_args) -> bool:
            await asyncio.sleep(3600)
            return False

        async def add_history_data_for_symbol(self, *_args, **_kwargs) -> bool:
            return True

        async def close(self) -> None:
            closed.append("closed")

    monkeypatch.setattr(history_warmup_module, "Data", FakeData)
    task = asyncio.create_task(
        warmup.warmup_active_trade_strategy_history(
            {}, timeframe="1m", required_candles=10, required_history_days=7
        )
    )
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == ["closed"]


# Value: protects=await_strategy_history_warmup_if_needed returning promptly with no tracked task and on normal completion without spurious warnings; fails_when=the no-task guard is dropped (wait_for(None) warns via TypeError) or completion is treated as an error; why_new=only timeout, parent-cancellation, child-cancelled and raising-task paths were covered; seam=none; no_claim=the 25s timeout (covered by timeout_leaves_task_running).
@pytest.mark.asyncio
async def test_await_strategy_history_warmup_if_needed_returns_when_no_task_or_done() -> (
    None
):
    logger = _RecordingLogger()
    warmup, _holder = _make_warmup(logger=logger)

    assert warmup._strategy_history_warmup_task is None
    await warmup.await_strategy_history_warmup_if_needed()

    async def completed() -> None:
        return None

    warmup._strategy_history_warmup_task = asyncio.create_task(completed())
    await warmup.await_strategy_history_warmup_if_needed()

    assert warmup._strategy_history_warmup_task.done()
    assert logger.warnings == []


# --------------------------------------------------------------------- #
# SymbolTargets (Phase 6o): target selection, moved out of engine.py    #
# into orchestration/symbol_targets.py.                                 #
# --------------------------------------------------------------------- #


def _make_symbol_targets(
    *,
    state: watcher_runtime.WatcherRuntimeState | None = None,
) -> tuple[SymbolTargets, watcher_runtime.WatcherRuntimeState]:
    """Build SymbolTargets bound to a standalone runtime state and fake reader."""
    holder_state = state or watcher_runtime.WatcherRuntimeState()

    class _FakeTrades:
        async def get_symbols(self) -> list[str]:
            return ["ETH/USDC"]

    targets = SymbolTargets(
        converter=helper.Utils(),
        trades=_FakeTrades(),
        get_runtime_state=lambda: holder_state,
    )
    return targets, holder_state


@pytest.mark.asyncio
async def test_refresh_from_trades_omitted_signals_keeps_signal_state() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.signal_symbols = {"BTC/USDC"}

    async def fake_get_symbols() -> list[str]:
        return ["ETH/USDC"]

    watcher.trades.get_symbols = fake_get_symbols

    ticker_symbols = await watcher._symbol_targets.refresh_from_trades()

    assert watcher.runtime_state.signal_symbols == {"BTC/USDC"}
    assert ticker_symbols == ["ETH/USDC", "BTC/USDC"]
    # The returned list is a separate outer copy of the stored targets.
    ticker_symbols.append("MUTATED/USDC")
    assert watcher.runtime_state.ticker_symbols == ["ETH/USDC", "BTC/USDC"]


@pytest.mark.asyncio
async def test_refresh_from_trades_empty_signal_list_clears_signal_state() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.signal_symbols = {"BTC/USDC"}

    async def fake_get_symbols() -> list[str]:
        return ["ETH/USDC"]

    watcher.trades.get_symbols = fake_get_symbols

    await watcher._symbol_targets.refresh_from_trades(signal_symbols=[])

    assert watcher.runtime_state.signal_symbols == set()
    assert watcher.runtime_state.ticker_symbols == ["ETH/USDC"]


@pytest.mark.asyncio
async def test_refresh_from_trades_replaces_signals_before_ledger_read() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    seen_at_read: list[set[str]] = []

    async def fake_get_symbols() -> list[str]:
        seen_at_read.append(set(watcher.runtime_state.signal_symbols))
        return ["ETH/USDC"]

    watcher.trades.get_symbols = fake_get_symbols

    await watcher._symbol_targets.refresh_from_trades(
        signal_symbols=[["BTC/USDC"], "BTC/USDC", "invalid"]
    )

    assert seen_at_read == [{"BTC/USDC"}]
    assert watcher.runtime_state.signal_symbols == {"BTC/USDC"}


@pytest.mark.asyncio
async def test_refresh_from_trades_notify_false_leaves_event_clear() -> None:
    targets, state = _make_symbol_targets()
    state.exchange_watcher_ohlcv = False
    state.clear_symbol_update()

    result = await targets.refresh_from_trades(notify=False)

    assert result == ["ETH/USDC"]
    assert state.ticker_symbols == ["ETH/USDC"]
    assert not state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_refresh_from_trades_uses_latest_runtime_after_awaited_read() -> None:
    watcher = Watcher()
    old_state = watcher.runtime_state
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated_get_symbols() -> list[str]:
        entered.set()
        await release.wait()
        return ["ETH/USDC"]

    watcher.trades.get_symbols = gated_get_symbols
    task = asyncio.create_task(watcher._symbol_targets.refresh_from_trades(notify=True))
    await entered.wait()
    # A new watcher replaces the active runtime while the read is in flight.
    replacement = Watcher()
    release.set()

    result = await task

    assert old_state.ticker_symbols == []
    assert result == [["ETH/USDC", "1m"]]
    assert replacement.runtime_state.ticker_symbols == [["ETH/USDC", "1m"]]
    assert replacement.runtime_state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_refresh_for_trade_change_uses_fresh_reader() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    factory_calls: list[int] = []

    class _Reader:
        async def get_symbols(self) -> list[str]:
            return ["SOL/USDC"]

    def factory() -> _Reader:
        factory_calls.append(1)
        return _Reader()

    result = await SymbolTargets.refresh_for_trade_change(
        converter=helper.Utils(),
        get_runtime_state=Watcher._get_runtime_state,
        trade_reader_factory=factory,
    )

    assert factory_calls == [1]
    assert result == ["SOL/USDC"]
    assert watcher.runtime_state.ticker_symbols == ["SOL/USDC"]
    assert watcher.runtime_state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_refresh_for_trade_change_uses_active_runtime_after_awaited_read() -> (
    None
):
    watcher = Watcher()
    old_state = watcher.runtime_state
    entered = asyncio.Event()
    release = asyncio.Event()

    class _GatedReader:
        async def get_symbols(self) -> list[str]:
            entered.set()
            await release.wait()
            return ["ETH/USDC"]

    task = asyncio.create_task(
        SymbolTargets.refresh_for_trade_change(
            converter=helper.Utils(),
            get_runtime_state=Watcher._get_runtime_state,
            trade_reader_factory=_GatedReader,
        )
    )
    await entered.wait()
    replacement = Watcher()
    release.set()

    result = await task

    assert old_state.ticker_symbols == []
    assert result == [["ETH/USDC", "1m"]]
    assert replacement.runtime_state.ticker_symbols == [["ETH/USDC", "1m"]]


@pytest.mark.asyncio
async def test_refresh_from_current_state_does_not_read_ledger() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.signal_symbols = {"BTC/USDC"}
    watcher.runtime_state.ticker_symbols = [["ETH/USDC", "1m"]]

    async def forbidden() -> list[str]:
        raise AssertionError("config-only recomposition must not read the ledger")

    watcher.trades.get_symbols = forbidden

    result = watcher._symbol_targets.refresh_from_current_state()

    assert result == ["ETH/USDC", "BTC/USDC"]
    assert watcher.runtime_state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_on_config_change_recomposes_from_current_tickers_without_db_read() -> (
    None
):
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    watcher.runtime_state.signal_symbols = {"BTC/USDC"}
    watcher.runtime_state.ticker_symbols = [["ETH/USDC", "1m"]]

    async def forbidden() -> list[str]:
        raise AssertionError("config change must not read the ledger")

    async def fake_reload(_self, _config: dict) -> None:
        return None

    watcher.trades.get_symbols = forbidden
    watcher._reload_exchange_client = types.MethodType(
        fake_reload, watcher
    )  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    watcher._history_warmup.schedule_btc_pulse_history_warmup = lambda *_a, **_k: None
    watcher._history_warmup.schedule_active_trade_strategy_history_warmup = (
        lambda *_a, **_k: None
    )

    watcher.on_config_change(
        {
            "btc_pulse": True,
            "currency": " usdt ",
            "timeframe": "5m",
            "watcher_ohlcv": True,
        }
    )

    assert watcher.runtime_state.mandatory_symbols == {"BTC/USDT"}
    assert watcher.runtime_state.timeframe == "5m"
    assert watcher.runtime_state.exchange_watcher_ohlcv is True
    assert watcher.runtime_state.ticker_symbols == [
        ["ETH/USDC", "5m"],
        ["BTC/USDC", "5m"],
        ["BTC/USDT", "5m"],
    ]

    watcher.runtime_state.clear_symbol_update()
    watcher.on_config_change(
        {
            "btc_pulse": False,
            "currency": "USDC",
            "timeframe": "5m",
            "watcher_ohlcv": True,
        }
    )

    assert watcher.runtime_state.mandatory_symbols == set()
    # Config-only recomposition takes the current targets as its base, so
    # BTC/USDT stays watched until the next ledger refresh even though
    # pulse is now disabled.
    assert watcher.runtime_state.ticker_symbols == [
        ["ETH/USDC", "5m"],
        ["BTC/USDC", "5m"],
        ["BTC/USDT", "5m"],
    ]
    await watcher._shutdown_runtime_tasks()


@pytest.mark.asyncio
async def test_watch_incoming_symbols_updates_targets_and_acks_queue() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False

    async def fake_get_symbols() -> list[str]:
        return ["ETH/USDC"]

    watcher.trades.get_symbols = fake_get_symbols
    watcher.runtime_state.clear_symbol_update()
    queue: asyncio.Queue = asyncio.Queue()
    done_calls: list[int] = []
    _original_task_done = queue.task_done

    def _tracking_task_done() -> None:
        done_calls.append(1)
        _original_task_done()

    queue.task_done = _tracking_task_done  # diff-guard-ok: test monkeypatch of asyncio.Queue.task_done to observe acknowledgement; suppression intentional  # type: ignore[method-assign]
    await queue.put(["BTC/USDC"])
    task = asyncio.create_task(watcher.watch_incoming_symbols(queue))
    try:
        for _ in range(100):
            if done_calls:
                break
            await asyncio.sleep(0.01)
        assert watcher.runtime_state.signal_symbols == {"BTC/USDC"}
        assert watcher.runtime_state.ticker_symbols == ["ETH/USDC", "BTC/USDC"]
        assert queue.empty()
        assert done_calls == [1]
    finally:
        watcher.status = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_trade_creation_hooks_refresh_only_on_creation(monkeypatch) -> None:
    import model

    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    factory_calls: list[int] = []

    class _Reader:
        async def get_symbols(self) -> list[str]:
            return ["ETH/USDC"]

    def factory() -> _Reader:
        factory_calls.append(1)
        return _Reader()

    monkeypatch.setattr(watcher_module, "Trades", factory)
    instance = model.Trades()

    await Watcher.watch_trade_symbols(
        sender=model.Trades,
        instance=instance,
        created=False,
        using_db=None,
        update_fields=[],
    )
    await Watcher.watch_closedtrade_symbols(
        sender=model.ClosedTrades,
        instance=model.ClosedTrades(),
        created=False,
        using_db=None,
        update_fields=[],
    )
    assert factory_calls == []
    assert watcher.runtime_state.ticker_symbols == []

    await Watcher.watch_trade_symbols(
        sender=model.Trades,
        instance=instance,
        created=True,
        using_db=None,
        update_fields=[],
    )
    await Watcher.watch_closedtrade_symbols(
        sender=model.ClosedTrades,
        instance=model.ClosedTrades(),
        created=True,
        using_db=None,
        update_fields=[],
    )
    assert factory_calls == [1, 1]
    assert watcher.runtime_state.ticker_symbols == ["ETH/USDC"]
    assert watcher.runtime_state.symbol_update_event.is_set()


@pytest.mark.asyncio
async def test_trade_creation_hook_reads_open_trades_from_isolated_sqlite(
    tmp_path,
) -> None:
    import model
    from tortoise import Tortoise

    await Tortoise.init(
        db_url=f"sqlite://{tmp_path / 'hooks.sqlite'}", modules={"models": ["model"]}
    )
    await Tortoise.generate_schemas()
    try:
        watcher = Watcher()
        watcher.runtime_state.exchange_watcher_ohlcv = False
        watcher.runtime_state.signal_symbols = {"BTC/USDC"}
        await model.OpenTrades.create(symbol="ETH/USDC")
        await model.OpenTrades.create(
            symbol="DUST/USDC", unsellable_amount=1.0, unsellable_reason="dust"
        )
        await model.OpenTrades.create(
            symbol="KEPT/USDC", unsellable_amount=1.0, unsellable_reason=None
        )
        await model.Trades.create(
            timestamp="2027-01-01T00:00:00Z",
            ordersize=1.0,
            fee=0.0,
            amount_fee=0.0,
            amount=1.0,
            price=1.0,
            symbol="ETH/USDC",
            orderid="order-1",
            bot="test",
            ordertype="buy",
            direction="buy",
            side="buy",
        )
        # post_save fires on creation; the watcher refresh is async, so
        # yield until the event wakes or the stored targets settle.
        for _ in range(100):
            if watcher.runtime_state.symbol_update_event.is_set():
                break
            await asyncio.sleep(0.01)
        assert watcher.runtime_state.symbol_update_event.is_set()
        assert watcher.runtime_state.ticker_symbols == [
            "ETH/USDC",
            "KEPT/USDC",
            "BTC/USDC",
        ]
    finally:
        await Tortoise.close_connections()


# Value: protects=the post_save hooks' error boundary after the Phase
#     6o move to SymbolTargets.refresh_for_trade_change: a failing
#     fresh reader must be logged and swallowed, not crash the save;
#     fails_when=the refresh call escapes the try/except or the
#     caught set narrows; why_new=existing hook tests covered only
#     created=False and successful refreshes; seam=monkeypatch
#     watcher_module.Trades, mirroring the existing hook test;
#     no_claim=log wording or non-caught exception types.
@pytest.mark.asyncio
async def test_trade_creation_hooks_swallow_refresh_errors(monkeypatch) -> None:
    import model

    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    current_error: list[type[Exception]] = [ValueError]

    class _FailingReader:
        async def get_symbols(self) -> list[str]:
            raise current_error[0]("reader failed")

    monkeypatch.setattr(watcher_module, "Trades", _FailingReader)

    for error_type in (RuntimeError, TypeError, ValueError):
        current_error[0] = error_type
        await Watcher.watch_trade_symbols(
            sender=model.Trades,
            instance=model.Trades(),
            created=True,
            using_db=None,
            update_fields=[],
        )
        await Watcher.watch_closedtrade_symbols(
            sender=model.ClosedTrades,
            instance=model.ClosedTrades(),
            created=True,
            using_db=None,
            update_fields=[],
        )

    assert watcher.runtime_state.ticker_symbols == []
    assert not watcher.runtime_state.symbol_update_event.is_set()


# Value: protects=watch_incoming_symbols staying alive after the Phase
#     6o delegation to SymbolTargets.refresh_from_trades: a failed
#     refresh must not ack the queue item or exit the loop, and the
#     next item must still be processed; fails_when=the except clause
#     is dropped or task_done runs on the failed item; why_new=the
#     existing queue test covered only the success path; seam=instance
#     fake on watcher._symbol_targets (real 2s backoff, polled);
#     no_claim=log wording or the backoff duration.
@pytest.mark.asyncio
async def test_watch_incoming_symbols_survives_refresh_error() -> None:
    watcher = Watcher()
    watcher.runtime_state.exchange_watcher_ohlcv = False
    calls: list[list] = []
    done_calls: list[int] = []

    async def fake_refresh(self, *, signal_symbols=None, notify: bool = True):
        calls.append(signal_symbols)
        if len(calls) == 1:
            raise ValueError("ledger unavailable")
        return ["ETH/USDC"]

    watcher._symbol_targets.refresh_from_trades = types.MethodType(
        fake_refresh, watcher._symbol_targets
    )
    queue: asyncio.Queue = asyncio.Queue()
    _original_task_done = queue.task_done

    def _tracking_task_done() -> None:
        done_calls.append(1)
        _original_task_done()

    queue.task_done = _tracking_task_done  # diff-guard-ok: test monkeypatch of asyncio.Queue.task_done to observe acknowledgement; suppression intentional  # type: ignore[method-assign]
    await queue.put(["BTC/USDC"])
    await queue.put(["SOL/USDC"])
    task = asyncio.create_task(watcher.watch_incoming_symbols(queue))
    try:
        for _ in range(1000):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.01)
        assert calls == [["BTC/USDC"], ["SOL/USDC"]]
        assert done_calls == [1]
        assert queue.empty()
    finally:
        watcher.status = False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
