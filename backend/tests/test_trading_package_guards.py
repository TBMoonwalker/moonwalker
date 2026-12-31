"""Structural guards for the service/trading/ package (refactor Phase 2).

Value: protects=the lazy public surface of the trading context: importing
    service.trading must load none of its member modules, every curated
    name resolves to its owner's own object on first access, the model leaf
    reaches the lifecycle vocabulary through the public API without pulling
    in any other service context, and the trading members stay stdlib-only.
fails_when=service/trading/__init__.py regrows an eager first-party import,
    a curated name stops resolving or resolves to a different object than
    its owner exports, the surface grows beyond the curated list without an
    update here, the model import pulls in a service module outside the
    trading leaf or reverts to a deep trading import, a probe passes green
    under PYTHONOPTIMIZE, or a trading member gains a non-stdlib import.
why_new=Phase 2 moved four shared modules into service/trading/ and fixed
    the model→service cycle (model/opentrades.py); the context guard pins
    the static import graph, but no test pinned the package surface or the
    runtime model edge; the Phase 2 review added the identity, fail-closed,
    public-surface, and stdlib-leaf guards.
seam=none (subprocess import probes with the venv interpreter and an
    isolated log directory, mirroring test_orders_package_guards.py;
    AST-only checks for the import-shape and leaf rules).
no_claim=runtime wiring, trading outcomes, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.trading
from service.trading import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "AccumulationIdentity",
    "AccumulationLifecycle",
    "AccumulationStateError",
    "BuyIntent",
    "DEFAULT_EXECUTION_DRIFT_ATR_FRACTION",
    "DEFAULT_EXECUTION_DRIFT_MAX_PERCENT",
    "DEFAULT_EXECUTION_DRIFT_MIN_PERCENT",
    "DEFAULT_RECOVERY_MAX_DEAL_QUOTE",
    "LEGACY_SIZING_MODE",
    "RECOVERY_SHADOW_MODE",
    "RECOVERY_SIZING_MODES",
    "RECOVERY_TARGET_MODE",
    "RecoverySizingPolicy",
    "SellIntent",
    "TRADING_ATR_TIMEFRAME",
    "TradeCloseReason",
    "TradeExposureState",
    "TradeLifecycleMode",
    "TradeModeConfigError",
    "TradeModeConfigErrorCode",
    "TradeModeErrorPayload",
    "build_invalid_backup_shape_error",
    "calculate_order_size",
    "calculate_so_percentage",
    "canonical_decimal",
    "coerce_finite_number",
    "count_decimal_places",
    "decimal_error_tolerance",
    "float_error_tolerance",
    "format_trade_datetime",
    "has_fee_inclusive_cost",
    "is_finite_number",
    "normalize_close_reason",
    "operand_ulp",
    "positive_finite_number",
    "normalize_recovery_sizing_mode",
    "normalize_trade_datetime",
    "parse_date_to_ms",
    "parse_lifecycle_mode",
    "resolve_mission_pause_fields",
    "resolve_recovery_atr_timeframe",
    "trade_datetime_from_ms",
]

# Constants carry no __module__, so they resolve by identity alone; the
# __module__-checked EXPECTED_OWNERS below covers classes and functions.
EXPECTED_CONSTANT_OWNERS = {
    "DEFAULT_EXECUTION_DRIFT_ATR_FRACTION": "service.trading.recovery_sizing",
    "DEFAULT_EXECUTION_DRIFT_MAX_PERCENT": "service.trading.recovery_sizing",
    "DEFAULT_EXECUTION_DRIFT_MIN_PERCENT": "service.trading.recovery_sizing",
    "DEFAULT_RECOVERY_MAX_DEAL_QUOTE": "service.trading.recovery_sizing",
    "LEGACY_SIZING_MODE": "service.trading.recovery_sizing",
    "RECOVERY_SHADOW_MODE": "service.trading.recovery_sizing",
    "RECOVERY_SIZING_MODES": "service.trading.recovery_sizing",
    "RECOVERY_TARGET_MODE": "service.trading.recovery_sizing",
    "TRADING_ATR_TIMEFRAME": "service.trading.recovery_sizing",
}

EXPECTED_OWNERS = {
    "AccumulationIdentity": "service.trading.accumulation_identity",
    "AccumulationLifecycle": "service.trading.accumulation_identity",
    "AccumulationStateError": "service.trading.accumulation_identity",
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
    "canonical_decimal": "service.trading.bounded_decimal",
    "coerce_finite_number": "service.trading.numeric",
    "decimal_error_tolerance": "service.trading.numeric",
    "float_error_tolerance": "service.trading.numeric",
    "is_finite_number": "service.trading.numeric",
    "operand_ulp": "service.trading.numeric",
    "positive_finite_number": "service.trading.numeric",
    "count_decimal_places": "service.trading.trade_math",
    "format_trade_datetime": "service.trading.trade_math",
    "has_fee_inclusive_cost": "service.trading.trade_math",
    "normalize_close_reason": "service.trading.lifecycle_types",
    "normalize_recovery_sizing_mode": "service.trading.recovery_sizing",
    "normalize_trade_datetime": "service.trading.trade_math",
    "RecoverySizingPolicy": "service.trading.recovery_sizing",
    "parse_date_to_ms": "service.trading.trade_math",
    "parse_lifecycle_mode": "service.trading.lifecycle_types",
    "resolve_mission_pause_fields": "service.trading.lifecycle_types",
    "resolve_recovery_atr_timeframe": "service.trading.recovery_sizing",
    "trade_datetime_from_ms": "service.trading.trade_math",
}


def _run_probe(probe: str, tmp_path: Path) -> str:
    """Run one probe in a fresh interpreter and return its stdout."""
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND_DIR),
        "MOONWALKER_LOG_DIR": str(tmp_path),
    }
    # Probe checks are assert statements: an optimized interpreter would
    # strip them and turn every guard into a no-op that passes green.
    env.pop("PYTHONOPTIMIZE", None)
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


def _resolution_probe(owners: dict[str, str]) -> str:
    """Build the probe that resolves every curated export in a fresh process.

    Each export is checked two ways: ``__module__`` must name its owner, and
    the resolved object must be the owner module's own attribute (``is``).
    The identity leg catches a same-module substitution (two curated names
    sharing one owner) that ``__module__`` alone cannot distinguish.
    """
    checks = "\n".join(
        f"_exported = getattr(service.trading, {name!r})\n"
        f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
        f"assert _exported.__module__ == {owner!r}, {name!r}"
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.trading\n"
        "assert not [n for n in sys.modules if n.startswith('service.trading.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated name resolves to its owner module on first access.

    Value: protects=all forty-two lazy exports against a missing, wrong, or
    aliased _LAZY_EXPORTS mapping; fails_when=the surface stops resolving a
    name, resolves it to the wrong module, or resolves it to a different
    object than the owner module exports under that name; why_new=the Phase
    2 review required every export to be probed (the Wave 1 lesson: a probe
    that exercises only one export lets a dropped mapping pass green) and
    the outside review reproduced a same-module substitution passing a
    __module__-only check; seam=none (fresh-process probe); no_claim=runtime
    wiring beyond attribute resolution.
    """
    assert set(EXPECTED_OWNERS).isdisjoint(EXPECTED_CONSTANT_OWNERS)
    assert set(EXPECTED_OWNERS) | set(EXPECTED_CONSTANT_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS), tmp_path)
    assert stdout == "resolved"


