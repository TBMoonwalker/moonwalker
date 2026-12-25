import pytest
from service.autopilot import ResolvedTradingPolicy
from service.dca import Dca


def _build_trades() -> dict[str, object]:
    return {
        "symbol": "XPL/USDC",
        "bot": "symsignal_XPLUSDC",
        "direction": "long",
        "total_cost": 100.0,
        "total_amount": 1.0,
        "sellable_amount": 1.0,
        "fee": 0.0,
        "timestamp": 1_742_000_000_000,
        "safetyorders_count": 0,
        "safetyorders": [],
        "bo_price": 100.0,
    }


def _configure_dca(dca: Dca, **config_overrides: object) -> None:
    dca.config = {
        "trailing_tp": 0,
        "mstc": 0,
        "tp_spike_confirm_enabled": True,
        "tp_spike_confirm_seconds": 3,
        "tp_spike_confirm_ticks": 0,
        **config_overrides,
    }


def _build_policy(**overrides: object) -> ResolvedTradingPolicy:
    payload = {
        "symbol": "XPL/USDC",
        "mode": "low",
        "effective_max_bots": 2,
        "take_profit": 10.0,
        "baseline_take_profit": 10.0,
        "stop_loss": 5.0,
        "stop_loss_timeout": 0,
        "adaptive_tp_applied": False,
        "adaptive_reason_code": None,
        "adaptive_trust_direction": None,
        "adaptive_trust_score": None,
        "adaptive_entry_size_applied": False,
        "adaptive_entry_reason_code": None,
        "memory_status": "fresh",
        "baseline_base_order": 50.0,
        "entry_order_size": 50.0,
        "suggested_base_order": 50.0,
    }
    payload.update(overrides)
    return ResolvedTradingPolicy(**payload)


