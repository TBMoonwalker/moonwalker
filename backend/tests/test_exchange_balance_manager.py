"""Tests for exchange balance manager."""

import asyncio
from unittest.mock import AsyncMock

import ccxt.async_support as ccxt
import pytest
from service.accumulation.exchange import AccumulationExchangeAdapter
from service.accumulation.notifications import accumulation_input_notifications
from service.dca import Dca
from service.dca.exchange import DcaExchange
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.exchange.balances import ExchangeBalanceManager
from service.orders.exchange.transport import Exchange


class _DummyLogger:
    def info(self, *_args, **_kwargs) -> None:
        pass

    def warning(self, *_args, **_kwargs) -> None:
        pass


class _DummyExchange:
    def __init__(self) -> None:
        self.fetch_balance_calls = 0
        self.balance = {
            "BTC": {"free": "1.2345"},
            "free": {"USDT": "250.5"},
        }

    async def fetch_balance(self) -> dict[str, object]:
        self.fetch_balance_calls += 1
        return self.balance

    def amount_to_precision(self, _symbol: str, amount: float) -> str:
        return f"{amount:.3f}"


class _FlakyBalanceExchange(_DummyExchange):
    def __init__(self) -> None:
        super().__init__()
        self._fail_once = True

    async def fetch_balance(self) -> dict[str, object]:
        self.fetch_balance_calls += 1
        if self._fail_once:
            self._fail_once = False
            raise ccxt.NetworkError("502 Bad Gateway")
        return self.balance


def _resolve_symbol(symbol: str) -> str | None:
    mapping = {
        "BTC/USDT": "BTC/USDT",
        "BTC/USDT:USDT": "BTC/USDT:USDT",
    }
    return mapping.get(symbol, symbol if "/" in symbol else None)


class _FakeNotifier:
    """In-memory notifier mirroring the ``connected``/``publish`` contract."""

    def __init__(
        self,
        *,
        connected: bool = True,
        fail_connected: bool = False,
        fail_publish: bool = False,
    ) -> None:
        self._connected = connected
        self.fail_connected = fail_connected
        self.fail_publish = fail_publish
        self.published: list[object] = []

    @property
    def connected(self) -> bool:
        if self.fail_connected:
            raise RuntimeError("connected probe failed")
        return self._connected

    def set_connected(self, value: bool) -> None:
        self._connected = value

    def publish(self, symbol: object = None) -> None:
        if self.fail_publish:
            raise RuntimeError("publish failed")
        self.published.append(symbol)


class _FundingExchange(_DummyExchange):
    """Exchange whose balance carries both free and used funding sections."""

    def __init__(self) -> None:
        super().__init__()
        self.markets = {"BTC/USDT": {"symbol": "BTC/USDT", "spot": True}}
        self.balance = {
            "free": {"USDT": "250.5", "BTC": "1.2345"},
            "used": {"USDT": "10", "BTC": "0"},
            "total": {"USDT": "260.5", "BTC": "1.2345"},
            "info": {"private": "never published"},
        }


def _make_manager(exchange, notifier=None):
    return ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
        balance_notifier=notifier,
    )


@pytest.mark.asyncio
async def test_balance_snapshot_is_cached() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )

    await manager.get_balance_snapshot()
    await manager.get_balance_snapshot()

    assert exchange.fetch_balance_calls == 1


@pytest.mark.asyncio
async def test_get_available_base_amount_uses_precision() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )

    amount = await manager.get_available_base_amount("BTC/USDT")

    assert amount == 1.234


@pytest.mark.asyncio
async def test_get_free_quote_balance_reads_quote_asset() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )

    balance = await manager.get_free_quote_balance("BTC/USDT")

    assert balance == 250.5


@pytest.mark.asyncio
async def test_free_asset_balance_can_bypass_an_existing_cache() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )
    assert await manager.get_free_balance_for_asset("USDT") == 250.5
    exchange.balance = {"free": {"USDT": "100"}}
    assert await manager.get_free_balance_for_asset("USDT", force_refresh=True) == 100
    assert exchange.fetch_balance_calls == 2


