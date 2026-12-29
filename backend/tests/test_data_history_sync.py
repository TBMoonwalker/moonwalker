import os
import types

import pytest
import service.marketdata.data as data_module
from service.marketdata.data import (
    Data,
    HistorySyncState,
    HistorySyncWindow,
    build_required_timestamps,
    is_complete_since_first_available_candle,
    plan_boundary_fetch_starts,
)
from tortoise import Tortoise


def _make_candle(timestamp: int, close: float) -> list[float]:
    return [
        float(timestamp),
        close - 1.0,
        close + 1.0,
        close - 2.0,
        close,
        10.0,
    ]


def test_plan_boundary_fetch_starts_prefers_missing_edges_only() -> None:
    window = HistorySyncWindow.build(
        required_since=1000,
        required_until=4000,
        timeframe_ms=1000,
    )

    fetch_starts = plan_boundary_fetch_starts(
        window=window,
        stored_timestamps={2000, 3000},
    )

    assert fetch_starts == [1000, 4000]


def test_history_sync_state_tracks_first_available_and_missing_count() -> None:
    window = HistorySyncWindow.build(
        required_since=1000,
        required_until=4000,
        timeframe_ms=1000,
    )
    state = HistorySyncState(stored_timestamps={3000, 4000})

    state.record_fetch(
        fetched_timestamps={3000, 4000},
        inserted_timestamps={3000, 4000},
    )

    assert state.earliest_available_timestamp == 3000
    assert state.is_required_complete(window) is False
    assert state.is_complete_from_first_available(window) is True
    assert state.missing_count(window) == 2


