"""Trade replay strategy indicator regression coverage."""

from __future__ import annotations

from typing import Any

import pytest
from service.analytics import (
    ReplayIndicatorCandle,
    ReplayIndicatorData,
    TradeReplayIndicatorService,
)

DEAL_ID = "11111111-1111-4111-8111-111111111111"


class _FakeTrades:
    def __init__(
        self, executions: list[dict[str, Any]], *, open_deal: bool = False
    ) -> None:
        self.executions = executions
        self.open_deal = open_deal

    async def get_trade_executions(self, deal_id: str) -> list[dict[str, Any]]:
        return self.executions

    async def is_open_deal(self, deal_id: str) -> bool:
        return self.open_deal


class _FakeBuilder:
    calls: list[tuple[tuple[str, int | None], ...]] = []
    build_calls: list[tuple[int, int]] = []
    warmup_candles = 0

    def __init__(self, symbol: str, timeframe: str) -> None:
        self.symbol = symbol
        self.timeframe = timeframe

    async def collect_versioned_strategy_requirements(
        self,
        references: list[tuple[str, int | None]],
    ) -> list[str]:
        self.calls.append(tuple(references))
        return list(
            dict.fromkeys(
                slug
                for slug, _version in references
                if slug not in {"missing_strategy", "momentum-confirmation"}
            )
        )

    async def build(
        self,
        indicators: Any,
        candles: list[ReplayIndicatorCandle],
        replay_start_index: int,
    ) -> list[dict[str, Any]]:
        self.build_calls.append((len(candles), replay_start_index))
        return [
            {
                "key": f"{self.symbol}:{self.timeframe}:ema",
                "label": "EMA 20",
                "pane": "price",
                "renderer": "line",
                "color": "#B7791F",
                "values": [
                    {
                        "time": candles[replay_start_index].timestamp,
                        "value": 100.0,
                    }
                ],
            }
        ]

    def required_warmup_candles(self) -> int:
        return self.warmup_candles


def _execution(
    strategy_name: str | None,
    *,
    strategy_slug: str | None = None,
    strategy_version: int | None = None,
) -> dict[str, Any]:
    return {
        "deal_id": DEAL_ID,
        "symbol": "BTC/USDT",
        "side": "buy",
        "role": "base_order",
        "timestamp": "1700000000000",
        "strategy_name": strategy_name,
        "strategy_slug": strategy_slug,
        "strategy_version": strategy_version,
        "timeframe": "1m",
    }


def _candle(index: int) -> ReplayIndicatorCandle:
    price = 100.0 + index
    return ReplayIndicatorCandle(
        timestamp=1_700_000_000_000 + index * 60_000,
        open=price,
        high=price,
        low=price,
        close=price,
        volume=10.0,
    )


@pytest.mark.asyncio
async def test_replay_indicators_return_series_for_persisted_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deals with a ledger strategy return indicator overlays."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    service = TradeReplayIndicatorService(_FakeTrades([_execution("ema20_swing")]))

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["source"] == "execution_ledger"
    assert payload["timeframe"] == "1h"
    assert payload["strategies"] == ["ema20_swing"]
    assert payload["indicators"][0]["label"] == "EMA 20"
    assert _FakeBuilder.calls == [(("ema20_swing", None),)]


@pytest.mark.asyncio
async def test_open_replay_includes_current_dca_indicators_before_first_safety_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External base entries still display the active recovery strategy."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0

    async def fake_config() -> dict[str, Any]:
        return {"dca_strategy": "ema_low"}

    service = TradeReplayIndicatorService(
        _FakeTrades([_execution("momentum-confirmation")], open_deal=True),
        config_snapshot_provider=fake_config,
    )

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["source"] == "execution_ledger_and_active_dca"
    assert payload["strategies"] == ["ema_low"]
    assert payload["indicators"][0]["label"] == "EMA 20"
    assert _FakeBuilder.calls == [(("momentum-confirmation", None), ("ema_low", None))]


