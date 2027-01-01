import asyncio

import pytest
import service.orchestration.engine as watcher_module
import service.orchestration.runtime as watcher_runtime_module
from service.analytics.replay import _get_live_archive_row
from service.marketdata import (
    bind_live_candle_reader,
    get_live_candle_snapshot,
    unbind_live_candle_reader,
)
from service.marketdata.data import Data
from service.orchestration import Watcher
from service.orchestration.runtime import WatcherRuntimeState, set_active_runtime_state


def test_prepare_ohlcv_write_merges_same_timestamp() -> None:
    watcher = Watcher()
    symbol = "BTC/USDC"

    first = [1_000, 10.0, 10.0, 10.0, 10.0, 1.0]
    assert watcher._Watcher__prepare_ohlcv_write(symbol, [first]) is None

    second = [1_000, 11.0, 12.0, 9.0, 11.0, 0.5]
    assert watcher._Watcher__prepare_ohlcv_write(symbol, [second]) is None

    assert watcher.runtime_state.candles[symbol] == [
        1000.0,
        10.0,
        12.0,
        9.0,
        11.0,
        1.5,
    ]


def test_prepare_ohlcv_write_returns_merged_payload_on_rollover() -> None:
    watcher = Watcher()
    symbol = "BTC/USDC"

    first = [1_000, 10.0, 10.0, 10.0, 10.0, 1.0]
    second = [1_000, 11.0, 12.0, 9.0, 11.0, 0.5]
    next_candle = [2_000, 11.0, 13.0, 10.0, 12.0, 2.0]

    watcher._Watcher__prepare_ohlcv_write(symbol, [first])
    watcher._Watcher__prepare_ohlcv_write(symbol, [second])
    payload = watcher._Watcher__prepare_ohlcv_write(symbol, [next_candle])

    assert payload == {
        "timestamp": 1000.0,
        "symbol": symbol,
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "volume": 1.5,
    }
    assert watcher.runtime_state.candles[symbol] == next_candle


def test_get_live_candle_snapshot_returns_a_copy() -> None:
    watcher = Watcher()
    watcher.runtime_state.candles["BTC/USDC"] = [1_000, 1, 2, 0.5, 1.5, 7]

    snapshot = Watcher.get_live_candle_snapshot("BTC/USDC")

    assert snapshot == [1_000, 1, 2, 0.5, 1.5, 7]
    assert snapshot is not watcher.runtime_state.candles["BTC/USDC"]


def test_unbound_marketdata_snapshot_returns_none() -> None:
    unbind_live_candle_reader()

    assert get_live_candle_snapshot("BTC/USDC") is None


def test_marketdata_snapshot_copies_and_survives_active_state_replacement() -> None:
    """Both readers see the new state after replacement, without rebinding."""
    previous_state = watcher_runtime_module._active_runtime_state
    previous_watcher_state = Watcher._runtime_state
    state_a = WatcherRuntimeState()
    state_a.candles["BTC/USDC"] = [1_000, 1.0, 2.0, 0.5, 1.5, 7.0]
    state_b = WatcherRuntimeState()
    state_b.candles["BTC/USDC"] = [2_000, 3.0, 4.0, 2.5, 3.5, 8.0]
    try:
        unbind_live_candle_reader()
        bind_live_candle_reader(Watcher.get_live_candle_snapshot)

        set_active_runtime_state(state_a)
        snapshot = get_live_candle_snapshot("BTC/USDC")
        assert snapshot == [1_000, 1.0, 2.0, 0.5, 1.5, 7.0]
        assert snapshot is not state_a.candles["BTC/USDC"]
        snapshot[0] = -1
        # Mutating the returned list changes neither storage nor the
        # other reader.
        assert state_a.candles["BTC/USDC"][0] == 1_000
        assert Watcher.get_live_candle_snapshot("BTC/USDC")[0] == 1_000

        set_active_runtime_state(state_b)
        assert get_live_candle_snapshot("BTC/USDC") == [
            2_000,
            3.0,
            4.0,
            2.5,
            3.5,
            8.0,
        ]
        assert Watcher.get_live_candle_snapshot("BTC/USDC") == [
            2_000,
            3.0,
            4.0,
            2.5,
            3.5,
            8.0,
        ]
        assert get_live_candle_snapshot("ETH/USDC") is None
        assert Watcher.get_live_candle_snapshot("ETH/USDC") is None
    finally:
        unbind_live_candle_reader()
        if previous_state is None:
            watcher_runtime_module._active_runtime_state = None
        else:
            set_active_runtime_state(previous_state)
        Watcher._runtime_state = previous_watcher_state


