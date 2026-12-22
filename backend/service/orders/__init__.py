"""Shared order machinery with the public surface kept lazy.

Importing this package must not load the exchange transport or the
placement recovery implementations (principle 4 of
docs/designs/backend-target-architecture.md): the curated classes resolve
on first attribute access, while internal arrows, tests, and guards use
the deep paths. The ``placement/`` subpackage may import the
``exchange/`` subpackage; the reverse direction is forbidden and
guard-tested (backend/tests/test_context_dependency_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.orders.exchange.transport import Exchange as Exchange
    from service.orders.placement.intents import (
        PlacementIntentService as PlacementIntentService,
    )
    from service.orders.placement.reconciliation import (
        PlacementReconciler as PlacementReconciler,
    )
    from service.orders.placement.recovery import (
        PlacementRecoveryHandler as PlacementRecoveryHandler,
    )
    from service.orders.placement.recovery_entry import (
        PlacementRecoveryEntry as PlacementRecoveryEntry,
    )
    from service.orders.placement.recovery_entry import (
        PlacementRecoveryLifecycle as PlacementRecoveryLifecycle,
    )
    from service.orders.placement.repair import (
        PlacementRepairService as PlacementRepairService,
    )
    from service.orders.placement.workflow import PlacementWorkflow as PlacementWorkflow

__all__ = [
    "Exchange",
    "PlacementIntentService",
    "PlacementReconciler",
    "PlacementRecoveryEntry",
    "PlacementRecoveryLifecycle",
    "PlacementRecoveryHandler",
    "PlacementRepairService",
    "PlacementWorkflow",
]

_LAZY_EXPORTS = {
    "Exchange": "service.orders.exchange.transport",
    "PlacementIntentService": "service.orders.placement.intents",
    "PlacementReconciler": "service.orders.placement.reconciliation",
    "PlacementRecoveryEntry": "service.orders.placement.recovery_entry",
    "PlacementRecoveryLifecycle": "service.orders.placement.recovery_entry",
    "PlacementRecoveryHandler": "service.orders.placement.recovery",
    "PlacementRepairService": "service.orders.placement.repair",
    "PlacementWorkflow": "service.orders.placement.workflow",
}


def __getattr__(name: str) -> object:
    """Load a curated public class only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
