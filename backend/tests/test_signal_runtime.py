import asyncio
import types

import model
import pytest
import service.signals.admission as signal_runtime_module
from service.autopilot import SymbolAdmissionProfile
from service.signals.admission import (
    SignalAdmissionBatch,
    SignalAdmissionDecision,
    SignalAdmissionLease,
    SignalEntryOrderDecision,
    build_common_runtime_settings,
    build_signal_buy_intent,
    execute_signal_entry_batch,
    is_max_bots_reached,
    parse_signal_settings,
    resolve_max_bots_log_interval,
    resolve_signal_admission_batch,
    resolve_signal_entry_orders,
)


def test_parse_signal_settings_accepts_json_and_dict() -> None:
    expected = {"api_key": "x", "schema_version": 1}
    assert parse_signal_settings({"api_key": "x"}) == expected
    assert parse_signal_settings('{"api_key":"x"}') == expected


def test_serialize_typed_signal_settings_delegates_for_str_tag() -> None:
    """The typed write helper serializes str-tagged payloads canonically."""
    from service.signals.settings import serialize_typed_signal_settings

    assert serialize_typed_signal_settings("str", {"api_key": "x"}) == (
        '{"api_key":"x","schema_version":1}'
    )
    assert serialize_typed_signal_settings("str", '{"api_key":"x"}') == (
        '{"api_key":"x","schema_version":1}'
    )
    assert serialize_typed_signal_settings("str", "   ") == '{"schema_version":1}'
    assert serialize_typed_signal_settings("str", "{}") == '{"schema_version":1}'
    assert (
        serialize_typed_signal_settings(
            "str", {"api_key": "x", "feedback_enabled": True}
        )
        == '{"api_key":"x","schema_version":1}'
    )


@pytest.mark.parametrize("value_type", ["int", "float", "bool", ""])
def test_serialize_typed_signal_settings_rejects_non_str_tag(value_type: str) -> None:
    """A wrong storage type fails before any JSON validation runs."""
    from service.signals import SignalSettingsError, serialize_typed_signal_settings

    with pytest.raises(ValueError) as caught:
        serialize_typed_signal_settings(value_type, "{not json")
    assert str(caught.value) == "signal_settings must use config type 'str'."
    # The plain type error stays distinguishable from JSON/contract errors.
    assert not isinstance(caught.value, SignalSettingsError)


def test_serialize_typed_signal_settings_propagates_contract_errors() -> None:
    """Str-tagged invalid payloads keep their SignalSettingsError contract."""
    from service.signals.settings import (
        SignalSettingsError,
        serialize_typed_signal_settings,
    )

    with pytest.raises(SignalSettingsError, match="valid JSON"):
        serialize_typed_signal_settings("str", "{not json")
    with pytest.raises(SignalSettingsError, match="unknown fields"):
        serialize_typed_signal_settings("str", {"unknown": "field"})
    with pytest.raises(SignalSettingsError, match="schema_version"):
        serialize_typed_signal_settings("str", {"schema_version": 2})


@pytest.mark.parametrize(
    "raw_value",
    [
        {
            "websocket_url": "wss://signals.example/stream",
            "feedback_enabled": True,
            "lifecycle_feedback_enabled": True,
        },
        '{"websocket_url":"wss://signals.example/stream",'
        '"feedback_enabled":true,"lifecycle_feedback_enabled":true}',
    ],
)
def test_parse_signal_settings_discards_retired_feedback_options(raw_value) -> None:
    """Existing saved opt-ins must not affect signal intake or delivery."""
    assert parse_signal_settings(raw_value) == {
        "websocket_url": "wss://signals.example/stream",
        "schema_version": 1,
    }


def test_parse_signal_settings_rejects_removed_python_literal_fallback() -> None:
    with pytest.raises(ValueError):
        parse_signal_settings("{'api_key': 'x'}")