@pytest.mark.asyncio
async def test_closed_replay_does_not_show_current_dca_strategy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing today's config must not rewrite a closed deal's overlays."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0

    async def fake_config() -> dict[str, Any]:
        raise AssertionError("closed deals must not load current config")

    service = TradeReplayIndicatorService(
        _FakeTrades([_execution("ema20_swing")]),
        config_snapshot_provider=fake_config,
    )

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["source"] == "execution_ledger"
    assert payload["strategies"] == ["ema20_swing"]
    assert _FakeBuilder.calls == [(("ema20_swing", None),)]


# Value: protects=versioned ledger rows replay against their exact
# immutable graph snapshot, with duplicate references deduped and
# unparseable versions degrading to None instead of dropping or
# duplicating the reference; fails_when=_execution_strategy_references
# stops coercing string versions, accepts bad versions as distinct
# errors, or loses its seen-set dedup; why_new=this test originally
# covered only a single clean version, so dedup and bad-version
# handling were unexercised; seam=none (injected fakes); no_claim=
# graph snapshot storage or chart rendering.
@pytest.mark.asyncio
async def test_replay_indicators_request_exact_persisted_strategy_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Versioned ledger rows replay against their immutable graph snapshot."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    service = TradeReplayIndicatorService(
        _FakeTrades(
            [
                _execution(
                    "old-display-name",
                    strategy_slug="ema20_swing",
                    strategy_version=3,
                ),
                _execution(
                    "old-display-name",
                    strategy_slug="ema20_swing",
                    strategy_version=3,
                ),
                _execution(
                    "old-display-name",
                    strategy_slug="ema20_swing",
                    strategy_version="not-a-version",
                ),
                _execution(
                    "old-display-name",
                    strategy_slug="ema20_swing",
                    strategy_version="4",
                ),
            ]
        )
    )

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["strategies"] == ["ema20_swing"]
    assert _FakeBuilder.calls == [
        (("ema20_swing", 3), ("ema20_swing", None), ("ema20_swing", 4))
    ]


@pytest.mark.asyncio
async def test_replay_indicators_skip_missing_strategy_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unavailable strategies are skipped without failing available overlays."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    service = TradeReplayIndicatorService(
        _FakeTrades([_execution("missing_strategy"), _execution("ema20_swing")])
    )

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["strategies"] == ["ema20_swing"]
    assert payload["indicators"][0]["values"][0]["value"] == 100.0
    assert _FakeBuilder.calls == [(("missing_strategy", None), ("ema20_swing", None))]


@pytest.mark.asyncio
async def test_replay_indicators_load_warmup_before_visible_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Long EMAs get source history while chart output starts at visible candles."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 3
    service = TradeReplayIndicatorService(_FakeTrades([_execution("ema_swing")]))
    visible_start = 1_700_000_000_000
    visible_end = visible_start + 60 * 60 * 1000
    expected_start = visible_start - 3 * 60 * 60 * 1000

    async def fake_load_candles(
        deal_id: str,
        symbol: str,
        timerange: str,
        start_ms: int,
        end_ms: int,
        *,
        visible_start_ms: int | None = None,
    ) -> list[ReplayIndicatorCandle]:
        assert start_ms == expected_start
        assert end_ms == visible_end
        assert visible_start_ms == visible_start
        return [
            ReplayIndicatorCandle(
                timestamp=expected_start + index * 60 * 60 * 1000,
                open=100.0 + index,
                high=100.0 + index,
                low=100.0 + index,
                close=100.0 + index,
                volume=10.0,
            )
            for index in range(5)
        ]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID,
        "1h",
        visible_start,
        visible_end,
    )

    assert payload["strategies"] == ["ema_swing"]
    assert payload["indicators"][0]["values"][0]["time"] == visible_start
    assert _FakeBuilder.build_calls == [(5, 3)]