def _constant_resolution_probe(owners: dict[str, str]) -> str:
    """Build the probe that resolves every curated constant by identity."""
    checks = "\n".join(
        f"_exported = getattr(service.trading, {name!r})\n"
        f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.trading\n"
        "assert not [n for n in sys.modules if n.startswith('service.trading.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_public_surface_constants_resolve_lazily(tmp_path: Path) -> None:
    """Every curated constant resolves to its owner module on first access.

    Value: protects=the Phase 4 #3 recovery-sizing constants against a
    missing or aliased _LAZY_EXPORTS mapping; fails_when=a constant stops
    resolving or resolves to a different object than the owner module
    exports under that name; why_new=constants carry no __module__, so the
    class/function probe cannot pin them; seam=none (fresh-process probe);
    no_claim=runtime wiring beyond attribute resolution.
    """
    stdout = _run_probe(_constant_resolution_probe(EXPECTED_CONSTANT_OWNERS), tmp_path)
    assert stdout == "resolved"


def test_probe_fails_closed_under_python_optimize(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken export must fail the probe even with PYTHONOPTIMIZE set.

    Value: protects=every subprocess probe against an optimized interpreter
        silently stripping their assert checks; fails_when=_run_probe stops
        scrubbing PYTHONOPTIMIZE from the probe environment, letting a
        green probe pass over a broken surface; why_new=the Phase 2 review
        reproduced a resolution probe passing over a wrong export mapping
        under PYTHONOPTIMIZE=2 because the asserts were compiled out;
        seam=none (fresh-process probe under a monkeypatched environment);
        no_claim=anything beyond the probe's own failure behavior.
    """
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    broken = dict(EXPECTED_OWNERS)
    # A wrong owner whose module lacks the name: the identity check must
    # raise AttributeError in the probe and fail it closed.
    broken["BuyIntent"] = "service.trading.lifecycle_types"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken), tmp_path)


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


def test_model_imports_trading_through_the_public_surface() -> None:
    """The model layer may import the trading surface, never its members.

    Value: protects=the documented model -> trading public-API boundary
        (design doc violation #8) against a silent revert to a deep import;
        fails_when=any model module imports service.trading.<member>
        directly — a form the runtime module-inventory probe and the static
        context guard both resolve to the same sanctioned edge, so the
        convention itself was unpinned; why_new=the Phase 2 review found a
        deep-import revert passing both existing guards; seam=none (AST
        only); no_claim=runtime import behavior (the fresh-process probe
        pins that separately).
    """
    for path in sorted((BACKEND_DIR / "model").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(BACKEND_DIR)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "service.trading" or module.startswith("service.trading."):
                    assert module == "service.trading", (
                        f"{relative} imports {module!r}; the model layer must "
                        "reach trading through the service.trading public surface"
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "service.trading" or alias.name.startswith(
                        "service.trading."
                    ):
                        assert alias.name == "service.trading", (
                            f"{relative} imports {alias.name!r}; the model layer "
                            "must reach trading through the service.trading "
                            "public surface"
                        )


def test_trading_members_import_only_the_standard_library() -> None:
    """Every trading member module must stay stdlib-only.

    Value: protects=the stdlib-only leaf rule stated by the package
        docstring and the design doc; fails_when=a trading member gains a
        first-party or third-party import; why_new=the static context guard
        drops imports whose root sits outside the tracked packages, so a
        third-party dependency would land silently, and the runtime probes
        pin import inventories rather than member dependencies; seam=none
        (AST only); no_claim=runtime behavior beyond the import inventory.
    """
    for path in sorted((BACKEND_DIR / "service" / "trading").glob("*.py")):
        if path.name == "__init__.py":
            # The package surface itself re-exports its members under
            # TYPE_CHECKING; that is the sanctioned PEP 562 mechanism, and
            # the no-members-loaded probe pins the surface separately.
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots = {alias.name.partition(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    # Level-1 relatives stay inside the package; anything
                    # escaping it would break the leaf rule.
                    assert node.level == 1, (
                        f"{path.name} escapes the package with a level-"
                        f"{node.level} relative import"
                    )
                    continue
                roots = {(node.module or "").partition(".")[0]}
            else:
                continue
            for root in roots:
                assert root in sys.stdlib_module_names, (
                    f"{path.name} imports non-stdlib {root!r}; the trading "
                    "context must stay stdlib-only"
                )
