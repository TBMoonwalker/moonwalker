import asyncio
import time
import types

import pytest
import service.orchestration.engine as watcher_module
from service.orchestration import Watcher
from service.orchestration.stream_health import StreamHealth


class _Logger:
    def __init__(self) -> None:
        self.warn: list[tuple[object, ...]] = []

    def warning(self, message: str, *args: object) -> None:
        self.warn.append((message, *args))

    def error(self, message: str, *args: object, **kwargs: object) -> None:
        self.warn.append((message, *args))

    def info(self, message: str, *args: object) -> None:
        return None


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeTask:
    def __init__(self, *, done: bool = False) -> None:
        self._done = done

    def done(self) -> bool:
        return self._done


def _count_notifications(watcher: Watcher) -> list[bool]:
    calls: list[bool] = []

    def notify() -> None:
        calls.append(True)

    watcher.runtime_state.notify_symbol_update = notify  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[method-assign]
    return calls


async def _hung() -> None:
    await asyncio.sleep(10_000)


# --------------------------------------------------------------------------- #
# StreamHealth unit tests (controlled clock)                                   #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("timeframe", "expected"),
    [
        ("1m", 1800.0),
        ("5m", 1800.0),
        ("1h", 3600.0),
        ("2h", 7200.0),
        ("1d", 86_400.0),
        ("1w", 7 * 86_400.0),
    ],
)
def test_stream_health_stale_timeout_uses_timeframe_floored_at_silence_timeout(
    timeframe: str, expected: float
) -> None:
    health = StreamHealth(clock=_FakeClock())
    assert health.stale_timeout(timeframe=timeframe, silence_timeout=1800.0) == expected


def test_stream_health_threshold_equality_is_not_stale() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("BTC/USDC")

    # Age exactly at the threshold (the 1800s floor for 1m) is not stale.
    assert (
        health.find_stalled_symbol(
            {"BTC/USDC": _FakeTask()}, timeframe="1m", silence_timeout=1800.0
        )
        is None
    )

    clock.advance(1800.0)
    assert (
        health.find_stalled_symbol(
            {"BTC/USDC": _FakeTask()}, timeframe="1m", silence_timeout=1800.0
        )
        is None
    )

    clock.advance(0.001)
    stalled = health.find_stalled_symbol(
        {"BTC/USDC": _FakeTask()}, timeframe="1m", silence_timeout=1800.0
    )
    assert stalled is not None
    assert stalled.symbol == "BTC/USDC"
    assert stalled.threshold_seconds == 1800.0
    assert stalled.silence_seconds > 1800.0


def test_stream_health_daily_threshold_equality_is_not_stale() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("BTC/USDC")
    clock.advance(86_400.0)
    assert (
        health.find_stalled_symbol(
            {"BTC/USDC": _FakeTask()}, timeframe="1d", silence_timeout=1800.0
        )
        is None
    )
    clock.advance(0.001)
    assert (
        health.find_stalled_symbol(
            {"BTC/USDC": _FakeTask()}, timeframe="1d", silence_timeout=1800.0
        )
        is not None
    )


def test_stream_health_first_stale_symbol_wins_and_task_map_is_untouched() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("ETH/USDC")
    health.record_symbol_activity("BTC/USDC")
    clock.advance(5000.0)
    health.record_symbol_activity("BTC/USDC")  # BTC fresh, ETH stale.

    tasks = {"ETH/USDC": _FakeTask(), "BTC/USDC": _FakeTask()}
    stalled = health.find_stalled_symbol(tasks, timeframe="1m", silence_timeout=1800.0)

    assert stalled is not None and stalled.symbol == "ETH/USDC"
    assert list(tasks) == ["ETH/USDC", "BTC/USDC"]
    assert all(not task.done() for task in tasks.values())


def test_stream_health_finds_stale_symbol_after_fresh_one() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("BTC/USDC")
    health.record_symbol_activity("ETH/USDC")
    clock.advance(5000.0)
    health.record_symbol_activity("BTC/USDC")

    stalled = health.find_stalled_symbol(
        {"BTC/USDC": _FakeTask(), "ETH/USDC": _FakeTask()},
        timeframe="1m",
        silence_timeout=1800.0,
    )
    assert stalled is not None and stalled.symbol == "ETH/USDC"


