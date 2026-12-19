"""Tests for exchange client manager."""

import pytest
from service.orders.exchange.clients import ExchangeClientManager


class _DummyLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass


class _DummyExchange:
    def __init__(self) -> None:
        self.id = "binance"
        self.close_calls = 0
        self.load_markets_calls = 0

    async def close(self) -> None:
        self.close_calls += 1

    async def load_markets(self, reload: bool = False) -> None:
        assert reload is True
        self.load_markets_calls += 1


class _ConfigurableExchange(_DummyExchange):
    def __init__(self, params: dict[str, object]) -> None:
        super().__init__()
        self.params = params
        self.demo_enabled = False
        self.sandbox_enabled = False

    def enableDemoTrading(self, enabled: bool) -> None:
        self.demo_enabled = enabled

    def set_sandbox_mode(self, enabled: bool) -> None:
        self.sandbox_enabled = enabled


@pytest.mark.asyncio
async def test_ensure_exchange_reuses_same_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    exchange = _DummyExchange()

    async def fake_init_exchange(_config: dict[str, object]) -> _DummyExchange:
        return exchange

    monkeypatch.setattr(manager, "_init_exchange", fake_init_exchange)

    config = {
        "exchange": "binance",
        "key": "key",
        "secret": "secret",
        "market": "spot",
        "dry_run": True,
    }

    assert await manager.ensure_exchange(config) is True
    assert await manager.ensure_exchange(config) is False
    assert manager.exchange is exchange


@pytest.mark.asyncio
async def test_ensure_markets_loaded_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    exchange = _DummyExchange()

    async def fake_init_exchange(_config: dict[str, object]) -> _DummyExchange:
        return exchange

    monkeypatch.setattr(manager, "_init_exchange", fake_init_exchange)
    await manager.ensure_exchange({"exchange": "binance"})

    await manager.ensure_markets_loaded()
    await manager.ensure_markets_loaded()

    assert exchange.load_markets_calls == 1


@pytest.mark.asyncio
async def test_ensure_markets_loaded_refreshes_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    exchange = _DummyExchange()

    async def fake_init_exchange(_config: dict[str, object]) -> _DummyExchange:
        return exchange

    monkeypatch.setattr(manager, "_init_exchange", fake_init_exchange)
    await manager.ensure_exchange({"exchange": "binance"})

    await manager.ensure_markets_loaded()
    manager._markets_loaded_ts -= manager.MARKETS_REFRESH_TTL_SECONDS + 1
    await manager.ensure_markets_loaded()

    assert exchange.load_markets_calls == 2


