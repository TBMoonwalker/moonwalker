"""Structural guards for the service/orders/ package (refactor Wave 1).

Value: protects=the lazy public surface of the orders context: importing
    service.orders must load neither the exchange transport nor the
    placement recovery implementations, and each curated name resolves
    to its owner class on first access.
fails_when=service/orders/__init__.py regrows an eager first-party
    import, a curated name stops resolving, or the surface grows beyond
    the curated list without an update here.
why_new=Wave 1 moved 20 modules into service/orders/; the context guard
    pins the static import graph and test_orders_split_guards.py probes
    the historical orders.py facade split, but no test pinned the
    package surface itself.
seam=none (subprocess import probes with the venv interpreter and an
    isolated log directory, mirroring test_orders_split_guards.py).
no_claim=runtime wiring, trading outcomes, or economic results.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.orders
from service.orders import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "Exchange",
    "PlacementIntentService",
    "PlacementReconciler",
    "PlacementRecoveryEntry",
    "PlacementRecoveryLifecycle",
    "PlacementRecoveryHandler",
    "PlacementRepairService",
    "PlacementWorkflow",
]

EXPECTED_OWNERS = {
    "Exchange": "service.orders.exchange.transport",
    "PlacementIntentService": "service.orders.placement.intents",
    "PlacementReconciler": "service.orders.placement.reconciliation",
    "PlacementRecoveryEntry": "service.orders.placement.recovery_entry",
    "PlacementRecoveryLifecycle": "service.orders.placement.recovery_entry",
    "PlacementRecoveryHandler": "service.orders.placement.recovery",
    "PlacementRepairService": "service.orders.placement.repair",
    "PlacementWorkflow": "service.orders.placement.workflow",
}


def _run_probe(probe: str, tmp_path: Path) -> str:
    """Run one probe in a fresh interpreter and return its stdout."""
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND_DIR),
        "MOONWALKER_LOG_DIR": str(tmp_path),
    }
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_importing_service_orders_loads_no_orders_submodule(
    tmp_path: Path,
) -> None:
    """The context surface must not pull transport or recovery at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.orders\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orders.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated name resolves to its owner module on first access.

    Value: protects=all seven lazy exports against a missing or wrong
    _LAZY_EXPORTS mapping; fails_when=the surface stops resolving a name
    or resolves it to the wrong module; why_new=the Wave 1 review found
    the original probe exercised only PlacementWorkflow, so a dropped
    mapping for any other export passed green; seam=none (fresh-process
    probe); no_claim=runtime wiring beyond attribute resolution.
    """
    assert set(EXPECTED_OWNERS) == set(CURATED_SURFACE)
    checks = "\n".join(
        f"assert getattr(service.orders, {name!r}).__module__ == {owner!r}, {name!r}"
        for name, owner in EXPECTED_OWNERS.items()
    )
    stdout = _run_probe(
        "import sys\n"
        "import service.orders\n"
        "assert not [n for n in sys.modules if n.startswith('service.orders.')]\n"
        f"{checks}\n"
        "print('resolved')\n",
        tmp_path,
    )
    assert stdout == "resolved"


def test_public_surface_is_curated() -> None:
    """The surface exports the cross-context entry points, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.orders raises AttributeError for names outside
        the curated surface, keeping hasattr() and introspection honest;
        fails_when=__getattr__ returns None, raises a non-AttributeError,
        or defaults unknown names to an import; why_new=the sibling guards
        probe curated resolution and import isolation only, so a broken
        fallback passed green; seam=none (in-process attribute probe);
        no_claim=runtime import isolation (the fresh-process guards pin
        that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.orders.MissingCuratedName
