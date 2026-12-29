"""ATH caching and fetch behavior for the merged enrichment module."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ccxt.async_support as ccxt
import pytest
from service.marketdata.enrichment import AthService, ath_logging
from tortoise import Tortoise

CONFIG_30D_4H = {"dynamic_dca_ath_timeframe": "4h", "history_lookback_time": "30d"}
WINDOW_30D_4H = "30d@4h"


@asynccontextmanager
async def _isolated_db(tmp_path: Path) -> AsyncIterator[None]:
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


def _expected_since(now: float, days: int) -> int:
    """Expected exchange ``since``: local calendar-day subtraction.

    Mirrors ``_fetch_ath_from_exchange`` so the assertion tracks the
    daylight-saving behavior instead of fixed 86400-second intervals.
    """
    return int((datetime.fromtimestamp(now) - timedelta(days=days)).timestamp() * 1000)


def _candles(*highs: float) -> list[list[float]]:
    return [
        [1_700_000_000_000, high - 1.0, high, high - 2.0, high, 10.0] for high in highs
    ]


def _fake_exchange(candles: list[list[float]] | None = None) -> Any:
    calls: list[dict[str, Any]] = []
    state = {"closed": False}

    async def get_history_for_symbol(**kwargs: Any) -> list[list[float]]:
        calls.append(kwargs)
        return list(candles or [])

    async def close() -> None:
        state["closed"] = True

    exchange = SimpleNamespace(
        get_history_for_symbol=get_history_for_symbol,
        close=close,
    )
    exchange._calls = calls  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
    exchange._state = state  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
    return exchange


# Value: protects=the recoverable-error boundary in
# ``_fetch_ath_from_exchange`` returning ``0.0`` for every exception
# family in its ``except`` tuple; fails_when=``OSError`` or
# ``RuntimeError`` is dropped from the tuple so an ordinary exchange
# transport failure propagates instead of failing soft; why_new=
# extension: the original case exercised only ``ccxt.NetworkError``;
# seam=fake exchange raising the parametrized error; no_claim=logging,
# which ``test_fetch_ath_logs_once_on_recoverable_error`` pins.
@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: ccxt.NetworkError("exchange unavailable"), id="ccxt"),
        pytest.param(lambda: OSError("exchange unavailable"), id="oserror"),
        pytest.param(lambda: RuntimeError("exchange unavailable"), id="runtime"),
    ],
)
@pytest.mark.asyncio
async def test_fetch_ath_returns_zero_for_recoverable_exchange_error(
    monkeypatch,
    exc_factory,
) -> None:
    service = AthService()

    async def fail_recoverable(**_kwargs):
        raise exc_factory()

    monkeypatch.setattr(
        service.exchange,
        "get_history_for_symbol",
        fail_recoverable,
    )

    result = await service._fetch_ath_from_exchange(
        symbol="BTC/USDT",
        config={},
        timeframe="4h",
        lookback_days=30,
    )

    assert result == 0.0


@pytest.mark.asyncio
async def test_fetch_ath_propagates_unexpected_programmer_errors(
    monkeypatch,
) -> None:
    service = AthService()

    async def fail_unexpected(**_kwargs):
        raise TypeError("unexpected candle parser bug")

    monkeypatch.setattr(
        service.exchange,
        "get_history_for_symbol",
        fail_unexpected,
    )

    with pytest.raises(TypeError, match="unexpected candle parser bug"):
        await service._fetch_ath_from_exchange(
            symbol="BTC/USDT",
            config={},
            timeframe="4h",
            lookback_days=30,
        )


@pytest.mark.asyncio
async def test_fetch_ath_logs_once_on_recoverable_error() -> None:
    service = AthService()
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    capture = _Capture()
    previous_level = ath_logging.level
    ath_logging.setLevel(logging.ERROR)
    ath_logging.addHandler(capture)
    try:

        async def fail_recoverable(**_kwargs: Any) -> list[list[float]]:
            raise ccxt.NetworkError("exchange unavailable")

        service.exchange = SimpleNamespace(  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
            get_history_for_symbol=fail_recoverable
        )
        assert (
            await service._fetch_ath_from_exchange(
                symbol="BTC/USDT",
                config={},
                timeframe="4h",
                lookback_days=30,
            )
            == 0.0
        )
    finally:
        ath_logging.removeHandler(capture)
        ath_logging.setLevel(previous_level)

    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert "BTC/USDT" in records[0].getMessage()
    assert "api-key" not in records[0].getMessage()


def test_normalize_lookback_normalizes_timeframe_and_history() -> None:
    service = AthService()

    assert service.normalize_lookback({}) == ("4h", 365, "365d@4h")
    assert service.normalize_lookback({"dynamic_dca_ath_timeframe": " 1D "}) == (
        "1d",
        1095,
        "1095d@1d",
    )
    assert service.normalize_lookback({"dynamic_dca_ath_timeframe": "2h"}) == (
        "4h",
        365,
        "365d@4h",
    )
    assert service.normalize_lookback({"dynamic_dca_ath_timeframe": ""}) == (
        "4h",
        365,
        "365d@4h",
    )
    assert service.normalize_lookback(CONFIG_30D_4H) == ("4h", 30, WINDOW_30D_4H)
    assert service.normalize_lookback(
        {"dynamic_dca_ath_timeframe": "1w", "history_lookback_time": "12w"}
    ) == ("1w", 84, "84d@1w")


# Value: protects=the pre-consolidation calendar-day lookback boundary:
# ``datetime.now() - timedelta(days=...)`` in local wall time, so a
# daylight-saving transition does not shift the exchange query by an
# hour; fails_when=the ``since`` computation uses fixed 86400-second
# intervals, serving a one-hour-early boundary across a DST transition;
# why_new=existing ``since`` assertions run in the host timezone and
# cannot distinguish calendar from fixed-duration arithmetic; seam=
# injected epoch clock under a ``TZ``/``tzset`` local timezone;
# no_claim=exchange-side candle bucketing, which the exchange owns.
@pytest.mark.skipif(
    not hasattr(time, "tzset"), reason="requires time.tzset (not on Windows)"
)
@pytest.mark.asyncio
async def test_fetch_ath_since_uses_local_calendar_days_across_dst(
    monkeypatch,
) -> None:
    # 2026-04-10 01:30 Europe/Vienna (CEST, UTC+2) = 2026-04-09 23:30 UTC.
    # Calendar subtraction lands on 2026-03-11 01:30 CET (UTC+1) =
    # 2026-03-11 00:30 UTC; fixed 86400-second intervals land an hour
    # earlier, at 2026-03-10 23:30 UTC.
    original_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "Europe/Vienna")
    time.tzset()
    try:
        service = AthService(clock=lambda: 1_775_777_400.0)
        captured: dict[str, Any] = {}

        async def capture(**kwargs: Any) -> list[list[float]]:
            captured.update(kwargs)
            return _candles(10.0)

        service.exchange = SimpleNamespace(  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]
            get_history_for_symbol=capture
        )
        assert (
            await service._fetch_ath_from_exchange(
                symbol="BTC/USDT",
                config={},
                timeframe="4h",
                lookback_days=30,
            )
            == 10.0
        )
    finally:
        # Restore the original environment before tzset so the process
        # timezone does not leak into later tests.
        if original_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", original_tz)
        time.tzset()

    assert captured["since"] == 1_773_189_000_000


def test_to_utc_aware_handles_naive_and_offset_values() -> None:
    service = AthService()

    naive = datetime(2026, 1, 1, 12, 0, 0)
    assert service._to_utc_aware(naive) == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    offset = datetime(2026, 1, 1, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    assert service._to_utc_aware(offset) == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_get_recent_ath_cold_miss_fetches_persists_and_isolates_symbols(
    tmp_path: Path,
) -> None:
    async with _isolated_db(tmp_path):
        import model

        clock = {"now": time.time()}
        service = AthService(clock=lambda: clock["now"])
        # A malformed short row must be skipped by the high extraction.
        candles = _candles(10.0, 42.0) + [[1_700_000_000_000, 99.0]]
        service.exchange = _fake_exchange(
            candles
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        ath, window = await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H))

        assert (ath, window) == (42.0, WINDOW_30D_4H)
        calls = service.exchange._calls  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
        assert len(calls) == 1
        assert calls[0]["symbol"] == "BTC/USDT"
        assert calls[0]["timeframe"] == "4h"
        assert calls[0]["limit"] == 500
        assert calls[0]["since"] == _expected_since(clock["now"], 30)

        persisted = await model.AthCache.get_or_none(
            symbol="BTC/USDT", window=WINDOW_30D_4H
        )
        assert persisted is not None
        assert persisted.ath == 42.0
        assert persisted.source_timeframe == "4h"
        assert persisted.window_days == 30

        # Memory hit within TTL: no second fetch.
        clock["now"] += 10
        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            42.0,
            WINDOW_30D_4H,
        )
        assert (
            len(service.exchange._calls) == 1
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]

        # Symbol isolation: a different symbol fetches and caches on its own.
        assert await service.get_recent_ath("ETH/USDT", dict(CONFIG_30D_4H)) == (
            42.0,
            WINDOW_30D_4H,
        )
        assert (
            len(service.exchange._calls) == 2
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
        assert (
            service.exchange._calls[-1]["symbol"] == "ETH/USDT"
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_get_recent_ath_uses_fresh_persisted_then_expires_and_refreshes(
    tmp_path: Path,
) -> None:
    async with _isolated_db(tmp_path):
        import model

        clock = {"now": time.time()}
        await model.AthCache.create(
            symbol="BTC/USDT",
            window=WINDOW_30D_4H,
            ath=99.0,
            source_timeframe="4h",
            window_days=30,
        )
        await model.AthCache.all().update(
            updated_at=datetime.fromtimestamp(clock["now"], tz=UTC)
        )

        service = AthService(clock=lambda: clock["now"])
        service.exchange = _fake_exchange(
            _candles(55.0)
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        # Fresh persisted hit: exchange untouched, memory populated.
        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            99.0,
            WINDOW_30D_4H,
        )
        assert (
            service.exchange._calls == []
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]

        clock["now"] += 10
        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            99.0,
            WINDOW_30D_4H,
        )
        assert (
            service.exchange._calls == []
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]

        # Past the TTL both caches expire and the exchange is refreshed.
        clock["now"] += 51
        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            55.0,
            WINDOW_30D_4H,
        )
        assert (
            len(service.exchange._calls) == 1
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
        persisted = await model.AthCache.get_or_none(
            symbol="BTC/USDT", window=WINDOW_30D_4H
        )
        assert persisted is not None and persisted.ath == 55.0


@pytest.mark.asyncio
async def test_get_recent_ath_stale_fallback_after_nonpositive_fetch(
    tmp_path: Path,
) -> None:
    async with _isolated_db(tmp_path):
        import model

        clock = {"now": time.time()}
        await model.AthCache.create(
            symbol="BTC/USDT",
            window=WINDOW_30D_4H,
            ath=77.0,
            source_timeframe="4h",
            window_days=30,
        )
        await model.AthCache.all().update(
            updated_at=datetime.fromtimestamp(clock["now"] - 3600, tz=UTC)
        )

        service = AthService(clock=lambda: clock["now"])
        service.exchange = _fake_exchange(
            []
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            77.0,
            WINDOW_30D_4H,
        )
        assert (
            len(service.exchange._calls) == 1
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_get_recent_ath_cold_miss_without_highs_returns_zero_and_caches(
    tmp_path: Path,
) -> None:
    async with _isolated_db(tmp_path):
        import model

        clock = {"now": time.time()}
        service = AthService(clock=lambda: clock["now"])
        service.exchange = _fake_exchange(
            []
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            0.0,
            WINDOW_30D_4H,
        )
        assert await model.AthCache.all().count() == 0

        clock["now"] += 10
        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            0.0,
            WINDOW_30D_4H,
        )
        assert (
            len(service.exchange._calls) == 1
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_get_recent_ath_enforces_minimum_ttl(tmp_path: Path) -> None:
    async with _isolated_db(tmp_path):
        clock = {"now": time.time()}
        service = AthService(clock=lambda: clock["now"])
        service.exchange = _fake_exchange(
            _candles(12.0)
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        assert await service.get_recent_ath(
            "BTC/USDT", dict(CONFIG_30D_4H), cache_ttl_seconds=1
        ) == (12.0, WINDOW_30D_4H)

        # Without the clamp the memory entry would have expired after one
        # second and the persisted row would be stale under a 1s TTL, so
        # this hit proves the 5-second floor.
        clock["now"] += 4
        assert await service.get_recent_ath(
            "BTC/USDT", dict(CONFIG_30D_4H), cache_ttl_seconds=1
        ) == (12.0, WINDOW_30D_4H)
        assert (
            len(service.exchange._calls) == 1
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]


# Value: protects=window isolation in the ATH cache key: the same
# symbol under a different lookback window must fetch separately even
# within the TTL; fails_when=the cache key drops the window (or the
# timeframe) so a ``30d@4h`` result is served for a ``7d@1d`` request;
# why_new=existing tests pin symbol isolation and window normalization
# separately but never two windows for one symbol; seam=isolated SQLite
# with an injected clock and a fake exchange; no_claim=persisted-row
# contents, which the cold-miss test pins.
@pytest.mark.asyncio
async def test_get_recent_ath_isolates_windows_for_same_symbol(
    tmp_path: Path,
) -> None:
    async with _isolated_db(tmp_path):
        clock = {"now": time.time()}
        service = AthService(clock=lambda: clock["now"])
        service.exchange = _fake_exchange(
            _candles(42.0)
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            42.0,
            WINDOW_30D_4H,
        )
        other_config = {
            "dynamic_dca_ath_timeframe": "1d",
            "history_lookback_time": "7d",
        }
        assert await service.get_recent_ath("BTC/USDT", other_config) == (
            42.0,
            "7d@1d",
        )
        calls = service.exchange._calls  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
        assert len(calls) == 2
        assert calls[1]["timeframe"] == "1d"
        assert calls[1]["since"] == _expected_since(clock["now"], 7)
        # The first window's entry is still a memory hit.
        assert await service.get_recent_ath("BTC/USDT", dict(CONFIG_30D_4H)) == (
            42.0,
            WINDOW_30D_4H,
        )
        assert (
            len(calls) == 2
        )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_ath_close_closes_exchange() -> None:
    service = AthService()
    service.exchange = _fake_exchange()  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[assignment]

    await service.close()

    assert (
        service.exchange._state["closed"] is True
    )  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[attr-defined]
