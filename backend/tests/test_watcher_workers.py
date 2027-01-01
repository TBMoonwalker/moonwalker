import asyncio
from typing import Any

import pytest
import service.orchestration.engine as watcher_module
import service.orchestration.workers as workers_module
from service.orchestration import Watcher
from service.orchestration.workers import (
    flush_ohlcv_buffer,
    process_dca_queue,
    process_ohlcv_queue,
)
from tortoise import Tortoise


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


class _FakeDca:
    """DCA stand-in recording deliveries and delegating to a handler."""

    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        self.handler: Any = None

    async def process_ticker_data(
        self, ticker_price: dict[str, Any], config: dict[str, Any] | None
    ) -> None:
        self.calls.append((ticker_price, config))
        if self.handler is not None:
            await self.handler(ticker_price, config, len(self.calls))


def _payload(symbol: str, price: float) -> dict[str, Any]:
    return {"type": "ticker_price", "ticker": {"symbol": symbol, "price": price}}


def _dca_worker(
    *,
    queue: asyncio.Queue[str],
    pending: dict[str, dict[str, Any]],
    queued: set[str],
    dca: _FakeDca,
    holder: dict[str, Any],
    logger: _RecordingLogger | None = None,
) -> asyncio.Task:
    return asyncio.create_task(
        process_dca_queue(
            queue=queue,
            pending_payloads=pending,
            queued_symbols=queued,
            dca=dca,
            is_running=lambda: holder["running"],
            get_config=lambda: holder["config"],
            logger=logger or _RecordingLogger(),
        )
    )