# Value: protects=the marketdata seam copies the reader's own list and a
#     second bind replaces the first without an unbind;
#     fails_when=list(snapshot) is dropped from get_live_candle_snapshot
#     (a shared reader list leaks mutations) or bind stops replacing
#     _reader unconditionally;
#     why_new=existing copy/replacement tests bind Watcher, whose
#     get_live_candle already copies, so they pass even if the seam
#     drops its own copy;
#     seam=none (bind a reader returning one shared list);
#     no_claim=none beyond protects.
def test_marketdata_snapshot_copies_reader_list_and_bind_overwrites() -> None:
    shared = [1_000, 1.0, 2.0, 0.5, 1.5, 7.0]
    try:
        bind_live_candle_reader(lambda _symbol: shared)
        snapshot = get_live_candle_snapshot("BTC/USDC")
        assert snapshot == shared
        assert snapshot is not shared
        snapshot[0] = -1
        assert shared[0] == 1_000
        assert get_live_candle_snapshot("BTC/USDC")[0] == 1_000

        bind_live_candle_reader(lambda _symbol: None)
        assert get_live_candle_snapshot("BTC/USDC") is None
    finally:
        unbind_live_candle_reader()


def test_both_consumers_read_through_the_real_binding() -> None:
    """Charts and replay share one live candle without patched imports."""
    previous_state = watcher_runtime_module._active_runtime_state
    previous_watcher_state = Watcher._runtime_state
    state = WatcherRuntimeState()
    state.candles["BTC/USDT"] = [1_700_000_120_000, 1.0, 1.2, 0.8, 1.1, 10.0]
    try:
        bind_live_candle_reader(Watcher.get_live_candle_snapshot)
        set_active_runtime_state(state)

        assert Data()._Data__get_live_candle_for_symbol(
            "BTC/USDT", 1_700_000_000_000
        ) == {
            "timestamp": 1_700_000_120_000.0,
            "symbol": "BTC/USDT",
            "open": 1.0,
            "high": 1.2,
            "low": 0.8,
            "close": 1.1,
            "volume": 10.0,
        }
        assert _get_live_archive_row(
            "BTC/USDT", start_ms=1_700_000_000_000, end_ms=1_700_000_120_000
        ) == {
            "timestamp": "1700000120000",
            "open": 1.0,
            "high": 1.2,
            "low": 0.8,
            "close": 1.1,
            "volume": 10.0,
        }
    finally:
        unbind_live_candle_reader()
        if previous_state is None:
            watcher_runtime_module._active_runtime_state = None
        else:
            set_active_runtime_state(previous_state)
        Watcher._runtime_state = previous_watcher_state


@pytest.mark.asyncio
async def test_dca_worker_survives_recoverable_processing_exception() -> None:
    watcher = Watcher()
    watcher.config = {}
    calls: list[float] = []

    async def fake_process_ticker_data(ticker_price: dict, config: dict) -> None:
        calls.append(float(ticker_price["ticker"]["price"]))
        if len(calls) == 1:
            raise ValueError("recoverable")
        watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    worker = watcher._create_worker_task(watcher.DCA_WORKER_TASK_NAME)
    assert worker is not None

    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 1.0}}
    )
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "ETH/USDC", "price": 2.0}}
    )

    await asyncio.wait_for(worker, timeout=2)

    assert calls == [1.0, 2.0]
    assert watcher.dca_queue.qsize() == 0