def test_stream_health_skips_missing_stamps_and_done_tasks() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("X/USDC")
    clock.advance(5000.0)
    # X/USDC is stale but done; Y/USDC is live with no stamp yet.
    assert (
        health.find_stalled_symbol(
            {"X/USDC": _FakeTask(done=True), "Y/USDC": _FakeTask()},
            timeframe="1m",
            silence_timeout=1800.0,
        )
        is None
    )


def test_stream_health_record_methods_use_clock_and_explicit_now() -> None:
    clock = _FakeClock(42.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("BTC/USDC")
    health.record_stream_event()
    assert health.last_seen_at("BTC/USDC") == 42.0
    assert health.last_stream_event_at == 42.0
    assert health.silence_seconds() == 0.0

    health.record_symbol_activity("BTC/USDC", now=7.0)
    health.record_stream_event(now=3.0)
    assert health.last_seen_at("BTC/USDC") == 7.0
    assert health.last_stream_event_at == 3.0
    assert health.silence_seconds(now=13.0) == 10.0
    clock.advance(10.0)
    assert health.silence_seconds() == 49.0


def test_stream_health_reconcile_prunes_seeds_and_retains() -> None:
    clock = _FakeClock(55.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("AAA/USDC", now=1.0)
    health.record_symbol_activity("BBB/USDC", now=2.0)

    health.reconcile(["BBB/USDC", "CCC/USDC"], now=99.0)
    assert health.last_seen_at("AAA/USDC") is None
    assert health.last_seen_at("BBB/USDC") == 2.0
    assert health.last_seen_at("CCC/USDC") == 99.0

    health.reconcile(["DDD/USDC"])
    assert health.last_seen_at("DDD/USDC") == 55.0


def test_stream_health_clear_and_instance_isolation() -> None:
    first = StreamHealth(clock=_FakeClock(1.0))
    second = StreamHealth(clock=_FakeClock(2.0))
    first.record_symbol_activity("BTC/USDC")
    assert second.last_seen_at("BTC/USDC") is None

    first.clear_symbol_heartbeats()
    assert first.symbol_heartbeats() == {}
    assert second.last_seen_at("BTC/USDC") is None


# --------------------------------------------------------------------------- #
# Watcher watchdog integration                                                 #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stream_watchdog_requests_reclaim_when_stream_silent(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance", "market": "spot"}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    notifications = _count_notifications(watcher)

    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.05

    watcher.symbol_tasks = {
        "BTC/USDC": asyncio.create_task(_hung()),
        "ETH/USDC": asyncio.create_task(_hung()),
    }
    watcher.status = True
    watcher._reclaim_stream_requested = False

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    try:
        await asyncio.sleep(0.2)
        assert watcher._reclaim_stream_requested is True
        assert any("Watcher stream silent" in str(entry[0]) for entry in logger.warn)
        assert notifications
    finally:
        watcher.status = False
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        for task in watcher.symbol_tasks.values():
            task.cancel()
        await asyncio.gather(*watcher.symbol_tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_watchdog_ignores_healthy_stream(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    monkeypatch.setattr(watcher_module, "logging", _Logger())

    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.10

    watcher.symbol_tasks = {"BTC/USDC": asyncio.create_task(_hung())}
    watcher.status = True
    watcher._reclaim_stream_requested = False

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    try:
        for _ in range(6):
            await asyncio.sleep(0.02)
            watcher._stream_health.record_stream_event()
        assert watcher._reclaim_stream_requested is False
    finally:
        watcher.status = False
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        watcher.symbol_tasks["BTC/USDC"].cancel()
        await asyncio.gather(watcher.symbol_tasks["BTC/USDC"], return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_watchdog_both_checks_fire_in_one_tick(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    notifications = _count_notifications(watcher)
    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.05

    watcher.symbol_tasks = {
        "BTC/USDC": asyncio.create_task(_hung()),
        "ETH/USDC": asyncio.create_task(_hung()),
    }
    now = time.monotonic()
    watcher._stream_health.record_symbol_activity("BTC/USDC", now=now - 100.0)
    watcher._stream_health.record_symbol_activity("ETH/USDC", now=now)
    watcher._stream_health.record_stream_event(now=now - 100.0)
    watcher.status = True
    watcher._reclaim_stream_requested = False

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    try:
        await asyncio.sleep(0.1)
        assert watcher._reclaim_stream_requested is True
        # Per-symbol warning first, collective warning second, then the
        # pending flag suppresses further ticks.
        assert len(logger.warn) == 2
        assert logger.warn[0][1] == "BTC/USDC"
        assert logger.warn[0][0].startswith("Watcher stream for %s silent")
        assert logger.warn[1][0].startswith("Watcher stream silent for")
        assert len(notifications) == 2
    finally:
        watcher.status = False
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        for task in watcher.symbol_tasks.values():
            task.cancel()
        await asyncio.gather(*watcher.symbol_tasks.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_watchdog_pending_request_skips_tick(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    notifications = _count_notifications(watcher)
    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.05

    watcher.symbol_tasks = {"BTC/USDC": asyncio.create_task(_hung())}
    now = time.monotonic()
    watcher._stream_health.record_symbol_activity("BTC/USDC", now=now - 100.0)
    watcher._stream_health.record_stream_event(now=now - 100.0)
    watcher.status = True
    watcher._reclaim_stream_requested = True

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    try:
        await asyncio.sleep(0.05)
        assert watcher._reclaim_stream_requested is True
        assert logger.warn == []
        assert notifications == []
    finally:
        watcher.status = False
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        watcher.symbol_tasks["BTC/USDC"].cancel()
        await asyncio.gather(watcher.symbol_tasks["BTC/USDC"], return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_watchdog_no_tasks_skips_tick(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    notifications = _count_notifications(watcher)
    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.05
    watcher.symbol_tasks = {}
    watcher._stream_health.record_stream_event(now=time.monotonic() - 100.0)
    watcher.status = True
    watcher._reclaim_stream_requested = False

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    try:
        await asyncio.sleep(0.05)
        assert watcher._reclaim_stream_requested is False
        assert logger.warn == []
        assert notifications == []
    finally:
        watcher.status = False
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_watchdog_cancellation_during_sleep(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 3600.0
    watcher.symbol_tasks = {"BTC/USDC": asyncio.create_task(_hung())}
    watcher.status = True
    watcher._reclaim_stream_requested = False

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    await asyncio.sleep(0.01)
    watchdog.cancel()
    await asyncio.gather(watchdog, return_exceptions=True)

    assert watchdog.done()
    assert watcher._reclaim_stream_requested is False
    assert logger.warn == []
    watcher.symbol_tasks["BTC/USDC"].cancel()
    await asyncio.gather(watcher.symbol_tasks["BTC/USDC"], return_exceptions=True)


# --------------------------------------------------------------------------- #
# Recovery: drain, reclaim ordering and failure handling                       #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_reclaim_resets_stale_symbol_heartbeats(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {}
    watcher.runtime_state.ticker_symbols = ["BARD/USDC"]
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher._stream_health.record_symbol_activity(
        "BARD/USDC", now=time.monotonic() - 20000
    )

    async def reload_client(_config: dict) -> None:
        return None

    async def watch_symbol(_symbol: str) -> None:
        await asyncio.Event().wait()

    watcher._reload_exchange_client = reload_client  # type: ignore[assignment]
    watcher.watch_symbol_with_reconnect = watch_symbol  # type: ignore[assignment]
    try:
        await watcher._reclaim_stalled_stream()
        assert (
            watcher._stream_health.find_stalled_symbol(
                watcher.symbol_tasks,
                timeframe=watcher.runtime_state.timeframe,
                silence_timeout=watcher.STREAM_SILENCE_TIMEOUT_SECONDS,
            )
            is None
        )
        assert watcher._stream_health.last_seen_at("BARD/USDC") is not None
    finally:
        await watcher._cancel_symbol_tasks()


@pytest.mark.asyncio
async def test_reclaim_stalled_stream_order(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    events: list[str] = []
    hung_task = asyncio.create_task(_hung())
    watcher.symbol_tasks = {"BTC/USDC": hung_task}
    old_stamp = time.monotonic() - 100.0
    watcher._stream_health.record_symbol_activity("BTC/USDC", now=old_stamp)
    watcher._stream_health.record_stream_event(now=old_stamp)

    async def fake_reload(_config: dict) -> None:
        events.append("reload")

    async def fake_sync() -> None:
        events.append("sync")

    # Record the health side effects by wrapping the public methods.
    original_clear = watcher._stream_health.clear_symbol_heartbeats
    original_record = watcher._stream_health.record_stream_event

    def clear_wrapper() -> None:
        events.append("clear")
        original_clear()

    def record_wrapper() -> None:
        events.append("reset")
        original_record()

    watcher._stream_health.clear_symbol_heartbeats = clear_wrapper  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[method-assign]
    watcher._stream_health.record_stream_event = record_wrapper  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[method-assign]
    watcher._reload_exchange_client = fake_reload  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    watcher._Watcher__sync_symbol_tasks = fake_sync  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]

    original_cancel = watcher._cancel_symbol_tasks

    async def recording_cancel() -> None:
        events.append("cancel")
        await original_cancel()

    watcher._cancel_symbol_tasks = recording_cancel  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]

    try:
        await watcher._reclaim_stalled_stream()
    finally:
        hung_task.cancel()
        await asyncio.gather(hung_task, return_exceptions=True)

    assert events == ["reload", "cancel", "clear", "sync", "reset"]
    assert hung_task.cancelled()
    assert watcher._stream_health.last_seen_at("BTC/USDC") is None
    assert watcher._stream_health.last_stream_event_at > old_stamp


@pytest.mark.asyncio
async def test_drain_reclaim_rebuilds_client_and_respawns(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {"exchange": "binance", "market": "spot", "dry_run": True}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.status = True

    rebuilt: list[str] = []

    async def fake_reload(_config: dict) -> None:
        rebuilt.append("reload")
        watcher.exchange = None

    async def fake_cancel() -> None:
        watcher.symbol_tasks = {}

    async def fake_sync() -> None:
        watcher.symbol_tasks = {}

    watcher._reload_exchange_client = fake_reload  # type: ignore[assignment]
    watcher._cancel_symbol_tasks = fake_cancel  # type: ignore[assignment]
    watcher._Watcher__sync_symbol_tasks = fake_sync  # type: ignore[assignment]

    watcher._reclaim_stream_requested = True
    await watcher._drain_reclaim_request()

    assert watcher._reclaim_stream_requested is False
    assert "reload" in rebuilt
    assert watcher.symbol_tasks == {}


@pytest.mark.asyncio
async def test_drain_reclaim_is_noop_without_pending_request(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.status = True

    called: list[str] = []

    async def fake_reload(_config: dict) -> None:
        called.append("reload")

    async def fake_cancel() -> None:
        watcher.symbol_tasks.clear()

    async def fake_sync() -> None:
        watcher.symbol_tasks = {}

    watcher._reload_exchange_client = fake_reload  # type: ignore[assignment]
    watcher._cancel_symbol_tasks = fake_cancel  # type: ignore[assignment]
    watcher._Watcher__sync_symbol_tasks = fake_sync  # type: ignore[assignment]

    watcher._reclaim_stream_requested = False
    await watcher._drain_reclaim_request()

    assert "reload" not in called
    assert watcher._reclaim_stream_requested is False


@pytest.mark.asyncio
async def test_reclaim_failure_does_not_propagate(monkeypatch) -> None:
    """F1 regression: a failing reclaim must be absorbed, not crash the loop.

    The reclaim runs inside the main loop, so an exchange-client rebuild that
    raises (misconfigured exchange name or a ccxt-pro error) must not
    propagate and kill the ticker-watcher task it exists to keep alive.
    """
    watcher = Watcher()
    watcher.config = {}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.status = True

    async def failing_reclaim() -> None:
        raise AttributeError("exchange not configured")

    watcher._reclaim_stalled_stream = failing_reclaim  # type: ignore[assignment]
    watcher._reclaim_stream_requested = True

    try:
        await watcher._drain_reclaim_request()
        propagated = False
    except AttributeError:
        propagated = True

    assert propagated is False
    assert watcher._reclaim_stream_requested is False


@pytest.mark.asyncio
async def test_drain_failed_reload_leaves_symbol_tasks_untouched(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    watcher.status = True
    hung_task = asyncio.create_task(_hung())
    watcher.symbol_tasks = {"BTC/USDC": hung_task}

    async def failing_reload(_config: dict) -> None:
        raise AttributeError("exchange not configured")

    watcher._reload_exchange_client = failing_reload  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]
    watcher._reclaim_stream_requested = True

    await watcher._drain_reclaim_request()

    assert watcher._reclaim_stream_requested is False
    assert not hung_task.done()
    assert watcher.symbol_tasks == {"BTC/USDC": hung_task}
    assert any(
        "Failed to reclaim stalled watcher stream" in str(e[0]) for e in logger.warn
    )
    hung_task.cancel()
    await asyncio.gather(hung_task, return_exceptions=True)


# --------------------------------------------------------------------------- #
# Per-symbol detection, thresholds and reconciliation through StreamHealth     #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stream_health_detects_one_hung_symbol_while_others_active(
    monkeypatch,
) -> None:
    """F3: a single hung feed must be caught even while others keep trading."""
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.5

    hung_task = asyncio.create_task(_hung())
    alive_task = asyncio.create_task(_hung())
    watcher.symbol_tasks = {"ETH/USDC": hung_task, "BTC/USDC": alive_task}
    now = time.monotonic()
    watcher._stream_health.record_symbol_activity("ETH/USDC", now=now - 100.0)
    watcher._stream_health.record_symbol_activity("BTC/USDC", now=now)
    watcher._reclaim_stream_requested = False

    stalled = watcher._stream_health.find_stalled_symbol(
        watcher.symbol_tasks,
        timeframe=watcher.runtime_state.timeframe,
        silence_timeout=watcher.STREAM_SILENCE_TIMEOUT_SECONDS,
    )

    # Detection returns evidence only; the watchdog turns it into a request.
    assert stalled is not None and stalled.symbol == "ETH/USDC"
    assert watcher._reclaim_stream_requested is False
    assert list(watcher.symbol_tasks) == ["ETH/USDC", "BTC/USDC"]

    for task in (hung_task, alive_task):
        task.cancel()
    await asyncio.gather(hung_task, alive_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stream_health_ignores_done_tasks(monkeypatch) -> None:
    """A crashed task is left to the symbol-sync loop, not the heartbeat scan."""
    watcher = Watcher()
    watcher.config = {}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.5

    async def done_task() -> None:
        return None

    finished = asyncio.create_task(done_task())
    await asyncio.sleep(0.01)
    assert finished.done()

    watcher.symbol_tasks = {"X/USDC": finished}
    watcher._stream_health.record_symbol_activity("X/USDC", now=time.monotonic() - 1.0)

    assert (
        watcher._stream_health.find_stalled_symbol(
            watcher.symbol_tasks,
            timeframe=watcher.runtime_state.timeframe,
            silence_timeout=watcher.STREAM_SILENCE_TIMEOUT_SECONDS,
        )
        is None
    )
    await finished


@pytest.mark.asyncio
async def test_stream_health_ignores_fresh_heartbeat(monkeypatch) -> None:
    """A live symbol with a recent read is not stalled even when the window elapses."""
    watcher = Watcher()
    watcher.config = {}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.5

    task = asyncio.create_task(_hung())
    watcher.symbol_tasks = {"BTC/USDC": task}
    watcher._stream_health.record_symbol_activity("BTC/USDC")

    assert (
        watcher._stream_health.find_stalled_symbol(
            watcher.symbol_tasks,
            timeframe=watcher.runtime_state.timeframe,
            silence_timeout=watcher.STREAM_SILENCE_TIMEOUT_SECONDS,
        )
        is None
    )
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("timeframe", "expected"),
    [("1d", 86_400.0), ("1m", 1800.0), ("1w", 7 * 86_400.0)],
)
def test_stream_health_stale_timeout_scales_with_timeframe(
    timeframe: str, expected: float
) -> None:
    health = StreamHealth()
    assert health.stale_timeout(timeframe=timeframe, silence_timeout=1800.0) == expected


@pytest.mark.asyncio
async def test_stream_health_reconcile_prunes_dropped_and_seeds_new(
    monkeypatch,
) -> None:
    """Heartbeats track the live symbol set: drop removed, seed freshly added."""
    watcher = Watcher()
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher._stream_health.record_symbol_activity("AAA/USDC", now=1.0)
    task = asyncio.create_task(_hung())
    watcher.symbol_tasks = {"BBB/USDC": task}

    watcher._stream_health.reconcile(watcher.symbol_tasks)

    assert watcher._stream_health.last_seen_at("AAA/USDC") is None
    assert watcher._stream_health.last_seen_at("BBB/USDC") is not None

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_watch_symbol_ohlcv_stamps_heartbeat(monkeypatch) -> None:
    """A successful watch_ohlcv read (data or not) refreshes that symbol's heartbeat."""
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.runtime_state.exchange_watcher_ohlcv = True
    watcher.runtime_state.timeframe = "1m"

    async def fake_watch_ohlcv(_symbol, _timeframe):
        return [[1, 1, 1, 1, 1.0, 1]]

    watcher.exchange = type("E", (), {"watch_ohlcv": fake_watch_ohlcv})

    await watcher.watch_symbol("BTC/USDC")

    assert watcher._stream_health.last_seen_at("BTC/USDC") is not None


@pytest.mark.asyncio
async def test_watch_symbol_trades_stamps_heartbeat_even_when_empty(
    monkeypatch,
) -> None:
    """A quiet-but-alive trades feed still refreshes its heartbeat on an empty read."""
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    watcher.runtime_state.exchange_watcher_ohlcv = False

    async def fake_watch_trades(_symbol):
        return []

    watcher.exchange = type("E", (), {"watch_trades": fake_watch_trades})

    await watcher.watch_symbol("ETH/USDC")

    assert watcher._stream_health.last_seen_at("ETH/USDC") is not None


@pytest.mark.asyncio
async def test_process_events_stamps_collective_activity_and_queues(
    monkeypatch,
) -> None:
    watcher = Watcher()
    watcher.config = {}
    monkeypatch.setattr(watcher_module, "logging", _Logger())
    old_stamp = time.monotonic() - 100.0
    watcher._stream_health.record_stream_event(now=old_stamp)

    await watcher.event_queue.put(
        {"symbol": "BTC/USDC", "price": 1.0, "ohlcv": [[1, 1, 1, 1, 1.0, 1]]}
    )
    consumer = asyncio.create_task(watcher.process_events())
    try:
        for _ in range(20):
            await asyncio.sleep(0.01)
            if watcher.dca_queue.qsize():
                break
        assert watcher.dca_queue.qsize() == 1
        assert watcher._stream_health.last_stream_event_at > old_stamp
        assert watcher.runtime_state.get_live_candle("BTC/USDC") == [
            1,
            1,
            1,
            1,
            1.0,
            1,
        ]
    finally:
        watcher.status = False
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)


# --------------------------------------------------------------------------- #
# End-to-end: real watchdog + main-loop drain with a fake exchange             #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_watch_tickers_drains_reclaim_after_watchdog_fires(monkeypatch) -> None:
    watcher = Watcher()
    watcher.config = {}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    watcher.REFRESH_TIMEOUT = 0.01
    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.05

    events: list[str] = []
    created_tasks: list[asyncio.Task] = []
    old_stamp = time.monotonic() - 100.0
    watcher._stream_health.record_symbol_activity("BTC/USDC", now=old_stamp)
    watcher._stream_health.record_stream_event(now=old_stamp)

    async def fake_await_warmup(self) -> None:
        return None

    async def fake_refresh(
        self, *, signal_symbols=None, notify: bool = True
    ) -> list[str]:
        return []

    async def fake_sync(self) -> None:
        events.append("sync")
        if "BTC/USDC" not in watcher.symbol_tasks:
            task = asyncio.create_task(_hung(), name="watch:BTC/USDC")
            created_tasks.append(task)
            watcher.symbol_tasks["BTC/USDC"] = task

    async def fake_process_events(self) -> None:
        await asyncio.sleep(3600)

    def fake_create_worker_task(self, task_name: str):
        return asyncio.create_task(asyncio.sleep(3600), name=task_name)

    async def fake_reload(_config: dict) -> None:
        events.append("reload")
        watcher.exchange = None

    watcher._history_warmup.await_btc_warmup_if_needed = types.MethodType(
        fake_await_warmup, watcher._history_warmup
    )
    watcher._history_warmup.await_strategy_history_warmup_if_needed = types.MethodType(
        fake_await_warmup, watcher._history_warmup
    )
    watcher._symbol_targets.refresh_from_trades = types.MethodType(
        fake_refresh, watcher._symbol_targets
    )
    watcher._Watcher__sync_symbol_tasks = types.MethodType(fake_sync, watcher)
    watcher.process_events = types.MethodType(fake_process_events, watcher)
    watcher._create_worker_task = types.MethodType(fake_create_worker_task, watcher)
    watcher._reload_exchange_client = fake_reload  # diff-guard-ok: test monkeypatch attribute assignment; suppression intentional  # type: ignore[assignment]

    task = asyncio.create_task(watcher.watch_tickers())
    try:
        for _ in range(200):
            if "reload" in events:
                break
            await asyncio.sleep(0.01)
        assert "reload" in events, events
        # Reload precedes the resync that follows cancellation and clearing.
        assert events.index("reload") < events.index("sync", events.index("reload"))
        assert created_tasks and created_tasks[0].cancelled()
        assert watcher._stream_health.last_seen_at("BTC/USDC") is None
        assert watcher._stream_health.last_stream_event_at > old_stamp
        assert watcher._reclaim_stream_requested is False
        assert any(
            e[0].startswith("Watcher stream for %s silent") and e[1] == "BTC/USDC"
            for e in logger.warn
        )
        assert any(e[0].startswith("Watcher stream silent for") for e in logger.warn)
    finally:
        watcher.status = False
        watcher.runtime_state.notify_symbol_update()
        await asyncio.wait_for(task, timeout=2)
        for symbol_task in list(watcher.symbol_tasks.values()):
            symbol_task.cancel()
        await asyncio.gather(*watcher.symbol_tasks.values(), return_exceptions=True)


# --------------------------------------------------------------------------- #
# Coverage gaps: construction, pruning, explicit-now, isolation, error paths #
# --------------------------------------------------------------------------- #


# Value: protects=StreamHealth seeds collective stamp from injected clock with zero silence, clear_symbol_heartbeats leaves collective stamp untouched, reconcile([]) prunes every per-symbol stamp; fails_when=__init__ uses real clock/zero, clear or reconcile resets collective stamp, or reconcile([]) seeds/retains symbols; why_new=existing tests record events before asserting silence, clear only checks heartbeats, and reconcile only uses non-empty sets; seam=none; no_claim=no production seam or persistence behavior is claimed.
def test_stream_health_init_clear_and_reconcile_empty() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)

    assert health.last_stream_event_at == 1000.0
    assert health.silence_seconds() == 0.0
    assert health.symbol_heartbeats() == {}

    clock.advance(25.0)
    assert health.silence_seconds() == 25.0

    health.record_symbol_activity("BTC/USDC")
    health.record_symbol_activity("ETH/USDC", now=900.0)
    health.record_stream_event(now=2000.0)

    health.clear_symbol_heartbeats()
    assert health.symbol_heartbeats() == {}
    assert health.last_seen_at("BTC/USDC") is None
    assert health.last_seen_at("ETH/USDC") is None
    assert health.last_stream_event_at == 2000.0

    health.record_symbol_activity("BTC/USDC", now=10.0)
    health.record_symbol_activity("ETH/USDC", now=20.0)
    health.reconcile([], now=3000.0)
    assert health.symbol_heartbeats() == {}
    assert health.last_seen_at("BTC/USDC") is None
    assert health.last_seen_at("ETH/USDC") is None
    assert health.last_stream_event_at == 2000.0


# Value: protects=find_stalled_symbol honors explicit now= instead of the injected clock; fails_when=explicit now is ignored and the fake clock decides staleness in either direction; why_new=existing stall tests advance the fake clock and record-method tests cover explicit now only for record/silence helpers; seam=none; no_claim=no watchdog reclaim behavior is claimed.
def test_stream_health_find_stalled_symbol_uses_explicit_now_override() -> None:
    clock = _FakeClock(1000.0)
    health = StreamHealth(clock=clock)
    health.record_symbol_activity("BTC/USDC")
    tasks = {"BTC/USDC": _FakeTask()}

    assert (
        health.find_stalled_symbol(
            tasks, timeframe="1m", silence_timeout=1800.0, now=2800.0
        )
        is None
    )
    stalled = health.find_stalled_symbol(
        tasks, timeframe="1m", silence_timeout=1800.0, now=2800.001
    )
    assert stalled is not None
    assert stalled.symbol == "BTC/USDC"
    assert stalled.threshold_seconds == 1800.0
    assert stalled.silence_seconds == pytest.approx(1800.001)

    clock.advance(10000.0)
    assert (
        health.find_stalled_symbol(
            tasks, timeframe="1m", silence_timeout=1800.0, now=1001.0
        )
        is None
    )


# Value: protects=each Watcher owns a distinct StreamHealth tracker; fails_when=trackers are shared/class-level or clearing one Watcher clears another; why_new=existing isolation tests only cover two standalone StreamHealth instances, not Watcher construction; seam=none; no_claim=no claim about shared runtime_state, which Watcher intentionally resets.
def test_watcher_instances_do_not_share_stream_health_state() -> None:
    first = Watcher()
    second = Watcher()

    assert first._stream_health is not second._stream_health

    first._stream_health.record_symbol_activity("BTC/USDC", now=111.0)
    first._stream_health.record_stream_event(now=222.0)
    assert first._stream_health.last_seen_at("BTC/USDC") == 111.0
    assert first._stream_health.last_stream_event_at == 222.0
    assert second._stream_health.last_seen_at("BTC/USDC") is None
    assert second._stream_health.last_stream_event_at != 222.0

    second._stream_health.record_symbol_activity("ETH/USDC", now=333.0)
    assert first._stream_health.last_seen_at("ETH/USDC") is None

    first._stream_health.clear_symbol_heartbeats()
    assert first._stream_health.symbol_heartbeats() == {}
    assert first._stream_health.last_stream_event_at == 222.0
    assert second._stream_health.last_seen_at("ETH/USDC") == 333.0


@pytest.mark.asyncio
async def test_stream_watchdog_per_symbol_only_when_collective_fresh(
    monkeypatch,
) -> None:
    # Value: protects=watchdog requests reclaim on a stalled symbol even when collective silence is below the timeout; fails_when=the post-stalled continue branch is removed or collective silence gates the per-symbol reclaim, or a collective warning fires spuriously; why_new=existing watchdog tests cover both checks firing and healthy collective silence, not a stalled symbol with fresh collective activity; seam=none; no_claim=no claim that collective-silence reclaim is suppressed when it should fire.
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    logger = _Logger()
    monkeypatch.setattr(watcher_module, "logging", logger)
    notifications = _count_notifications(watcher)
    watcher.STREAM_WATCHDOG_CHECK_INTERVAL_SECONDS = 0.01
    watcher.STREAM_SILENCE_TIMEOUT_SECONDS = 0.05

    watcher.symbol_tasks = {"BTC/USDC": asyncio.create_task(_hung())}
    now = time.monotonic()
    watcher._stream_health.record_symbol_activity("BTC/USDC", now=now - 100.0)
    watcher._stream_health.record_stream_event(now=now)
    watcher.status = True
    watcher._reclaim_stream_requested = False

    watchdog = asyncio.create_task(watcher._stream_watchdog())
    try:
        await asyncio.sleep(0.1)
        assert watcher._reclaim_stream_requested is True
        assert len(logger.warn) == 1
        assert logger.warn[0][1] == "BTC/USDC"
        assert logger.warn[0][0].startswith("Watcher stream for %s silent")
        assert len(notifications) == 1
    finally:
        watcher.status = False
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        watcher.symbol_tasks["BTC/USDC"].cancel()
        await asyncio.gather(watcher.symbol_tasks["BTC/USDC"], return_exceptions=True)


@pytest.mark.asyncio
async def test_watch_symbol_does_not_stamp_heartbeat_when_read_raises(
    monkeypatch,
) -> None:
    # Value: protects=watch_symbol stamps a heartbeat only after a successful exchange read; fails_when=heartbeat is recorded before the await or in a finally/except path, masking a dead feed as alive; why_new=existing tests assert stamping on successful OHLCV and empty-trades reads, not on raising reads in either branch; seam=none; no_claim=no claim about reconnect/backoff handling of the raised error.
    watcher = Watcher()
    watcher.config = {"exchange": "binance"}
    monkeypatch.setattr(watcher_module, "logging", _Logger())

    watcher.runtime_state.exchange_watcher_ohlcv = True

    async def failing_watch_ohlcv(_symbol, _timeframe):
        raise RuntimeError("ohlcv read failed")

    watcher.exchange = type("E", (), {"watch_ohlcv": failing_watch_ohlcv})

    with pytest.raises(RuntimeError, match="ohlcv read failed"):
        await watcher.watch_symbol("BTC/USDC")
    assert watcher._stream_health.last_seen_at("BTC/USDC") is None

    watcher.runtime_state.exchange_watcher_ohlcv = False

    async def failing_watch_trades(_symbol):
        raise RuntimeError("trades read failed")

    watcher.exchange = type("E", (), {"watch_trades": failing_watch_trades})

    with pytest.raises(RuntimeError, match="trades read failed"):
        await watcher.watch_symbol("ETH/USDC")
    assert watcher._stream_health.last_seen_at("ETH/USDC") is None