@pytest.mark.asyncio
async def test_replay_indicators_legacy_deal_without_strategy_metadata_is_empty() -> (
    None
):
    """Value: protects=post-removal replay contract (executions without strategy
    metadata render no overlays and never fall back to the runtime config);
    fails_when=a legacy config backfill is reintroduced or a config snapshot is
    consulted for a strategy-less deal; why_new=the backfill tests were removed
    with the backfill and no remaining test feeds a strategy-less execution;
    seam=none; no_claim=does not assert chart rendering."""
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0

    async def refuse_config_snapshot() -> dict[str, Any]:
        raise AssertionError("config snapshot must not backfill legacy strategies")

    service = TradeReplayIndicatorService(
        _FakeTrades([_execution(None)]),
        config_snapshot_provider=refuse_config_snapshot,
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_006_000
    )

    assert payload["strategies"] == []
    assert payload["indicators"] == []
    assert payload["source"] == "execution_ledger"
    assert _FakeBuilder.calls == []


# Value: protects=the Phase 6g lazy default: constructing with no trades
# collaborator resolves service.ledger.Trades at construction, not at
# module import; fails_when=replay regrows a module-level ledger import
# or the trades-is-None default is dropped; why_new=every other test
# injects a fake, so the default-construction path was unexercised;
# seam=none (direct construction); no_claim=ledger database behaviour.
def test_default_constructor_resolves_ledger_trades_lazily() -> None:
    from service.ledger import Trades

    service = TradeReplayIndicatorService()

    assert isinstance(service.trades, Trades)
    assert service._config_snapshot_provider == service._load_config_snapshot


# Value: protects=the get_indicators parse guard: a non-UUID deal id,
# non-numeric timestamps and an end <= start range return the empty
# payload without touching the ledger or strategy builder;
# fails_when=the UUID/float coercion or range check is dropped or the
# except clause narrows; why_new=existing tests only pass well-formed
# identifiers and ranges; seam=none (injected fakes); no_claim=chart
# rendering for valid ranges.
@pytest.mark.parametrize(
    ("deal_id", "start", "end"),
    [
        ("not-a-uuid", 1_700_000_000_000, 1_700_000_060_000),
        (DEAL_ID, "not-a-number", 1_700_000_060_000),
        (DEAL_ID, 1_700_000_060_000, 1_700_000_000_000),
        (DEAL_ID, 1_700_000_000_000, 1_700_000_000_000),
    ],
)
@pytest.mark.asyncio
async def test_get_indicators_rejects_invalid_identifiers_and_inverted_ranges(
    deal_id: str, start: Any, end: Any
) -> None:
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    service = TradeReplayIndicatorService(_FakeTrades([_execution("ema20_swing")]))

    payload = await service.get_indicators(deal_id, "1h", start, end)

    assert payload == {
        "indicators": [],
        "strategies": [],
        "timeframe": "1h",
        "source": "execution_ledger",
    }
    assert _FakeBuilder.calls == []


# Value: protects=the active-DCA error handler: a failing, missing or
# blank config snapshot for an open deal keeps the ledger overlays and
# the execution_ledger source instead of crashing or inventing a
# strategy; fails_when=_active_dca_strategy stops catching provider
# errors or treats a blank/missing dca_strategy as a strategy;
# why_new=the open-deal test only covers a successful provider;
# seam=none (injected provider); no_claim=runtime Config behaviour.
@pytest.mark.parametrize("provider_kind", ["raise", "missing", "blank"])
@pytest.mark.asyncio
async def test_open_replay_active_dca_provider_failure_keeps_ledger_overlays(
    monkeypatch: pytest.MonkeyPatch, provider_kind: str
) -> None:
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0

    async def provider() -> dict[str, Any]:
        if provider_kind == "raise":
            raise RuntimeError("config down")
        if provider_kind == "missing":
            return {}
        return {"dca_strategy": "  "}

    service = TradeReplayIndicatorService(
        _FakeTrades([_execution("ema20_swing")], open_deal=True),
        config_snapshot_provider=provider,
    )

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["source"] == "execution_ledger"
    assert payload["strategies"] == ["ema20_swing"]
    assert payload["indicators"][0]["label"] == "EMA 20"
    assert _FakeBuilder.calls == [(("ema20_swing", None),)]