@pytest.mark.asyncio
async def test_dca_worker_crashes_on_unexpected_processing_exception_and_restarts() -> (
    None
):
    watcher = Watcher()
    watcher.config = {}
    calls: list[float] = []

    async def fake_process_ticker_data(ticker_price: dict, config: dict) -> None:
        calls.append(float(ticker_price["ticker"]["price"]))
        if len(calls) == 1:
            raise KeyError("unexpected")
        watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    worker = watcher._create_worker_task(watcher.DCA_WORKER_TASK_NAME)
    assert worker is not None
    watcher._worker_tasks = [worker]

    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 1.0}}
    )
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "ETH/USDC", "price": 2.0}}
    )

    with pytest.raises(KeyError, match="unexpected"):
        await asyncio.wait_for(worker, timeout=2)

    watcher._ensure_worker_tasks()
    replacement = watcher._worker_tasks[0]

    assert replacement is not worker
    await asyncio.wait_for(replacement, timeout=2)

    assert calls == [1.0, 2.0]
    assert watcher.dca_queue.qsize() == 0


@pytest.mark.asyncio
async def test_dca_queue_coalesces_pending_updates_per_symbol() -> None:
    watcher = Watcher()
    watcher.config = {}
    processed: list[float] = []
    release_processing = asyncio.Event()
    started_processing = asyncio.Event()

    async def fake_process_ticker_data(ticker_price: dict, config: dict) -> None:
        processed.append(float(ticker_price["ticker"]["price"]))
        started_processing.set()
        if len(processed) == 1:
            await release_processing.wait()
        else:
            watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    worker = watcher._create_worker_task(watcher.DCA_WORKER_TASK_NAME)
    assert worker is not None

    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 1.0}}
    )
    await asyncio.wait_for(started_processing.wait(), timeout=1)
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 2.0}}
    )
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 3.0}}
    )

    assert watcher.dca_queue.qsize() == 1

    release_processing.set()
    await asyncio.wait_for(worker, timeout=2)

    assert processed == [1.0, 3.0]
    assert watcher.dca_queue.qsize() == 0


@pytest.mark.asyncio
async def test_dca_queue_handoff_delivers_latest_payload_and_config() -> None:
    watcher = Watcher()
    watcher.config = {"timezone": "Europe/Vienna", "dry_run": True}
    delivered: list[tuple[dict[str, object], dict[str, object] | None]] = []

    async def fake_process_ticker_data(
        ticker_price: dict[str, object],
        config: dict[str, object] | None,
    ) -> None:
        delivered.append((ticker_price, config))
        watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 1.0}}
    )
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 2.0}}
    )

    worker = watcher._create_worker_task(watcher.DCA_WORKER_TASK_NAME)
    assert worker is not None
    await asyncio.wait_for(worker, timeout=2)

    assert delivered == [
        (
            {
                "type": "ticker_price",
                "ticker": {"symbol": "BTC/USDC", "price": 2.0},
            },
            watcher.config,
        )
    ]
    assert watcher.dca_queue.qsize() == 0


@pytest.mark.asyncio
async def test_dca_queue_overflow_drops_new_payload_with_warning(monkeypatch) -> None:
    watcher = Watcher()
    watcher.dca_queue = asyncio.Queue(maxsize=1)
    warnings: list[tuple[object, ...]] = []

    monkeypatch.setattr(
        watcher_module.logging,
        "warning",
        lambda *args, **_kwargs: warnings.append(args),
    )

    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "BTC/USDC", "price": 1.0}}
    )
    watcher._queue_dca_payload(
        {"type": "ticker_price", "ticker": {"symbol": "ETH/USDC", "price": 2.0}}
    )

    assert watcher.dca_queue.qsize() == 1
    assert "BTC/USDC" in watcher._pending_dca_payloads
    assert "ETH/USDC" not in watcher._pending_dca_payloads
    assert warnings == [
        (
            "dca queue full; dropping event for %s. qsize=%s workers=[%s]",
            "ETH/USDC",
            1,
            "none",
        )
    ]


@pytest.mark.asyncio
async def test_ensure_worker_tasks_restarts_crashed_dca_worker() -> None:
    watcher = Watcher()

    async def crash() -> None:
        raise RuntimeError("boom")

    crashed_task = asyncio.create_task(
        crash(),
        name=watcher.DCA_WORKER_TASK_NAME,
    )
    await asyncio.sleep(0)
    assert crashed_task.done()

    watcher._worker_tasks = [crashed_task]
    watcher._ensure_worker_tasks()

    replacement = watcher._worker_tasks[0]
    assert replacement is not crashed_task
    assert replacement.get_name() == watcher.DCA_WORKER_TASK_NAME
    assert not replacement.done()

    watcher.status = False
    replacement.cancel()
    await asyncio.gather(replacement, return_exceptions=True)


