import pytest
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.orders.placement.recovery_entry import PlacementRecoveryEntry
from service.runtime_services import (
    RuntimeServiceProxy,
    RuntimeServiceShutdownError,
    activate_runtime_services,
    build_runtime_services,
    deactivate_runtime_services,
    get_active_accumulation_runtime,
    get_runtime_services,
    reset_runtime_services_for_testing,
)


def test_runtime_services_share_lifecycle_collaborators() -> None:
    reset_runtime_services_for_testing()
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    services = build_runtime_services(placement_recovery=entry)

    assert services.order_lifecycle is lifecycle
    assert services.trades is lifecycle.trades
    assert services.statistic.trades is services.trades
    assert services.trading_controls._order_lifecycle is services.order_lifecycle
    assert services.trading_controls._trades is services.trades
    assert services.trade_replay_indicators.trades is services.trades
    assert services.accumulation is None


# Value: protects=build_runtime_services uses the explicitly supplied
#     concrete DcaOrderLifecycle for the controller graph;
#     fails_when=the graph is derived from the protocol-typed entry.dca
#     via getattr/cast instead of the concrete parameter;
#     why_new=existing sharing coverage passes the lifecycle only via
#     the recovery entry; seam=none (in-process construction);
#     no_claim=none beyond protects.
def test_runtime_services_use_explicit_order_lifecycle() -> None:
    reset_runtime_services_for_testing()
    lifecycle = DcaOrderLifecycle()
    entry = PlacementRecoveryEntry(lifecycle=lifecycle)
    services = build_runtime_services(
        placement_recovery=entry, order_lifecycle=lifecycle
    )

    assert services.order_lifecycle is lifecycle
    assert services.trades is lifecycle.trades
    assert services.trading_controls._order_lifecycle is lifecycle


# Value: protects=build_runtime_services refuses a protocol-only
#     placement_recovery without an explicit concrete lifecycle;
#     fails_when=it derives order_lifecycle from entry.dca and falls
#     back to a fresh Trades(), disconnecting shared trade state;
#     why_new=no test exercises a non-DCA protocol implementation
#     against the runtime-service builder; seam=none (in-process
#     construction); no_claim=none beyond protects.
def test_runtime_services_reject_protocol_only_entry_without_lifecycle() -> None:
    from collections.abc import Callable
    from types import SimpleNamespace
    from typing import Any

    class _ProtocolOnlyLifecycle:
        def __init__(self) -> None:
            self.exchange = SimpleNamespace()
            self.placement_intents = SimpleNamespace()
            self.reconciler_factory: Callable[[], Any] | None = None

        def build_recovery_handler(self) -> Any:
            return SimpleNamespace(resume=None)

        async def close(self) -> None:
            return None

    reset_runtime_services_for_testing()
    entry = PlacementRecoveryEntry(
        lifecycle=_ProtocolOnlyLifecycle()
    )  # diff-guard-ok: test protocol-only fake intentionally bypasses DcaOrderLifecycle typing; suppression intentional  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="order_lifecycle must be a DcaOrderLifecycle"):
        build_runtime_services(placement_recovery=entry)


# Value: protects=placement_recovery and order_lifecycle must be the
#     same lifecycle instance; fails_when=mismatched pairs are accepted
#     and split the graph (repair on one lifecycle, trades on another);
#     why_new=the explicit-parameter test only passes the matching
#     pair; seam=none (in-process construction);
#     no_claim=none beyond protects.
def test_runtime_services_reject_mismatched_order_lifecycle() -> None:
    reset_runtime_services_for_testing()
    entry = PlacementRecoveryEntry(lifecycle=DcaOrderLifecycle())

    with pytest.raises(TypeError, match="must wrap the supplied"):
        build_runtime_services(
            placement_recovery=entry, order_lifecycle=DcaOrderLifecycle()
        )


# Value: protects=build_runtime_services(order_lifecycle=...) reuses an
#     already-owned lifecycle's entry instead of raising;
#     fails_when=constructing a second entry for the same lifecycle
#     raises RuntimeError from the single-owner guard;
#     why_new=the explicit-parameter test always wraps a fresh
#     lifecycle; seam=none (in-process construction);
#     no_claim=none beyond protects.
def test_runtime_services_reuse_entry_for_already_owned_lifecycle() -> None:
    reset_runtime_services_for_testing()
    lifecycle = DcaOrderLifecycle()
    PlacementRecoveryEntry(lifecycle=lifecycle)

    services = build_runtime_services(order_lifecycle=lifecycle)

    assert services.order_lifecycle is lifecycle
    assert services.trades is lifecycle.trades