# Value: protects=_load_candles source selection: archived rows win and
# are merged with a >-60s ticker warmup capped at the visible start,
# while a deal with no archived rows falls back to a single ticker
# query over the whole range; fails_when=the archived-first branch,
# warmup bounds/operators, or ticker fallback order changes;
# why_new=every get_indicators test stubs _load_candles outright;
# seam=none (instance-level _query_rows/_rows_to_candles fakes);
# no_claim=real SQL or resampling (covered separately).
@pytest.mark.asyncio
async def test_load_candles_archived_first_then_ticker_fallback() -> None:
    service = TradeReplayIndicatorService(_FakeTrades([]))
    calls: list[dict[str, Any]] = []
    seen_rows: list[list[dict[str, Any]]] = []

    async def fake_query_rows(**kwargs: Any) -> list[dict[str, Any]]:
        calls.append(kwargs)
        if kwargs["table_name"] == "tradereplaycandles":
            return [{"timestamp": "1500000"}]
        if kwargs.get("end_ms") == 1_500_000:
            return [{"timestamp": "940000"}]
        return [{"timestamp": "900000"}]

    def fake_rows_to_candles(
        rows: list[dict[str, Any]], _timerange: str
    ) -> list[ReplayIndicatorCandle]:
        seen_rows.append(list(rows))
        return [
            ReplayIndicatorCandle(
                timestamp=int(rows[0]["timestamp"]),
                open=1.0,
                high=1.0,
                low=1.0,
                close=1.0,
                volume=1.0,
            )
        ]

    service._query_rows = fake_query_rows  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
    service._rows_to_candles = fake_rows_to_candles  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]

    archived = await service._load_candles(
        DEAL_ID, "BTC/USDT", "1h", 1_000_000, 2_000_000, visible_start_ms=1_500_000
    )
    assert calls == [
        {
            "table_name": "tradereplaycandles",
            "identity_column": "deal_id",
            "identity_value": DEAL_ID,
            "start_ms": 1_000_000,
            "end_ms": 2_000_000,
            "start_operator": ">=",
        },
        {
            "table_name": "tickers",
            "identity_column": "symbol",
            "identity_value": "BTC/USDT",
            "start_ms": 940_000,
            "end_ms": 1_500_000,
            "start_operator": ">",
        },
    ]
    assert seen_rows == [[{"timestamp": "940000"}, {"timestamp": "1500000"}]]
    assert archived[0].timestamp == 940_000

    calls.clear()
    seen_rows.clear()

    async def fake_query_rows_no_archive(**kwargs: Any) -> list[dict[str, Any]]:
        calls.append(kwargs)
        if kwargs["table_name"] == "tradereplaycandles":
            return []
        return [{"timestamp": "900000"}]

    service._query_rows = fake_query_rows_no_archive  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
    fallback = await service._load_candles(
        DEAL_ID, "BTC/USDT", "1h", 1_000_000, 2_000_000, visible_start_ms=1_500_000
    )
    assert calls == [
        {
            "table_name": "tradereplaycandles",
            "identity_column": "deal_id",
            "identity_value": DEAL_ID,
            "start_ms": 1_000_000,
            "end_ms": 2_000_000,
            "start_operator": ">=",
        },
        {
            "table_name": "tickers",
            "identity_column": "symbol",
            "identity_value": "BTC/USDT",
            "start_ms": 940_000,
            "end_ms": 2_000_000,
            "start_operator": ">",
        },
    ]
    assert seen_rows == [[{"timestamp": "900000"}]]
    assert fallback[0].timestamp == 900_000


