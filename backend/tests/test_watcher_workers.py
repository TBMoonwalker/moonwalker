"""Characterization tests for the Watcher queue workers, pre-extraction.

These tests pin the behavior of ``Watcher._process_dca_queue``,
``Watcher._process_ohlcv_queue`` and ``Watcher._flush_ohlcv_buffer`` as
they live in ``engine.py`` before the Phase 6p extraction into
``orchestration/workers.py``. The extraction commit retargets these
same scenarios at the new module; this commit exists so the behavior
was characterized first.
"""

import asyncio
from typing import Any

import pytest
import service.orchestration.engine as watcher_module
from service.orchestration import Watcher


def _payload(symbol: str, price: float) -> dict[str, Any]:
    return {"type": "ticker_price", "ticker": {"symbol": symbol, "price": price}}


def _candle_payload(timestamp: int, symbol: str = "BTC/USDC") -> dict[str, Any]:
    return {
        "timestamp": timestamp,
        "symbol": symbol,
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "volume": 1.5,
    }


class _FakeTickers:
    """Tickers stand-in recording batches and simulating write failures."""

    batches: list[list[dict[str, Any]]] = []
    fail_with: Exception | None = None
    on_batch: Any = None

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)

    @classmethod
    async def bulk_create(cls, rows: list[Any], using_db: Any = None) -> None:
        if cls.fail_with is not None:
            raise cls.fail_with
        cls.batches.append(
            [
                {
                    "timestamp": row.timestamp,
                    "symbol": row.symbol,
                    "open": row.open,
                    "high": row.high,
                    "low": row.low,
                    "close": row.close,
                    "volume": row.volume,
                }
                for row in rows
            ]
        )
        if cls.on_batch is not None:
            cls.on_batch()


def _install_fake_tickers(monkeypatch: pytest.MonkeyPatch) -> type[_FakeTickers]:
    _FakeTickers.batches = []
    _FakeTickers.fail_with = None
    _FakeTickers.on_batch = None
    monkeypatch.setattr(watcher_module.model, "Tickers", _FakeTickers)
    return _FakeTickers


def _install_passthrough_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_retry(operation, operation_name, retries: int = 5):
        return await operation()

    monkeypatch.setattr(watcher_module, "run_sqlite_write_with_retry", fake_retry)


# --------------------------------------------------------------------- #
# DCA worker (Watcher._process_dca_queue)
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_dca_worker_reads_config_at_dispatch_time() -> None:
    watcher = Watcher()
    watcher.config = {"marker": "before"}
    calls: list[tuple[dict[str, Any], Any]] = []

    async def fake_process_ticker_data(ticker_price: dict, config: Any) -> None:
        calls.append((ticker_price, config))
        watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))
    # Config reload between enqueue and dispatch.
    watcher.config = {"marker": "after"}

    worker = asyncio.create_task(watcher._process_dca_queue())
    await asyncio.wait_for(worker, timeout=1)

    assert calls == [(_payload("BTC/USDC", 1.0), {"marker": "after"})]
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_keeps_queue_position_and_uses_newest_payload() -> None:
    watcher = Watcher()
    watcher.config = {}
    calls: list[float] = []

    async def fake_process_ticker_data(ticker_price: dict, _config: Any) -> None:
        calls.append(float(ticker_price["ticker"]["price"]))
        if len(calls) == 2:
            watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))
    watcher._queue_dca_payload(_payload("ETH/USDC", 2.0))
    # Newer BTC price: same queue position, newest payload wins.
    watcher._queue_dca_payload(_payload("BTC/USDC", 3.0))

    worker = asyncio.create_task(watcher._process_dca_queue())
    await asyncio.wait_for(worker, timeout=1)

    assert calls == [3.0, 2.0]
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_releases_symbol_before_processing() -> None:
    watcher = Watcher()
    watcher.config = {}
    calls: list[float] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_process_ticker_data(ticker_price: dict, _config: Any) -> None:
        calls.append(float(ticker_price["ticker"]["price"]))
        if len(calls) == 1:
            started.set()
            await release.wait()
        else:
            watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))

    worker = asyncio.create_task(watcher._process_dca_queue())
    await asyncio.wait_for(started.wait(), timeout=1)
    # The symbol was released on dequeue, so a newer price queues again
    # while the first call is still in flight.
    assert "BTC/USDC" not in watcher._queued_dca_symbols
    watcher._queue_dca_payload(_payload("BTC/USDC", 2.0))
    release.set()

    await asyncio.wait_for(worker, timeout=1)

    assert calls == [1.0, 2.0]
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_missing_payload_still_acks_exactly_once() -> None:
    watcher = Watcher()
    watcher.config = {}
    calls: list[str] = []

    async def fake_process_ticker_data(ticker_price: dict, _config: Any) -> None:
        calls.append(str(ticker_price["ticker"]["symbol"]))
        watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    await watcher.dca_queue.put("GHOST/USDC")
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))

    worker = asyncio.create_task(watcher._process_dca_queue())
    await asyncio.wait_for(worker, timeout=1)

    assert calls == ["BTC/USDC"]
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_survives_recoverable_processing_exception() -> None:
    watcher = Watcher()
    watcher.config = {}
    calls: list[float] = []

    async def fake_process_ticker_data(ticker_price: dict, _config: Any) -> None:
        calls.append(float(ticker_price["ticker"]["price"]))
        if len(calls) == 1:
            raise RuntimeError("recoverable")
        watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))
    watcher._queue_dca_payload(_payload("ETH/USDC", 2.0))

    worker = asyncio.create_task(watcher._process_dca_queue())
    await asyncio.wait_for(worker, timeout=1)

    assert calls == [1.0, 2.0]
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_crashes_on_unexpected_processing_exception_and_restart() -> (
    None
):
    watcher = Watcher()
    watcher.config = {}

    async def fake_process_ticker_data(_ticker_price: dict, _config: Any) -> None:
        raise KeyError("unexpected")

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))

    worker = asyncio.create_task(watcher._process_dca_queue())
    with pytest.raises(KeyError, match="unexpected"):
        await asyncio.wait_for(worker, timeout=1)

    # The dequeued symbol was still acked in the finally block.
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)
    assert "BTC/USDC" not in watcher._queued_dca_symbols