@pytest.mark.asyncio
async def test_dca_worker_reads_config_at_dispatch_time() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: dict[str, dict[str, Any]] = {}
    queued: set[str] = set()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {"marker": "before"}}

    async def stop_after_first(*_args: Any) -> None:
        holder["running"] = False

    dca.handler = stop_after_first
    worker = _dca_worker(
        queue=queue, pending=pending, queued=queued, dca=dca, holder=holder
    )

    # Enqueue, then reload the config before the worker starts.
    pending["BTC/USDC"] = _payload("BTC/USDC", 1.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")
    holder["config"] = {"marker": "after"}

    await asyncio.wait_for(worker, timeout=1)

    assert dca.calls == [(_payload("BTC/USDC", 1.0), {"marker": "after"})]
    await asyncio.wait_for(queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_keeps_queue_position_and_uses_newest_payload() -> None:
    watcher = Watcher()
    watcher.config = {}
    calls: list[float] = []

    async def fake_process_ticker_data(ticker_price: dict, _config: dict) -> None:
        calls.append(float(ticker_price["ticker"]["price"]))
        if len(calls) == 2:
            watcher.status = False

    watcher.dca.process_ticker_data = fake_process_ticker_data
    watcher._queue_dca_payload(_payload("BTC/USDC", 1.0))
    watcher._queue_dca_payload(_payload("ETH/USDC", 2.0))
    # Newer BTC price: same queue position, newest payload wins.
    watcher._queue_dca_payload(_payload("BTC/USDC", 3.0))

    worker = watcher._create_worker_task(watcher.DCA_WORKER_TASK_NAME)
    assert worker is not None
    await asyncio.wait_for(worker, timeout=1)

    assert calls == [3.0, 2.0]
    await asyncio.wait_for(watcher.dca_queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_releases_symbol_before_processing() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: dict[str, dict[str, Any]] = {}
    queued: set[str] = set()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {}}
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(_ticker: dict, _config: Any, count: int) -> None:
        if count == 1:
            started.set()
            await release.wait()
        else:
            holder["running"] = False

    dca.handler = handler
    worker = _dca_worker(
        queue=queue, pending=pending, queued=queued, dca=dca, holder=holder
    )

    pending["BTC/USDC"] = _payload("BTC/USDC", 1.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")
    await asyncio.wait_for(started.wait(), timeout=1)
    # The symbol was released on dequeue, so a newer price queues again
    # while the first call is still in flight.
    assert "BTC/USDC" not in queued
    pending["BTC/USDC"] = _payload("BTC/USDC", 2.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")
    release.set()

    await asyncio.wait_for(worker, timeout=1)

    assert [call[0]["ticker"]["price"] for call in dca.calls] == [1.0, 2.0]
    await asyncio.wait_for(queue.join(), timeout=1)


@pytest.mark.asyncio
async def test_dca_worker_missing_payload_still_acks_exactly_once() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: dict[str, dict[str, Any]] = {}
    queued: set[str] = set()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {}}

    async def stop_after_first(*_args: Any) -> None:
        holder["running"] = False

    dca.handler = stop_after_first
    worker = _dca_worker(
        queue=queue, pending=pending, queued=queued, dca=dca, holder=holder
    )

    await queue.put("GHOST/USDC")
    pending["BTC/USDC"] = _payload("BTC/USDC", 1.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")

    await asyncio.wait_for(worker, timeout=1)

    assert [call[0]["ticker"]["symbol"] for call in dca.calls] == ["BTC/USDC"]
    await asyncio.wait_for(queue.join(), timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, TypeError, ValueError, OSError])
async def test_dca_worker_survives_recoverable_errors(error: type[Exception]) -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: dict[str, dict[str, Any]] = {}
    queued: set[str] = set()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {}}
    logger = _RecordingLogger()

    async def handler(_ticker: dict, _config: Any, count: int) -> None:
        if count == 1:
            raise error("recoverable")
        holder["running"] = False

    dca.handler = handler
    worker = _dca_worker(
        queue=queue,
        pending=pending,
        queued=queued,
        dca=dca,
        holder=holder,
        logger=logger,
    )
    pending["BTC/USDC"] = _payload("BTC/USDC", 1.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")
    pending["ETH/USDC"] = _payload("ETH/USDC", 2.0)
    queued.add("ETH/USDC")
    await queue.put("ETH/USDC")

    await asyncio.wait_for(worker, timeout=1)

    assert [call[0]["ticker"]["price"] for call in dca.calls] == [1.0, 2.0]
    await asyncio.wait_for(queue.join(), timeout=1)
    assert logger.errors and "Error processing DCA queue" in logger.errors[0][0]


@pytest.mark.asyncio
async def test_dca_worker_unexpected_error_propagates_and_still_acks() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: dict[str, dict[str, Any]] = {}
    queued: set[str] = set()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {}}

    async def handler(_ticker: dict, _config: Any, _count: int) -> None:
        raise KeyError("unexpected")

    dca.handler = handler
    worker = _dca_worker(
        queue=queue, pending=pending, queued=queued, dca=dca, holder=holder
    )
    pending["BTC/USDC"] = _payload("BTC/USDC", 1.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")

    with pytest.raises(KeyError, match="unexpected"):
        await asyncio.wait_for(worker, timeout=1)

    await asyncio.wait_for(queue.join(), timeout=1)
    assert "BTC/USDC" not in queued


@pytest.mark.asyncio
async def test_dca_worker_cancellation_during_processing_acks_and_releases() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    pending: dict[str, dict[str, Any]] = {}
    queued: set[str] = set()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {}}
    started = asyncio.Event()

    async def handler(_ticker: dict, _config: Any, _count: int) -> None:
        started.set()
        await asyncio.sleep(3600)

    dca.handler = handler
    worker = _dca_worker(
        queue=queue, pending=pending, queued=queued, dca=dca, holder=holder
    )
    pending["BTC/USDC"] = _payload("BTC/USDC", 1.0)
    queued.add("BTC/USDC")
    await queue.put("BTC/USDC")
    await asyncio.wait_for(started.wait(), timeout=1)
    worker.cancel()

    # The worker catches the cancellation, acks the dequeued symbol in
    # its finally block, and returns; the queued symbol stays released.
    await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1)
    assert worker.done()

    await asyncio.wait_for(queue.join(), timeout=1)
    assert "BTC/USDC" not in queued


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
    # Both workers catch cancellation and return after their cleanup,
    # so they are finished (not necessarily flagged cancelled).
    assert all(task.done() for task in tasks)


@pytest.mark.asyncio
async def test_watcher_instances_have_independent_worker_state() -> None:
    first = Watcher()
    second = Watcher()

    first._queue_dca_payload(_payload("BTC/USDC", 1.0))

    assert first.dca_queue.qsize() == 1
    assert second.dca_queue.qsize() == 0
    assert "BTC/USDC" in first._pending_dca_payloads
    assert "BTC/USDC" not in second._pending_dca_payloads


@pytest.mark.asyncio
async def test_ohlcv_overflow_drops_new_payload_with_warning(monkeypatch) -> None:
    watcher = Watcher()
    watcher.ohlcv_queue = asyncio.Queue(maxsize=1)
    warnings: list[tuple[object, ...]] = []
    monkeypatch.setattr(
        watcher_module.logging,
        "warning",
        lambda *args, **_kwargs: warnings.append(args),
    )

    watcher._queue_put(watcher.ohlcv_queue, {"symbol": "BTC/USDC"}, "ohlcv")
    watcher._queue_put(watcher.ohlcv_queue, {"symbol": "ETH/USDC"}, "ohlcv")

    assert watcher.ohlcv_queue.qsize() == 1
    assert warnings == [
        ("%s queue full; dropping event. qsize=%s workers=[%s]", "ohlcv", 1, "none")
    ]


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
    fail_once_with: Exception | None = None
    gate: asyncio.Event | None = None
    started: asyncio.Event | None = None
    on_batch: Any = None

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)

    @classmethod
    async def bulk_create(cls, rows: list[Any], using_db: Any = None) -> None:
        if cls.started is not None:
            cls.started.set()
        if cls.gate is not None:
            await cls.gate.wait()
        if cls.fail_once_with is not None:
            error, cls.fail_once_with = cls.fail_once_with, None
            raise error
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
    _FakeTickers.fail_once_with = None
    _FakeTickers.gate = None
    _FakeTickers.started = None
    _FakeTickers.on_batch = None
    monkeypatch.setattr(workers_module.model, "Tickers", _FakeTickers)
    return _FakeTickers


