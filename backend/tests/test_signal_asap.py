import asyncio
import types
from typing import Any

import pytest
import signals.asap as asap_module
from service.signals.admission import (
    SignalAdmissionBatch,
    SignalAdmissionDecision,
    SignalAdmissionLease,
    execute_signal_entry_batch,
)
from signals.asap import SignalPlugin, SymbolSelectionResult


@pytest.mark.asyncio
async def test_asap_run_uses_shared_admission_batch(monkeypatch) -> None:
    watcher_queue = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)

    monkeypatch.setattr(asap_module, "get_active_open_symbols", _async_symbols([]))

    # Force one iteration by flipping status after first sleep.
    async def fake_sleep(seconds: int) -> None:
        if seconds == 5:
            plugin.status = False

    monkeypatch.setattr(asap_module.asyncio, "sleep", fake_sleep)

    # Bypass internal checks and provide two passing symbols.
    async def fake_check_max_bots() -> None:
        return False

    async def fake_get_new_symbol_list(*_args) -> SymbolSelectionResult:
        return SymbolSelectionResult(
            symbols=("ETH/USDT", "BTC/USDT"),
            reason_code="ready",
        )

    async def fake_check_entry_point(_symbol) -> None:
        return True

    captured: dict[str, list[str]] = {}

    async def fake_resolve_signal_admission_batch(
        _config,
        _statistic,
        _autopilot,
        candidate_symbols,
    ) -> SignalAdmissionBatch:
        captured["candidate_symbols"] = list(candidate_symbols)
        return SignalAdmissionBatch(
            decisions=[
                SignalAdmissionDecision(
                    symbol="ETH/USDT",
                    admitted=False,
                    reason_code="skipped_ranked_out",
                    memory_status="fresh",
                    trust_direction="neutral",
                    trust_score=50.0,
                    available_slots=1,
                    competing_candidates=2,
                ),
                SignalAdmissionDecision(
                    symbol="BTC/USDT",
                    admitted=True,
                    reason_code="admitted_trust_priority",
                    memory_status="fresh",
                    trust_direction="favored",
                    trust_score=75.0,
                    available_slots=1,
                    competing_candidates=2,
                ),
            ]
        )

    monkeypatch.setattr(plugin, "_SignalPlugin__check_max_bots", fake_check_max_bots)
    monkeypatch.setattr(
        plugin, "_SignalPlugin__get_new_symbol_list", fake_get_new_symbol_list
    )
    monkeypatch.setattr(
        plugin, "_SignalPlugin__check_entry_point", fake_check_entry_point
    )
    monkeypatch.setattr(
        asap_module,
        "resolve_signal_admission_batch",
        fake_resolve_signal_admission_batch,
    )

    async def fake_resolve_signal_entry_orders(
        _config,
        _statistic,
        _autopilot,
        admitted_symbols,
        *,
        signal_name,
        strategy_name,
        timeframe,
    ) -> dict[str, types.SimpleNamespace]:
        assert admitted_symbols == ["BTC/USDT"]
        assert signal_name == "asap"
        assert strategy_name is None
        assert timeframe == "1m"
        return {
            "BTC/USDT": types.SimpleNamespace(
                symbol="BTC/USDT",
                order_size=17.5,
                baseline_order_size=10.0,
                suggested_order_size=17.5,
                entry_size_applied=True,
                reason_code="quick_profitable_closes",
                memory_status="fresh",
                trust_direction="favored",
                trust_score=75.0,
                signal_name="asap",
                strategy_name=None,
                strategy_slug=None,
                strategy_version=None,
                timeframe="1m",
                metadata_json='{"entry_sizing":{"applied":true}}',
            )
        }

    monkeypatch.setattr(
        asap_module,
        "resolve_signal_entry_orders",
        fake_resolve_signal_entry_orders,
    )

    orders = []

    async def fake_receive_buy_order(order, _config) -> None:
        orders.append(order)

    plugin.order_lifecycle = types.SimpleNamespace(
        receive_buy_order=fake_receive_buy_order
    )

    await plugin.run({"bo": 10})

    assert captured["candidate_symbols"] == ["ETH/USDT", "BTC/USDT"]
    assert len(orders) == 1
    assert orders[0]["symbol"] == "BTC/USDT"
    assert orders[0]["ordersize"] == 17.5
    assert orders[0]["baseline_order_size"] == 10.0
    assert orders[0]["entry_size_applied"] is True
    assert orders[0]["metadata_json"] == '{"entry_sizing":{"applied":true}}'
    queued_symbols = await watcher_queue.get()
    assert queued_symbols == ["BTC/USDT"]