# Value: protects=_query_rows allowlist and error handler: unapproved
# tables/identity columns return [] without opening a connection, and
# an ORM failure returns [] instead of propagating;
# fails_when=the allowlist widens or BaseORMException escapes the
# query; why_new=_query_rows was only ever stubbed by callers, never
# exercised directly; seam=none (Tortoise.get_connection patched);
# no_claim=real SQL results.
@pytest.mark.asyncio
async def test_query_rows_rejects_unapproved_tables_and_swallows_orm_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tortoise.exceptions import BaseORMException

    service = TradeReplayIndicatorService(_FakeTrades([]))

    def no_connection(_name: str) -> Any:
        raise AssertionError("unapproved query must not open a connection")

    monkeypatch.setattr("tortoise.Tortoise.get_connection", no_connection)
    assert (
        await service._query_rows(
            table_name="closedtrades",
            identity_column="deal_id",
            identity_value=DEAL_ID,
            start_ms=0,
            end_ms=1,
            start_operator=">=",
        )
        == []
    )
    assert (
        await service._query_rows(
            table_name="tickers",
            identity_column="open",
            identity_value="BTC/USDT",
            start_ms=0,
            end_ms=1,
            start_operator=">",
        )
        == []
    )

    class _FailingConnection:
        async def execute_query_dict(self, *_args: Any, **_kwargs: Any) -> Any:
            raise BaseORMException("boom")

    monkeypatch.setattr(
        "tortoise.Tortoise.get_connection", lambda _name: _FailingConnection()
    )
    assert (
        await service._query_rows(
            table_name="tickers",
            identity_column="symbol",
            identity_value="BTC/USDT",
            start_ms=0,
            end_ms=1,
            start_operator=">",
        )
        == []
    )


# Value: protects=_fetch_exchange_archive_rows returns [] without
# constructing an Exchange or attempting a network fetch when the
# configured exchange name is missing, empty, or only whitespace;
# fails_when=the blank-exchange guard is dropped or the exchange is
# constructed before the guard; why_new=every other archive path was
# stubbed at _query_rows/_load_candles, so this early return was
# unexercised; seam=none (patched Config and Exchange factories);
# no_claim=exchange candle filtering or error handling for a named
# exchange.
@pytest.mark.parametrize("snapshot", [{}, {"exchange": ""}, {"exchange": "   "}])
@pytest.mark.asyncio
async def test_fetch_exchange_archive_rows_returns_empty_for_blank_exchange(
    monkeypatch: pytest.MonkeyPatch, snapshot: dict[str, Any]
) -> None:
    from service.analytics.replay import _fetch_exchange_archive_rows

    class _FakeConfig:
        @classmethod
        async def instance(cls) -> Any:
            config = cls()

            def _snapshot() -> dict[str, Any]:
                return snapshot

            config.snapshot = _snapshot  # diff-guard-ok: test fake injection attribute assignment; suppression intentional  # type: ignore[method-assign]
            return config

    class _ExplodingExchange:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("Exchange must not be constructed")

    monkeypatch.setattr("service.config.settings.Config", _FakeConfig)
    monkeypatch.setattr(
        "service.orders.exchange.transport.Exchange", _ExplodingExchange
    )

    assert (
        await _fetch_exchange_archive_rows(
            "BTC/USDT", start_ms=1_000_000, end_ms=2_000_000
        )
        == []
    )


