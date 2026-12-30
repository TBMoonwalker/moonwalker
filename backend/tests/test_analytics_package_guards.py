"""Structural guards for the service/analytics/ package (Phase 5h).

Value: protects=the lazy public surface of the analytics context:
    importing service.analytics must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, and production code outside the context reaches analytics
    only through that surface (never through an analytics member
    module);
fails_when=service/analytics/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the
    curated list without an update here, a deep
    ``service.analytics.<member>`` import reappears outside the context,
    or a probe passes green under PYTHONOPTIMIZE;
why_new=Phase 5h moved the six flat analytics modules into
    service/analytics/; Phase 6g consolidated the repair queue and
    indicator overlays into ``replay``; the context guard pins the
    static import graph, but no test pinned the package surface or the
    public-surface-only boundary for cross-context callers, mirroring
    the dedicated guards for config, marketdata, signals, and autopilot;
seam=none (subprocess import probes with the venv interpreter;
    AST-only checks for the import-shape rules);
no_claim=runtime wiring, reporting values, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.analytics
from service.analytics import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "ANALYTICS_CACHE_TTL_SECONDS",
    "ANALYTICS_LOOKBACK_YEARS",
    "AccumulationPerformanceReader",
    "AccumulationPerformanceSnapshot",
    "Analytics",
    "Backtest",
    "BacktestData",
    "BacktestTrade",
    "BacktestValidationError",
    "DcaSimulator",
    "OhlcvCandle",
    "PROFIT_TIMELINE_HORIZON",
    "ReplayIndicatorCandle",
    "ReplayIndicatorData",
    "Statistic",
    "TIMELINE_CACHE_TTL_SECONDS",
    "TradeReplayIndicatorService",
    "archive_replay_candles_for_deal",
    "bind_accumulation_performance_reader",
    "calculate_atr_percent_series",
    "candles_to_dataframe",
    "compute_stats_from_trades",
    "estimate_candle_count",
    "fetch_ohlcv",
    "read_accumulation_performance",
    "replay_repair_queue",
    "resolve_replay_archive_window_ms",
    "unbind_accumulation_performance_reader",
    "validate_backtest_range",
]

# Classes and functions carry __module__, so they resolve by identity
# and by owner module; the identity leg catches a same-module
# substitution that __module__ alone cannot distinguish. Constants and
# the replay_repair_queue singleton carry no __module__ of their own,
# so the probe checks them by identity only.
EXPECTED_OWNERS = {
    "ANALYTICS_CACHE_TTL_SECONDS": "service.analytics.overview",
    "ANALYTICS_LOOKBACK_YEARS": "service.analytics.overview",
    "AccumulationPerformanceReader": "service.analytics.performance",
    "AccumulationPerformanceSnapshot": "service.analytics.performance",
    "Analytics": "service.analytics.overview",
    "Backtest": "service.analytics.backtest",
    "BacktestData": "service.analytics.backtest",
    "BacktestTrade": "service.analytics.backtest",
    "BacktestValidationError": "service.analytics.backtest",
    "DcaSimulator": "service.analytics.backtest",
    "OhlcvCandle": "service.analytics.backtest",
    "PROFIT_TIMELINE_HORIZON": "service.analytics.performance",
    "ReplayIndicatorCandle": "service.analytics.replay",
    "ReplayIndicatorData": "service.analytics.replay",
    "Statistic": "service.analytics.performance",
    "TIMELINE_CACHE_TTL_SECONDS": "service.analytics.performance",
    "TradeReplayIndicatorService": "service.analytics.replay",
    "archive_replay_candles_for_deal": "service.analytics.replay",
    "bind_accumulation_performance_reader": "service.analytics.performance",
    "calculate_atr_percent_series": "service.analytics.backtest",
    "candles_to_dataframe": "service.analytics.backtest",
    "compute_stats_from_trades": "service.analytics.overview",
    "estimate_candle_count": "service.analytics.backtest",
    "fetch_ohlcv": "service.analytics.backtest",
    "read_accumulation_performance": "service.analytics.performance",
    "replay_repair_queue": "service.analytics.replay",
    "resolve_replay_archive_window_ms": "service.analytics.replay",
    "unbind_accumulation_performance_reader": "service.analytics.performance",
    "validate_backtest_range": "service.analytics.backtest",
}

# Member modules of the analytics package; importing one by name from
# the package itself (``from service.analytics import overview``) is a
# deep import.
_ANALYTICS_MEMBERS = frozenset(
    {
        "backtest",
        "overview",
        "performance",
        "replay",
    }
)

# Phase 6g consolidated the repair queue and indicator overlays into
# ``replay``; the retired member paths must not resolve again.
_RETIRED_REPLAY_MODULES = (
    "service.analytics.repair_queue",
    "service.analytics.replay_indicators",
)

# ``service.analytics`` itself survives as the package; the five other
# pre-move flat modules must not resolve anymore.
_OLD_FLAT_MODULES = (
    "service.backtest",
    "service.replay_candles",
    "service.replay_repair_queue",
    "service.statistic",
    "service.trade_replay_indicators",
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


def _resolution_probe(owners: dict[str, str]) -> str:
    """Build the probe that resolves every curated export in a fresh process."""
    # replay_repair_queue is a BoundedWorkQueue instance whose class
    # lives in infra.work_queue, so only its identity is checked.
    checks = "\n".join(
        (
            f"_exported = getattr(service.analytics, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            + (
                ""
                if name == "replay_repair_queue"
                else (
                    f"if hasattr(_exported, '__module__'):\n"
                    f"    assert _exported.__module__ == {owner!r}, {name!r}"
                )
            )
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.analytics\n"
        "assert not [n for n in sys.modules if n.startswith('service.analytics.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_analytics_loads_no_member_module(tmp_path: Path) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.analytics\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.analytics.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_owner_module(tmp_path: Path) -> None:
    """Accessing the queue export loads only ``replay`` and no heavy deps."""
    stdout = _run_probe(
        "import sys\n"
        "import service.analytics\n"
        "assert not [n for n in sys.modules if n.startswith('service.analytics.')]\n"
        "assert service.analytics.replay_repair_queue is not None\n"
        "assert service.analytics.replay_repair_queue._queue.maxsize == 128\n"
        "assert service.analytics.replay_repair_queue._worker_count == 1\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.analytics.')\n"
        ")\n"
        "print(loaded)\n"
        "assert 'pandas' not in sys.modules\n"
        "assert 'ccxt' not in sys.modules\n"
        "assert 'model' not in sys.modules\n"
        "print('queue-lightweight-ok')\n",
        tmp_path,
    )
    assert stdout == "['service.analytics.replay']\nqueue-lightweight-ok"


def test_public_surface_access_loads_only_the_owner_module_for_overview(
    tmp_path: Path,
) -> None:
    """Accessing an overview export loads that owner and nothing else."""
    stdout = _run_probe(
        "import sys\n"
        "import service.analytics\n"
        "assert not [n for n in sys.modules if n.startswith('service.analytics.')]\n"
        "assert service.analytics.compute_stats_from_trades is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.analytics.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.analytics.overview']"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class/function resolves to its owner module on access."""
    assert set(EXPECTED_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS), tmp_path)
    assert stdout == "resolved"