def _install_passthrough_retry(
    monkeypatch: pytest.MonkeyPatch, names: list[str] | None = None
) -> None:
    async def fake_retry(operation, operation_name, retries: int = 5):
        if names is not None:
            names.append(operation_name)
        return await operation()

    monkeypatch.setattr(workers_module, "run_sqlite_write_with_retry", fake_retry)


def _ohlcv_worker(
    *,
    queue: Any,
    holder: dict[str, Any],
    flush_interval: float = 1.0,
    batch_size: int = 200,
    logger: _RecordingLogger | None = None,
) -> asyncio.Task:
    return asyncio.create_task(
        process_ohlcv_queue(
            queue=queue,
            is_running=lambda: holder["running"],
            flush_interval=flush_interval,
            batch_size=batch_size,
            logger=logger or _RecordingLogger(),
        )
    )


@pytest.mark.asyncio
async def test_ohlcv_worker_flushes_at_batch_size_in_order(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set
    worker = _ohlcv_worker(queue=queue, holder=holder, flush_interval=5.0, batch_size=3)

    for timestamp in (1_000, 2_000, 3_000):
        await queue.put(_candle_payload(timestamp))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert _FakeTickers.batches == [
        [
            _candle_payload(1_000),
            _candle_payload(2_000),
            _candle_payload(3_000),
        ]
    ]
    assert not worker.done()

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_flushes_on_idle_timeout(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=0.05, batch_size=200
    )

    await queue.put(_candle_payload(1_000))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert _FakeTickers.batches == [[_candle_payload(1_000)]]
    assert not worker.done()

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_continuous_arrivals_reset_idle_wait(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=0.3, batch_size=200
    )

    await queue.put(_candle_payload(1_000))
    await asyncio.sleep(0.08)
    await queue.put(_candle_payload(2_000))
    await asyncio.sleep(0.08)
    await queue.put(_candle_payload(3_000))
    # 0.34 s since the first arrival -- past the original 0.3 s deadline,
    # so an unreset wait would already have flushed -- but only 0.18 s
    # since the last arrival, inside the reset 0.3 s wait.
    await asyncio.sleep(0.18)
    assert _FakeTickers.batches == []

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert _FakeTickers.batches == [
        [_candle_payload(1_000), _candle_payload(2_000), _candle_payload(3_000)]
    ]

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_empty_timeout_flushes_nothing(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=0.05, batch_size=200
    )

    await asyncio.sleep(0.12)

    assert _FakeTickers.batches == []
    assert not worker.done()

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)
    assert _FakeTickers.batches == []


