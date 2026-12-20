"""Structural guards for the service/trading/ package (refactor Phase 2).

Value: protects=the lazy public surface of the trading context: importing
    service.trading must load none of its member modules, every curated
    name resolves to its owner on first access, and the model leaf reaches
    the lifecycle vocabulary through the public API without pulling in any
    other service context.
fails_when=service/trading/__init__.py regrows an eager first-party import,
    a curated name stops resolving, the surface grows beyond the curated
    list without an update here, or the model import pulls in a service
    module outside the trading leaf.
why_new=Phase 2 moved four shared modules into service/trading/ and fixed
    the model→service cycle (model/opentrades.py); the context guard pins
    the static import graph, but no test pinned the package surface or the
    runtime model edge.
seam=none (subprocess import probes with the venv interpreter and an
    isolated log directory, mirroring test_orders_package_guards.py).
no_claim=runtime wiring, trading outcomes, or economic results.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.trading
from service.trading import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "BuyIntent",
    "SellIntent",
    "TradeCloseReason",
    "TradeExposureState",
    "TradeLifecycleMode",
    "TradeModeConfigError",
    "TradeModeConfigErrorCode",
    "TradeModeErrorPayload",
    "build_invalid_backup_shape_error",
    "calculate_order_size",
    "calculate_so_percentage",
    "count_decimal_places",
    "has_fee_inclusive_cost",
    "normalize_close_reason",
    "parse_date_to_ms",
    "parse_lifecycle_mode",
]

EXPECTED_OWNERS = {
    "BuyIntent": "service.trading.trading_contracts",
    "SellIntent": "service.trading.trading_contracts",
    "TradeCloseReason": "service.trading.lifecycle_types",
    "TradeExposureState": "service.trading.lifecycle_types",
    "TradeLifecycleMode": "service.trading.lifecycle_types",
    "TradeModeConfigError": "service.trading.trade_lifecycle_config",
    "TradeModeConfigErrorCode": "service.trading.trade_lifecycle_config",
    "TradeModeErrorPayload": "service.trading.trade_lifecycle_config",
    "build_invalid_backup_shape_error": "service.trading.trade_lifecycle_config",
    "calculate_order_size": "service.trading.trade_math",
    "calculate_so_percentage": "service.trading.trade_math",
    "count_decimal_places": "service.trading.trade_math",
    "has_fee_inclusive_cost": "service.trading.trade_math",
    "normalize_close_reason": "service.trading.lifecycle_types",
    "parse_date_to_ms": "service.trading.trade_math",
    "parse_lifecycle_mode": "service.trading.lifecycle_types",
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


def test_importing_service_trading_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.trading\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.trading.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated name resolves to its owner module on first access.

    Value: protects=all sixteen lazy exports against a missing or wrong
    _LAZY_EXPORTS mapping; fails_when=the surface stops resolving a name
    or resolves it to the wrong module; why_new=the Phase 2 review required
    every export to be probed (the Wave 1 lesson: a probe that exercises
    only one export lets a dropped mapping pass green); seam=none
    (fresh-process probe); no_claim=runtime wiring beyond attribute
    resolution.
    """
    assert set(EXPECTED_OWNERS) == set(CURATED_SURFACE)
    checks = "\n".join(
        f"assert getattr(service.trading, {name!r}).__module__ == {owner!r}, {name!r}"
        for name, owner in EXPECTED_OWNERS.items()
    )
    stdout = _run_probe(
        "import sys\n"
        "import service.trading\n"
        "assert not [n for n in sys.modules if n.startswith('service.trading.')]\n"
        f"{checks}\n"
        "print('resolved')\n",
        tmp_path,
    )
    assert stdout == "resolved"


def test_public_surface_is_curated() -> None:
    """The surface exports the shared trading vocabulary, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.trading raises AttributeError for names outside
        the curated surface, keeping hasattr() and introspection honest;
        fails_when=__getattr__ returns None, raises a non-AttributeError,
        or defaults unknown names to an import; why_new=the sibling guards
        probe curated resolution and import isolation only, so a broken
        fallback passed green; seam=none (in-process attribute probe);
        no_claim=runtime import isolation (the fresh-process guards pin
        that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.trading.MissingCuratedName


def test_model_opentrades_imports_only_the_trading_leaf(tmp_path: Path) -> None:
    """The model leaf reaches trading through the public API alone.

    Value: protects=the Phase 2 cycle fix at runtime: model.opentrades
        must pull exactly the service, service.trading, and
        service.trading.lifecycle_types modules into a fresh interpreter —
        no other service context may leak into the model import graph;
        fails_when=the model imports another service context, or the
        trading surface stops resolving the lifecycle vocabulary the model
        field defaults need; why_new=the static guard pins the graph but
        not the runtime import behavior of the model package;
        seam=none (fresh-process probe); no_claim=database wiring or
        trading outcomes.
    """
    stdout = _run_probe(
        "import sys\n"
        "import model.opentrades\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name == 'service' or name.startswith('service.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service', 'service.trading', 'service.trading.lifecycle_types']"