@pytest.mark.asyncio
async def test_history_sync_backfills_only_missing_newer_boundary(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    await model.Tickers.create(
        timestamp=1000,
        symbol="BTC/USDC",
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10.0,
    )
    await model.Tickers.create(
        timestamp=2000,
        symbol="BTC/USDC",
        open=2.0,
        high=3.0,
        low=1.5,
        close=2.5,
        volume=10.0,
    )

    data = Data()
    fetch_calls: list[int] = []

    async def fake_get_history_for_symbol(
        config: dict, symbol: str, timeframe: str, limit: int = 1, since: int = 0
    ):
        fetch_calls.append(int(since))
        return [_make_candle(3000, 3.5)]

    async def fake_close() -> None:
        return None

    monkeypatch.setattr(
        data_module,
        "resolve_required_history_window",
        lambda history_data, timeframe, since_ms=None: (1000, 3000, 1000),
    )
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=fake_get_history_for_symbol,
        close=fake_close,
    )

    success = await data.add_history_data_for_symbol(
        symbol="BTC/USDC",
        history_data=1,
        config={"timeframe": "1s"},
    )

    rows = (
        await model.Tickers.filter(symbol="BTC/USDC")
        .order_by("timestamp")
        .values_list("timestamp", flat=True)
    )

    assert success is True
    assert fetch_calls == [3000]
    assert [int(float(row)) for row in rows] == [1000, 2000, 3000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_history_sync_refreshes_latest_existing_closed_candle(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    await model.Tickers.create(
        timestamp=1000,
        symbol="BTC/USDC",
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10.0,
    )
    await model.Tickers.create(
        timestamp=2000,
        symbol="BTC/USDC",
        open=2.0,
        high=3.0,
        low=1.5,
        close=2.5,
        volume=10.0,
    )
    await model.Tickers.create(
        timestamp=3000,
        symbol="BTC/USDC",
        open=98.0,
        high=100.0,
        low=97.0,
        close=99.0,
        volume=1.0,
    )

    data = Data()
    fetch_calls: list[int] = []

    async def fake_get_history_for_symbol(
        config: dict, symbol: str, timeframe: str, limit: int = 1, since: int = 0
    ):
        fetch_calls.append(int(since))
        return [_make_candle(3000, 3.5)]

    async def fake_close() -> None:
        return None

    monkeypatch.setattr(
        data_module,
        "resolve_required_history_window",
        lambda history_data, timeframe, since_ms=None: (1000, 3000, 1000),
    )
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=fake_get_history_for_symbol,
        close=fake_close,
    )

    success = await data.add_history_data_for_symbol(
        symbol="BTC/USDC",
        history_data=1,
        config={"timeframe": "1s"},
    )

    rows = (
        await model.Tickers.filter(symbol="BTC/USDC")
        .order_by("timestamp")
        .values("timestamp", "open", "high", "low", "close", "volume")
    )

    assert success is True
    assert fetch_calls == [3000]
    assert len(rows) == 3
    assert rows[-1] == {
        "timestamp": "3000",
        "open": 2.5,
        "high": 4.5,
        "low": 1.5,
        "close": 3.5,
        "volume": 10.0,
    }

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_history_sync_falls_back_to_full_refill_for_internal_gap(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    await model.Tickers.create(
        timestamp=1000,
        symbol="BTC/USDC",
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10.0,
    )
    await model.Tickers.create(
        timestamp=3000,
        symbol="BTC/USDC",
        open=3.0,
        high=4.0,
        low=2.5,
        close=3.5,
        volume=10.0,
    )

    data = Data()
    fetch_calls: list[int] = []

    async def fake_get_history_for_symbol(
        config: dict, symbol: str, timeframe: str, limit: int = 1, since: int = 0
    ):
        fetch_calls.append(int(since))
        return [
            _make_candle(1000, 1.5),
            _make_candle(2000, 2.5),
            _make_candle(3000, 3.5),
        ]

    async def fake_close() -> None:
        return None

    monkeypatch.setattr(
        data_module,
        "resolve_required_history_window",
        lambda history_data, timeframe, since_ms=None: (1000, 3000, 1000),
    )
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=fake_get_history_for_symbol,
        close=fake_close,
    )

    success = await data.add_history_data_for_symbol(
        symbol="BTC/USDC",
        history_data=1,
        config={"timeframe": "1s"},
    )

    rows = (
        await model.Tickers.filter(symbol="BTC/USDC")
        .order_by("timestamp")
        .values_list("timestamp", flat=True)
    )

    assert success is True
    assert fetch_calls == [1000]
    assert [int(float(row)) for row in rows] == [1000, 2000, 3000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_history_sync_preserves_existing_rows_when_exchange_fetch_fails(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    await model.Tickers.create(
        timestamp=1000,
        symbol="BTC/USDC",
        open=1.0,
        high=2.0,
        low=0.5,
        close=1.5,
        volume=10.0,
    )

    data = Data()
    fetch_calls: list[int] = []

    async def fake_get_history_for_symbol(
        config: dict, symbol: str, timeframe: str, limit: int = 1, since: int = 0
    ):
        fetch_calls.append(int(since))
        return []

    async def fake_close() -> None:
        return None

    monkeypatch.setattr(
        data_module,
        "resolve_required_history_window",
        lambda history_data, timeframe, since_ms=None: (1000, 3000, 1000),
    )
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=fake_get_history_for_symbol,
        close=fake_close,
    )

    success = await data.add_history_data_for_symbol(
        symbol="BTC/USDC",
        history_data=1,
        config={"timeframe": "1s"},
    )

    rows = (
        await model.Tickers.filter(symbol="BTC/USDC")
        .order_by("timestamp")
        .values_list("timestamp", flat=True)
    )

    assert success is False
    assert fetch_calls == [2000, 1000]
    assert [int(float(row)) for row in rows] == [1000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_history_sync_accepts_complete_window_since_first_available_candle(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    data = Data()
    fetch_calls: list[int] = []

    async def fake_get_history_for_symbol(
        config: dict, symbol: str, timeframe: str, limit: int = 1, since: int = 0
    ):
        fetch_calls.append(int(since))
        return [
            _make_candle(3000, 3.5),
            _make_candle(4000, 4.5),
        ]

    async def fake_close() -> None:
        return None

    monkeypatch.setattr(
        data_module,
        "resolve_required_history_window",
        lambda history_data, timeframe, since_ms=None: (1000, 4000, 1000),
    )
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=fake_get_history_for_symbol,
        close=fake_close,
    )

    success = await data.add_history_data_for_symbol(
        symbol="BTC/USDC",
        history_data=1,
        config={"timeframe": "1s"},
    )

    rows = (
        await model.Tickers.filter(symbol="BTC/USDC")
        .order_by("timestamp")
        .values_list("timestamp", flat=True)
    )

    assert success is True
    assert fetch_calls == [1000]
    assert [int(float(row)) for row in rows] == [3000, 4000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_history_sync_accepts_strategy_warmup_when_full_window_has_gap(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    data = Data()
    fetch_calls: list[int] = []

    async def fake_get_history_for_symbol(
        config: dict, symbol: str, timeframe: str, limit: int = 1, since: int = 0
    ):
        fetch_calls.append(int(since))
        return [
            _make_candle(1000, 1.5),
            _make_candle(3000, 3.5),
            _make_candle(4000, 4.5),
            _make_candle(5000, 5.5),
        ]

    async def fake_close() -> None:
        return None

    async def fake_get_resampled_history_candle_count(
        _symbol: str,
        _timerange: str,
        minimum_candles: int,
    ) -> int:
        assert minimum_candles == 4
        return 4

    monkeypatch.setattr(
        data_module,
        "resolve_required_history_window",
        lambda history_data, timeframe, since_ms=None: (1000, 5000, 1000),
    )
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=fake_get_history_for_symbol,
        close=fake_close,
    )
    monkeypatch.setattr(
        data,
        "get_resampled_history_candle_count",
        fake_get_resampled_history_candle_count,
    )

    success = await data.add_history_data_for_symbol(
        symbol="BTC/USDC",
        history_data=1,
        config={"timeframe": "1s"},
        success_timeframe="1s",
        success_minimum_candles=4,
    )

    rows = (
        await model.Tickers.filter(symbol="BTC/USDC")
        .order_by("timestamp")
        .values_list("timestamp", flat=True)
    )

    assert success is True
    assert fetch_calls == [1000]
    assert [int(float(row)) for row in rows] == [1000, 3000, 4000, 5000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached_days", [None, 6])
async def test_pair_age_rechecks_recent_cache_with_bounded_history(
    monkeypatch, cached_days
):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    now = datetime.now(timezone.utc)
    cached = (
        None
        if cached_days is None
        else types.SimpleNamespace(listing_date=now - timedelta(days=cached_days))
    )
    old = now - timedelta(days=40)
    lookup = AsyncMock(return_value=cached)
    save = AsyncMock()
    monkeypatch.setattr(data_module.model.Listings, "get_or_none", lookup)
    monkeypatch.setattr(data_module.model.Listings, "update_or_create", save)
    data = Data(persist_exchange=True)
    fetch = AsyncMock(return_value=[_make_candle(int(old.timestamp() * 1000), 1.0)])
    data.exchange = types.SimpleNamespace(get_history_for_symbol=fetch)

    assert await data.is_token_old_enough({}, "AERO/USDC") is True
    kwargs = fetch.call_args.kwargs
    assert kwargs["limit"] == 1000
    assert abs(kwargs["until"] / 1000 - (now - timedelta(days=30)).timestamp()) < 5
    assert save.call_args.kwargs["defaults"]["listing_date"] == old.replace(
        microsecond=(old.microsecond // 1000) * 1000
    )


@pytest.mark.asyncio
async def test_pair_age_keeps_proven_old_cache(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    old = datetime.now(timezone.utc) - timedelta(days=60)
    monkeypatch.setattr(
        data_module.model.Listings,
        "get_or_none",
        AsyncMock(return_value=types.SimpleNamespace(listing_date=old)),
    )
    data = Data(persist_exchange=True)
    fetch = AsyncMock()
    data.exchange = types.SimpleNamespace(get_history_for_symbol=fetch)
    assert await data.is_token_old_enough({}, "WIF/USDC") is True
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_pair_age_without_old_history_remains_blocked(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        data_module.model.Listings,
        "get_or_none",
        AsyncMock(
            return_value=types.SimpleNamespace(listing_date=datetime.now(timezone.utc))
        ),
    )
    save = AsyncMock()
    monkeypatch.setattr(data_module.model.Listings, "update_or_create", save)
    data = Data(persist_exchange=True)
    data.exchange = types.SimpleNamespace(
        get_history_for_symbol=AsyncMock(return_value=[])
    )
    assert await data.is_token_old_enough({}, "NEW/USDC") is False
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_completed_windows_share_concurrent_reads_and_isolate_sources():
    import asyncio

    from service.marketdata.data import CompletedHistoryWindows

    cache = CompletedHistoryWindows()
    window = HistorySyncWindow.build(
        required_since=1000, required_until=2000, timeframe_ms=1000
    )
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return [_make_candle(1000, 1), _make_candle(2000, 2), _make_candle(3000, 3)]

    async def read(config):
        return await cache.read(
            config=config, symbol="BTC/USDC", timeframe="1s", window=window, fetch=fetch
        )

    rows, other = await asyncio.gather(
        read({"exchange": "binance"}), read({"exchange": "binance"})
    )
    assert calls == 1
    assert len(rows) == 2  # forming/future candles never enter the shared window
    rows[0][4] = 999
    assert other[0][4] == 1
    assert (await read({"exchange": "binance"}))[0][4] == 1
    for config in (
        {"exchange": "bybit"},
        {"exchange": "binance", "dry_run": True},
        {"exchange": "binance", "key": "changed"},
    ):
        await read(config)
    assert calls == 4
    assert not cache._locks


@pytest.mark.asyncio
async def test_completed_windows_retry_gaps_and_cancelled_fetches():
    import asyncio

    from service.marketdata.data import CompletedHistoryWindows

    cache = CompletedHistoryWindows()
    window = HistorySyncWindow.build(
        required_since=1000, required_until=2000, timeframe_ms=1000
    )
    started = asyncio.Event()
    mode = "cancel"
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        if mode == "cancel":
            started.set()
            await asyncio.Event().wait()
        return (
            [_make_candle(1000, 1)]
            if mode == "gap"
            else [_make_candle(1000, 1), _make_candle(2000, 2)]
        )

    async def read():
        return await cache.read(
            config={}, symbol="BTC/USDC", timeframe="1s", window=window, fetch=fetch
        )

    task = asyncio.create_task(read())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    mode = "gap"
    await read()
    mode = "complete"
    assert len(await read()) == 2
    await read()
    assert calls == 3
    assert not cache._locks


def test_history_sync_guards_and_record_fetch_tracks_earliest_lowering() -> None:
    """Merged history-sync helpers reject degenerate windows and lower the earliest candle.

    Value: protects=``build_required_timestamps``,
    ``is_complete_since_first_available_candle`` and
    ``HistorySyncState.record_fetch`` from silently treating invalid windows
    as complete or missing the earliest fetched candle after a later fetch;
    fails_when=invalid timeframe/range yields timestamps, a completeness
    guard returns True, or a later earlier fetch does not lower
    ``earliest_available_timestamp``; why_new=no existing test exercises
    the invalid-window guards or the second-fetch lowering branch;
    seam=none (pure helpers, no exchange or database).
    """
    assert build_required_timestamps(1000, 4000, 1000) == {1000, 2000, 3000, 4000}
    assert build_required_timestamps(1000, 4000, 0) == set()
    assert build_required_timestamps(1000, 4000, -1000) == set()
    assert build_required_timestamps(4000, 1000, 1000) == set()
    assert (
        HistorySyncWindow.build(
            required_since=1000, required_until=4000, timeframe_ms=0
        ).required_timestamps
        == set()
    )

    assert (
        is_complete_since_first_available_candle(
            stored_timestamps={1000},
            available_since=None,
            required_until=1000,
            timeframe_ms=1000,
        )
        is False
    )
    assert (
        is_complete_since_first_available_candle(
            stored_timestamps={1000},
            available_since=1000,
            required_until=1000,
            timeframe_ms=0,
        )
        is False
    )
    assert (
        is_complete_since_first_available_candle(
            stored_timestamps={1000},
            available_since=2000,
            required_until=1000,
            timeframe_ms=1000,
        )
        is False
    )
    assert (
        is_complete_since_first_available_candle(
            stored_timestamps={1000},
            available_since=1000,
            required_until=2000,
            timeframe_ms=1000,
        )
        is False
    )
    assert (
        is_complete_since_first_available_candle(
            stored_timestamps={1000, 2000},
            available_since=1000,
            required_until=2000,
            timeframe_ms=1000,
        )
        is True
    )

    state = HistorySyncState(stored_timestamps=set())
    state.record_fetch(fetched_timestamps={3000, 4000}, inserted_timestamps={4000})
    assert state.earliest_available_timestamp == 3000
    state.record_fetch(fetched_timestamps={1000, 2000}, inserted_timestamps={1000})
    assert state.earliest_available_timestamp == 1000
    assert state.stored_timestamps == {1000, 4000}


@pytest.mark.asyncio
async def test_completed_windows_bypass_cache_for_empty_and_oversized_windows():
    """Merged completed-window cache bypasses the cache for empty and oversized windows.

    Value: protects=``CompletedHistoryWindows.read`` from caching or
    coalescing windows with no required timestamps or more than 20000
    required timestamps; fails_when=an empty or oversized window is served
    from cache, fetched only once, or leaves a per-key lock behind;
    why_new=no existing test exercises the bypass guard; seam=none
    (injected fake fetch, no exchange).
    """
    from service.marketdata.data import CompletedHistoryWindows

    cache = CompletedHistoryWindows()
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return [_make_candle(1000, 1.0)]

    empty_window = HistorySyncWindow.build(
        required_since=1000, required_until=500, timeframe_ms=1000
    )
    assert empty_window.required_timestamps == set()
    await cache.read(
        config={}, symbol="BTC/USDC", timeframe="1s", window=empty_window, fetch=fetch
    )
    await cache.read(
        config={}, symbol="BTC/USDC", timeframe="1s", window=empty_window, fetch=fetch
    )
    assert calls == 2
    assert not cache._locks

    oversized_window = HistorySyncWindow.build(
        required_since=0, required_until=20000 * 1000, timeframe_ms=1000
    )
    assert len(oversized_window.required_timestamps) == 20001

    # Return a complete window so a broken bypass (caching it) would be
    # caught by the second read hitting the cache instead of refetching.
    oversized_calls = 0

    async def complete_fetch():
        nonlocal oversized_calls
        oversized_calls += 1
        return [_make_candle(ts, 1.0) for ts in range(0, 20001 * 1000, 1000)]

    await cache.read(
        config={},
        symbol="BTC/USDC",
        timeframe="1s",
        window=oversized_window,
        fetch=complete_fetch,
    )
    await cache.read(
        config={},
        symbol="BTC/USDC",
        timeframe="1s",
        window=oversized_window,
        fetch=complete_fetch,
    )
    assert oversized_calls == 2
    assert len(cache._rows) == 0
    assert not cache._locks


@pytest.mark.asyncio
async def test_completed_windows_never_caches_malformed_or_duplicate_rows() -> None:
    """Malformed and duplicate fetch results are refetched, never cached.

    Value: protects=``CompletedHistoryWindows.read`` from caching
    malformed evidence (non-list rows, short rows, non-numeric
    timestamps) or duplicate timestamps as if they were a complete
    window; fails_when=any malformed or duplicate payload is served
    from cache on the second read instead of refetching, or leaves a
    per-key lock behind; why_new=existing tests cover gaps, forming
    candles and cancellation, but not malformed or duplicate rows;
    seam=none (injected fake fetch, no exchange);
    no_claim=the fake fetch stands in for the exchange; only cache
    admission, not exchange behavior, is claimed.
    """
    from service.marketdata.data import CompletedHistoryWindows

    window = HistorySyncWindow.build(
        required_since=1000, required_until=2000, timeframe_ms=1000
    )
    payloads = [
        ["not-a-row", _make_candle(1000, 1.0), _make_candle(2000, 2.0)],
        [_make_candle(1000, 1.0), [2000, 2.0]],
        [["1000", 1.0, 2.0, 0.5, 1.5, 10.0], _make_candle(2000, 2.0)],
        [_make_candle(1000, 1.0), _make_candle(1000, 1.0), _make_candle(2000, 2.0)],
    ]
    for payload in payloads:
        cache = CompletedHistoryWindows()
        calls = 0

        async def fetch():
            nonlocal calls
            calls += 1
            return [list(row) if isinstance(row, list) else row for row in payload]

        await cache.read(
            config={}, symbol="BTC/USDC", timeframe="1s", window=window, fetch=fetch
        )
        await cache.read(
            config={}, symbol="BTC/USDC", timeframe="1s", window=window, fetch=fetch
        )
        assert calls == 2, payload
        assert not cache._locks


def test_completed_history_window_isolates_registries_per_event_loop() -> None:
    """Different event loops get separate ``CompletedHistoryWindows`` instances.

    Value: protects=``completed_history_window`` from sharing one
    cache across event loops, which would serve another loop's
    completed window without refetching; fails_when=two loops map to
    the same ``CompletedHistoryWindows`` instance or the second loop
    is served from the first loop's cache; why_new=existing tests
    instantiate ``CompletedHistoryWindows`` directly or run inside a
    single pytest-asyncio loop, never creating two loops through the
    registry; seam=none (manually created event loops and an injected
    fake fetch, no exchange);
    no_claim=the fake fetch stands in for the exchange; only registry
    identity and per-loop fetch counts are claimed, not exchange
    behavior.
    """
    import asyncio

    from service.marketdata.data import completed_history_window

    window = HistorySyncWindow.build(
        required_since=1000, required_until=2000, timeframe_ms=1000
    )
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return [_make_candle(1000, 1.0), _make_candle(2000, 2.0)]

    async def read_once():
        return await completed_history_window(
            config={},
            symbol="BTC/USDC",
            timeframe="1s",
            window=window,
            fetch=fetch,
        )

    first_loop = asyncio.new_event_loop()
    second_loop = asyncio.new_event_loop()
    try:
        assert len(first_loop.run_until_complete(read_once())) == 2
        assert calls == 1
        assert len(second_loop.run_until_complete(read_once())) == 2
        assert calls == 2
        assert (
            data_module._completed_windows[first_loop]
            is not (data_module._completed_windows[second_loop])
        )
        # A repeat read on the first loop still hits its own cache.
        assert len(first_loop.run_until_complete(read_once())) == 2
        assert calls == 2
    finally:
        for loop in (first_loop, second_loop):
            data_module._completed_windows.pop(loop, None)
            loop.close()
