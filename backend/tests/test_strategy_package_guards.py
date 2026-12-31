"""Structural guards for the service/strategies/ package (Phase 5d).

Value: protects=the lazy public surface of the strategies context:
    importing service.strategies must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, and production code outside the context reaches strategy
    services only through that surface (never through a strategies
    member module);
fails_when=service/strategies/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the
    curated list without an update here, a deep
    ``service.strategies.<member>`` import reappears outside the
    context, or a probe passes green under PYTHONOPTIMIZE;
why_new=Phase 5d moved nine flat strategy modules into
    service/strategies/; the context guard pins the static import
    graph, but no test pinned the package surface or the
    public-surface-only boundary for cross-context callers, mirroring
    the dedicated guards for config, marketdata, and signals;
seam=none (subprocess import probes with the venv interpreter,
    mirroring test_signal_package_guards.py; AST-only checks for
    the import-shape rules);
no_claim=runtime wiring, strategy values, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.strategies
from service.strategies import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "BUILTIN_STRATEGIES",
    "BUILTIN_STRATEGY_BY_SLUG",
    "NODE_PALETTE",
    "PUBLIC_BUILTIN_SLUGS",
    "REQUIRED_INDICATOR_METHODS",
    "STRATEGY_IR_SCHEMA_VERSION",
    "SUPPORTED_INDICATORS",
    "BuiltinStrategySpec",
    "StrategyChartIndicatorBuilder",
    "build_builtin_ir",
    "build_strategy_explanation",
    "candle_frame",
    "create_blank_strategy",
    "delete_custom_strategy",
    "duplicate_strategy",
    "evaluate_conditions",
    "evaluate_strategy_graph",
    "filter_supported_strategies",
    "get_accumulation_strategy_support_error",
    "get_configured_strategy_history_lookback_days",
    "get_configured_strategy_min_history_candles",
    "get_strategy_adapter",
    "get_strategy_detail",
    "get_strategy_min_history_candles",
    "get_strategy_support_error",
    "get_supported_public_builtin_strategies",
    "graph_history",
    "indicator_history",
    "indicator_series",
    "list_strategy_options",
    "list_strategy_summaries",
    "load_accumulation_strategy_version",
    "normalize_strategy_slug",
    "promote_strategy_version",
    "regime_accumulation_graph",
    "run_strategy_health_check",
    "seed_builtin_strategies",
    "validate_strategy_ir",
    "validate_strategy_ir_document",
]

# Classes and functions carry __module__, so they resolve by identity
# and by owner module; the identity leg catches a same-module
# substitution that __module__ alone cannot distinguish.
EXPECTED_OWNERS = {
    "BuiltinStrategySpec": "service.strategies.catalog",
    "StrategyChartIndicatorBuilder": "service.strategies.charts",
    "build_builtin_ir": "service.strategies.persistence",
    "build_strategy_explanation": "service.strategies.persistence",
    "candle_frame": "service.strategies.conditions",
    "create_blank_strategy": "service.strategies.persistence",
    "delete_custom_strategy": "service.strategies.persistence",
    "duplicate_strategy": "service.strategies.persistence",
    "evaluate_conditions": "service.strategies.conditions",
    "evaluate_strategy_graph": "service.strategies.runtime",
    "filter_supported_strategies": "service.strategies.capability",
    "get_accumulation_strategy_support_error": "service.strategies.capability",
    "get_configured_strategy_history_lookback_days": "service.strategies.capability",
    "get_configured_strategy_min_history_candles": "service.strategies.capability",
    "get_strategy_adapter": "service.strategies.runtime",
    "get_strategy_detail": "service.strategies.persistence",
    "get_strategy_min_history_candles": "service.strategies.capability",
    "get_strategy_support_error": "service.strategies.capability",
    "get_supported_public_builtin_strategies": "service.strategies.capability",
    "graph_history": "service.strategies.conditions",
    "indicator_history": "service.strategies.conditions",
    "indicator_series": "service.strategies.conditions",
    "list_strategy_options": "service.strategies.persistence",
    "list_strategy_summaries": "service.strategies.persistence",
    "load_accumulation_strategy_version": "service.strategies.runtime",
    "normalize_strategy_slug": "service.strategies.persistence",
    "promote_strategy_version": "service.strategies.persistence",
    "regime_accumulation_graph": "service.strategies.presets",
    "run_strategy_health_check": "service.strategies.runtime",
    "seed_builtin_strategies": "service.strategies.persistence",
    "validate_strategy_ir": "service.strategies.persistence",
    "validate_strategy_ir_document": "service.strategies.ir",
}

# Constants and collections carry no usable owner __module__, so they
# resolve by identity alone.
EXPECTED_CONSTANT_OWNERS = {
    "BUILTIN_STRATEGIES": "service.strategies.catalog",
    "BUILTIN_STRATEGY_BY_SLUG": "service.strategies.catalog",
    "NODE_PALETTE": "service.strategies.catalog",
    "PUBLIC_BUILTIN_SLUGS": "service.strategies.catalog",
    "REQUIRED_INDICATOR_METHODS": "service.strategies.capability",
    "STRATEGY_IR_SCHEMA_VERSION": "service.strategies.catalog",
    "SUPPORTED_INDICATORS": "service.strategies.catalog",
}

# Member modules of the strategies package; importing one by name from
# the package itself (``from service.strategies import runtime``) is a
# deep import.
_STRATEGIES_MEMBERS = frozenset(
    {
        "catalog",
        "capability",
        "charts",
        "conditions",
        "ir",
        "persistence",
        "presets",
        "runtime",
    }
)

_OLD_FLAT_MODULES = (
    "service.shared_accumulation",
    "service.strategy_builder",
    "service.strategy_capability",
    "service.strategy_catalog",
    "service.strategy_chart_indicators",
    "service.strategy_conditions",
    "service.strategy_ir",
    "service.strategy_persistence",
    "service.strategy_runtime",
)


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


def _resolution_probe(owners: dict[str, str], *, check_module: bool) -> str:
    """Build the probe that resolves every curated export in a fresh process.

    Each export is checked by identity against its owner module. When
    ``check_module`` is set, ``__module__`` must name the owner too, so a
    same-module substitution cannot pass on identity alone.
    """
    checks = "\n".join(
        (
            f"_exported = getattr(service.strategies, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            + (
                f"assert _exported.__module__ == {owner!r}, {name!r}\n"
                if check_module
                else ""
            )
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.strategies\n"
        "assert not [n for n in sys.modules if n.startswith('service.strategies.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_strategies_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.strategies\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.strategies.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_owner_module(tmp_path: Path) -> None:
    """Accessing one export loads its owner module and nothing else.

    Value: protects=the lazy surface against an eager cascade from one
        export to the whole package; the catalog owner imports only the
        standard library, so exactly one member module may appear;
        fails_when=accessing the export loads additional member modules
        or the value stops resolving; seam=none (fresh-process probe);
        no_claim=runtime behavior beyond the import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.strategies\n"
        "assert not [n for n in sys.modules if n.startswith('service.strategies.')]\n"
        "assert service.strategies.STRATEGY_IR_SCHEMA_VERSION == 1\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.strategies.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.strategies.catalog']"