def test_probe_fails_closed_under_python_optimize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken export must fail the probe even with PYTHONOPTIMIZE set."""
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    broken = dict(EXPECTED_OWNERS)
    # A wrong owner whose module lacks the name: the identity check must
    # raise in the probe and fail it closed.
    broken["Statistic"] = "service.analytics.overview"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the analytics API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_type_checking_imports_match_curated_surface() -> None:
    """TYPE_CHECKING imports name exactly the curated exports, from their owners."""
    tree = ast.parse(
        (BACKEND_DIR / "service" / "analytics" / "__init__.py").read_text(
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
    assert set(imports) == set(CURATED_SURFACE)
    assert imports == EXPECTED_OWNERS


def test_resolved_import_module_edge_cases() -> None:
    """Relative resolution returns None for bare and overflowing imports."""
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse("from ....analytics.overview import Analytics\n").body[0]
    assert isinstance(overflowing, ast.ImportFrom)
    assert (
        _resolved_import_module(
            overflowing, BACKEND_DIR / "service" / "dca" / "synthetic.py"
        )
        is None
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute."""
    with pytest.raises(AttributeError, match="has no attribute"):
        service.analytics.MissingCuratedName


def test_queue_singleton_identity_is_preserved() -> None:
    """The public surface returns the repair queue's own singleton object."""
    from service.analytics.replay import replay_repair_queue

    assert service.analytics.replay_repair_queue is replay_repair_queue