@pytest.mark.asyncio
async def test_tp_spike_confirmation_skips_single_tick_wick(monkeypatch) -> None:
    dca = Dca()
    _configure_dca(dca)
    sell_calls: list[dict[str, object]] = []

    async def fake_receive_sell_order(order, _config) -> None:
        sell_calls.append(order)

    async def fake_update_statistic_data(_payload) -> None:
        return None

    monkeypatch.setattr(
        dca.order_lifecycle, "receive_sell_order", fake_receive_sell_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    monkeypatch.setattr(dca, "_Dca__get_monotonic_time", lambda: 100.0)

    await dca._Dca__calculate_tp(111.0, _build_trades(), _build_policy())

    assert sell_calls == []
    assert "XPL/USDC" in dca._pending_tp_confirmations


@pytest.mark.asyncio
async def test_tp_spike_confirmation_sells_after_duration_and_tick_filter(
    monkeypatch,
) -> None:
    dca = Dca()
    _configure_dca(dca, tp_spike_confirm_ticks=2)
    sell_calls: list[dict[str, object]] = []
    clock = {"now": 100.0}

    async def fake_receive_sell_order(order, _config) -> None:
        sell_calls.append(order)

    async def fake_update_statistic_data(_payload) -> None:
        return None

    async def fake_get_bid_price_for_symbol(_symbol: str, _config: dict) -> str:
        return "111.4"

    monkeypatch.setattr(
        dca.order_lifecycle, "receive_sell_order", fake_receive_sell_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    monkeypatch.setattr(dca, "_Dca__get_monotonic_time", lambda: clock["now"])
    monkeypatch.setattr(
        dca.exchange, "get_bid_price_for_symbol", fake_get_bid_price_for_symbol
    )

    trades = _build_trades()
    await dca._Dca__calculate_tp(111.0, trades, _build_policy())
    clock["now"] = 103.2
    await dca._Dca__calculate_tp(111.4, trades, _build_policy())

    assert len(sell_calls) == 1
    assert sell_calls[0]["symbol"] == "XPL/USDC"
    assert sell_calls[0]["fallback_min_price"] == pytest.approx(110.0)
    assert "XPL/USDC" not in dca._pending_tp_confirmations


@pytest.mark.asyncio
async def test_tp_spike_confirmation_restarts_after_fade_below_tp(monkeypatch) -> None:
    dca = Dca()
    _configure_dca(dca)
    sell_calls: list[dict[str, object]] = []
    clock = {"now": 100.0}

    async def fake_receive_sell_order(order, _config) -> None:
        sell_calls.append(order)

    async def fake_update_statistic_data(_payload) -> None:
        return None

    async def fake_get_bid_price_for_symbol(_symbol: str, _config: dict) -> str:
        return "111.3"

    monkeypatch.setattr(
        dca.order_lifecycle, "receive_sell_order", fake_receive_sell_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    monkeypatch.setattr(dca, "_Dca__get_monotonic_time", lambda: clock["now"])
    monkeypatch.setattr(
        dca.exchange, "get_bid_price_for_symbol", fake_get_bid_price_for_symbol
    )

    trades = _build_trades()
    await dca._Dca__calculate_tp(111.0, trades, _build_policy())
    clock["now"] = 101.0
    await dca._Dca__calculate_tp(109.0, trades, _build_policy())
    clock["now"] = 103.5
    await dca._Dca__calculate_tp(111.2, trades, _build_policy())
    clock["now"] = 106.7
    await dca._Dca__calculate_tp(111.3, trades, _build_policy())

    assert len(sell_calls) == 1
    assert sell_calls[0]["fallback_min_price"] == pytest.approx(110.0)


@pytest.mark.asyncio
async def test_tp_spike_confirmation_does_not_delay_stop_loss(monkeypatch) -> None:
    dca = Dca()
    _configure_dca(dca)
    sell_calls: list[dict[str, object]] = []

    async def fake_receive_sell_order(order, _config) -> None:
        sell_calls.append(order)

    async def fake_update_statistic_data(_payload) -> None:
        return None

    async def fake_get_bid_price_for_symbol(_symbol: str, _config: dict) -> str:
        return "94.0"

    monkeypatch.setattr(
        dca.order_lifecycle, "receive_sell_order", fake_receive_sell_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    monkeypatch.setattr(dca, "_Dca__get_monotonic_time", lambda: 100.0)
    monkeypatch.setattr(
        dca.exchange, "get_bid_price_for_symbol", fake_get_bid_price_for_symbol
    )

    trades = _build_trades()
    trades["safetyorders_count"] = 0
    await dca._Dca__calculate_tp(94.0, trades, _build_policy())

    assert len(sell_calls) == 1
    assert sell_calls[0]["symbol"] == "XPL/USDC"


@pytest.mark.asyncio
async def test_tp_limit_prearm_arms_before_tp_when_near(monkeypatch) -> None:
    dca = Dca()
    _configure_dca(
        dca,
        sell_order_type="limit",
        tp_spike_confirm_enabled=False,
        tp_limit_prearm_enabled=True,
        tp_limit_prearm_margin_percent=0.25,
    )
    arm_calls: list[dict[str, object]] = []

    async def fake_reconcile_tp_limit_order(_trades, _config) -> bool:
        return False

    async def fake_arm_tp_limit_order(order, _config) -> bool:
        arm_calls.append(order)
        return True

    async def fake_receive_sell_order(_order, _config) -> None:
        raise AssertionError("pre-arm should not submit an immediate sell")

    async def fake_update_statistic_data(_payload) -> None:
        return None

    monkeypatch.setattr(
        dca.order_lifecycle,
        "reconcile_tp_limit_order",
        fake_reconcile_tp_limit_order,
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "arm_tp_limit_order", fake_arm_tp_limit_order
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "receive_sell_order", fake_receive_sell_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )

    await dca._Dca__calculate_tp(109.8, _build_trades(), _build_policy())

    assert len(arm_calls) == 1
    assert arm_calls[0]["symbol"] == "XPL/USDC"
    assert arm_calls[0]["limit_price"] == pytest.approx(110.0)
    assert arm_calls[0]["fallback_min_price"] == pytest.approx(110.0)
    assert arm_calls[0]["total_amount"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_tp_limit_prearm_skips_when_spike_confirmation_enabled(
    monkeypatch,
) -> None:
    dca = Dca()
    _configure_dca(
        dca,
        sell_order_type="limit",
        tp_limit_prearm_enabled=True,
        tp_limit_prearm_margin_percent=0.25,
    )
    arm_calls: list[dict[str, object]] = []

    async def fake_reconcile_tp_limit_order(_trades, _config) -> bool:
        return False

    async def fake_arm_tp_limit_order(order, _config) -> bool:
        arm_calls.append(order)
        return True

    async def fake_update_statistic_data(_payload) -> None:
        return None

    monkeypatch.setattr(
        dca.order_lifecycle,
        "reconcile_tp_limit_order",
        fake_reconcile_tp_limit_order,
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "arm_tp_limit_order", fake_arm_tp_limit_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )
    monkeypatch.setattr(dca, "_Dca__get_monotonic_time", lambda: 100.0)

    await dca._Dca__calculate_tp(109.8, _build_trades(), _build_policy())

    assert arm_calls == []


@pytest.mark.asyncio
async def test_tp_limit_prearm_waits_for_existing_order_at_tp(monkeypatch) -> None:
    dca = Dca()
    _configure_dca(
        dca,
        sell_order_type="limit",
        tp_spike_confirm_enabled=False,
        tp_limit_prearm_enabled=True,
        tp_limit_prearm_margin_percent=0.25,
    )
    trades = _build_trades()
    trades.update(
        {
            "tp_limit_order_id": "tp-1",
            "tp_limit_order_price": 110.0,
            "tp_limit_order_amount": 1.0,
        }
    )
    stat_payloads: list[dict[str, object]] = []

    async def fake_reconcile_tp_limit_order(_trades, _config) -> bool:
        return False

    async def fake_receive_sell_order(_order, _config) -> None:
        raise AssertionError("existing proactive limit order should own TP fill")

    async def fake_update_statistic_data(payload) -> None:
        stat_payloads.append(payload)

    monkeypatch.setattr(
        dca.order_lifecycle,
        "reconcile_tp_limit_order",
        fake_reconcile_tp_limit_order,
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "receive_sell_order", fake_receive_sell_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )

    await dca._Dca__calculate_tp(111.0, trades, _build_policy())

    assert stat_payloads[-1]["sell"] is False
    assert stat_payloads[-1]["tp_limit_order_armed"] is True


@pytest.mark.asyncio
async def test_tp_limit_prearm_rearms_existing_order_with_remaining_sellable_amount(
    monkeypatch,
) -> None:
    dca = Dca()
    _configure_dca(
        dca,
        sell_order_type="limit",
        tp_spike_confirm_enabled=False,
        tp_limit_prearm_enabled=True,
        tp_limit_prearm_margin_percent=0.25,
    )
    trades = _build_trades()
    trades.update(
        {
            "total_amount": 1.0,
            "sellable_amount": 0.4,
            "tp_limit_order_id": "tp-1",
            "tp_limit_order_price": 110.0,
            "tp_limit_order_amount": 1.0,
        }
    )
    cancel_calls: list[str] = []
    arm_calls: list[dict[str, object]] = []

    async def fake_reconcile_tp_limit_order(_trades, _config) -> bool:
        return False

    async def fake_cancel_tp_limit_order(symbol, _config) -> bool:
        cancel_calls.append(symbol)
        return True

    async def fake_arm_tp_limit_order(order, _config) -> bool:
        arm_calls.append(order)
        return True

    async def fake_update_statistic_data(_payload) -> None:
        return None

    monkeypatch.setattr(
        dca.order_lifecycle,
        "reconcile_tp_limit_order",
        fake_reconcile_tp_limit_order,
    )
    monkeypatch.setattr(
        dca.order_lifecycle,
        "cancel_tp_limit_order",
        fake_cancel_tp_limit_order,
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "arm_tp_limit_order", fake_arm_tp_limit_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )

    await dca._Dca__calculate_tp(109.8, trades, _build_policy())

    assert cancel_calls == ["XPL/USDC"]
    assert len(arm_calls) == 1
    assert arm_calls[0]["total_amount"] == pytest.approx(0.4)


@pytest.mark.asyncio
async def test_arm_tp_limit_order_uses_explicit_zero_sellable_amount(
    monkeypatch,
) -> None:
    # Value: protects=an explicit sellable_amount of 0 (fully sold deal)
    # arms with amount 0, not the total_amount fallback that would
    # re-sell the deal; fails_when=`or total_amount` treats 0 as missing;
    # why_new=zero-sellable arm path untested; seam=none (stubbed lifecycle)
    dca = Dca()
    _configure_dca(dca)
    arm_calls: list[dict[str, object]] = []

    async def fake_arm_tp_limit_order(order, _config) -> bool:
        arm_calls.append(order)
        return True

    monkeypatch.setattr(
        dca.order_lifecycle, "arm_tp_limit_order", fake_arm_tp_limit_order
    )

    trades = _build_trades()
    trades["sellable_amount"] = 0.0
    trades["total_amount"] = 1.0
    await dca._Dca__arm_tp_limit_order(
        trades=trades,
        current_price=109.8,
        take_profit_price=110.0,
        actual_pnl=9.8,
    )
    assert len(arm_calls) == 1
    assert arm_calls[0]["total_amount"] == pytest.approx(0.0)

    # A missing sellable_amount still falls back to total_amount.
    del trades["sellable_amount"]
    await dca._Dca__arm_tp_limit_order(
        trades=trades,
        current_price=109.8,
        take_profit_price=110.0,
        actual_pnl=9.8,
    )
    assert arm_calls[-1]["total_amount"] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_calculate_tp_zero_sellable_amount_rearms_with_zero(
    monkeypatch,
) -> None:
    # Value: protects=the outdated check in __calculate_tp compares
    # against an explicit sellable_amount of 0, so a stale full-size
    # TP is cancelled and re-armed at 0 instead of being kept; fails_when
    # =`or total_amount` hides the zero and the outdated full-size order
    # is left in place; why_new=zero-sellable calculate_tp path untested;
    # seam=none (stubbed lifecycle)
    dca = Dca()
    _configure_dca(
        dca,
        sell_order_type="limit",
        tp_spike_confirm_enabled=False,
        tp_limit_prearm_enabled=True,
        tp_limit_prearm_margin_percent=0.25,
    )
    trades = _build_trades()
    trades.update(
        {
            "total_amount": 1.0,
            "sellable_amount": 0.0,
            "tp_limit_order_id": "tp-1",
            "tp_limit_order_price": 110.0,
            "tp_limit_order_amount": 1.0,
        }
    )
    cancel_calls: list[str] = []
    arm_calls: list[dict[str, object]] = []

    async def fake_reconcile_tp_limit_order(_trades, _config) -> bool:
        return False

    async def fake_cancel_tp_limit_order(symbol, _config) -> bool:
        cancel_calls.append(symbol)
        return True

    async def fake_arm_tp_limit_order(order, _config) -> bool:
        arm_calls.append(order)
        return True

    async def fake_update_statistic_data(_payload) -> None:
        return None

    monkeypatch.setattr(
        dca.order_lifecycle,
        "reconcile_tp_limit_order",
        fake_reconcile_tp_limit_order,
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "cancel_tp_limit_order", fake_cancel_tp_limit_order
    )
    monkeypatch.setattr(
        dca.order_lifecycle, "arm_tp_limit_order", fake_arm_tp_limit_order
    )
    monkeypatch.setattr(
        dca.statistic, "update_statistic_data", fake_update_statistic_data
    )

    await dca._Dca__calculate_tp(109.8, trades, _build_policy())

    assert cancel_calls == ["XPL/USDC"]
    assert len(arm_calls) == 1
    assert arm_calls[0]["total_amount"] == pytest.approx(0.0)