@pytest.mark.asyncio
async def test_slow_forced_asset_balance_does_not_block_normal_read() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowFirstExchange(_DummyExchange):
        async def fetch_balance(self) -> dict[str, object]:
            self.fetch_balance_calls += 1
            if self.fetch_balance_calls == 1:
                started.set()
                await release.wait()
            return self.balance

    exchange = SlowFirstExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )
    forced = asyncio.create_task(
        manager.get_free_balance_for_asset("USDT", force_refresh=True)
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert (
            await asyncio.wait_for(manager.get_free_balance_for_asset("USDT"), 1)
            == 250.5
        )
        release.set()
        assert await asyncio.wait_for(forced, 1) == 250.5
    finally:
        release.set()
        await asyncio.gather(forced, return_exceptions=True)


@pytest.mark.asyncio
async def test_reset_clears_cached_balance() -> None:
    exchange = _DummyExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )

    await manager.get_balance_snapshot()
    manager.reset()
    await manager.get_balance_snapshot()

    assert exchange.fetch_balance_calls == 2


@pytest.mark.asyncio
async def test_get_balance_snapshot_retries_transient_fetch_failure() -> None:
    exchange = _FlakyBalanceExchange()
    manager = ExchangeBalanceManager(
        logger=_DummyLogger(),
        balance_cache_ttl_seconds=60.0,
        get_exchange=lambda: exchange,
        resolve_symbol=_resolve_symbol,
    )

    balance = await manager.get_balance_snapshot()

    assert balance == exchange.balance
    assert exchange.fetch_balance_calls == 2


def test_exchange_accepts_custom_balance_cache_ttl() -> None:
    exchange = Exchange(balance_cache_ttl_seconds=5.0)

    assert exchange._balance_manager._balance_cache_ttl_seconds == 5.0


@pytest.mark.asyncio
async def test_connected_refresh_publishes_once_per_funding_change() -> None:
    notifier = _FakeNotifier()
    exchange = _FundingExchange()
    manager = _make_manager(exchange, notifier)

    await manager.get_balance_snapshot()
    assert notifier.published == [None]

    # Cache hit: no fetch, no publish.
    await manager.get_balance_snapshot()
    assert exchange.fetch_balance_calls == 1
    assert notifier.published == [None]

    # Forced refresh with unchanged free/used (other keys changed) stays silent.
    exchange.balance["info"] = {"changed": "ignored"}
    exchange.balance["total"] = {"USDT": "999", "BTC": "9"}
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]

    exchange.balance["free"]["USDT"] = "300"
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None, None]

    exchange.balance["used"]["USDT"] = "20"
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None, None, None]


@pytest.mark.asyncio
async def test_disconnected_refresh_stays_silent_and_keeps_first_connected_publish() -> (
    None
):
    notifier = _FakeNotifier(connected=False)
    exchange = _FundingExchange()
    manager = _make_manager(exchange, notifier)

    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == []

    # The disconnected refresh must not seed the funding baseline: the first
    # connected snapshot publishes even though the balance is unchanged.
    notifier.set_connected(True)
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]

    notifier.set_connected(False)
    exchange.balance["free"]["USDT"] = "400"
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]


@pytest.mark.asyncio
async def test_late_attachment_and_detachment_preserve_publish_rules() -> None:
    exchange = _FundingExchange()
    manager = _make_manager(exchange)
    await manager.get_balance_snapshot(force_refresh=True)

    notifier = _FakeNotifier()
    manager.balance_notifier = notifier
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]

    manager.balance_notifier = None
    exchange.balance["used"]["BTC"] = "1"
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]


@pytest.mark.asyncio
async def test_reset_rearms_first_connected_publish() -> None:
    notifier = _FakeNotifier()
    exchange = _FundingExchange()
    manager = _make_manager(exchange, notifier)

    await manager.get_balance_snapshot()
    manager.reset()
    await manager.get_balance_snapshot()

    assert notifier.published == [None, None]