def test_supported_public_builtin_helper_loads_only_capability_and_catalog(
    tmp_path: Path,
) -> None:
    """Phase 6k: the Config discovery helper loads only its sibling owners.

    Value: protects=``get_supported_public_builtin_strategies`` from
        pulling runtime/persistence or market-data modules when Config
        resolves it during metadata refresh;
        fails_when=resolving the helper loads any service.strategies
        member other than capability and its catalog sibling, or the
        ordered result drifts;
        seam=none (fresh-process probe);
        no_claim=capability behavior (covered by test_strategy_capability.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.strategies\n"
        "assert not [n for n in sys.modules if n.startswith('service.strategies.')]\n"
        "assert service.strategies.get_supported_public_builtin_strategies() == [\n"
        "    'regime_accumulation', 'ema_down', 'ema20_swing',\n"
        "    'ema20_swing_reverse', 'ema_low', 'ema_swing', 'bollinger_buy',\n"
        "]\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.strategies.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.strategies.capability', 'service.strategies.catalog']"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class/function resolves to its owner module on access."""
    assert set(EXPECTED_OWNERS).isdisjoint(EXPECTED_CONSTANT_OWNERS)
    assert set(EXPECTED_OWNERS) | set(EXPECTED_CONSTANT_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS, check_module=True), tmp_path)
    assert stdout == "resolved"


def test_public_surface_constants_resolve_lazily(tmp_path: Path) -> None:
    """Every curated constant/collection export resolves by identity on access."""
    stdout = _run_probe(
        _resolution_probe(EXPECTED_CONSTANT_OWNERS, check_module=False), tmp_path
    )
    assert stdout == "resolved"