@pytest.mark.asyncio
async def test_ohlcv_flush_clears_buffer_before_write(monkeypatch) -> None:
    fake = _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    buffer = [_candle_payload(1_000), _candle_payload(2_000)]
    seen_buffer_states: list[list] = []

    original_bulk_create = fake.bulk_create

    async def recording_bulk_create(cls, rows, using_db=None):
        seen_buffer_states.append(list(buffer))
        return await original_bulk_create(rows, using_db=using_db)

    monkeypatch.setattr(fake, "bulk_create", classmethod(recording_bulk_create))

    await flush_ohlcv_buffer(buffer, logger=_RecordingLogger())

    assert buffer == []
    assert seen_buffer_states == [[]]
    assert fake.batches == [[_candle_payload(1_000), _candle_payload(2_000)]]


@pytest.mark.asyncio
async def test_ohlcv_flush_empty_buffer_is_noop(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    await flush_ohlcv_buffer([], logger=_RecordingLogger())
    assert _FakeTickers.batches == []


@pytest.mark.asyncio
async def test_ohlcv_flush_uses_retry_helper_with_row_count(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    names: list[str] = []
    _install_passthrough_retry(monkeypatch, names)

    await flush_ohlcv_buffer(
        [_candle_payload(1_000), _candle_payload(2_000)], logger=_RecordingLogger()
    )

    assert names == ["bulk write OHLCV batch (2 rows)"]


@pytest.mark.asyncio
async def test_ohlcv_worker_survives_retry_then_writes_once(monkeypatch) -> None:
    fake = _install_fake_tickers(monkeypatch)
    # The first write attempt fails with a lock error; the retry helper
    # retries the operation internally and the second attempt succeeds.
    fake.fail_once_with = RuntimeError("database is locked")
    attempts = {"count": 0}

    async def retrying(operation, _operation_name, retries: int = 5):
        for attempt in range(retries + 1):
            attempts["count"] += 1
            try:
                return await operation()
            except RuntimeError:
                if attempt == retries:
                    raise
        raise AssertionError("unreachable")

    monkeypatch.setattr(workers_module, "run_sqlite_write_with_retry", retrying)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=0.05, batch_size=1
    )

    await queue.put(_candle_payload(1_000))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert attempts["count"] == 2
    assert _FakeTickers.batches == [[_candle_payload(1_000)]]

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_handled_write_failure_continues_without_replay(
    monkeypatch,
) -> None:
    fake = _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    fake.fail_once_with = RuntimeError("disk full")
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    logger = _RecordingLogger()
    flushed = asyncio.Event()
    fake.on_batch = flushed.set
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=0.05, batch_size=1, logger=logger
    )

    await queue.put(_candle_payload(1_000))
    await queue.put(_candle_payload(2_000))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    # The failed first batch is not replayed; only the second is written.
    assert fake.batches == [[_candle_payload(2_000)]]
    assert logger.errors and "Error writing OHLCV batch" in logger.errors[0][0]

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_restart_after_unexpected_failure(monkeypatch) -> None:
    fake = _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    fake.fail_once_with = KeyError("unexpected")
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    first = _ohlcv_worker(queue=queue, holder=holder, flush_interval=0.05, batch_size=1)
    await queue.put(_candle_payload(1_000))
    await queue.put(_candle_payload(2_000))

    with pytest.raises(KeyError, match="unexpected"):
        await asyncio.wait_for(first, timeout=1)

    replacement = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=0.05, batch_size=1
    )
    await asyncio.sleep(0.1)
    assert fake.batches == [[_candle_payload(2_000)]]

    replacement.cancel()
    await asyncio.gather(replacement, return_exceptions=True)


@pytest.mark.asyncio
async def test_ohlcv_worker_cancel_during_pending_read_flushes_partial_batch_once(
    monkeypatch,
) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=5.0, batch_size=10
    )

    await queue.put(_candle_payload(1_000))
    await queue.put(_candle_payload(2_000))
    await asyncio.sleep(0.05)  # Let the worker accumulate both rows.
    worker.cancel()

    # The worker catches the cancellation and returns after the final
    # flush, so the partial batch is written exactly once.
    await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1)
    assert worker.done()

    assert _FakeTickers.batches == [[_candle_payload(1_000), _candle_payload(2_000)]]


