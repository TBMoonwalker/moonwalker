import asyncio
import json
import os

import ccxt.async_support as ccxt
import pytest
import service.orders.contracts.persistence as persistence_module
from service.analytics import archive_replay_candles_for_deal
from service.infra.database import Database
from service.infra.work_queue import BoundedWorkQueue
from service.ledger import Trades
from service.marketdata.data import Data
from service.orders.contracts.persistence import persist_closed_trade
from tortoise import Tortoise


@pytest.mark.asyncio
async def test_post_commit_replay_repair_runs_in_supervised_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Terminal persistence returns before exchange-history repair completes."""
    queue = BoundedWorkQueue(
        name="Replay repair test",
        task_prefix="replay-repair-test",
        logger=persistence_module.logging,
        capacity=2,
        worker_count=1,
    )
    started = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()

    async def fake_archive(*_args, **_kwargs) -> None:
        started.set()
        await release.wait()
        completed.set()

    monkeypatch.setattr(persistence_module, "replay_repair_queue", queue)
    monkeypatch.setattr(
        persistence_module,
        "archive_replay_candles_for_deal",
        fake_archive,
    )

    async with asyncio.TaskGroup() as task_group:
        await queue.start(task_group)
        await persistence_module._repair_replay_archive_after_commit(
            "11111111-1111-4111-8111-111111111111",
            "BTC/USDC",
            open_date="0",
            close_date="60000",
        )
        await asyncio.wait_for(started.wait(), timeout=1)

        assert completed.is_set() is False
        assert queue.status()["pending_count"] == 1

        release.set()
        await queue.stop()

    assert completed.is_set()


async def _init_test_db(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()


def _make_candle(timestamp: int, close: float) -> list[float]:
    return [
        timestamp,
        close - 1.0,
        close + 1.0,
        close - 2.0,
        close,
        10.0,
    ]


@pytest.mark.asyncio
async def test_archive_replay_candles_for_closed_deal_persists_bounded_window(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 60_000)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 120_000)

    deal_id = "11111111-1111-1111-1111-111111111111"
    symbol = "ABC/USDT"

    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="120000",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="240000",
        price=11.0,
        amount=1.0,
        ordersize=11.0,
        fee=0.0,
    )

    for timestamp in (0, 60_000, 120_000, 180_000, 240_000, 300_000, 420_000):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=1.0,
            high=2.0,
            low=0.5,
            close=1.5,
            volume=10.0,
        )

    archived = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="120000",
        close_date="240000",
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id)
    archived_timestamps = sorted(int(row.timestamp) for row in archived_rows)

    assert archived == 5
    assert archived_timestamps == [60_000, 120_000, 180_000, 240_000, 300_000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_data_service_reads_archived_replay_candles(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model

    deal_id = "22222222-2222-2222-2222-222222222222"

    for timestamp, open_price, close_price in (
        (0, 9.0, 9.5),
        (60_000, 10.0, 10.5),
        (120_000, 10.5, 11.0),
        (180_000, 11.0, 11.5),
        (240_000, 11.5, 12.0),
    ):
        await model.TradeReplayCandles.create(
            deal_id=deal_id,
            symbol="ABC/USDT",
            timestamp=str(timestamp),
            open=open_price,
            high=open_price + 0.5,
            low=open_price - 0.5,
            close=close_price,
            volume=10.0,
        )

    data = Data()
    payload = await data.get_archived_ohlcv_for_deal(
        deal_id,
        "1m",
        60_000,
        180_000,
        0,
    )
    records = [payload] if isinstance(payload, dict) else json.loads(payload)

    assert [record["time"] for record in records] == [60.0, 120.0, 180.0]
    assert [record["open"] for record in records] == [10.0, 10.5, 11.0]

    await data.close()
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_archive_replay_candles_persists_live_close_candle(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 60_000)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 120_000)
    monkeypatch.setattr(
        replay_module,
        "get_live_candle_snapshot",
        lambda _symbol: [240_000, 10.8, 11.3, 10.7, 11.1, 15.0],
    )

    deal_id = "2a2a2a2a-2222-4444-8888-222222222222"
    symbol = "ABC/USDT"

    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="120000",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="240000",
        price=11.1,
        amount=1.0,
        ordersize=11.1,
        fee=0.0,
    )

    for timestamp, close_price in (
        (60_000, 9.8),
        (120_000, 10.0),
        (180_000, 10.6),
    ):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    archived = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="120000",
        close_date="240000",
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp", "close"
    )
    archived_rows.sort(key=lambda row: int(row["timestamp"]))

    assert archived == 4
    assert [int(row["timestamp"]) for row in archived_rows] == [
        60_000,
        120_000,
        180_000,
        240_000,
    ]
    assert archived_rows[-1]["close"] == 11.1

    await Tortoise.close_connections()


@pytest.mark.parametrize(
    ("live_candle", "start_ms", "end_ms", "expected"),
    [
        # Both interval endpoints are inclusive.
        (
            [60_000, 1.0, 2.0, 0.5, 1.5, 10.0],
            60_000,
            240_000,
            {
                "timestamp": "60000",
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": 1.5,
                "volume": 10.0,
            },
        ),
        (
            [240_000, 1.0, 2.0, 0.5, 1.5, 10.0],
            60_000,
            240_000,
            {
                "timestamp": "240000",
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": 1.5,
                "volume": 10.0,
            },
        ),
        # Out-of-range timestamps are excluded.
        ([59_999, 1.0, 2.0, 0.5, 1.5, 10.0], 60_000, 240_000, None),
        ([240_001, 1.0, 2.0, 0.5, 1.5, 10.0], 60_000, 240_000, None),
        # Short rows are excluded even when their timestamp is in range.
        ([120_000, 1.0, 2.0], 60_000, 240_000, None),
    ],
)
def test_get_live_archive_row_enforces_inclusive_bounds_and_shape(
    monkeypatch: pytest.MonkeyPatch,
    live_candle: list,
    start_ms: int,
    end_ms: int,
    expected: dict | None,
) -> None:
    import service.analytics.replay as replay_module

    monkeypatch.setattr(
        replay_module, "get_live_candle_snapshot", lambda _symbol: live_candle
    )

    assert (
        replay_module._get_live_archive_row(
            "ABC/USDT", start_ms=start_ms, end_ms=end_ms
        )
        == expected
    )


def test_merge_archive_source_rows_prefers_live_row_and_sorts() -> None:
    from service.analytics.replay import _merge_archive_source_rows

    rows = _merge_archive_source_rows(
        [
            {
                "timestamp": "180000",
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": 1.5,
                "volume": 10.0,
            },
            {
                "timestamp": "60000",
                "open": 1.0,
                "high": 2.0,
                "low": 0.5,
                "close": 1.5,
                "volume": 10.0,
            },
            {
                "timestamp": "120000",
                "open": 9.0,
                "high": 9.2,
                "low": 8.8,
                "close": 9.1,
                "volume": 90.0,
            },
        ],
        {
            "timestamp": "120000",
            "open": 1.0,
            "high": 1.2,
            "low": 0.8,
            "close": 1.1,
            "volume": 10.0,
        },
    )

    assert [row["timestamp"] for row in rows] == ["60000", "120000", "180000"]
    assert rows[1]["close"] == 1.1


@pytest.mark.asyncio
async def test_archive_replay_candles_repairs_existing_incomplete_archive(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 60_000)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 120_000)
    monkeypatch.setattr(replay_module, "get_live_candle_snapshot", lambda _symbol: None)

    deal_id = "3b3b3b3b-3333-4444-8888-333333333333"
    symbol = "ABC/USDT"

    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="120000",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="240000",
        price=11.1,
        amount=1.0,
        ordersize=11.1,
        fee=0.0,
    )

    for timestamp, close_price in (
        (60_000, 9.8),
        (120_000, 10.0),
        (180_000, 10.6),
        (240_000, 11.1),
    ):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    for timestamp, close_price in (
        (60_000, 9.8),
        (120_000, 10.0),
        (180_000, 10.6),
    ):
        await model.TradeReplayCandles.create(
            deal_id=deal_id,
            symbol=symbol,
            timestamp=str(timestamp),
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    archived = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="120000",
        close_date="240000",
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp", "close"
    )
    archived_rows.sort(key=lambda row: int(row["timestamp"]))

    assert archived == 4
    assert [int(row["timestamp"]) for row in archived_rows] == [
        60_000,
        120_000,
        180_000,
        240_000,
    ]
    assert archived_rows[-1]["close"] == 11.1

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_archive_replay_candles_repairs_sparse_archive_from_exchange_history(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    class _FakeConfig:
        def snapshot(self) -> dict[str, str]:
            return {"exchange": "binance", "timeframe": "4h"}

    class _FakeExchange:
        async def get_history_for_symbol(
            self,
            config: dict[str, str],
            symbol: str,
            timeframe: str,
            limit: int = 1,
            since: int = 0,
            until: int | None = None,
        ) -> list[list[float]]:
            assert config["exchange"] == "binance"
            assert symbol == "ABC/USDT"
            assert timeframe == "4h"
            assert since == 0
            assert until == 43_200_000
            return [
                _make_candle(0, 10.0),
                _make_candle(14_400_000, 11.0),
                _make_candle(28_800_000, 12.0),
                _make_candle(43_200_000, 13.0),
            ]

        async def close(self) -> None:
            return None

    async def _fake_config_instance() -> _FakeConfig:
        return _FakeConfig()

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 0)
    monkeypatch.setattr(
        replay_module,
        "get_live_candle_snapshot",
        lambda _symbol: [43_200_000, 12.8, 13.2, 12.6, 13.0, 10.0],
    )
    from service.config import Config as _Config

    monkeypatch.setattr(_Config, "instance", _fake_config_instance)
    monkeypatch.setattr("service.orders.exchange.transport.Exchange", _FakeExchange)

    deal_id = "4c4c4c4c-4444-4444-8888-444444444444"
    symbol = "ABC/USDT"

    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="0",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="43200000",
        price=13.0,
        amount=1.0,
        ordersize=13.0,
        fee=0.0,
    )

    for timestamp, close_price in (
        (0, 10.0),
        (43_200_000, 13.0),
    ):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )
        await model.TradeReplayCandles.create(
            deal_id=deal_id,
            symbol=symbol,
            timestamp=str(timestamp),
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    archived = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="0",
        close_date="43200000",
        allow_live_snapshot_exchange_repair=True,
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp"
    )
    archived_timestamps = sorted(int(row["timestamp"]) for row in archived_rows)

    unchanged = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="0",
        close_date="43200000",
        allow_live_snapshot_exchange_repair=True,
    )

    assert archived == 4
    assert unchanged == 0
    assert archived_timestamps == [0, 14_400_000, 28_800_000, 43_200_000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_archive_replay_candles_skips_exchange_repair_for_missing_archive(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    class _FailingExchange:
        async def get_history_for_symbol(
            self,
            config: dict[str, str],
            symbol: str,
            timeframe: str,
            limit: int = 1,
            since: int = 0,
            until: int | None = None,
        ) -> list[list[float]]:
            raise AssertionError("exchange repair should not run without an archive")

        async def close(self) -> None:
            return None

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "get_live_candle_snapshot", lambda _symbol: None)
    monkeypatch.setattr("service.orders.exchange.transport.Exchange", _FailingExchange)

    deal_id = "5c5c5c5c-5555-4444-8888-555555555555"
    symbol = "ABC/USDT"

    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="0",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="43200000",
        price=13.0,
        amount=1.0,
        ordersize=13.0,
        fee=0.0,
    )

    for timestamp, close_price in (
        (0, 10.0),
        (43_200_000, 13.0),
    ):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    archived = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="0",
        close_date="43200000",
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp"
    )
    archived_timestamps = sorted(int(row["timestamp"]) for row in archived_rows)

    assert archived == 2
    assert archived_timestamps == [0, 43_200_000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_persist_closed_trade_repairs_sparse_archive_after_commit(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    class _FakeConfig:
        def snapshot(self) -> dict[str, str]:
            return {"exchange": "binance", "timeframe": "4h"}

    class _FakeExchange:
        async def get_history_for_symbol(
            self,
            config: dict[str, str],
            symbol: str,
            timeframe: str,
            limit: int = 1,
            since: int = 0,
            until: int | None = None,
        ) -> list[list[float]]:
            assert config["exchange"] == "binance"
            assert symbol == "ABC/USDT"
            assert timeframe == "4h"
            assert since == 0
            assert until == 43_200_000
            return [
                _make_candle(0, 10.0),
                _make_candle(14_400_000, 11.0),
                _make_candle(28_800_000, 12.0),
                _make_candle(43_200_000, 13.0),
            ]

        async def close(self) -> None:
            return None

    async def _fake_config_instance() -> _FakeConfig:
        return _FakeConfig()

    async def _no_prediction(_deal_id: str | None) -> bool:
        return False

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 0)
    monkeypatch.setattr(
        replay_module,
        "get_live_candle_snapshot",
        lambda _symbol: [43_200_000, 12.8, 13.2, 12.6, 13.0, 10.0],
    )
    from service.config import Config as _Config

    monkeypatch.setattr(_Config, "instance", _fake_config_instance)
    monkeypatch.setattr("service.orders.exchange.transport.Exchange", _FakeExchange)
    monkeypatch.setattr(
        "service.orders.contracts.persistence.has_prediction_for_deal",
        _no_prediction,
    )

    deal_id = "5d5d5d5d-5555-4444-8888-555555555555"
    symbol = "ABC/USDT"
    await model.OpenTrades.create(
        symbol=symbol,
        deal_id=deal_id,
        execution_history_complete=True,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="0",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )

    for timestamp, close_price in (
        (0, 10.0),
        (43_200_000, 13.0),
    ):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    await persist_closed_trade(
        symbol,
        {
            "symbol": symbol,
            "so_count": 0,
            "profit": 3.0,
            "profit_percent": 30.0,
            "amount": 1.0,
            "cost": 10.0,
            "tp_price": 13.0,
            "avg_price": 10.0,
            "open_date": "0",
            "close_date": "43200000",
            "duration": "{}",
            "sell_executions": [
                {
                    "symbol": symbol,
                    "side": "sell",
                    "role": "final_sell",
                    "timestamp": "43200000",
                    "price": 13.0,
                    "amount": 1.0,
                    "ordersize": 13.0,
                    "fee": 0.0,
                }
            ],
        },
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp"
    )
    archived_timestamps = sorted(int(row["timestamp"]) for row in archived_rows)

    assert archived_timestamps == [0, 14_400_000, 28_800_000, 43_200_000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_background_replay_backfill_repairs_missing_archive_before_reads(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    class _FakeConfig:
        def snapshot(self) -> dict[str, str]:
            return {"exchange": "binance", "timeframe": "4h"}

    class _FakeExchange:
        async def get_history_for_symbol(
            self,
            config: dict[str, str],
            symbol: str,
            timeframe: str,
            limit: int = 1,
            since: int = 0,
            until: int | None = None,
        ) -> list[list[float]]:
            assert config["exchange"] == "binance"
            assert symbol == "ABC/USDT"
            assert timeframe == "4h"
            assert since == 0
            assert until == 43_200_000
            return [
                _make_candle(0, 10.0),
                _make_candle(14_400_000, 11.0),
                _make_candle(28_800_000, 12.0),
                _make_candle(43_200_000, 13.0),
            ]

        async def close(self) -> None:
            return None

    async def _fake_config_instance() -> _FakeConfig:
        return _FakeConfig()

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "get_live_candle_snapshot", lambda _symbol: None)
    from service.config import Config as _Config

    monkeypatch.setattr(_Config, "instance", _fake_config_instance)
    monkeypatch.setattr("service.orders.exchange.transport.Exchange", _FakeExchange)

    deal_id = "5e5e5e5e-5555-4444-8888-555555555555"
    symbol = "ABC/USDT"

    await model.ClosedTrades.create(
        symbol=symbol,
        deal_id=deal_id,
        execution_history_complete=False,
        so_count=0,
        profit=3.0,
        profit_percent=30.0,
        amount=1.0,
        cost=10.0,
        tp_price=13.0,
        avg_price=10.0,
        open_date="0",
        close_date="43200000",
        duration="{}",
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="0",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="43200000",
        price=13.0,
        amount=1.0,
        ordersize=13.0,
        fee=0.0,
    )

    database = Database()
    database.db_url = "sqlite:///tmp/healthy.sqlite"
    await database._backfill_trade_replay_candles()

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp"
    )
    archived_timestamps = sorted(int(row["timestamp"]) for row in archived_rows)

    data = Data()
    payload = await data.get_archived_ohlcv_for_deal(
        deal_id,
        "4h",
        0,
        43_200_000,
        0,
    )
    records = [payload] if isinstance(payload, dict) else json.loads(payload)

    assert [record["time"] for record in records] == [
        0.0,
        14_400.0,
        28_800.0,
        43_200.0,
    ]
    assert archived_timestamps == [0, 14_400_000, 28_800_000, 43_200_000]

    await data.close()
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_data_service_reads_sparse_archive_without_mutating_it(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model

    deal_id = "8a8a8a8a-8888-4444-8888-888888888888"

    for timestamp, open_price, close_price in (
        (0, 9.0, 9.5),
        (43_200_000, 11.5, 12.0),
    ):
        await model.TradeReplayCandles.create(
            deal_id=deal_id,
            symbol="ABC/USDT",
            timestamp=str(timestamp),
            open=open_price,
            high=open_price + 0.5,
            low=open_price - 0.5,
            close=close_price,
            volume=10.0,
        )

    data = Data()
    payload = await data.get_archived_ohlcv_for_deal(
        deal_id,
        "4h",
        0,
        43_200_000,
        0,
    )
    records = [payload] if isinstance(payload, dict) else json.loads(payload)

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp"
    )
    archived_timestamps = sorted(int(row["timestamp"]) for row in archived_rows)

    assert [record["time"] for record in records] == [0.0, 43_200.0]
    assert archived_timestamps == [0, 43_200_000]

    await data.close()
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_archive_replay_candles_keeps_sparse_archive_when_exchange_repair_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model
    import service.analytics.replay as replay_module

    class _FakeConfig:
        def snapshot(self) -> dict[str, str]:
            return {"exchange": "binance", "timeframe": "4h"}

    class _FailingExchange:
        async def get_history_for_symbol(
            self,
            config: dict[str, str],
            symbol: str,
            timeframe: str,
            limit: int = 1,
            since: int = 0,
            until: int | None = None,
        ) -> list[list[float]]:
            raise ccxt.NetworkError("boom")

        async def close(self) -> None:
            return None

    async def _fake_config_instance() -> _FakeConfig:
        return _FakeConfig()

    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_PRE_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "REPLAY_ARCHIVE_POST_ROLL_MS", 0)
    monkeypatch.setattr(replay_module, "get_live_candle_snapshot", lambda _symbol: None)
    from service.config import Config as _Config

    monkeypatch.setattr(_Config, "instance", _fake_config_instance)
    monkeypatch.setattr("service.orders.exchange.transport.Exchange", _FailingExchange)

    deal_id = "5d5d5d5d-5555-4444-8888-555555555555"
    symbol = "ABC/USDT"

    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="buy",
        role="base_order",
        timestamp="0",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol=symbol,
        side="sell",
        role="final_sell",
        timestamp="43200000",
        price=13.0,
        amount=1.0,
        ordersize=13.0,
        fee=0.0,
    )

    for timestamp, close_price in (
        (0, 10.0),
        (43_200_000, 13.0),
    ):
        await model.Tickers.create(
            timestamp=str(timestamp),
            symbol=symbol,
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )
        await model.TradeReplayCandles.create(
            deal_id=deal_id,
            symbol=symbol,
            timestamp=str(timestamp),
            open=close_price - 0.2,
            high=close_price + 0.2,
            low=close_price - 0.4,
            close=close_price,
            volume=10.0,
        )

    archived = await archive_replay_candles_for_deal(
        deal_id,
        symbol,
        open_date="0",
        close_date="43200000",
    )

    archived_rows = await model.TradeReplayCandles.filter(deal_id=deal_id).values(
        "timestamp"
    )
    archived_timestamps = sorted(int(row["timestamp"]) for row in archived_rows)

    assert archived == 0
    assert archived_timestamps == [0, 43_200_000]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_delete_closed_trade_cascades_archived_replay_candles(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model

    deal_id = "33333333-3333-3333-3333-333333333333"
    closed_trade = await model.ClosedTrades.create(
        symbol="ABC/USDT",
        deal_id=deal_id,
        execution_history_complete=True,
        so_count=0,
        profit=1.0,
        profit_percent=10.0,
        amount=1.0,
        cost=10.0,
        tp_price=11.0,
        avg_price=10.0,
        open_date="120000",
        close_date="240000",
        duration="{}",
    )
    await model.TradeExecutions.create(
        deal_id=deal_id,
        symbol="ABC/USDT",
        side="sell",
        role="final_sell",
        timestamp="240000",
        price=11.0,
        amount=1.0,
        ordersize=11.0,
        fee=0.0,
    )
    await model.TradeReplayCandles.create(
        deal_id=deal_id,
        symbol="ABC/USDT",
        timestamp="180000",
        open=10.0,
        high=11.0,
        low=9.5,
        close=10.5,
        volume=10.0,
    )

    deleted = await Trades().delete_closed_trade(closed_trade.id)

    assert deleted is True
    assert await model.ClosedTrades.filter(deal_id=deal_id).count() == 0
    assert await model.TradeExecutions.filter(deal_id=deal_id).count() == 0
    assert await model.TradeReplayCandles.filter(deal_id=deal_id).count() == 0

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_delete_all_unsellable_trades_cascades_only_detached_history(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _init_test_db(tmp_path, monkeypatch)

    import model

    detached_deal_id = "44444444-4444-4444-4444-444444444444"
    linked_deal_id = "55555555-5555-5555-5555-555555555555"
    live_deal_id = "66666666-6666-6666-6666-666666666666"

    await model.UnsellableTrades.create(
        symbol="DETACHED/USDT",
        deal_id=detached_deal_id,
        execution_history_complete=True,
        amount=0.01,
        cost=0.02,
        current_price=2.0,
        avg_price=2.0,
        open_date="120000",
        unsellable_reason="minimum_notional",
    )
    await model.TradeExecutions.create(
        deal_id=detached_deal_id,
        symbol="DETACHED/USDT",
        side="sell",
        role="final_sell",
        timestamp="180000",
        price=2.0,
        amount=0.01,
        ordersize=0.02,
        fee=0.0,
    )
    await model.TradeReplayCandles.create(
        deal_id=detached_deal_id,
        symbol="DETACHED/USDT",
        timestamp="150000",
        open=2.0,
        high=2.1,
        low=1.9,
        close=2.0,
        volume=10.0,
    )

    await model.UnsellableTrades.create(
        symbol="LINKED/USDT",
        deal_id=linked_deal_id,
        execution_history_complete=True,
        amount=0.02,
        cost=0.04,
        current_price=2.0,
        avg_price=2.0,
        open_date="240000",
        unsellable_reason="minimum_notional",
    )
    await model.ClosedTrades.create(
        symbol="LINKED/USDT",
        deal_id=linked_deal_id,
        execution_history_complete=True,
        so_count=0,
        profit=1.0,
        profit_percent=10.0,
        amount=1.0,
        cost=10.0,
        tp_price=11.0,
        avg_price=10.0,
        open_date="120000",
        close_date="240000",
        duration="{}",
    )
    await model.TradeExecutions.create(
        deal_id=linked_deal_id,
        symbol="LINKED/USDT",
        side="sell",
        role="final_sell",
        timestamp="240000",
        price=11.0,
        amount=1.0,
        ordersize=11.0,
        fee=0.0,
    )
    await model.TradeReplayCandles.create(
        deal_id=linked_deal_id,
        symbol="LINKED/USDT",
        timestamp="180000",
        open=10.0,
        high=11.0,
        low=9.5,
        close=10.5,
        volume=10.0,
    )

    await model.UnsellableTrades.create(
        symbol="LIVE/USDT",
        deal_id=live_deal_id,
        execution_history_complete=True,
        amount=0.02,
        cost=0.04,
        current_price=2.0,
        avg_price=2.0,
        open_date="240000",
        unsellable_reason="minimum_notional",
    )
    await model.OpenTrades.create(
        symbol="LIVE/USDT",
        deal_id=live_deal_id,
    )
    await model.Trades.create(
        timestamp="240000",
        ordersize=10.0,
        fee=0.0,
        amount=1.0,
        amount_fee=0.0,
        price=10.0,
        symbol="LIVE/USDT",
        deal_id=live_deal_id,
        orderid="live-order",
        bot="asap_LIVE/USDT",
        ordertype="market",
        baseorder=True,
        safetyorder=False,
        direction="long",
        side="buy",
    )
    await model.TradeExecutions.create(
        deal_id=live_deal_id,
        symbol="LIVE/USDT",
        side="buy",
        role="base_order",
        timestamp="240000",
        price=10.0,
        amount=1.0,
        ordersize=10.0,
        fee=0.0,
    )
    await model.TradeReplayCandles.create(
        deal_id=live_deal_id,
        symbol="LIVE/USDT",
        timestamp="240000",
        open=10.0,
        high=11.0,
        low=9.5,
        close=10.5,
        volume=10.0,
    )

    deleted = await Trades().delete_all_unsellable_trades()

    assert deleted == 3
    assert await model.UnsellableTrades.all().count() == 0
    assert await model.TradeExecutions.filter(deal_id=detached_deal_id).count() == 0
    assert await model.TradeReplayCandles.filter(deal_id=detached_deal_id).count() == 0
    assert await model.TradeExecutions.filter(deal_id=linked_deal_id).count() == 1
    assert await model.TradeReplayCandles.filter(deal_id=linked_deal_id).count() == 1
    assert await model.ClosedTrades.filter(deal_id=linked_deal_id).count() == 1
    assert await model.TradeExecutions.filter(deal_id=live_deal_id).count() == 1
    assert await model.TradeReplayCandles.filter(deal_id=live_deal_id).count() == 1
    assert await model.OpenTrades.filter(deal_id=live_deal_id).count() == 1
    assert await model.Trades.filter(deal_id=live_deal_id).count() == 1

    await Tortoise.close_connections()