@pytest.mark.parametrize(
    "raw_value",
    [
        '["not", "an", "object"]',
        '{"headers":[]}',
        '{"allowed_signals":[true]}',
        '{"schema_version":2}',
        '{"unknown":"field"}',
    ],
)
def test_parse_signal_settings_rejects_invalid_contracts(raw_value: str) -> None:
    """Malformed settings should never silently become an empty object."""
    with pytest.raises(ValueError):
        parse_signal_settings(raw_value)


def test_build_common_runtime_settings_parses_shared_filters() -> None:
    runtime = build_common_runtime_settings(
        {
            "pair_denylist": "btc/usdt, eth/usdt",
            "pair_allowlist": "BTC/USDT,ETH/USDT",
            "volume": '{"size": 5, "range": "M"}',
            "timeframe": "15m",
        }
    )

    assert runtime.pair_denylist == ["BTC", "ETH"]
    assert runtime.pair_allowlist == ["BTC/USDT", "ETH/USDT"]
    assert runtime.volume == {"size": 5, "range": "M"}
    assert runtime.strategy_timeframe == "15m"


def test_build_common_runtime_settings_treats_false_string_lists_as_empty() -> None:
    runtime = build_common_runtime_settings(
        {
            "pair_denylist": False,
            "pair_allowlist": "false",
            "timeframe": "1m",
        }
    )

    assert runtime.pair_denylist is None
    assert runtime.pair_allowlist is None


def test_resolve_max_bots_log_interval_clamps_invalid_values() -> None:
    assert resolve_max_bots_log_interval({"max_bots_log_interval_sec": "0"}) == 1.0
    assert resolve_max_bots_log_interval({"max_bots_log_interval_sec": "bad"}) == 60.0


# Value: protects=pending_admission_boundary sharing the single admission
#     lock and reservation set through a live, read-only view;
#     fails_when=the view snapshots at entry, __contains__/__len__ drift
#     from the live set, pending_symbols returns the mutable set itself,
#     or the lock is not held for the whole body / not released on
#     exception; why_new=Phase 5c added this seam for accumulation entry
#     but only exercised pending_symbols on the happy path;
#     seam=none (module globals monkeypatched, as in _entry_service).
@pytest.mark.asyncio
async def test_pending_admission_boundary_exposes_live_read_only_view(
    monkeypatch,
) -> None:
    reservations = {"BTC/USDC"}
    lock = asyncio.Lock()
    monkeypatch.setattr(
        signal_runtime_module, "_PENDING_ADMISSION_SYMBOLS", reservations
    )
    monkeypatch.setattr(signal_runtime_module, "_PENDING_ADMISSION_LOCK", lock)

    async with signal_runtime_module.pending_admission_boundary() as pending:
        assert isinstance(pending.pending_symbols, frozenset)
        assert pending.pending_symbols == frozenset({"BTC/USDC"})
        assert "BTC/USDC" in pending
        assert "ETH/USDC" not in pending
        assert len(pending) == 1
        snapshot = pending.pending_symbols
        reservations.add("ETH/USDC")
        # Live read, not a snapshot taken at entry; the earlier copy
        # must not grow with the underlying set.
        assert pending.pending_symbols == frozenset({"BTC/USDC", "ETH/USDC"})
        assert len(pending) == 2
        assert snapshot == frozenset({"BTC/USDC"})

        async def _reenter():
            async with signal_runtime_module.pending_admission_boundary() as view:
                assert len(view) == 2
                return view.pending_symbols

        reentry = asyncio.create_task(_reenter())
        await asyncio.sleep(0.01)
        assert not reentry.done()

    assert await asyncio.wait_for(reentry, timeout=1) == frozenset(
        {"BTC/USDC", "ETH/USDC"}
    )
    assert not lock.locked()

    with pytest.raises(RuntimeError, match="boom"):
        async with signal_runtime_module.pending_admission_boundary():
            raise RuntimeError("boom")
    assert not lock.locked()


class _DummyOpenTradesModel:
    rows = []

    @classmethod
    def all(cls):
        return cls()

    async def values(self, *_args, **_kwargs):
        return list(self.rows)


