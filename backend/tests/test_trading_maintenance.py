"""Regression tests for restore/order mutual exclusion."""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
import service.dca.engine as dca_module
from service.dca import Dca
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.contracts.lifecycle_mutation import LifecycleMutationCoordinator
from service.trading_maintenance import TradingMaintenanceBarrier


@pytest.mark.asyncio
async def test_maintenance_waits_for_active_order_operation() -> None:
    """Destructive maintenance must start only after admitted work drains."""
    barrier = TradingMaintenanceBarrier()
    operation_started = asyncio.Event()
    release_operation = asyncio.Event()
    maintenance_started = asyncio.Event()

    async def run_operation() -> None:
        async with barrier.operation() as admitted:
            assert admitted is True
            operation_started.set()
            await release_operation.wait()

    async def run_maintenance() -> None:
        async with barrier.maintenance():
            maintenance_started.set()

    operation_task = asyncio.create_task(run_operation())
    await operation_started.wait()
    maintenance_task = asyncio.create_task(run_maintenance())
    await asyncio.sleep(0)

    assert maintenance_started.is_set() is False
    release_operation.set()
    await operation_task
    await maintenance_task
    assert maintenance_started.is_set() is True


@pytest.mark.asyncio
async def test_sell_is_rejected_while_restore_owns_maintenance_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale DCA sell snapshot must not reach the exchange during restore."""
    barrier = TradingMaintenanceBarrier()
    monkeypatch.setattr(
        "service.dca.order_lifecycle.lifecycle_mutation_coordinator",
        LifecycleMutationCoordinator(barrier),
    )
    exchange_called = False

    async def create_spot_sell(
        _order: dict[str, Any],
        _config: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal exchange_called
        exchange_called = True
        return {}

    lifecycle = DcaOrderLifecycle()
    lifecycle.exchange = types.SimpleNamespace(
        create_spot_sell=create_spot_sell,
        close=types.SimpleNamespace(),
    )

    async with barrier.maintenance():
        await lifecycle.receive_sell_order({"symbol": "BTC/USDT"}, {})

    assert exchange_called is False


@pytest.mark.asyncio
async def test_buy_is_rejected_while_restore_owns_lifecycle_coordinator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No buy mutation may enter while destructive maintenance is active."""
    barrier = TradingMaintenanceBarrier()
    monkeypatch.setattr(
        "service.dca.order_lifecycle.lifecycle_mutation_coordinator",
        LifecycleMutationCoordinator(barrier),
    )
    lifecycle = DcaOrderLifecycle()

    async with barrier.maintenance():
        accepted = await lifecycle.receive_buy_order(
            {"symbol": "ETH/USDC"},
            {},
        )

    assert accepted is False


@pytest.mark.asyncio
@pytest.mark.usefixtures("classic_lifecycle_route")
async def test_maintenance_drains_complete_dca_evaluation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ticker snapshot cannot survive across restore and sell restored state."""
    barrier = TradingMaintenanceBarrier()
    monkeypatch.setattr(dca_module, "trading_maintenance_barrier", barrier)
    evaluation_started = asyncio.Event()
    release_evaluation = asyncio.Event()
    maintenance_started = asyncio.Event()

    async def get_trades_for_orders(_symbol: str) -> None:
        evaluation_started.set()
        await release_evaluation.wait()
        return None

    dca = Dca()
    dca.trades = types.SimpleNamespace(
        get_trades_for_orders=get_trades_for_orders,
    )

    ticker_task = asyncio.create_task(
        dca.process_ticker_data(
            {
                "type": "ticker_price",
                "ticker": {"symbol": "BTC/USDT", "price": 100.0},
            },
            {},
        )
    )
    await evaluation_started.wait()

    async def run_maintenance() -> None:
        async with barrier.maintenance():
            maintenance_started.set()

    maintenance_task = asyncio.create_task(run_maintenance())
    await asyncio.sleep(0)
    assert maintenance_started.is_set() is False

    release_evaluation.set()
    await ticker_task
    await maintenance_task
    assert maintenance_started.is_set() is True