@pytest.mark.asyncio
async def test_ohlcv_worker_cancel_during_write_does_not_replay(monkeypatch) -> None:
    fake = _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    gate = asyncio.Event()
    started = asyncio.Event()
    fake.gate = gate
    fake.started = started
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    worker = _ohlcv_worker(queue=queue, holder=holder, flush_interval=5.0, batch_size=1)

    await queue.put(_candle_payload(1_000))
    await asyncio.wait_for(started.wait(), timeout=1)
    worker.cancel()

    # The worker catches the cancellation during the write and returns
    # without a final flush: the buffer was cleared before the write, so
    # the interrupted batch is not replayed.
    await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), timeout=1)
    assert worker.done()

    assert fake.batches == []


@pytest.mark.asyncio
async def test_ohlcv_worker_persists_rows_through_real_retry_and_db(tmp_path) -> None:
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    try:
        await Tortoise.generate_schemas()
        import model

        queue: asyncio.Queue[Any] = asyncio.Queue()
        holder: dict[str, Any] = {"running": True}
        worker = _ohlcv_worker(
            queue=queue, holder=holder, flush_interval=0.05, batch_size=2
        )
        await queue.put({**_candle_payload(1_000), "timestamp": "1000"})
        await queue.put({**_candle_payload(2_000), "timestamp": "2000"})
        # Flush on batch size; poll the persisted rows instead of sleeping
        # a fixed interval for the write to land.
        deadline = asyncio.get_running_loop().time() + 2
        while await model.Tickers.all().count() < 2:
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(0.01)

        assert await model.Tickers.all().order_by("id").values_list(
            "timestamp", "symbol", "close"
        ) == [("1000", "BTC/USDC", 11.0), ("2000", "BTC/USDC", 11.0)]

        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    finally:
        await Tortoise.close_connections()


# Value: protects=engine OHLCV wiring in ``_create_worker_task`` (queue,
#     flush_interval, batch_size, logger); fails_when=the factory passes
#     the wrong queue, swaps interval/batch size, or hard-codes values
#     instead of reading ``self.OHLCV_FLUSH_INTERVAL`` /
#     ``self.OHLCV_BATCH_SIZE``; why_new=no existing test drives the
#     OHLCV worker through ``_create_worker_task`` -- only task
#     names/shutdown are asserted; seam=none (real Watcher factory,
#     faked Tickers); no_claim=real-DB persistence (covered by
#     test_ohlcv_worker_persists_rows_through_real_retry_and_db).
@pytest.mark.asyncio
async def test_create_worker_task_wires_ohlcv_queue_interval_and_batch_size(
    monkeypatch,
) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    watcher = Watcher()
    watcher.OHLCV_FLUSH_INTERVAL = 0.05
    watcher.OHLCV_BATCH_SIZE = 2
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set

    worker = watcher._create_worker_task(watcher.OHLCV_WORKER_TASK_NAME)
    assert worker is not None
    assert worker.get_name() == watcher.OHLCV_WORKER_TASK_NAME

    await watcher.ohlcv_queue.put(_candle_payload(1_000))
    await watcher.ohlcv_queue.put(_candle_payload(2_000))

    # Batch-size flush is prompt; an idle-timeout-only flush (e.g. a
    # hard-coded 200-row batch) cannot land before the 0.05 s idle
    # timeout, so this 0.04 s window only passes with batch size 2 wired.
    await asyncio.wait_for(flushed.wait(), timeout=0.04)
    assert _FakeTickers.batches == [[_candle_payload(1_000), _candle_payload(2_000)]]

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


# Value: protects=DCA worker's ``symbol is None`` guard in the finally
#     block (no ``task_done()`` when cancellation hits ``queue.get()``);
#     fails_when=``task_done()`` runs unconditionally, raising ValueError
#     on an empty queue and masking the cancellation; why_new=
#     cancellation is only tested during ``process_ticker_data`` (symbol
#     already dequeued) and via shutdown, which asserts only ``done()``;
#     seam=none; no_claim=supervision restart (covered by
#     test_dca_worker_crashes_on_unexpected_processing_exception_and_restarts).
@pytest.mark.asyncio
async def test_dca_worker_cancellation_during_get_does_not_ack() -> None:
    queue: asyncio.Queue[str] = asyncio.Queue()
    dca = _FakeDca()
    holder: dict[str, Any] = {"running": True, "config": {}}
    worker = _dca_worker(queue=queue, pending={}, queued=set(), dca=dca, holder=holder)

    await asyncio.sleep(0.05)  # Let the worker block on queue.get().
    worker.cancel()

    results = await asyncio.wait_for(
        asyncio.gather(worker, return_exceptions=True), timeout=1
    )
    # results == [None] is the no-ack proof: an unconditional
    # task_done() on this empty queue would raise ValueError from the
    # finally block and surface here instead of a clean return.
    assert results == [None]
    assert worker.done()
    assert dca.calls == []