def test_replay_exports_stay_lightweight(tmp_path: Path) -> None:
    """Archive and indicator exports load only ``replay`` (Phase 6g).

    Value: protects=the consolidated module from regrowing module-level
    pandas/ccxt/model/ledger imports that would re-enter the
    ledger -> infra -> analytics cycle or make queue access heavy;
    fails_when=accessing a replay export loads pandas, ccxt, model, the
    ledger, strategies, or the market-data ``data`` module;
    seam=fresh-process probe; no_claim=runtime behavior.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.analytics\n"
        "assert not [n for n in sys.modules if n.startswith('service.analytics.')]\n"
        "from service.analytics import (\n"
        "    ReplayIndicatorCandle,\n"
        "    TradeReplayIndicatorService,\n"
        "    archive_replay_candles_for_deal,\n"
        "    replay_repair_queue,\n"
        "    resolve_replay_archive_window_ms,\n"
        ")\n"
        "assert sorted(\n"
        "    n for n in sys.modules if n.startswith('service.analytics.')\n"
        ") == ['service.analytics.replay']\n"
        "for _heavy in (\n"
        "    'pandas', 'ccxt', 'ccxt.async_support', 'model',\n"
        "    'service.ledger', 'service.ledger.trades',\n"
        "    'service.strategies', 'service.marketdata.data',\n"
        "):\n"
        "    assert _heavy not in sys.modules, _heavy\n"
        "print('replay-lightweight-ok')\n",
        tmp_path,
    )
    assert stdout == "replay-lightweight-ok"


def test_replay_import_orders_do_not_cycle(tmp_path: Path) -> None:
    """Database, ledger and persistence import first without a cycle (Phase 6g).

    Value: protects=the deferred ``Trades``/archive imports from
    re-entering a half-initialized ``replay`` module when a consumer
    loads before analytics; fails_when=any consumer-first order raises
    ``ImportError`` or the queue identity splits;
    seam=fresh-process probes; no_claim=runtime behavior.
    """
    probes = (
        (
            "from service.infra.database import Database\n"
            "from service.analytics import archive_replay_candles_for_deal\n"
            "print('database-first-ok')\n",
            "database-first-ok",
        ),
        (
            "from service.ledger import Trades\n"
            "from service.analytics import TradeReplayIndicatorService\n"
            "print('ledger-first-ok')\n",
            "ledger-first-ok",
        ),
        (
            "from service.orders.contracts import persistence\n"
            "from service.analytics import replay_repair_queue\n"
            "assert persistence.replay_repair_queue is replay_repair_queue\n"
            "print('persistence-first-ok')\n",
            "persistence-first-ok",
        ),
        (
            "from service.analytics import replay_repair_queue\n"
            "from service.infra.database import Database\n"
            "from service.ledger import Trades\n"
            "print('analytics-first-ok')\n",
            "analytics-first-ok",
        ),
    )
    for probe, expected in probes:
        assert _run_probe(probe, tmp_path) == expected


def test_replay_loggers_route_to_distinct_files(tmp_path: Path) -> None:
    """The three replay loggers keep their separate files (Phase 6g).

    Value: protects=archive repair, order persistence and trade
    indicator messages from collapsing into one file when the three
    former ``logging`` globals were renamed; fails_when=a logger
    attaches a handler for a different log file;
    seam=fresh-process probe; no_claim=log contents.
    """
    stdout = _run_probe(
        "import logging\n"
        "import service.analytics.replay as replay\n"
        "expected = {\n"
        "    replay.replay_candles_logging: 'replay_candles.log',\n"
        "    replay.order_persistence_logging: 'order_persistence.log',\n"
        "    replay.trades_logging: 'trades.log',\n"
        "}\n"
        "for _logger, _filename in expected.items():\n"
        "    _files = [\n"
        "        handler.baseFilename\n"
        "        for handler in _logger.handlers\n"
        "        if isinstance(handler, logging.FileHandler)\n"
        "    ]\n"
        "    assert len(_files) == 1, _logger.name\n"
        "    assert _files[0].endswith('/' + _filename), _logger.name\n"
        "assert replay.order_persistence_logging is logging.getLogger(\n"
        "    'order_persistence'\n"
        ")\n"
        "print('replay-loggers-ok')\n",
        tmp_path,
    )
    assert stdout == "replay-loggers-ok"


def test_retired_replay_modules_are_gone(tmp_path: Path) -> None:
    """Phase 6g: ``repair_queue`` and ``replay_indicators`` no longer exist."""
    probe = (
        "import importlib\n"
        f"for _name in {_RETIRED_REPLAY_MODULES!r}:\n"
        "    try:\n"
        "        importlib.import_module(_name)\n"
        "    except ModuleNotFoundError:\n"
        "        continue\n"
        "    raise AssertionError(_name)\n"
        "print('retired replay modules gone')\n"
    )
    assert _run_probe(probe, tmp_path) == "retired replay modules gone"


def test_old_flat_analytics_modules_are_gone(tmp_path: Path) -> None:
    """The five pre-move flat modules must not resolve anymore."""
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
    members = sorted(f"service.analytics.{member}" for member in _ANALYTICS_MEMBERS)
    probe = (
        "import importlib\n"
        f"for _name in {members!r}:\n"
        "    importlib.import_module(_name)\n"
        "print('members resolved')\n"
    )
    assert _run_probe(probe, tmp_path) == "members resolved"


def test_production_paths_excludes_only_the_analytics_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deep-import scan covers non-analytics code, even under an ``analytics`` checkout."""
    backend = tmp_path / "analytics" / "backend"
    for relative in (
        "controller/view.py",
        "service/orchestration/engine.py",
        "service/analytics/overview.py",
        "service/analytics/performance.py",
        "service/orders/admission/trading_controls.py",
        "app.py",
    ):
        path = backend / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "BACKEND_DIR", backend)
    found = {path.relative_to(backend).as_posix() for path in _production_paths()}
    assert found == {
        "app.py",
        "controller/view.py",
        "service/orders/admission/trading_controls.py",
        "service/orchestration/engine.py",
    }


