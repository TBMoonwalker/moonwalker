"""Startup recovery entry for durable exchange placement intents.

Composes a caller-constructed recovery lifecycle through the orders-owned
protocol (implemented by ``DcaOrderLifecycle``) with the late-bound
accumulation seam. Owns the startup reconciliation entry point, the
operator placement-repair builder, and the shared exchange close.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

import helper
from service.orders.exchange.transport import Exchange
from service.orders.placement.intents import PlacementIntentService
from service.orders.placement.reconciliation import (
    PlacementReconciler,
    PlacementReconciliationSummary,
    RecoverAccumulation,
)
from service.orders.placement.recovery import PlacementRecoveryHandler
from service.orders.placement.repair import PlacementRepairService

logging = helper.LoggerFactory.get_logger("logs/orders.log", "orders")

# Identity-keyed ownership: id(lifecycle) -> (weakref to lifecycle,
# weakref to owning entry). Both sides are weak, so the registry never
# roots a lifecycle/entry pair; the identity check on lookup keeps
# distinct-but-equal lifecycles from resolving to one another's entry.
_OWNERS: dict[int, tuple[weakref.ReferenceType[Any], weakref.ReferenceType[Any]]] = {}


def entry_for_lifecycle(
    lifecycle: PlacementRecoveryLifecycle,
) -> PlacementRecoveryEntry | None:
    """Return the entry owning ``lifecycle``, or ``None`` if unowned."""
    pair = _OWNERS.get(id(lifecycle))
    if pair is None:
        return None
    lifecycle_ref, entry_ref = pair
    if lifecycle_ref() is not lifecycle:
        return None
    entry = entry_ref()
    if entry is None or entry.dca is not lifecycle:
        return None
    return entry


@runtime_checkable
class PlacementRecoveryLifecycle(Protocol):
    """Recovery surface a lifecycle must expose to startup reconciliation.

    Only the members ``PlacementRecoveryEntry`` uses: the shared exchange
    transport, the durable placement intents, the recovery handler builder,
    the writable reconciler factory, and the async close that releases the
    shared exchange. ``DcaOrderLifecycle`` implements this protocol
    structurally; orders code never imports the mode engine.

    ``reconciler_factory`` must be writable: ``PlacementRecoveryEntry``
    assigns its ``build_reconciler`` on construction. Lifecycles must
    support weak references: single-owner tracking is identity-based and
    never roots an entry/lifecycle pair. ``runtime_checkable``
    ``isinstance`` proves member presence only; mypy enforces the types
    and signatures.
    """

    @property
    def exchange(self) -> Exchange:
        """The shared exchange transport (read-only; DCA supplies a subtype)."""
        ...

    placement_intents: PlacementIntentService
    reconciler_factory: Callable[[], PlacementReconciler] | None

    def build_recovery_handler(self) -> PlacementRecoveryHandler:
        """Build the recovery handler for confirmed exchange effects."""
        ...

    async def close(self) -> None:
        """Close the shared exchange transport."""
        ...


class PlacementRecoveryEntry:
    """Start placement reconciliation and build the operator repair service."""

    def __init__(self, *, lifecycle: PlacementRecoveryLifecycle) -> None:
        """Compose the mode-neutral recovery entry over one recovery lifecycle.

        The entry is the documented wiring point for the bybit reconciler
        factory: it must read the accumulation seam at call time so the
        application can bind the seam after construction.
        """
        self.dca = lifecycle
        self.accumulation_recovery: RecoverAccumulation | None = None
        if entry_for_lifecycle(lifecycle) is not None:
            raise RuntimeError(
                "lifecycle already owned by another PlacementRecoveryEntry"
            )
        try:
            lifecycle_ref = weakref.ref(lifecycle)
            entry_ref = weakref.ref(self)
        except TypeError as exc:
            raise TypeError(
                "lifecycle must support weak references for single-owner tracking"
            ) from exc
        _OWNERS[id(lifecycle)] = (lifecycle_ref, entry_ref)
        try:
            lifecycle.reconciler_factory = self.build_reconciler
        except BaseException:
            _OWNERS.pop(id(lifecycle), None)
            raise

    def build_reconciler(self) -> PlacementReconciler:
        """Build the recovery reconciler, reading the seam at call time."""
        return PlacementReconciler(
            self.dca.exchange,
            self.dca.build_recovery_handler().resume,
            self.dca.placement_intents,
            accumulation_recovery=self.accumulation_recovery,
        )

    async def reconcile_placement_intents(
        self,
        config: dict[str, Any],
    ) -> PlacementReconciliationSummary:
        """Reconcile durable exchange effects before runtime producers start."""
        try:
            reconciler = self.build_reconciler()
            result = await reconciler.reconcile(config)
        except BaseException:
            try:
                await self.dca.close()
            except asyncio.CancelledError:
                raise
            except BaseException:
                logging.exception("recovery entry close failed while handling an error")
            raise
        try:
            await self.dca.close()
        except Exception:
            logging.exception(
                "recovery entry close failed after successful reconciliation"
            )
            raise
        return result

    def build_placement_repair(self) -> PlacementRepairService:
        """Build the operator repair service over the shared recovery path."""
        return PlacementRepairService(
            exchange=self.dca.exchange,
            intents=self.dca.placement_intents,
            resume_placement=self.build_reconciler().resume_placement,
        )

    async def close(self) -> None:
        """Close exchange resources owned by the composed lifecycle."""
        await self.dca.close()