# Value: protects=``process_ohlcv_queue``'s recoverable-error handler
#     ("Error processing OHLCV queue", with exc_info) keeping the writer
#     alive when ``queue.get()`` fails; fails_when=the loop handler is
#     removed or narrowed, so a transient queue error crashes the worker
#     instead of logging and continuing; why_new=write failures are only
#     tested through ``flush_ohlcv_buffer``'s own handler, never the
#     loop's; seam=none (flaky queue raising once, then delegating);
#     no_claim=flush-write errors (covered by
#     test_ohlcv_worker_handled_write_failure_continues_without_replay).
@pytest.mark.asyncio
async def test_ohlcv_worker_survives_recoverable_queue_get_error(monkeypatch) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)

    class _FlakyQueue:
        def __init__(self, inner: asyncio.Queue[Any]) -> None:
            self._inner = inner
            self._failures = 1

        async def get(self) -> Any:
            if self._failures:
                self._failures -= 1
                raise RuntimeError("queue boom")
            return await self._inner.get()

    inner: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    logger = _RecordingLogger()
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set
    worker = _ohlcv_worker(
        queue=_FlakyQueue(inner),
        holder=holder,
        flush_interval=0.05,
        batch_size=200,
        logger=logger,
    )

    await inner.put(_candle_payload(1_000))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    assert _FakeTickers.batches == [[_candle_payload(1_000)]]
    assert logger.errors and "Error processing OHLCV queue" in logger.errors[0][0]
    assert logger.errors[0][2].get("exc_info") is True

    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)


# Value: protects=``flush_ohlcv_buffer``'s TypeError/ValueError branch
#     (log with exc_info, clear buffer, do not propagate); fails_when=
#     the flush handler is narrowed to RuntimeError only, so a malformed
#     payload / bad row type crashes the worker; why_new=only RuntimeError
#     write failures are exercised, through the worker rather than the
#     flush directly; seam=none; no_claim=row-construction TypeError from
#     the real ``model.Tickers`` (covered indirectly by the real-DB test).
@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TypeError, ValueError])
async def test_ohlcv_flush_logs_type_and_value_errors_and_clears(
    monkeypatch, error: type[Exception]
) -> None:
    fake = _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    fake.fail_with = error("bad batch")
    logger = _RecordingLogger()
    buffer = [_candle_payload(1_000), _candle_payload(2_000)]

    await flush_ohlcv_buffer(buffer, logger=logger)

    assert buffer == []
    assert fake.batches == []
    assert logger.errors and "Error writing OHLCV batch" in logger.errors[0][0]
    assert logger.errors[0][2].get("exc_info") is True


# Value: protects=natural OHLCV exit on ``is_running()`` becoming False:
#     the partial batch is flushed exactly once after the loop, without
#     cancellation; fails_when=the post-loop flush is removed or the
#     while condition is ignored, so a graceful stop drops (or stalls on)
#     the accumulated batch; why_new=final-flush coverage uses only
#     cancellation; seam=none; no_claim=cancellation during a write
#     (covered by test_ohlcv_worker_cancel_during_write_does_not_replay).
@pytest.mark.asyncio
async def test_ohlcv_worker_natural_stop_flushes_partial_batch_once(
    monkeypatch,
) -> None:
    _install_fake_tickers(monkeypatch)
    _install_passthrough_retry(monkeypatch)
    queue: asyncio.Queue[Any] = asyncio.Queue()
    holder: dict[str, Any] = {"running": True}
    flushed = asyncio.Event()
    _FakeTickers.on_batch = flushed.set
    worker = _ohlcv_worker(
        queue=queue, holder=holder, flush_interval=5.0, batch_size=10
    )

    await queue.put(_candle_payload(1_000))
    await asyncio.sleep(0.05)  # Let the worker accumulate the first row.
    holder["running"] = False
    await queue.put(_candle_payload(2_000))

    await asyncio.wait_for(flushed.wait(), timeout=1)
    await asyncio.wait_for(worker, timeout=1)
    assert worker.done()
    assert _FakeTickers.batches == [[_candle_payload(1_000), _candle_payload(2_000)]]