def test_probe_fails_closed_under_python_optimize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken export must fail the probe even with PYTHONOPTIMIZE set.

    Value: protects=every subprocess probe against an optimized
        interpreter silently stripping their assert checks;
        fails_when=_run_probe stops scrubbing PYTHONOPTIMIZE from the
        probe environment, letting a green probe pass over a broken
        surface; why_new=the Phase 5a/2 guards reproduced a resolution
        probe passing over a wrong export mapping under
        PYTHONOPTIMIZE=2 because the asserts were compiled out;
        seam=none (fresh-process probe under a monkeypatched
        environment); no_claim=anything beyond the probe's own failure
        behavior.
    """
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    broken = dict(EXPECTED_OWNERS)
    # A wrong owner whose module lacks the name: the identity check must
    # raise in the probe and fail it closed.
    broken["StrategyChartIndicatorBuilder"] = "service.strategies.catalog"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken, check_module=True), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the strategy API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_type_checking_imports_match_curated_surface() -> None:
    """TYPE_CHECKING imports name exactly the curated exports, from their owners.

    Value: protects=the static typing surface from drifting from the
        runtime lazy surface (mypy only sees the TYPE_CHECKING block);
        fails_when=a TYPE_CHECKING import is added, dropped, or pointed
        at a different owner module than _LAZY_EXPORTS resolves;
        why_new=the curated-surface test reads __all__ at runtime, which
        never imports the TYPE_CHECKING block; seam=none (AST only);
        no_claim=runtime resolution (the fresh-process probes pin that).
    """
    tree = ast.parse(
        (BACKEND_DIR / "service" / "strategies" / "__init__.py").read_text(
            encoding="utf-8"
        )
    )
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.ImportFrom) and stmt.module:
                    for alias in stmt.names:
                        imports[alias.asname or alias.name] = stmt.module
    owners = EXPECTED_OWNERS | EXPECTED_CONSTANT_OWNERS
    assert set(imports) == set(CURATED_SURFACE)
    assert imports == owners


def test_resolved_import_module_edge_cases() -> None:
    """Relative resolution returns None for bare and overflowing imports.

    Value: protects=_deep_strategies_imports from crashing or misjudging
        imports that resolve to no dotted module; fails_when=the
        level-overflow guard or the bare ``from . import`` fallback is
        dropped; why_new=the synthetic relative cases covered only
        resolvable member imports; seam=none (synthetic AST);
        no_claim=dynamic import access (no production caller).
    """
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse(
        "from ....strategies.runtime import GraphStrategyAdapter\n"
    ).body[0]
    assert isinstance(overflowing, ast.ImportFrom)
    assert (
        _resolved_import_module(
            overflowing, BACKEND_DIR / "service" / "dca" / "synthetic.py"
        )
        is None
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.strategies raises AttributeError for names
        outside the curated surface, keeping hasattr() and introspection
        honest; fails_when=__getattr__ returns None, raises a
        non-AttributeError, or defaults unknown names to an import;
        seam=none (in-process attribute probe); no_claim=runtime
        import isolation (the fresh-process guards pin that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.strategies.MissingCuratedName


def test_old_flat_strategy_modules_are_gone(tmp_path: Path) -> None:
    """The nine pre-move flat modules must not resolve anymore.

    Value: protects=Phase 5d from leaving forwarding shims behind;
        fails_when=any old flat path imports again; seam=none
        (fresh-process import probe); no_claim=the new deep paths
        resolve (the resolution probes pin those).
    """
    probe = (
        "import importlib\n"
        f"for _name in {_OLD_FLAT_MODULES!r}:\n"
        "    try:\n"
        "        importlib.import_module(_name)\n"
        "    except ModuleNotFoundError:\n"
        "        continue\n"
        "    raise AssertionError(_name)\n"
        "print('flat modules gone')\n"
    )
    assert _run_probe(probe, tmp_path) == "flat modules gone"


def test_member_modules_import_cleanly(tmp_path: Path) -> None:
    """Every new deep module path imports in a fresh interpreter."""
    probe = (
        "import importlib\n"
        f"for _name in {sorted(_STRATEGIES_MEMBERS)!r}:\n"
        "    importlib.import_module(f'service.strategies.{_name}')\n"
        "print('members resolved')\n"
    )
    assert _run_probe(probe, tmp_path) == "members resolved"


def _order_probe(*, strategies_first: bool) -> str:
    """Probe export resolution after importing the linked contexts in order.

    Strategies imports accumulation and marketdata (and vice versa), so
    resolution and preset construction must not depend on which side is
    imported first.
    """
    if strategies_first:
        head = (
            "import service.strategies\n"
            "import service.accumulation.strategy\n"
            "import service.marketdata\n"
        )
    else:
        head = (
            "import service.accumulation.strategy\n"
            "import service.marketdata\n"
            "import service.strategies\n"
        )
    return (
        head + "from importlib import import_module\n"
        "assert service.strategies.load_accumulation_strategy_version "
        "is getattr(import_module('service.strategies.runtime'), "
        "'load_accumulation_strategy_version')\n"
        "assert service.strategies.graph_history "
        "is getattr(import_module('service.strategies.conditions'), "
        "'graph_history')\n"
        "assert service.strategies.regime_accumulation_graph()['slug'] "
        "== 'regime_accumulation'\n"
        "print('order ok')\n"
    )


def test_strategies_resolve_before_accumulation_and_marketdata(
    tmp_path: Path,
) -> None:
    """Importing strategies first still resolves runtime/condition exports."""
    assert _run_probe(_order_probe(strategies_first=True), tmp_path) == "order ok"


def test_strategies_resolve_after_accumulation_and_marketdata(
    tmp_path: Path,
) -> None:
    """Importing accumulation/marketdata first still resolves the surface."""
    assert _run_probe(_order_probe(strategies_first=False), tmp_path) == "order ok"


def _production_paths():
    """Yield production modules outside the strategies context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the strategies context itself, by repo-relative
        # path: matching "strategies" anywhere in the absolute path
        # would silently skip every nested module when the checkout
        # sits under a directory named strategies.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "strategies"):
            yield path