# Value: protects=a lifecycle without a trades collaborator is
#     rejected instead of silently diverging the graph;
#     fails_when=a replacement Trades() is substituted while the
#     lifecycle and recovery handler keep None;
#     why_new=the sharing tests always start from a constructed
#     lifecycle whose trades is set; seam=none (in-process
#     construction); no_claim=none beyond protects.
def test_runtime_services_reject_lifecycle_without_trades() -> None:
    reset_runtime_services_for_testing()
    lifecycle = DcaOrderLifecycle()
    lifecycle.trades = None  # diff-guard-ok: test mutation of collaborator attribute; suppression intentional  # type: ignore[assignment]

    with pytest.raises(TypeError, match="has no trades collaborator"):
        build_runtime_services(order_lifecycle=lifecycle)


# Value: protects=placement_recovery must not impersonate another
#     entry's lifecycle; fails_when=a fabricated entry pointing at a
#     lifecycle owned by a real entry is accepted;
#     why_new=existing tests only pass entries built through
#     PlacementRecoveryEntry; seam=none (in-process construction);
#     no_claim=none beyond protects.
def test_runtime_services_reject_entry_impersonating_owners_lifecycle() -> None:
    reset_runtime_services_for_testing()
    lifecycle = DcaOrderLifecycle()
    PlacementRecoveryEntry(lifecycle=lifecycle)
    fabricated = object.__new__(PlacementRecoveryEntry)
    fabricated.dca = lifecycle  # diff-guard-ok: test fabricated-entry attribute injection; suppression intentional  # type: ignore[attr-defined]

    with pytest.raises(TypeError, match="must be the entry owning"):
        build_runtime_services(
            placement_recovery=fabricated
        )  # diff-guard-ok: test fabricated-entry injection; suppression intentional  # type: ignore[arg-type]


def test_accumulation_resolver_never_constructs_compatibility_graph(monkeypatch):
    reset_runtime_services_for_testing()
    monkeypatch.setattr(
        "service.runtime_services.build_runtime_services",
        lambda: pytest.fail("no lifespan"),
    )
    assert get_active_accumulation_runtime() is None


def test_runtime_service_proxy_prefers_active_lifespan_graph() -> None:
    reset_runtime_services_for_testing()
    compatibility = get_runtime_services()
    active = build_runtime_services()
    proxy = RuntimeServiceProxy[DcaOrderLifecycle]("order_lifecycle")

    assert proxy._resolve() is compatibility.order_lifecycle

    activate_runtime_services(active)
    try:
        assert proxy._resolve() is active.order_lifecycle
        assert proxy._resolve() is proxy._resolve()
    finally:
        deactivate_runtime_services(active)
        reset_runtime_services_for_testing()


@pytest.mark.asyncio
async def test_runtime_services_close_controller_owned_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = build_runtime_services()
    closed: list[str] = []

    async def close_data() -> None:
        closed.append("data")

    async def close_statistics_exchange() -> None:
        closed.append("statistics_exchange")

    async def close_order_lifecycle() -> None:
        closed.append("order_lifecycle")

    monkeypatch.setattr(services.data, "close", close_data)
    monkeypatch.setattr(
        services.statistics_exchange,
        "close",
        close_statistics_exchange,
    )
    monkeypatch.setattr(services.order_lifecycle, "close", close_order_lifecycle)

    await services.shutdown()

    assert closed == ["data", "statistics_exchange", "order_lifecycle"]


@pytest.mark.asyncio
async def test_runtime_services_attempt_every_close_after_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services = build_runtime_services()
    closed: list[str] = []

    async def fail_data() -> None:
        closed.append("data")
        raise RuntimeError("data close failed")

    async def close_statistics_exchange() -> None:
        closed.append("statistics_exchange")

    async def close_order_lifecycle() -> None:
        closed.append("order_lifecycle")

    monkeypatch.setattr(services.data, "close", fail_data)
    monkeypatch.setattr(
        services.statistics_exchange,
        "close",
        close_statistics_exchange,
    )
    monkeypatch.setattr(services.order_lifecycle, "close", close_order_lifecycle)

    with pytest.raises(
        RuntimeServiceShutdownError,
        match="Controller service shutdown failed",
    ):
        await services.shutdown()

    assert closed == ["data", "statistics_exchange", "order_lifecycle"]