@pytest.mark.asyncio
async def test_watcher_reload_coalesces_rapid_config_changes(monkeypatch) -> None:
    watcher = Watcher()
    events: list[str] = []
    old_close_started = asyncio.Event()
    old_close_release = asyncio.Event()
    created_exchanges: list[object] = []

    class ExistingExchange:
        async def close(self) -> None:
            events.append("old_close_start")
            old_close_started.set()
            await old_close_release.wait()
            events.append("old_close_end")

    class FakeExchange:
        def __init__(self, params: dict) -> None:
            self.params = params
            self.closed = False
            created_exchanges.append(self)

        def set_sandbox_mode(self, _enabled: bool) -> None:
            return None

        async def close(self) -> None:
            self.closed = True
            events.append(self.params["options"]["defaultType"])

    monkeypatch.setattr(watcher_module.ccxtpro, "binance", FakeExchange)

    watcher.exchange = ExistingExchange()

    watcher.on_config_change(
        {
            "exchange": "binance",
            "market": "spot",
            "dry_run": False,
            "sandbox": False,
        }
    )
    await asyncio.wait_for(old_close_started.wait(), timeout=1)

    first_reload_task = watcher._reload_task
    watcher.on_config_change(
        {
            "exchange": "binance",
            "market": "future",
            "dry_run": False,
            "sandbox": False,
        }
    )

    assert watcher._reload_task is first_reload_task

    old_close_release.set()
    await asyncio.wait_for(watcher._reload_task, timeout=1)

    assert len(created_exchanges) == 2
    assert created_exchanges[0].closed is True
    assert created_exchanges[1].closed is False
    assert created_exchanges[1].params["options"]["defaultType"] == "future"


@pytest.mark.asyncio
async def test_watcher_reload_ignores_sandbox_in_dry_run(monkeypatch) -> None:
    watcher = Watcher()
    calls: list[str] = []

    class FakeExchange:
        def __init__(self, _params: dict) -> None:
            return None

        def enableDemoTrading(self, enabled: bool) -> None:
            if enabled:
                calls.append("demo")

        def set_sandbox_mode(self, enabled: bool) -> None:
            if enabled:
                calls.append("sandbox")

    monkeypatch.setattr(watcher_module.ccxtpro, "binance", FakeExchange)

    await watcher._reload_exchange_client(
        {
            "exchange": "binance",
            "market": "spot",
            "dry_run": True,
            "sandbox": True,
        }
    )

    assert calls == ["demo"]


@pytest.mark.asyncio
async def test_strategy_history_warmup_reload_cancel_does_not_cancel_startup(
    monkeypatch,
) -> None:
    watcher = Watcher()
    warnings: list[tuple[object, ...]] = []

    async def warmup() -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(
        watcher_module.logging,
        "warning",
        lambda *args, **_kwargs: warnings.append(args),
    )

    warmup_task = asyncio.create_task(warmup())
    watcher._history_warmup._strategy_history_warmup_task = warmup_task
    warmup_task.cancel()

    await watcher._history_warmup.await_strategy_history_warmup_if_needed()

    assert warnings == [
        (
            "Strategy history warmup was replaced during watcher startup; "
            "continuing startup.",
        )
    ]


@pytest.mark.asyncio
async def test_btc_warmup_reload_cancel_does_not_cancel_startup(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"btc_pulse": True}
    warnings: list[tuple[object, ...]] = []

    async def warmup() -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(
        watcher_module.logging,
        "warning",
        lambda *args, **_kwargs: warnings.append(args),
    )

    warmup_task = asyncio.create_task(warmup())
    watcher._history_warmup._btc_warmup_task = warmup_task
    warmup_task.cancel()

    await watcher._history_warmup.await_btc_warmup_if_needed()

    assert warnings == [
        ("BTC pulse warmup was replaced during watcher startup; continuing startup.",)
    ]