# Value: protects=resolve_replay_archive_window_ms falls back to
# open_date/close_date when executions are absent or only one side is
# present, applying the pre/post roll, and returns (None, None) for an
# inverted or missing fallback window; fails_when=the date fallback,
# the earliest-buy/latest-sell selection, or the inverted-window guard
# is dropped; why_new=the archive window was only ever reached through
# archive_replay_candles_for_deal, never directly with date-only or
# one-sided executions; seam=none (patched model.TradeExecutions
# query); no_claim=real SQL or archive persistence.
@pytest.mark.parametrize(
    ("executions", "open_date", "close_date", "expected"),
    [
        (
            [],
            1_700_000_000_000,
            1_700_003_600_000,
            (1_699_827_200_000, 1_700_349_200_000),
        ),
        (
            [{"side": "buy", "timestamp": "1700000100000"}],
            1,
            1_700_003_600_000,
            (1_699_827_300_000, 1_700_349_200_000),
        ),
        (
            [
                {"side": "sell", "timestamp": 1_700_002_000_000},
                {"side": "sell", "timestamp": 1_700_003_000_000},
            ],
            1_700_000_000_000,
            1,
            (1_699_827_200_000, 1_700_348_600_000),
        ),
        (([]), 2_000_000_000_000, 1_000_000_000_000, (None, None)),
        (([]), None, None, (None, None)),
    ],
)
@pytest.mark.asyncio
async def test_resolve_replay_archive_window_ms_falls_back_to_dates(
    monkeypatch: pytest.MonkeyPatch,
    executions: list[dict[str, Any]],
    open_date: Any,
    close_date: Any,
    expected: tuple[int | None, int | None],
) -> None:
    from service.analytics.replay import resolve_replay_archive_window_ms

    class _FakeQuery:
        def __init__(self, rows: list[dict[str, Any]]) -> None:
            self._rows = rows

        def using_db(self, _conn: Any) -> _FakeQuery:
            return self

        async def values(self, *_fields: str) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeTradeExecutions:
        @classmethod
        def filter(cls, **_kwargs: Any) -> _FakeQuery:
            return _FakeQuery(executions)

    monkeypatch.setattr("model.TradeExecutions", _FakeTradeExecutions)

    assert (
        await resolve_replay_archive_window_ms(
            DEAL_ID, open_date=open_date, close_date=close_date
        )
        == expected
    )


# Value: protects=get_indicators returns a payload with the resolved
# strategies but no indicators when no candles load, instead of an
# empty _empty payload that would also drop the strategy list or
# crash in the builder; fails_when=the no-candles early return is
# dropped or it reuses _empty; why_new=every get_indicators test
# stubs _load_candles to return candles; seam=none (injected fakes);
# no_claim=real candle loading or indicator computation.
@pytest.mark.asyncio
async def test_get_indicators_returns_strategies_without_candles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    service = TradeReplayIndicatorService(_FakeTrades([_execution("ema20_swing")]))

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return []

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload == {
        "indicators": [],
        "strategies": ["ema20_swing"],
        "timeframe": "1h",
        "source": "execution_ledger",
    }
    assert _FakeBuilder.build_calls == []


# Value: protects=_rows_to_candles returns [] for no rows and for a
# timerange resampling rejects, and converts numeric rows by
# aggregating into the requested timeframe (first open, max high, min
# low, last close, summed volume); fails_when=the empty/None guards
# are dropped or the resample/conversion fields change; why_new=
# _load_candles tests stub _rows_to_candles outright, so the real
# conversion was unexercised; seam=none (direct static call);
# no_claim=database row fetching.
def test_rows_to_candles_empty_rejected_timerange_and_aggregation() -> None:
    assert TradeReplayIndicatorService._rows_to_candles([], "1h") == []

    base = 1_699_999_200_000
    rows = [
        {
            "timestamp": base,
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 10.0,
        },
        {
            "timestamp": base + 60_000,
            "open": 100.5,
            "high": 102.0,
            "low": 100.0,
            "close": 101.5,
            "volume": 5.0,
        },
    ]
    assert TradeReplayIndicatorService._rows_to_candles(rows, "bogus") == []
    assert TradeReplayIndicatorService._rows_to_candles(rows, "1h") == [
        ReplayIndicatorCandle(
            timestamp=base,
            open=100.0,
            high=102.0,
            low=99.0,
            close=101.5,
            volume=15.0,
        )
    ]
    assert TradeReplayIndicatorService._rows_to_candles(rows, "1m") == [
        ReplayIndicatorCandle(
            timestamp=base,
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.5,
            volume=10.0,
        ),
        ReplayIndicatorCandle(
            timestamp=base + 60_000,
            open=100.5,
            high=102.0,
            low=100.0,
            close=101.5,
            volume=5.0,
        ),
    ]