def test_proxy_monkeypatch_undo_restores_class_method(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Patch through the proxy; pytest 9.2.0 undoes with delattr on the proxy.

    The proxy forwards writes to the underlying service, so undo() must delete
    the shadowed instance attribute there and restore the class method without
    raising. Regression guard for the pytest 9.1.1 -> 9.2.0 toolchain bump:
    9.2.0 records NOTSET for forwarded setattr targets and undoes them via
    delattr, which the proxy must forward (RuntimeServiceProxy.__delattr__).
    """
    reset_runtime_services_for_testing()
    services = get_runtime_services()
    proxy = RuntimeServiceProxy("order_lifecycle")
    original = type(services.order_lifecycle).close

    monkeypatch.setattr(proxy, "close", lambda: None)
    assert proxy.close is not original
    # Fixture teardown after this body must restore the class method.


# Value: protects=build_runtime_services wires the accumulation notifier
#     into the default lifecycle and statistics exchanges, and delivery
#     reaches a listener through a real statistics balance read;
#     fails_when=the balance_notifier argument is dropped from either
#     construction site in runtime_services.py;
#     why_new=unit tests stub the notifier or call Exchange directly, so
#     dropping the production wiring would leave them green;
#     seam=none (in-process construction, stubbed CCXT client).
@pytest.mark.asyncio
async def test_default_runtime_services_deliver_balance_hints(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from service.accumulation.notifications import accumulation_input_notifications

    reset_runtime_services_for_testing()
    services = build_runtime_services()

    assert services.order_lifecycle.exchange._balance_manager._balance_notifier is (
        accumulation_input_notifications
    )
    assert services.statistics_exchange._balance_manager._balance_notifier is (
        accumulation_input_notifications
    )

    class _StubClient:
        markets = {"BTC/USDT": {"symbol": "BTC/USDT", "spot": True}}
        balance = {
            "free": {"USDT": "250.5", "BTC": "1.2345"},
            "used": {"USDT": "10", "BTC": "0"},
        }

        async def fetch_balance(self):
            return self.balance

    client = _StubClient()
    services.statistics_exchange.exchange = client
    monkeypatch.setattr(services.statistics_exchange, "_ensure_exchange", AsyncMock())
    monkeypatch.setattr(
        services.statistics_exchange, "_ensure_markets_loaded", AsyncMock()
    )

    hints: list[object] = []
    owner = object()
    accumulation_input_notifications.attach(owner, hints.append)
    try:
        assert (
            await services.statistics_exchange.get_free_quote_balance({}, "BTC/USDT")
            == 250.5
        )
        assert hints == [None]
        client.balance["used"]["USDT"] = "20"
        assert (
            await services.statistics_exchange.get_free_quote_balance(
                {}, "BTC/USDT", force_refresh=True
            )
            == 250.5
        )
        assert hints == [None, None]
    finally:
        accumulation_input_notifications.detach(owner)
    assert not accumulation_input_notifications.connected


def _fake_accumulation_runtime(*, ready, report, currency="USDC"):
    """Stand in for AccumulationRuntime at the reader seam.

    Value: protects=the analytics performance reader from depending on
        runtime objects; fails_when=activate stops binding the reader or
        the reader stops checking readiness on demand;
        seam=the public analytics reader (no DB); no_claim=valuation math.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    return SimpleNamespace(
        ready=ready,
        adapter=SimpleNamespace(config_provider=lambda: {"currency": currency}),
        performance=AsyncMock(return_value=report),
    )


@pytest.mark.asyncio
async def test_performance_reader_absent_without_active_accumulation() -> None:
    from service.analytics import read_accumulation_performance

    reset_runtime_services_for_testing()
    try:
        assert await read_accumulation_performance() is None
        services = build_runtime_services()
        activate_runtime_services(services)
        assert await read_accumulation_performance() is None
    finally:
        deactivate_runtime_services(services)
        reset_runtime_services_for_testing()
    assert await read_accumulation_performance() is None


@pytest.mark.asyncio
async def test_performance_reader_skips_unready_runtime_until_ready() -> None:
    """Repair-only startup binds an unready runtime that contributes nothing."""
    from service.analytics import read_accumulation_performance

    reset_runtime_services_for_testing()
    runtime = _fake_accumulation_runtime(
        ready=False, report={"complete": True, "by_quote": []}
    )
    services = build_runtime_services(accumulation=runtime)
    activate_runtime_services(services)
    try:
        assert await read_accumulation_performance() is None
        runtime.ready = True
        snapshot = await read_accumulation_performance()
        assert snapshot is not None
        assert snapshot.report == {"complete": True, "by_quote": []}
        assert snapshot.quote_currency == "USDC"
    finally:
        deactivate_runtime_services(services)
        reset_runtime_services_for_testing()


@pytest.mark.asyncio
async def test_performance_reader_replacement_and_stale_shutdown() -> None:
    from service.analytics import read_accumulation_performance

    reset_runtime_services_for_testing()
    first = _fake_accumulation_runtime(ready=True, report={"tag": "first"})
    second = _fake_accumulation_runtime(
        ready=True, report={"tag": "second"}, currency="USDT"
    )
    first_services = build_runtime_services(accumulation=first)
    second_services = build_runtime_services(accumulation=second)
    try:
        activate_runtime_services(first_services)
        assert (await read_accumulation_performance()).report == {"tag": "first"}
        activate_runtime_services(second_services)
        snapshot = await read_accumulation_performance()
        assert snapshot.report == {"tag": "second"}
        assert snapshot.quote_currency == "USDT"
        # A stale shutdown of the replaced graph must not unbind the new one.
        deactivate_runtime_services(first_services)
        assert (await read_accumulation_performance()).report == {"tag": "second"}
    finally:
        deactivate_runtime_services(second_services)
        reset_runtime_services_for_testing()
    assert await read_accumulation_performance() is None
