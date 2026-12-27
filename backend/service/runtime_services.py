"""Resolve the controller-facing service graph for one application lifespan."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, Literal, TypeVar, cast, overload

from service.accumulation.notifications import accumulation_input_notifications
from service.analytics import (
    AccumulationPerformanceReader,
    AccumulationPerformanceSnapshot,
    Analytics,
    Statistic,
    TradeReplayIndicatorService,
    bind_accumulation_performance_reader,
    unbind_accumulation_performance_reader,
)
from service.backup_restore import BackupService
from service.dca.order_lifecycle import DcaOrderLifecycle
from service.ledger import Trades
from service.log_viewer import LogViewerService
from service.marketdata import Data
from service.orders.admission.delisting_protection import DelistingProtectionService
from service.orders.admission.trading_controls import TradingControlsService
from service.orders.exchange.transport import Exchange
from service.orders.placement.recovery_entry import (
    PlacementRecoveryEntry,
    entry_for_lifecycle,
)
from service.orders.placement.repair import PlacementRepairService

if TYPE_CHECKING:
    from service.accumulation.runtime import AccumulationRuntime

ServiceT = TypeVar("ServiceT")


class RuntimeServiceShutdownError(RuntimeError):
    """Aggregate controller-service close failures after best-effort cleanup."""

    def __init__(self, failures: list[Exception]) -> None:
        self.failures = tuple(failures)
        super().__init__(
            f"Controller service shutdown failed in {len(failures)} step(s)"
        )


@dataclass(frozen=True)
class RuntimeServices:
    """Controller-facing collaborators owned by one application lifespan."""

    order_lifecycle: DcaOrderLifecycle
    trades: Trades
    data: Data
    analytics: Analytics
    backup: BackupService
    log_viewer: LogViewerService
    statistic: Statistic
    statistics_exchange: Exchange
    trading_controls: TradingControlsService
    trade_replay_indicators: TradeReplayIndicatorService
    delisting_protection: DelistingProtectionService
    placement_repair: PlacementRepairService
    accumulation: AccumulationRuntime | None = None

    async def shutdown(self) -> None:
        """Close clients held by controller-facing services."""
        failures: list[Exception] = []
        for close in (
            self.data.close,
            self.statistics_exchange.close,
            self.order_lifecycle.close,
        ):
            try:
                await close()
            except Exception as exc:  # noqa: BLE001 - attempt every owned closer.
                failures.append(exc)
        if failures:
            raise RuntimeServiceShutdownError(failures)


_active_services: RuntimeServices | None = None
_compatibility_services: RuntimeServices | None = None


def build_runtime_services(
    *,
    placement_recovery: PlacementRecoveryEntry | None = None,
    order_lifecycle: DcaOrderLifecycle | None = None,
    delisting_protection: DelistingProtectionService | None = None,
    statistics_balance_cache_ttl_seconds: float = 5.0,
    accumulation: AccumulationRuntime | None = None,
) -> RuntimeServices:
    """Build one internally shared controller service graph."""
    if placement_recovery is not None:
        entry = placement_recovery
        owner = entry_for_lifecycle(entry.dca)
        if owner is not None and owner is not entry:
            raise TypeError("placement_recovery must be the entry owning its lifecycle")
        if order_lifecycle is None:
            order_lifecycle = entry.dca
        elif entry.dca is not order_lifecycle:
            raise TypeError("placement_recovery must wrap the supplied order_lifecycle")
    else:
        if order_lifecycle is None:
            order_lifecycle = DcaOrderLifecycle(
                balance_notifier=accumulation_input_notifications
            )
        entry = entry_for_lifecycle(order_lifecycle)
        if entry is None:
            entry = PlacementRecoveryEntry(lifecycle=order_lifecycle)
    if not isinstance(order_lifecycle, DcaOrderLifecycle):
        raise TypeError("order_lifecycle must be a DcaOrderLifecycle")
    if order_lifecycle.trades is None:
        raise TypeError("order_lifecycle has no trades collaborator")
    lifecycle = order_lifecycle
    trades_service = order_lifecycle.trades
    statistic_service = Statistic(trades=trades_service)
    return RuntimeServices(
        order_lifecycle=lifecycle,
        trades=trades_service,
        data=Data(),
        analytics=Analytics(),
        backup=BackupService(),
        log_viewer=LogViewerService(),
        statistic=statistic_service,
        statistics_exchange=Exchange(
            balance_cache_ttl_seconds=statistics_balance_cache_ttl_seconds,
            balance_notifier=accumulation_input_notifications,
        ),
        trading_controls=TradingControlsService(
            order_lifecycle=lifecycle,
            trades=trades_service,
        ),
        trade_replay_indicators=TradeReplayIndicatorService(trades_service),
        delisting_protection=(
            delisting_protection or DelistingProtectionService.shared()
        ),
        placement_repair=entry.build_placement_repair(),
        accumulation=accumulation,
    )


def _accumulation_performance_reader(
    runtime: AccumulationRuntime,
) -> AccumulationPerformanceReader:
    """Supply the ready runtime's valuation on demand, without leaking it.

    The reader checks readiness at read time, so a runtime that stops
    being ready after its graph activates stops contributing immediately,
    and the currency is read from the same configuration source as before
    the analytics package seam.
    """

    class _RuntimePerformanceReader:
        async def read(self) -> AccumulationPerformanceSnapshot | None:
            if not runtime.ready:
                return None
            report = await runtime.performance()
            currency = str(
                runtime.adapter.config_provider().get("currency", "")
            ).upper()
            return AccumulationPerformanceSnapshot(
                report=report, quote_currency=currency
            )

    return _RuntimePerformanceReader()


def activate_runtime_services(services: RuntimeServices) -> None:
    """Expose the ready lifespan graph to controllers."""
    global _active_services
    _active_services = services
    bind_accumulation_performance_reader(
        _accumulation_performance_reader(services.accumulation)
        if services.accumulation is not None
        else None,
        owner=services,
    )


def deactivate_runtime_services(services: RuntimeServices) -> None:
    """Clear the active graph without disturbing a newer lifespan."""
    global _active_services
    if _active_services is services:
        _active_services = None
    # Unbinding is owner-gated in analytics, so a stale graph's shutdown
    # cannot clear a newer graph's reader.
    unbind_accumulation_performance_reader(services)


def get_runtime_services() -> RuntimeServices:
    """Resolve the active graph or lazily build the import-compatibility graph."""
    global _compatibility_services

    # Controller import
    #     |
    #     +--> no construction
    #     |
    # request during lifespan --> active graph
    # direct test/script call  --> one lazy compatibility graph
    if _active_services is not None:
        return _active_services
    if _compatibility_services is None:
        _compatibility_services = build_runtime_services()
    return _compatibility_services


def get_active_accumulation_runtime() -> AccumulationRuntime | None:
    """Resolve only the lifespan owner, never construct compatibility services."""
    return _active_services.accumulation if _active_services is not None else None


def reset_runtime_services_for_testing() -> None:
    """Clear resolver state between identity-focused unit tests."""
    global _active_services
    global _compatibility_services
    _active_services = None
    _compatibility_services = None
    unbind_accumulation_performance_reader()


class RuntimeServiceProxy(Generic[ServiceT]):
    """Delegate attribute access to one named service in the resolved graph."""

    def __init__(self, service_name: str) -> None:
        object.__setattr__(self, "_service_name", service_name)

    def _resolve(self) -> ServiceT:
        services = get_runtime_services()
        return cast(ServiceT, getattr(services, self._service_name))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._resolve(), name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "_service_name":
            object.__setattr__(self, name, value)
            return
        setattr(self._resolve(), name, value)

    def __delattr__(self, name: str) -> None:
        if name == "_service_name":
            object.__delattr__(self, name)
            return
        delattr(self._resolve(), name)


@overload
def runtime_service_proxy(
    service_name: Literal["order_lifecycle"],
) -> DcaOrderLifecycle: ...


@overload
def runtime_service_proxy(service_name: Literal["trades"]) -> Trades: ...


@overload
def runtime_service_proxy(service_name: Literal["data"]) -> Data: ...


@overload
def runtime_service_proxy(service_name: Literal["analytics"]) -> Analytics: ...


@overload
def runtime_service_proxy(service_name: Literal["backup"]) -> BackupService: ...


@overload
def runtime_service_proxy(service_name: Literal["log_viewer"]) -> LogViewerService: ...


@overload
def runtime_service_proxy(service_name: Literal["statistic"]) -> Statistic: ...


@overload
def runtime_service_proxy(
    service_name: Literal["statistics_exchange"],
) -> Exchange: ...


@overload
def runtime_service_proxy(
    service_name: Literal["trading_controls"],
) -> TradingControlsService: ...


@overload
def runtime_service_proxy(
    service_name: Literal["trade_replay_indicators"],
) -> TradeReplayIndicatorService: ...


@overload
def runtime_service_proxy(
    service_name: Literal["delisting_protection"],
) -> DelistingProtectionService: ...


@overload
def runtime_service_proxy(
    service_name: Literal["placement_repair"],
) -> PlacementRepairService: ...


def runtime_service_proxy(service_name: str) -> Any:
    """Return a lazy compatibility proxy for a controller module."""
    return RuntimeServiceProxy(service_name)