@pytest.mark.asyncio
async def test_close_resets_client_state(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    exchange = _DummyExchange()

    async def fake_init_exchange(_config: dict[str, object]) -> _DummyExchange:
        return exchange

    monkeypatch.setattr(manager, "_init_exchange", fake_init_exchange)
    await manager.ensure_exchange({"exchange": "binance"})
    await manager.ensure_markets_loaded()

    await manager.close()

    assert exchange.close_calls == 1
    assert manager.exchange is None


@pytest.mark.asyncio
async def test_ensure_exchange_rebuilds_when_sandbox_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    created: list[_DummyExchange] = []

    async def fake_init_exchange(_config: dict[str, object]) -> _DummyExchange:
        exchange = _DummyExchange()
        created.append(exchange)
        return exchange

    monkeypatch.setattr(manager, "_init_exchange", fake_init_exchange)

    assert (
        await manager.ensure_exchange(
            {"exchange": "binance", "dry_run": False, "sandbox": False}
        )
        is True
    )
    assert (
        await manager.ensure_exchange(
            {"exchange": "binance", "dry_run": False, "sandbox": True}
        )
        is True
    )

    assert len(created) == 2
    assert created[0].close_calls == 1


@pytest.mark.asyncio
async def test_build_exchange_config_ignores_sandbox_in_dry_run() -> None:
    manager = ExchangeClientManager(_DummyLogger())

    desired = manager.build_exchange_config(
        {
            "exchange": "binance",
            "dry_run": True,
            "sandbox": True,
        }
    )

    assert desired["dry_run"] is True
    assert desired["sandbox"] is False


@pytest.mark.asyncio
async def test_init_exchange_uses_demo_without_sandbox_when_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    monkeypatch.setattr(
        "service.orders.exchange.clients.ccxt.binance", _ConfigurableExchange
    )

    exchange = await manager._init_exchange(
        {
            "exchange": "binance",
            "market": "spot",
            "dry_run": True,
            "sandbox": True,
        }
    )

    assert exchange.demo_enabled is True
    assert exchange.sandbox_enabled is False


@pytest.mark.asyncio
async def test_init_exchange_uses_sandbox_only_when_not_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    monkeypatch.setattr(
        "service.orders.exchange.clients.ccxt.binance", _ConfigurableExchange
    )

    exchange = await manager._init_exchange(
        {
            "exchange": "binance",
            "market": "spot",
            "dry_run": False,
            "sandbox": True,
        }
    )

    assert exchange.demo_enabled is False
    assert exchange.sandbox_enabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exchange_id", ["bybit", "bybiteu"])
async def test_init_bybit_exchange_acknowledges_fetch_order_contract(
    monkeypatch: pytest.MonkeyPatch,
    exchange_id: str,
) -> None:
    manager = ExchangeClientManager(_DummyLogger())
    monkeypatch.setattr(
        f"service.orders.exchange.clients.ccxt.{exchange_id}",
        _ConfigurableExchange,
    )

    exchange = await manager._init_exchange(
        {
            "exchange": exchange_id,
            "market": "spot",
            "dry_run": False,
            "sandbox": False,
        }
    )

    assert exchange.params["options"] == {
        "defaultType": "spot",
        "fetchOrder": {"acknowledged": True},
        "adjustForTimeDifference": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_accumulation_preflighted_orders_use_demo_client_without_live_fallback(
    monkeypatch: pytest.MonkeyPatch, supported: bool
) -> None:
    from service.orders.exchange.transport import Exchange

    clients = []

    class DemoExchange(_ConfigurableExchange):
        def __init__(self, params):
            super().__init__(params)
            self.calls = []
            clients.append(self)

        def enableDemoTrading(self, enabled):
            if not supported:
                raise NotImplementedError("Demo unavailable")
            super().enableDemoTrading(enabled)

        async def create_order(self, symbol, kind, side, amount, price, params):
            assert self.demo_enabled and not self.sandbox_enabled
            self.calls.append(side)
            return {"id": f"demo-{side}"}

        async def create_market_sell_order(self, symbol, amount, params):
            return await self.create_order(
                symbol, "market", "sell", amount, None, params
            )

    monkeypatch.setattr("service.orders.exchange.clients.ccxt.binance", DemoExchange)
    exchange = Exchange()
    config = {
        "exchange": "binance",
        "market": "spot",
        "dry_run": True,
        "key": "demo-key",
        "secret": "test-secret-demo",
    }
    try:
        if not supported:
            with pytest.raises(ValueError, match="could not enable demo trading"):
                await exchange.submit_preflighted_spot_buy(
                    symbol="BTC/USDC",
                    amount="0.001",
                    price="60000",
                    client_order_id="mw-demo-order",
                    config=config,
                )
            assert len(clients) == 1 and not clients[0].calls
            return
        assert (
            await exchange.submit_preflighted_spot_buy(
                symbol="BTC/USDC",
                amount="0.001",
                price="60000",
                client_order_id="mw-demo-order",
                config=config,
            )
        )["id"] == "demo-buy"
        assert (
            await exchange.submit_preflighted_spot_sell(
                symbol="BTC/USDC",
                amount="0.001",
                client_order_id="mw-demo-sale",
                config=config,
            )
        )["id"] == "demo-sell"
        assert len(clients) == 1 and clients[0].calls == ["buy", "sell"]
    finally:
        await exchange.close()


def test_mode_packages_keep_lazy_engine_export_and_shared_transport_boundary():
    """Public Dca export works without importing the engine for an adapter."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = """
import sys
from service.dca.exchange import DcaExchange
from service.orders.exchange.transport import Exchange
from service.accumulation.exchange import AccumulationExchangeAdapter
assert 'service.dca.engine' not in sys.modules
assert not hasattr(Exchange, 'finalize_market_buy')
assert not hasattr(Exchange, 'build_spot_sell_order_status')
assert hasattr(Exchange, 'submit_preflighted_spot_buy')
assert hasattr(Exchange, 'submit_preflighted_spot_sell')
from service.dca import Dca
from service.dca.engine import Dca as Engine
assert Dca is Engine
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