@pytest.mark.asyncio
async def test_exchange_passes_balance_notifier_to_manager(monkeypatch) -> None:
    notifier = _FakeNotifier()
    exchange = Exchange(balance_cache_ttl_seconds=60.0, balance_notifier=notifier)
    assert exchange._balance_manager._balance_notifier is notifier
    assert exchange.balance_notifier is notifier

    client = _FundingExchange()
    exchange.exchange = client
    monkeypatch.setattr(exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(exchange, "_ensure_markets_loaded", AsyncMock())

    assert await exchange.get_free_quote_balance({}, "BTC/USDT") == 250.5
    assert notifier.published == [None]

    client.balance["free"]["USDT"] = "300"
    assert (
        await exchange.get_free_quote_balance({}, "BTC/USDT", force_refresh=True) == 300
    )
    assert notifier.published == [None, None]

    # Late attachment through the Exchange property reaches the manager.
    exchange.balance_notifier = None
    client.balance["free"]["USDT"] = "350"
    assert (
        await exchange.get_free_quote_balance({}, "BTC/USDT", force_refresh=True) == 350
    )
    assert notifier.published == [None, None]

    # Value: protects=re-attaching through the Exchange property
    #     delegates to the manager setter and re-arms the baseline, so an
    #     unchanged 350 balance publishes again;
    #     fails_when=Exchange.balance_notifier setter only handles None
    #     (or the manager setter stops re-arming on identity change);
    #     why_new=the detach case above passes even if the setter ignores
    #     non-None values; seam=none (stubbed CCXT client).
    exchange.balance_notifier = notifier
    assert (
        await exchange.get_free_quote_balance({}, "BTC/USDT", force_refresh=True) == 350
    )
    assert notifier.published == [None, None, None]


@pytest.mark.asyncio
async def test_accumulation_adapter_exchange_delivers_balance_hints(
    monkeypatch,
) -> None:
    adapter = AccumulationExchangeAdapter(lambda: {})
    assert adapter.exchange._balance_manager._balance_notifier is (
        accumulation_input_notifications
    )

    client = _FundingExchange()
    adapter.exchange.exchange = client
    monkeypatch.setattr(adapter.exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(adapter.exchange, "_ensure_markets_loaded", AsyncMock())

    hints: list[object] = []
    owner = object()
    accumulation_input_notifications.attach(owner, hints.append)
    try:
        assert await adapter.exchange.get_free_quote_balance({}, "BTC/USDT") == 250.5
        assert hints == [None]
        # TTL 0 refreshes every call, but an unchanged balance stays silent.
        assert await adapter.exchange.get_free_quote_balance({}, "BTC/USDT") == 250.5
        assert hints == [None]
        client.balance["used"]["USDT"] = "25"
        assert await adapter.exchange.get_free_quote_balance({}, "BTC/USDT") == 250.5
        assert hints == [None, None]
    finally:
        accumulation_input_notifications.detach(owner)
    assert not accumulation_input_notifications.connected


@pytest.mark.asyncio
async def test_replacing_notifier_rearms_first_publish() -> None:
    first = _FakeNotifier()
    exchange = _FundingExchange()
    manager = _make_manager(exchange, first)
    await manager.get_balance_snapshot()
    assert first.published == [None]

    # A different notifier sees a first hint even though the balance
    # is unchanged; the previous baseline must not suppress it.
    second = _FakeNotifier()
    manager.balance_notifier = second
    await manager.get_balance_snapshot(force_refresh=True)
    assert second.published == [None]
    assert first.published == [None]

    # Re-attaching the same instance keeps the baseline.
    manager.balance_notifier = second
    await manager.get_balance_snapshot(force_refresh=True)
    assert second.published == [None]


@pytest.mark.asyncio
async def test_publish_failure_does_not_fail_balance_read_and_is_retried() -> None:
    notifier = _FakeNotifier(fail_publish=True)
    exchange = _FundingExchange()
    manager = _make_manager(exchange, notifier)

    # The balance read succeeds despite the notifier failure.
    assert await manager.get_free_quote_balance("BTC/USDT") == 250.5
    assert notifier.published == []

    # The baseline was not advanced, so the hint retries on refresh.
    notifier.fail_publish = False
    assert await manager.get_free_quote_balance("BTC/USDT", force_refresh=True) == 250.5
    assert notifier.published == [None]


@pytest.mark.asyncio
async def test_connected_failure_does_not_fail_balance_read() -> None:
    notifier = _FakeNotifier(fail_connected=True)
    exchange = _FundingExchange()
    manager = _make_manager(exchange, notifier)

    assert await manager.get_free_quote_balance("BTC/USDT") == 250.5
    assert notifier.published == []


# Value: protects=Dca forwards one balance_notifier to both its own
#     Exchange and its self-wired DcaOrderLifecycle (through
#     DcaExchange), and DcaExchange forwards it to the balance manager;
#     fails_when=the balance_notifier argument is dropped from either
#     Dca construction site or from DcaExchange.__init__;
#     why_new=existing Dca() tests assert no notifier, so dropping the
#     argument leaves them green while Watcher-built engines go silent;
#     seam=none (in-process construction, no CCXT fetch);
#     no_claim=none beyond protects.
def test_dca_and_lifecycle_forward_balance_notifier_to_self_wired_exchanges() -> None:
    notifier = _FakeNotifier()

    dca = Dca(balance_notifier=notifier)

    assert dca.exchange._balance_manager._balance_notifier is notifier
    assert isinstance(dca.order_lifecycle.exchange, DcaExchange)
    assert dca.order_lifecycle.exchange._balance_manager._balance_notifier is notifier

    direct = DcaExchange(balance_notifier=notifier)
    assert direct._balance_manager._balance_notifier is notifier

    assert Dca().exchange._balance_manager._balance_notifier is None


# Value: protects=DcaOrderLifecycle(balance_notifier=...) only reaches a
#     self-wired exchange; an injected exchange keeps the notifier it
#     was built with;
#     fails_when=lifecycle construction overwrites an injected exchange's
#     notifier with the lifecycle-level argument;
#     why_new=no test injects an exchange with a different notifier, so
#     that overwrite would pass every self-wired assertion;
#     seam=none (in-process construction, no CCXT fetch);
#     no_claim=none beyond protects.
def test_dca_order_lifecycle_injected_exchange_keeps_its_own_notifier() -> None:
    own = _FakeNotifier()
    other = _FakeNotifier()
    injected = DcaExchange(balance_notifier=own)

    lifecycle = DcaOrderLifecycle(exchange=injected, balance_notifier=other)

    assert lifecycle.exchange is injected
    assert lifecycle.exchange._balance_manager._balance_notifier is own


# Value: protects=a balance snapshot missing free/used sections still
#     publishes once as a first snapshot, stays silent when unchanged,
#     and publishes again when either section first appears;
#     fails_when=_publish_funding_change indexes balance["free"]/["used"]
#     directly (KeyError swallowed by the notifier boundary, so the
#     first hint is lost) instead of using balance.get;
#     why_new=every other notifier test seeds both sections, so a
#     direct-index regression leaves them green;
#     seam=none (stubbed fetch_balance returning the manager's dict);
#     no_claim=none beyond protects.
@pytest.mark.asyncio
async def test_missing_funding_sections_publish_first_then_appearance() -> None:
    notifier = _FakeNotifier()
    exchange = _FundingExchange()
    exchange.balance = {"info": {"private": "never published"}}
    manager = _make_manager(exchange, notifier)

    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]

    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None]

    exchange.balance = {"free": {"USDT": "10"}}
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None, None]

    exchange.balance = {"free": {"USDT": "10"}, "used": {"USDT": "1"}}
    await manager.get_balance_snapshot(force_refresh=True)
    assert notifier.published == [None, None, None]
