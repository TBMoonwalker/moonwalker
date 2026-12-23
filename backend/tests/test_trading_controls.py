import os
from typing import Any, cast

import model
import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.admission.trading_controls import (
    TpLimitCancellationLifecycle,
    TradingControlsService,
)
from tortoise import Tortoise


class _FakeLifecycle:
    def __init__(self, *, cancel_result: bool) -> None:
        self.cancel_result = cancel_result
        self.cancel_calls: list[tuple[str, dict[str, object]]] = []

    async def cancel_tp_limit_order_prelocked(
        self,
        symbol: str,
        config: dict[str, object],
    ) -> bool:
        from service.orders.contracts.lifecycle_mutation import (
            lifecycle_mutation_coordinator,
        )

        lifecycle_mutation_coordinator.assert_prelocked(symbol)
        self.cancel_calls.append((symbol, dict(config)))
        if not self.cancel_result:
            return False
        await model.OpenTrades.filter(symbol=symbol).update(
            tp_limit_order_id=None,
            tp_limit_order_price=None,
            tp_limit_order_amount=None,
            tp_limit_order_armed_at=None,
        )
        return True


class _FakeTrades:
    def __init__(self) -> None:
        self.invalidate_calls = 0

    async def invalidate_trade_caches(self) -> None:
        self.invalidate_calls += 1


# Value: protects=TradingControlsService requires an injected lifecycle
#     (the Phase 4 #6 tightening); fails_when=order_lifecycle regains a
#     None default and the lazy DcaOrderLifecycle fallback can return;
#     why_new=every other construction site injects a lifecycle, so a
#     reintroduced default would leave the suite green; seam=none
#     (constructor signature); no_claim=runtime None validation (the
#     constructor rejects explicit None at runtime as well).
def test_trading_controls_service_requires_injected_order_lifecycle() -> None:
    with pytest.raises(
        TypeError, match="missing 1 required keyword-only argument: 'order_lifecycle'"
    ):
        TradingControlsService()
    with pytest.raises(TypeError, match="order_lifecycle is required"):
        TradingControlsService(order_lifecycle=cast("Any", None))


def test_dca_lifecycle_satisfies_cancellation_protocol() -> None:
    assert isinstance(DcaOrderLifecycle(), TpLimitCancellationLifecycle)
    assert isinstance(_FakeLifecycle(cancel_result=True), TpLimitCancellationLifecycle)


@pytest.mark.asyncio
async def test_pause_and_resume_classic_mission_are_idempotent(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "pause-classic.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.OpenTrades.create(
        symbol="BTC/USDT",
        amount=1.0,
        cost=100.0,
        current_price=100.0,
        tp_price=110.0,
        avg_price=100.0,
        open_date="2026-05-14T08:00:00+00:00",
        tp_limit_order_id="tp-limit-1",
        tp_limit_order_price=110.0,
        tp_limit_order_amount=1.0,
        tp_limit_order_armed_at="2026-05-14T08:05:00+00:00",
    )

    fake_lifecycle = _FakeLifecycle(cancel_result=True)
    fake_trades = _FakeTrades()
    controls = TradingControlsService(
        order_lifecycle=fake_lifecycle, trades=fake_trades
    )

    paused = await controls.pause_mission("BTC/USDT", {"exchange": "binance"})
    assert paused.status == "paused"
    assert paused.automation_paused is True
    assert fake_lifecycle.cancel_calls == [("BTC/USDT", {"exchange": "binance"})]
    assert fake_trades.invalidate_calls == 1

    open_trade = await model.OpenTrades.get(symbol="BTC/USDT")
    assert open_trade.automation_paused is True
    assert open_trade.automation_paused_at is not None
    assert open_trade.tp_limit_order_id is None

    already_paused = await controls.pause_mission("BTC/USDT", {"exchange": "binance"})
    assert already_paused.status == "already_paused"
    assert fake_lifecycle.cancel_calls == [("BTC/USDT", {"exchange": "binance"})]

    resumed = await controls.resume_mission("BTC/USDT")
    assert resumed.status == "resumed"
    assert resumed.automation_paused is False
    assert fake_trades.invalidate_calls == 2

    open_trade = await model.OpenTrades.get(symbol="BTC/USDT")
    assert open_trade.automation_paused is False
    assert open_trade.automation_paused_at is None

    already_resumed = await controls.resume_mission("BTC/USDT")
    assert already_resumed.status == "already_resumed"
    # Resume never cancels, and the idempotent no-op must not invalidate.
    assert fake_lifecycle.cancel_calls == [("BTC/USDT", {"exchange": "binance"})]
    assert fake_trades.invalidate_calls == 2
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_pause_mission_reports_tp_cancel_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "pause-failed.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.OpenTrades.create(
        symbol="SOL/USDT",
        amount=2.0,
        cost=120.0,
        current_price=60.0,
        tp_price=66.0,
        avg_price=60.0,
        open_date="2026-05-14T08:00:00+00:00",
        tp_limit_order_id="tp-limit-9",
    )

    fake_lifecycle = _FakeLifecycle(cancel_result=False)
    fake_trades = _FakeTrades()
    controls = TradingControlsService(
        order_lifecycle=fake_lifecycle, trades=fake_trades
    )

    # config=None normalizes to {} at the cancellation call site.
    result = await controls.pause_mission("SOL/USDT", None)

    assert result.status == "tp_cancel_failed"
    assert result.automation_paused is False
    assert fake_lifecycle.cancel_calls == [("SOL/USDT", {})]
    assert fake_trades.invalidate_calls == 0
    open_trade = await model.OpenTrades.get(symbol="SOL/USDT")
    assert open_trade.automation_paused is False
    assert open_trade.tp_limit_order_id == "tp-limit-9"
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_pause_mission_without_armed_tp_order_skips_cancellation(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "pause-no-tp.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    await model.OpenTrades.create(
        symbol="ETH/USDT",
        amount=1.0,
        cost=200.0,
        current_price=200.0,
        tp_price=220.0,
        avg_price=200.0,
        open_date="2026-05-14T08:00:00+00:00",
    )

    fake_lifecycle = _FakeLifecycle(cancel_result=True)
    controls = TradingControlsService(order_lifecycle=fake_lifecycle)

    result = await controls.pause_mission("ETH/USDT", {})

    assert result.status == "paused"
    assert result.automation_paused is True
    assert fake_lifecycle.cancel_calls == []
    open_trade = await model.OpenTrades.get(symbol="ETH/USDT")
    assert open_trade.automation_paused is True
    await Tortoise.close_connections()