@pytest.mark.asyncio
async def test_dca_worker_cancellation_during_processing_acks() -> None:
    watcher = Watcher()
    watcher.config = {}
    started = asyncio.Event()

    async def fake_process_ticker_data(_ticker_price: dict, _config: Any) -> None:
        started.set()
        await asyncio.sleep(3600)

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))

    worker = asyncio.create_task(watcher._process_dca_queue())
    await asyncio.wait_for(started.wait(), timeout=1)
    worker.cancel()

    await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1)
    assert worker.done()
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)
    assert "BTC/USDC" not in watcher._queued_dca_symbols


@pytest.mark.asyncio
async def test_create_worker_task_unknown_name_returns_none() -> None:
    watcher = Watcher()
    assert watcher._create_worker_task("watcher:unknown") is None


@pytest.mark.asyncio
async def test_start_worker_tasks_creates_named_tasks_and_shutdown_cancels_them() -> (
    None
):
    watcher = Watcher()
    watcher._start_worker_tasks()

    assert [task.get_name() for task in watcher._worker_tasks] == [
        watcher.DCA_WORKER_TASK_NAME,
        watcher.OHLCV_WORKER_TASK_NAME,
    ]
    assert all(not task.done() for task in watcher._worker_tasks)
    tasks = list(watcher._worker_tasks)

    await watcher._shutdown_runtime_tasks()

    assert watcher._worker_tasks == []
    assert all(task.done() for task in tasks)


# --------------------------------------------------------------------- #
# OHLCV worker (Watcher._process_ohlcv_queue / _flush_ohlcv_buffer)
# --------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_ohlcv_worker_flushes_at_batch_size_in_order(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    watcher = Watcher()
    watcher.OHLCV_FLUSH_INTERVAL = 5.0
    watcher.OHLCV_BATCH_SIZE = 3
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set

    worker = asyncio.create_task(watcher._process_ohlcv_queue())
    for timestamp in (1_000, 2_000, 3_000):
        await watcher.ohlcv_queue.put(_candle_payload(timestamp))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert _FakeTickers.batches == [
        [_candle_payload(1_000), _candle_payload(2_000), _candle_payload(3_000)]
    ]
    assert not worker.done()

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_flushes_on_idle_timeout(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    watcher = Watcher()
    watcher.OHLCV_FLUSH_INTERVAL = 0.05
    watcher.OHLCV_BATCH_SIZE = 200
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set

    worker = asyncio.create_task(watcher._process_ohlcv_queue())
    await watcher.ohlcv_queue.put(_candle_payload(1_000))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert _FakeTickers.batches == [[_candle_payload(1_000)]]
    assert not worker.done()

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_cancel_during_pending_read_flushes_partial_batch_once(
    monkeypatch,
) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    watcher = Watcher()
    watcher.OHLCV_FLUSH_INTERVAL = 5.0
    watcher.OHLCV_BATCH_SIZE = 200

    worker = asyncio.create_task(watcher._process_ohlcv_queue())
    await watcher.ohlcv_queue.put(_candle_payload(1_000))
    # Let the worker consume the item into its local buffer.
    await asyncio.sleep(0.1)
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    assert _FakeTickers.batches == [[_candle_payload(1_000)]]


@pytest.mark.asyncio
async def test_ohlcv_flush_clears_buffer_before_write(monkeypatch) -> None:
    fake = _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    watcher = Watcher()
    buffer = [_candle_payload(1_000), _candle_payload(2_000)]
    seen_buffer_states: list[list] = []

    original_bulk_create = fake.bulk_create

    async def recording_bulk_create(cls, rows, using_db=None):
        seen_buffer_states.append(list(buffer))
        return await original_bulk_create(rows, using_db=using_db)

    monkeypatch.setattr(fake, "bulk_create", classmethod(recording_bulk_create))

    await watcher._flush_ohlcv_buffer(buffer)

    assert buffer == []
    assert seen_buffer_states == [[]]
    assert fake.batches == [[_candle_payload(1_000), _candle_payload(2_000)]]


@pytest.mark.asyncio
async def test_ohlcv_flush_empty_buffer_is_noop(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    watcher = Watcher()

    await watcher._flush_ohlcv_buffer([])

    assert _FakeTickers.batches == []