@pytest.mark.asyncio
async def test_asap_releases_admission_when_watcher_queue_fails() -> None:
    """History preparation failures must not reserve a bot slot forever."""

    class FailingQueue(asyncio.Queue):
        async def put(self, item: Any) -> None:
            raise RuntimeError(f"queue unavailable for {item}")

    class RecordingLease(SignalAdmissionLease):
        def __init__(self) -> None:
            super().__init__(["BTC/USDT"])
            self.released = False

        async def release(self) -> None:
            self.released = True
            await super().release()

    lease = RecordingLease()
    batch = SignalAdmissionBatch(
        decisions=[
            SignalAdmissionDecision(
                symbol="BTC/USDT",
                admitted=True,
                reason_code="admitted_available_slot",
                memory_status="baseline",
                trust_direction="neutral",
                trust_score=None,
                available_slots=1,
                competing_candidates=1,
            )
        ],
        lease=lease,
    )
    plugin = SignalPlugin(FailingQueue())

    async def resolve_admission(*_args, **_kwargs) -> SignalAdmissionBatch:
        return batch

    async def resolve_entry_orders(*_args, **_kwargs) -> dict[str, Any]:
        raise AssertionError("Sizing must not run after watcher queue failure")

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await execute_signal_entry_batch(
            {},
            plugin.statistic,
            plugin.autopilot,
            plugin.watcher_queue,
            plugin.order_lifecycle,
            ["BTC/USDT"],
            signal_name="asap",
            strategy_name=None,
            timeframe="1m",
            botname_factory=lambda symbol: f"asap_{symbol}",
            admission_resolver=resolve_admission,
            entry_order_resolver=resolve_entry_orders,
        )

    assert lease.released is True


def _async_symbols(symbols: list[str]):
    async def _inner() -> list[str]:
        return list(symbols)

    return _inner


def _async_value(value):
    async def _inner(*_args, **_kwargs):
        return value

    return _inner


async def _async_noop(*_args, **_kwargs) -> None:
    return None


@pytest.mark.asyncio
async def test_asap_skips_symbols_with_insufficient_history(monkeypatch) -> None:
    watcher_queue = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)
    plugin.config = {"symbol_list": "BTC/USDT"}
    plugin._strategy_timeframe = "1m"
    plugin._required_history_days = 30
    plugin._required_history_candles = 200

    async def fake_has_sufficient_resampled_history(*_args, **_kwargs) -> bool:
        return False

    async def fake_add_history_data_for_symbol(*_args, **_kwargs) -> bool:
        return True

    async def fake_get_resampled_history_candle_count(*_args, **_kwargs) -> int:
        return 120

    plugin.data = types.SimpleNamespace(
        has_sufficient_resampled_history=fake_has_sufficient_resampled_history,
        add_history_data_for_symbol=fake_add_history_data_for_symbol,
        get_resampled_history_candle_count=fake_get_resampled_history_candle_count,
    )

    result = await plugin._SignalPlugin__get_new_symbol_list(
        tuple(),
        plugin.config.get("symbol_list"),
        plugin._strategy_timeframe,
        plugin._required_history_days,
        plugin._required_history_candles,
    )

    assert result.symbols == tuple()
    assert result.reason_code == "insufficient_history"
    assert watcher_queue.empty() is True