# Value: protects=_score_archive_timestamps inverted-window branch:
# when the normalized end precedes the normalized start, completeness
# is 0 but density and recency still report the actual timestamps
# instead of building an impossible expected range;
# fails_when=the normalized_end < normalized_start guard is dropped or
# completeness is computed from an empty/reversed expected set;
# why_new=no test exercised _score_archive_timestamps directly, only
# through archive_replay_candles_for_deal paths that never invert;
# seam=none (direct function call); no_claim=archive persistence or
# exchange repair decisions built on the score.
def test_score_archive_timestamps_inverted_window_reports_density_and_recency() -> None:
    from service.analytics.replay import _score_archive_timestamps

    assert _score_archive_timestamps(
        {0, 60_000, 120_000}, start_ms=120_000, end_ms=60_000, timeframe_ms=60_000
    ) == (0, 3, 120_000)
    # Ceil-normalized start (120_000) still precedes floor-normalized
    # end (60_000) for an unaligned inverted window.
    assert _score_archive_timestamps(
        {60_000}, start_ms=61_000, end_ms=119_000, timeframe_ms=60_000
    ) == (0, 1, 60_000)


# Value: protects=get_indicators symbol guard (replay.py:550-552): an
# execution ledger with a strategy but no, blank, whitespace-only, or
# missing symbol returns the empty payload without consulting the
# strategy builder or loading candles;
# fails_when=the `not symbol` half of the guard is dropped and a
# symbol-less deal reaches the builder with a None symbol;
# why_new=the legacy no-strategy test keeps a valid symbol, so the
# symbol guard itself was unexercised;
# seam=none (injected fakes); no_claim=indicator computation for
# deals that do carry a symbol.
@pytest.mark.parametrize(
    ("symbol", "omit_symbol"),
    [("", False), ("   ", False), (None, False), (None, True)],
)
@pytest.mark.asyncio
async def test_get_indicators_no_or_blank_symbol_returns_empty(
    monkeypatch: pytest.MonkeyPatch, symbol: Any, omit_symbol: bool
) -> None:
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    execution = _execution("ema20_swing")
    if omit_symbol:
        execution.pop("symbol")
    else:
        execution["symbol"] = symbol
    service = TradeReplayIndicatorService(_FakeTrades([execution]))

    async def refuse_load_candles(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("symbol-less deals must not load candles")

    monkeypatch.setattr(service, "_load_candles", refuse_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload == {
        "indicators": [],
        "strategies": [],
        "timeframe": "1h",
        "source": "execution_ledger",
    }
    assert _FakeBuilder.calls == []
    assert _FakeBuilder.build_calls == []


# Value: protects=get_indicators legacy collector fallback
# (replay.py:554-563): when the builder has no callable
# collect_versioned_strategy_requirements, strategy names are loaded
# via collect_strategy_requirements(*strategies) and overlays still
# build; fails_when=getattr is replaced by a direct versioned call
# or the callable() check is dropped, crashing legacy builders;
# why_new=every existing get_indicators test patches in _FakeBuilder,
# which always defines the versioned collector;
# seam=none (injected fake builder); no_claim=real strategy loading.
@pytest.mark.asyncio
async def test_get_indicators_legacy_collector_fallback_when_versioned_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _LegacyBuilder(_FakeBuilder):
        legacy_calls: list[tuple[str, ...]] = []
        collect_versioned_strategy_requirements = None

        async def collect_strategy_requirements(self, *strategies: str) -> list[str]:
            self.legacy_calls.append(tuple(strategies))
            return list(strategies)

    _LegacyBuilder.legacy_calls = []
    _LegacyBuilder.build_calls = []
    _LegacyBuilder.warmup_candles = 0
    _FakeBuilder.calls = []
    service = TradeReplayIndicatorService(_FakeTrades([_execution("ema20_swing")]))

    async def fake_load_candles(
        *args: Any, **kwargs: Any
    ) -> list[ReplayIndicatorCandle]:
        return [_candle(0), _candle(1)]

    monkeypatch.setattr(service, "_load_candles", fake_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _LegacyBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload["strategies"] == ["ema20_swing"]
    assert payload["indicators"][0]["label"] == "EMA 20"
    assert _LegacyBuilder.legacy_calls == [("ema20_swing",)]
    assert _FakeBuilder.calls == []


# Value: protects=get_indicators no-loaded-strategies payload
# (replay.py:564-565): when the collector resolves to no strategies,
# the requested strategy names are still reported with no indicators
# and candle loading is skipped, rather than returning _empty (which
# would drop the names) or building overlays;
# fails_when=the `if not loaded_strategies` branch is dropped or it
# reuses _empty; why_new=the missing-strategy test keeps one valid
# strategy, so a fully unloaded collector was unexercised;
# seam=none (injected fakes); no_claim=why a strategy failed to load.
@pytest.mark.asyncio
async def test_get_indicators_no_loaded_strategies_keeps_names_without_candles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeBuilder.calls = []
    _FakeBuilder.build_calls = []
    _FakeBuilder.warmup_candles = 0
    service = TradeReplayIndicatorService(_FakeTrades([_execution("missing_strategy")]))

    async def refuse_load_candles(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unloaded strategies must not load candles")

    monkeypatch.setattr(service, "_load_candles", refuse_load_candles)
    monkeypatch.setattr(
        "service.strategies.charts.StrategyChartIndicatorBuilder", _FakeBuilder
    )

    payload = await service.get_indicators(
        DEAL_ID, "1h", 1_700_000_000_000, 1_700_000_060_000
    )

    assert payload == {
        "indicators": [],
        "strategies": ["missing_strategy"],
        "timeframe": "1h",
        "source": "execution_ledger",
    }
    assert _FakeBuilder.calls == [(("missing_strategy", None),)]
    assert _FakeBuilder.build_calls == []


# Value: protects=ReplayIndicatorData as the Indicators data source:
# get_data_for_pair and get_data_for_pair_by_days return the stored
# frame, get_latest_timestamp_for_pair reports its max timestamp
# (None when empty), and resample_data delegates to
# resample_ohlcv_data including its None for a rejected timerange;
# fails_when=any accessor returns a copy/mutated frame, the empty
# guard is dropped, or resampling is reimplemented locally;
# why_new=ReplayIndicatorData was only ever constructed inside
# get_indicators, never asserted directly;
# seam=none (direct construction); no_claim=indicator computation
# on top of the frame.
@pytest.mark.asyncio
async def test_replay_indicator_data_get_data_latest_and_resample() -> None:
    import pandas as pd

    frame = TradeReplayIndicatorService._candles_to_dataframe([_candle(0), _candle(1)])
    data = ReplayIndicatorData(frame)

    assert await data.get_data_for_pair("BTC/USDT", "1h", 10) is frame
    assert await data.get_data_for_pair_by_days("BTC/USDT", 7) is frame
    assert await data.get_latest_timestamp_for_pair("BTC/USDT") == 1_700_000_060_000.0

    empty = ReplayIndicatorData(pd.DataFrame())
    assert await empty.get_latest_timestamp_for_pair("BTC/USDT") is None

    resampled = data.resample_data(frame, "1h")
    assert resampled is not None
    assert len(resampled) == 1
    assert resampled.iloc[0]["open"] == 100.0
    assert resampled.iloc[0]["high"] == 101.0
    assert resampled.iloc[0]["low"] == 100.0
    assert resampled.iloc[0]["close"] == 101.0
    assert resampled.iloc[0]["volume"] == 20.0
    assert data.resample_data(frame, "bogus") is None