def _resolved_import_module(node: ast.ImportFrom, path: Path) -> str | None:
    """Resolve an ``ImportFrom`` to its absolute dotted module name.

    Relative imports (``level > 0``) resolve against the importing
    file's package; absolute imports return ``node.module`` as written.
    Returns ``None`` for a bare ``from . import name`` with no module
    part.
    """
    if node.level == 0:
        return node.module
    package_parts = path.parent.relative_to(BACKEND_DIR).parts
    if node.level - 1 > len(package_parts):
        return None
    base = package_parts[: len(package_parts) - (node.level - 1)]
    if node.module:
        return ".".join((*base, *node.module.split(".")))
    return ".".join(base) or None


def _deep_strategies_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.strategies.<member>`` imports in one parsed file.

    The public surface itself (``service.strategies``) is allowed; only
    member modules count, including importing a member by name from
    the package. Relative imports are resolved, so a
    ``from ..strategies.runtime import ...`` from a sibling package is
    caught the same way as the absolute form.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.strategies."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.strategies":
                # ``from service.strategies import runtime`` imports a member
                # module by name; the public names themselves are allowed.
                for alias in node.names:
                    if alias.name in _STRATEGIES_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.strategies import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.strategies."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_strategies_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.strategies.<member>`` path.

    Value: protects=the Phase 5d public-surface boundary against a
        silent revert to deep imports (the static context guard
        resolves lazy surface imports to their owners, so a deep revert
        would pass it); fails_when=any production module outside
        service/strategies imports a member module directly, absolutely
        or relatively; why_new=the flat-to-package move created the
        deep paths this test pins; seam=none (AST only); no_claim=
        runtime import behavior (the fresh-process probes pin that
        separately).
    """
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_strategies_imports(path, tree))
    assert not offenders, (
        "production code must use the service.strategies public surface: "
        + "; ".join(offenders)
    )


def test_deep_strategies_imports_catches_relative_member_imports() -> None:
    """A relative member import from a sibling package must be flagged.

    Value: protects=the public-surface AST guard against a
        relative-import bypass (``from ..strategies.runtime import ...``
        from ``service/dca/`` resolves to the same member path the
        absolute form is caught for); fails_when=
        _deep_strategies_imports ignores ``ImportFrom`` level; why_new=
        the config guard shipped matching only the absolute prefix, so
        a relative deep import evaded it while the context guard still
        passed; seam=none (synthetic AST, no file on disk);
        no_claim=dynamic importlib/__import__ access (no production
        caller).
    """
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_strategies_imports(
        path, ast.parse("from ..strategies.runtime import GraphStrategyAdapter\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.strategies.runtime import ..."
    ]
    # The public surface itself, even relatively, is allowed.
    assert (
        _deep_strategies_imports(
            path, ast.parse("from ..strategies import graph_history\n")
        )
        == []
    )
    assert (
        _deep_strategies_imports(
            path, ast.parse("from service.strategies import graph_history\n")
        )
        == []
    )
    # Importing a member by name from the package itself is a deep import,
    # absolutely and relatively.
    assert _deep_strategies_imports(
        path, ast.parse("from service.strategies import runtime\n")
    ) == ["service/dca/synthetic.py: from service.strategies import runtime ..."]
    assert _deep_strategies_imports(
        path, ast.parse("from ..strategies import charts\n")
    ) == ["service/dca/synthetic.py: from service.strategies import charts ..."]
    # A bare package import is not a member import.
    assert (
        _deep_strategies_imports(path, ast.parse("import service.strategies\n")) == []
    )
    assert _deep_strategies_imports(
        path, ast.parse("import service.strategies.runtime\n")
    ) == ["service/dca/synthetic.py: import service.strategies.runtime"]