@pytest.mark.asyncio
async def test_asap_fetches_symbol_list_with_async_http_client(monkeypatch) -> None:
    watcher_queue = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)
    captured: dict[str, Any] = {}

    class DummyResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, list[str]]:
            return {"pairs": ["BTC/USDT", "ETH/USDT"]}

    class DummyAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            captured["timeout"] = kwargs.get("timeout")

        async def __aenter__(self) -> "DummyAsyncClient":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type, tb  # Required by the async context-manager contract.
            return None

        async def get(self, url: str) -> DummyResponse:
            captured["url"] = url
            return DummyResponse()

    async def fail_to_thread(*_args, **_kwargs) -> None:
        raise AssertionError(
            "ASAP URL fetch should not offload sync HTTP via to_thread"
        )

    monkeypatch.setattr(asap_module.httpx, "AsyncClient", DummyAsyncClient)
    monkeypatch.setattr(asap_module.asyncio, "to_thread", fail_to_thread)

    result = await plugin._SignalPlugin__fetch_symbol_list_from_url(
        "https://example.invalid/pairs"
    )

    assert result == ["BTC/USDT", "ETH/USDT"]
    assert captured["url"] == "https://example.invalid/pairs"
    assert captured["timeout"] == 10.0


@pytest.mark.asyncio
async def test_asap_missing_symbol_list_logs_app_config_message(monkeypatch) -> None:
    watcher_queue = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)
    plugin.config = {}
    captured: list[str] = []

    def fake_error(message: str, *args: object) -> None:
        captured.append(message % args if args else message)

    monkeypatch.setattr(asap_module.logging, "error", fake_error)

    result = await plugin._SignalPlugin__get_new_symbol_list(
        tuple(),
        plugin.config.get("symbol_list"),
        "1m",
        30,
        200,
    )

    assert result.symbols == tuple()
    assert result.reason_code == "missing_config"
    assert len(captured) == 1
    assert "config.ini" not in captured[0]
    assert "app configuration" in captured[0]


@pytest.mark.asyncio
async def test_asap_run_does_not_log_stale_config_ini_message(monkeypatch) -> None:
    watcher_queue = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)
    captured: list[str] = []

    async def fake_sleep(seconds: int) -> None:
        if seconds == 5:
            plugin.status = False

    async def fake_check_max_bots() -> None:
        return False

    async def fake_get_new_symbol_list(*_args) -> SymbolSelectionResult:
        return SymbolSelectionResult(
            symbols=tuple(),
            reason_code="insufficient_history",
        )

    def fake_error(message: str, *args: object) -> None:
        captured.append(message % args if args else message)

    monkeypatch.setattr(asap_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(asap_module, "get_active_open_symbols", _async_symbols([]))
    monkeypatch.setattr(plugin, "_SignalPlugin__check_max_bots", fake_check_max_bots)
    monkeypatch.setattr(
        plugin,
        "_SignalPlugin__get_new_symbol_list",
        fake_get_new_symbol_list,
    )
    monkeypatch.setattr(asap_module.logging, "error", fake_error)

    await plugin.run({"bo": 10})

    assert captured == []


@pytest.mark.asyncio
async def test_accumulation_asap_uses_entry_adapter_without_classic_order(monkeypatch):
    from unittest.mock import AsyncMock

    from service.accumulation.entry import AccumulationEntryResult

    queue = asyncio.Queue()
    plugin = SignalPlugin(queue)
    classic = AsyncMock(side_effect=AssertionError("Must not enter classic DCA"))
    monkeypatch.setattr(plugin, "_SignalPlugin__prepare_runtime_settings", classic)
    entry = AsyncMock(
        return_value=(AccumulationEntryResult("BTC/USDC", "entry-1", "ENABLED"),)
    )
    plugin.accumulation_entry = types.SimpleNamespace(asap=entry)

    async def stop(_seconds):
        plugin.status = False

    monkeypatch.setattr(asap_module.asyncio, "sleep", stop)
    await plugin.run({"trade_mode": "accumulation"})
    assert await queue.get() == ["BTC/USDC"]
    entry.assert_awaited_once()
    classic.assert_not_awaited()
    await plugin.shutdown()


@pytest.mark.asyncio
async def test_accumulation_asap_rejects_disabled_runtime():
    plugin = SignalPlugin(asyncio.Queue())
    with pytest.raises(ValueError, match="not enabled"):
        await plugin.run({"trade_mode": "accumulation"})
    await plugin.shutdown()