class _DummyAccumulationModel:
    @classmethod
    def all(cls):
        return cls()

    def exclude(self, **kwargs):
        assert kwargs == {"state": "stopped"}
        return self

    async def values_list(self, *_args, **_kwargs):
        return []


class _DummyMemoryService:
    def __init__(self, profiles: dict[str, SymbolAdmissionProfile]) -> None:
        self._profiles = profiles

    def build_admission_profiles(
        self,
        symbols: list[str],
        *,
        enabled: bool,
    ) -> dict[str, SymbolAdmissionProfile]:
        assert enabled is True
        return {
            symbol: self._profiles[symbol]
            for symbol in symbols
            if symbol in self._profiles
        }


@pytest.fixture(autouse=True)
def _clear_signal_runtime_reservations(monkeypatch) -> None:
    signal_runtime_module._PENDING_ADMISSION_SYMBOLS.clear()
    monkeypatch.setattr(model, "AccumulationActivation", _DummyAccumulationModel)


@pytest.mark.asyncio
async def test_is_max_bots_reached_prefers_effective_autopilot_limit(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = [
        {"symbol": "BTC/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
        {"symbol": "ETH/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
    ]
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    statistic = types.SimpleNamespace(
        get_profit=_async_result(
            {
                "funds_locked": 120.0,
                "autopilot_effective_max_bots": 1,
            }
        )
    )
    autopilot = types.SimpleNamespace(resolve_runtime_state=_async_result({}))

    blocked = await is_max_bots_reached(
        {"max_bots": 5},
        statistic,
        autopilot,
    )

    assert blocked is True


@pytest.mark.asyncio
async def test_is_max_bots_reached_uses_active_open_trade_count(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = [
        {"symbol": "BTC/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
        {"symbol": "ETH/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
        {"symbol": "SOL/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
    ]
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    statistic = types.SimpleNamespace(get_profit=_async_result({}))
    autopilot = types.SimpleNamespace(resolve_runtime_state=_async_result({}))

    blocked = await is_max_bots_reached(
        {"max_bots": 2},
        statistic,
        autopilot,
    )

    assert blocked is True


@pytest.mark.asyncio
async def test_is_max_bots_reached_ignores_unsellable_open_trade_rows(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = [
        {"symbol": "BTC/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
        {
            "symbol": "ETH/USDT",
            "unsellable_amount": 0.42,
            "unsellable_reason": "minimum_notional",
        },
    ]
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    statistic = types.SimpleNamespace(get_profit=_async_result({}))
    autopilot = types.SimpleNamespace(resolve_runtime_state=_async_result({}))

    blocked = await is_max_bots_reached(
        {"max_bots": 2},
        statistic,
        autopilot,
    )

    assert blocked is False


@pytest.mark.asyncio
async def test_is_max_bots_reached_counts_active_flat_open_trades_toward_capacity(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = [
        {"symbol": "BTC/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
        {"symbol": "ETH/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
    ]
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    statistic = types.SimpleNamespace(get_profit=_async_result({}))
    autopilot = types.SimpleNamespace(resolve_runtime_state=_async_result({}))

    blocked = await is_max_bots_reached(
        {"max_bots": 2},
        statistic,
        autopilot,
    )

    assert blocked is True


@pytest.mark.asyncio
async def test_resolve_signal_admission_batch_prefers_favored_symbol(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = [
        {"symbol": "ADA/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
    ]
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    async def fake_memory_instance():
        return _DummyMemoryService(
            {
                "BTC/USDT": SymbolAdmissionProfile(
                    symbol="BTC/USDT",
                    memory_status="fresh",
                    trust_direction="favored",
                    trust_score=82.0,
                    reason_code="quick_profitable_closes",
                    uses_trust_ranking=True,
                ),
                "ETH/USDT": SymbolAdmissionProfile(
                    symbol="ETH/USDT",
                    memory_status="fresh",
                    trust_direction="neutral",
                    trust_score=51.0,
                    reason_code=None,
                    uses_trust_ranking=True,
                ),
            }
        )

    monkeypatch.setattr(
        signal_runtime_module.AutopilotMemoryService,
        "instance",
        staticmethod(fake_memory_instance),
    )

    batch = await resolve_signal_admission_batch(
        {"max_bots": 2, "autopilot": True},
        types.SimpleNamespace(
            get_profit=_async_result({"autopilot_effective_max_bots": 2})
        ),
        types.SimpleNamespace(resolve_runtime_state=_async_result({})),
        ["ETH/USDT", "BTC/USDT"],
    )

    assert batch.admitted_symbols == ["BTC/USDT"]
    decisions = {decision.symbol: decision for decision in batch.decisions}
    assert decisions["BTC/USDT"].reason_code == "admitted_trust_priority"
    assert decisions["BTC/USDT"].trust_direction == "favored"
    assert decisions["ETH/USDT"].reason_code == "skipped_ranked_out"
    assert decisions["ETH/USDT"].memory_status == "fresh"
    await batch.release()


@pytest.mark.asyncio
async def test_resolve_signal_admission_batch_respects_global_pause() -> None:
    batch = await resolve_signal_admission_batch(
        {"max_bots": 4, "trading_paused": True},
        types.SimpleNamespace(get_profit=_async_result({})),
        types.SimpleNamespace(resolve_runtime_state=_async_result({})),
        ["BTC/USDT", "ETH/USDT"],
    )

    assert batch.admitted_symbols == []
    assert [decision.reason_code for decision in batch.decisions] == [
        "skipped_global_pause",
        "skipped_global_pause",
    ]


@pytest.mark.asyncio
async def test_resolve_signal_admission_batch_falls_back_to_symbol_order_when_memory_is_not_fresh(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = [
        {"symbol": "ADA/USDT", "unsellable_amount": 0.0, "unsellable_reason": None},
    ]
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    async def fake_memory_instance():
        return _DummyMemoryService(
            {
                "BTC/USDT": SymbolAdmissionProfile(
                    symbol="BTC/USDT",
                    memory_status="warming_up",
                    trust_direction="neutral",
                    trust_score=67.0,
                    reason_code=None,
                    uses_trust_ranking=False,
                ),
                "SOL/USDT": SymbolAdmissionProfile(
                    symbol="SOL/USDT",
                    memory_status="warming_up",
                    trust_direction="neutral",
                    trust_score=91.0,
                    reason_code=None,
                    uses_trust_ranking=False,
                ),
            }
        )

    monkeypatch.setattr(
        signal_runtime_module.AutopilotMemoryService,
        "instance",
        staticmethod(fake_memory_instance),
    )

    batch = await resolve_signal_admission_batch(
        {"max_bots": 2, "autopilot": True},
        types.SimpleNamespace(
            get_profit=_async_result({"autopilot_effective_max_bots": 2})
        ),
        types.SimpleNamespace(resolve_runtime_state=_async_result({})),
        ["SOL/USDT", "BTC/USDT"],
    )

    assert batch.admitted_symbols == ["BTC/USDT"]
    decisions = {decision.symbol: decision for decision in batch.decisions}
    assert decisions["BTC/USDT"].reason_code == "admitted_fallback_order"
    assert decisions["BTC/USDT"].memory_status == "warming_up"
    assert decisions["SOL/USDT"].reason_code == "skipped_ranked_out"
    await batch.release()


@pytest.mark.asyncio
async def test_resolve_signal_admission_batch_respects_pending_reservations(
    monkeypatch,
) -> None:
    _DummyOpenTradesModel.rows = []
    monkeypatch.setattr(model, "OpenTrades", _DummyOpenTradesModel)

    async def fake_memory_instance():
        return _DummyMemoryService(
            {
                "BTC/USDT": SymbolAdmissionProfile(
                    symbol="BTC/USDT",
                    memory_status="fresh",
                    trust_direction="neutral",
                    trust_score=50.0,
                    reason_code=None,
                    uses_trust_ranking=True,
                ),
                "ETH/USDT": SymbolAdmissionProfile(
                    symbol="ETH/USDT",
                    memory_status="fresh",
                    trust_direction="neutral",
                    trust_score=50.0,
                    reason_code=None,
                    uses_trust_ranking=True,
                ),
            }
        )

    monkeypatch.setattr(
        signal_runtime_module.AutopilotMemoryService,
        "instance",
        staticmethod(fake_memory_instance),
    )

    first_batch = await resolve_signal_admission_batch(
        {"max_bots": 1, "autopilot": True},
        types.SimpleNamespace(
            get_profit=_async_result({"autopilot_effective_max_bots": 1})
        ),
        types.SimpleNamespace(resolve_runtime_state=_async_result({})),
        ["BTC/USDT"],
    )
    second_batch = await resolve_signal_admission_batch(
        {"max_bots": 1, "autopilot": True},
        types.SimpleNamespace(
            get_profit=_async_result({"autopilot_effective_max_bots": 1})
        ),
        types.SimpleNamespace(resolve_runtime_state=_async_result({})),
        ["ETH/USDT"],
    )

    assert first_batch.admitted_symbols == ["BTC/USDT"]
    assert second_batch.admitted_symbols == []
    assert second_batch.decisions[0].reason_code == "skipped_capacity_full"

    await first_batch.release()

    third_batch = await resolve_signal_admission_batch(
        {"max_bots": 1, "autopilot": True},
        types.SimpleNamespace(
            get_profit=_async_result({"autopilot_effective_max_bots": 1})
        ),
        types.SimpleNamespace(resolve_runtime_state=_async_result({})),
        ["ETH/USDT"],
    )

    assert third_batch.admitted_symbols == ["ETH/USDT"]
    await third_batch.release()


@pytest.mark.asyncio
async def test_resolve_signal_entry_orders_reuses_shared_autopilot_policy() -> None:
    statistic = types.SimpleNamespace(
        get_profit=_async_result({"funds_locked": 42.0}),
    )
    autopilot = types.SimpleNamespace(
        resolve_runtime_state=_async_result(
            {
                "mode": "low",
                "effective_max_bots": 2,
                "green_phase_active": False,
                "green_phase_extra_deals": 0,
                "memory_status": "fresh",
            }
        ),
        resolve_trading_policy=_async_result(
            types.SimpleNamespace(
                baseline_base_order=100.0,
                suggested_base_order=115.0,
                entry_order_size=115.0,
                adaptive_entry_size_applied=True,
                adaptive_entry_reason_code="quick_profitable_closes",
                adaptive_trust_direction="favored",
                adaptive_trust_score=72.0,
                memory_status="fresh",
            )
        ),
    )

    decisions = await resolve_signal_entry_orders(
        {
            "autopilot": True,
            "bo": 100.0,
            "timeframe": "15m",
        },
        statistic,
        autopilot,
        ["BTC/USDT"],
        signal_name="asap",
        strategy_name="ema20_swing",
        timeframe="15m",
        strategy_identity_by_symbol={"BTC/USDT": ("ema20_swing", 3)},
    )

    decision = decisions["BTC/USDT"]
    assert decision.order_size == 115.0
    assert decision.baseline_order_size == 100.0
    assert decision.entry_size_applied is True
    assert decision.reason_code == "quick_profitable_closes"
    assert decision.strategy_slug == "ema20_swing"
    assert decision.strategy_version == 3
    assert (
        build_signal_buy_intent(decision, botname="asap_BTC/USDT")["strategy_version"]
        == 3
    )
    assert '"resolved_order_size": 115.0' in decision.metadata_json


def _entry_decision(symbol: str) -> SignalEntryOrderDecision:
    return SignalEntryOrderDecision(
        symbol=symbol,
        entry_sizing_configured=False,
        order_size=10.0,
        baseline_order_size=10.0,
        suggested_order_size=10.0,
        entry_size_applied=False,
        reason_code=None,
        memory_status="fresh",
        trust_direction="neutral",
        trust_score=50.0,
        signal_name="shared-signal",
        strategy_name="ema",
        timeframe="1m",
    )


def _admitted_batch(*symbols: str) -> SignalAdmissionBatch:
    signal_runtime_module._PENDING_ADMISSION_SYMBOLS.update(symbols)
    return SignalAdmissionBatch(
        decisions=[
            SignalAdmissionDecision(
                symbol=symbol,
                admitted=True,
                reason_code="admitted_capacity_available",
                memory_status="fresh",
                trust_direction="neutral",
                trust_score=50.0,
                available_slots=len(symbols),
                competing_candidates=len(symbols),
            )
            for symbol in symbols
        ],
        lease=SignalAdmissionLease(symbols),
    )


@pytest.mark.asyncio
async def test_execute_signal_entry_batch_owns_prepare_size_submit_and_release() -> (
    None
):
    batch = _admitted_batch("BTC/USDT", "ETH/USDT")
    watcher_queue: asyncio.Queue[list[str]] = asyncio.Queue()
    submitted_orders = []

    async def resolve_admission(*_args, **_kwargs) -> SignalAdmissionBatch:
        return batch

    async def resolve_entry_orders(
        _config,
        _statistic,
        _autopilot,
        symbols,
        **_kwargs,
    ) -> dict[str, SignalEntryOrderDecision]:
        assert symbols == ["BTC/USDT"]
        return {symbol: _entry_decision(symbol) for symbol in symbols}

    async def prepare_symbol(symbol: str) -> bool:
        return symbol == "BTC/USDT"

    async def receive_buy_order(order, _config) -> None:
        submitted_orders.append(order)

    result = await execute_signal_entry_batch(
        {},
        types.SimpleNamespace(),
        types.SimpleNamespace(),
        watcher_queue,
        types.SimpleNamespace(receive_buy_order=receive_buy_order),
        ["btc/usdt", "eth/usdt"],
        signal_name="shared-signal",
        strategy_name="ema",
        timeframe="1m",
        botname_factory=lambda symbol: f"signal_{symbol}",
        prepare_symbol=prepare_symbol,
        admission_resolver=resolve_admission,
        entry_order_resolver=resolve_entry_orders,
    )

    assert result.admitted_symbols == ("BTC/USDT", "ETH/USDT")
    assert result.prepared_symbols == ("BTC/USDT",)
    assert result.submitted_symbols == ("BTC/USDT",)
    assert await watcher_queue.get() == ["BTC/USDT"]
    assert submitted_orders[0]["botname"] == "signal_BTC/USDT"
    assert signal_runtime_module._PENDING_ADMISSION_SYMBOLS == set()


@pytest.mark.asyncio
async def test_execute_signal_entry_batch_releases_all_slots_on_order_failure() -> None:
    batch = _admitted_batch("BTC/USDT")
    watcher_queue: asyncio.Queue[list[str]] = asyncio.Queue()

    async def resolve_admission(*_args, **_kwargs) -> SignalAdmissionBatch:
        return batch

    async def resolve_entry_orders(
        _config,
        _statistic,
        _autopilot,
        symbols,
        **_kwargs,
    ) -> dict[str, SignalEntryOrderDecision]:
        return {symbol: _entry_decision(symbol) for symbol in symbols}

    async def receive_buy_order(_order, _config) -> None:
        raise RuntimeError("exchange unavailable")

    with pytest.raises(RuntimeError, match="exchange unavailable"):
        await execute_signal_entry_batch(
            {},
            types.SimpleNamespace(),
            types.SimpleNamespace(),
            watcher_queue,
            types.SimpleNamespace(receive_buy_order=receive_buy_order),
            ["BTC/USDT"],
            signal_name="shared-signal",
            strategy_name="ema",
            timeframe="1m",
            botname_factory=lambda symbol: f"signal_{symbol}",
            admission_resolver=resolve_admission,
            entry_order_resolver=resolve_entry_orders,
        )

    assert signal_runtime_module._PENDING_ADMISSION_SYMBOLS == set()


def _async_result(value):
    async def _inner(*_args, **_kwargs):
        return value

    return _inner