def _production_paths():
    """Yield production modules outside the analytics context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the analytics context itself, by repo-relative
        # path: matching "analytics" anywhere in the absolute path would
        # silently skip every nested module when the checkout sits under
        # a directory named analytics.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "analytics"):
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


def _deep_analytics_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.analytics.<member>`` imports in one parsed file.

    The public surface itself (``service.analytics``) is allowed; only
    member modules count, including importing a member by name from the
    package. Relative imports are resolved, so a
    ``from ..analytics.performance import ...`` from a sibling package
    is caught the same way as the absolute form. Function-local imports
    are included because ``ast.walk`` visits every scope.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.analytics."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.analytics":
                for alias in node.names:
                    if alias.name in _ANALYTICS_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.analytics import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.analytics."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_analytics_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.analytics.<member>`` path."""
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_analytics_imports(path, tree))
    assert not offenders, (
        "production code must use the service.analytics public surface: "
        + "; ".join(offenders)
    )


def test_deep_analytics_imports_catches_relative_member_imports() -> None:
    """Relative member imports from a sibling package must be flagged."""
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_analytics_imports(
        path, ast.parse("from ..analytics.performance import Statistic\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.analytics.performance import ..."
    ]
    assert (
        _deep_analytics_imports(path, ast.parse("from ..analytics import Statistic\n"))
        == []
    )
    assert (
        _deep_analytics_imports(
            path, ast.parse("from service.analytics import Statistic\n")
        )
        == []
    )
    assert _deep_analytics_imports(
        path, ast.parse("from service.analytics import performance\n")
    ) == ["service/dca/synthetic.py: from service.analytics import performance ..."]
    assert _deep_analytics_imports(
        path, ast.parse("from ..analytics import overview\n")
    ) == ["service/dca/synthetic.py: from service.analytics import overview ..."]
    assert _deep_analytics_imports(path, ast.parse("import service.analytics\n")) == []
    assert _deep_analytics_imports(
        path, ast.parse("import service.analytics.performance\n")
    ) == ["service/dca/synthetic.py: import service.analytics.performance"]


def test_deep_analytics_imports_catches_function_local_member_imports() -> None:
    """A lazy (function-local) deep import must be flagged too."""
    path = BACKEND_DIR / "service" / "orders" / "admission" / "synthetic.py"
    offenders = _deep_analytics_imports(
        path,
        ast.parse(
            "def _get_statistic():\n"
            "    from service.analytics.performance import Statistic\n"
            "    return Statistic()\n"
        ),
    )
    assert offenders == [
        "service/orders/admission/synthetic.py: from service.analytics.performance import ..."
    ]
    assert (
        _deep_analytics_imports(
            path,
            ast.parse(
                "def _get_statistic():\n"
                "    from service.analytics import Statistic\n"
                "    return Statistic()\n"
            ),
        )
        == []
    )
