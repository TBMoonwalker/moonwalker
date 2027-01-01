"""Structural guards for the service/orchestration/ package (Phase 5f).

Value: protects=the lazy public surface of the orchestration context:
    importing service.orchestration must load none of its member modules,
    the curated ``Watcher`` resolves to its owner's own object on first
    access, and production code outside the context reaches the
    orchestration only through that surface (never through a member
    module), and only the composition root (``app.py``) imports it at all;
fails_when=service/orchestration/__init__.py regrows an eager first-party
    import, ``Watcher`` stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the curated
    list without an update here, a deep
    ``service.orchestration.<member>`` import reappears outside the
    context, another production module starts importing orchestration,
    or a probe passes green under PYTHONOPTIMIZE;
why_new=Phase 5f moved the four flat watcher modules into
    service/orchestration/ (Phase 6m added the internal
    stream_health member, Phase 6n added history_warmup, Phase 6o added
    symbol_targets, Phase 6p added workers, Phase 6q added
    candles); the context guard pins the static import
    graph, but no test pinned the package surface or the
    public-surface-only boundary for cross-context callers, mirroring
    the dedicated guards for config, marketdata, signals, strategies,
    and ledger;
seam=none (subprocess import probes with the venv interpreter,
    mirroring test_ledger_package_guards.py; AST-only checks for the
    import-shape rules);
no_claim=runtime wiring, watcher behavior, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.orchestration
from service.orchestration import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = ["Watcher"]

# ``Watcher`` carries __module__, so it resolves by identity and by
# owner module; the identity leg catches a same-module substitution
# that __module__ alone cannot distinguish.
EXPECTED_OWNERS = {
    "Watcher": "service.orchestration.engine",
}

# Member modules of the orchestration package; importing one by name
# from the package itself (``from service.orchestration import engine``)
# is a deep import.
_ORCHESTRATION_MEMBERS = frozenset(
    {
        "candles",
        "engine",
        "history_warmup",
        "queue",
        "runtime",
        "stream_health",
        "symbol_targets",
        "tasks",
        "workers",
    }
)

_OLD_FLAT_MODULES = (
    "service.watcher",
    "service.watcher_queue",
    "service.watcher_runtime",
    "service.watcher_tasks",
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
    """Build the probe that resolves every curated export in a fresh process.

    Each export is checked by identity against its owner module and by
    ``__module__``, so a same-module substitution cannot pass on
    identity alone.
    """
    checks = "\n".join(
        (
            f"_exported = getattr(service.orchestration, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            f"assert _exported.__module__ == {owner!r}, {name!r}"
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.orchestration\n"
        "assert not [n for n in sys.modules if n.startswith('service.orchestration.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_orchestration_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_engine_and_its_siblings(
    tmp_path: Path,
) -> None:
    """Accessing ``Watcher`` loads the engine and its sibling modules.

    Value: protects=the lazy surface against an eager cascade beyond
        the engine's own imports; ``engine`` imports its eight
        siblings (candles, history_warmup, queue, runtime,
        stream_health, symbol_targets, tasks, workers), so exactly
        those nine member modules may appear;
        fails_when=accessing ``Watcher`` loads additional member
        modules or the value stops resolving; seam=none
        (fresh-process probe); no_claim=runtime behavior beyond the
        import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration\n"
        "assert not [n for n in sys.modules if n.startswith('service.orchestration.')]\n"
        "assert service.orchestration.Watcher is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == (
        "['service.orchestration.candles', 'service.orchestration.engine', "
        "'service.orchestration.history_warmup', 'service.orchestration.queue', "
        "'service.orchestration.runtime', 'service.orchestration.stream_health', "
        "'service.orchestration.symbol_targets', 'service.orchestration.tasks', "
        "'service.orchestration.workers']"
    )


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class/function resolves to its owner module on access."""
    assert set(EXPECTED_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS), tmp_path)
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
    broken["Watcher"] = "service.orchestration.runtime"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the orchestration API, nothing else."""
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
        (BACKEND_DIR / "service" / "orchestration" / "__init__.py").read_text(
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


def test_lazy_exports_match_curated_surface() -> None:
    """The runtime ``_LAZY_EXPORTS`` dict names exactly the curated exports.

    Value: protects=the runtime lazy surface from growing a hidden
        export (or dropping/mis-pointing a curated one) while
        ``__all__`` and the TYPE_CHECKING block still look right;
        the resolution probe pins only the curated names, so an
        extra ``_LAZY_EXPORTS`` entry -- for example one leaking a
        queue helper or runtime state through attribute access --
        would pass every other guard; fails_when=_LAZY_EXPORTS
        gains, drops, or re-points an entry relative to
        EXPECTED_OWNERS; seam=none (AST only, reading the dict
        literal and any subscript registrations);
        no_claim=runtime resolution (the fresh-process probes pin
        that separately).
    """
    tree = ast.parse(
        (BACKEND_DIR / "service" / "orchestration" / "__init__.py").read_text(
            encoding="utf-8"
        )
    )
    lazy_exports: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if isinstance(node.value, ast.Dict) and any(
            isinstance(target, ast.Name) and target.id == "_LAZY_EXPORTS"
            for target in node.targets
        ):
            for key, value in zip(node.value.keys, node.value.values):
                if isinstance(key, ast.Constant) and isinstance(value, ast.Constant):
                    lazy_exports[str(key.value)] = str(value.value)
        elif isinstance(node.value, ast.Constant):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "_LAZY_EXPORTS"
                    and isinstance(target.slice, ast.Constant)
                ):
                    lazy_exports[str(target.slice.value)] = str(node.value.value)
    assert lazy_exports == EXPECTED_OWNERS


def test_resolved_import_module_edge_cases() -> None:
    """Relative resolution returns None for bare and overflowing imports.

    Value: protects=_deep_orchestration_imports from crashing or
        misjudging imports that resolve to no dotted module;
        fails_when=the level-overflow guard or the bare ``from . import``
        fallback is dropped; why_new=the synthetic relative cases
        covered only resolvable member imports; seam=none (synthetic
        AST); no_claim=dynamic import access (no production caller).
    """
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse("from ....orchestration.engine import Watcher\n").body[0]
    assert isinstance(overflowing, ast.ImportFrom)
    assert (
        _resolved_import_module(
            overflowing, BACKEND_DIR / "service" / "dca" / "synthetic.py"
        )
        is None
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.orchestration raises AttributeError for
        names outside the curated surface, keeping hasattr() and
        introspection honest; fails_when=__getattr__ returns None,
        raises a non-AttributeError, or defaults unknown names to an
        import; seam=none (in-process attribute probe); no_claim=runtime
        import isolation (the fresh-process guards pin that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.orchestration.MissingCuratedName


def test_old_flat_watcher_modules_are_gone(tmp_path: Path) -> None:
    """The four pre-move flat modules must not resolve anymore.

    Value: protects=Phase 5f from leaving forwarding shims behind;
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
        f"for _name in {sorted(_ORCHESTRATION_MEMBERS)!r}:\n"
        "    importlib.import_module(f'service.orchestration.{_name}')\n"
        "print('members resolved')\n"
    )
    assert _run_probe(probe, tmp_path) == "members resolved"


def test_stream_health_imports_without_loading_engine(tmp_path: Path) -> None:
    """The heartbeat module must not pull the Watcher engine in.

    Value: protects=Phase 6m's extraction from re-coupling heartbeat
        state to the engine: ``stream_health`` imports only the
        marketdata timeframe conversion, so a fresh import loads
        neither ``engine`` nor any other orchestration member;
        fails_when=stream_health imports the engine (or a member
        that does); seam=none (fresh-process probe);
        no_claim=heartbeat behavior (test_watcher_stream_watchdog.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration.stream_health\n"
        "from service.orchestration.stream_health import StreamHealth\n"
        "assert StreamHealth is not None\n"
        "assert 'service.orchestration.engine' not in sys.modules\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.orchestration.stream_health']"


def test_stream_health_and_engine_import_in_either_order(tmp_path: Path) -> None:
    """Importing heartbeat first or engine first must resolve identically.

    Value: protects=the internal stream_health -> engine arrow from
        forming a module-level cycle when the heartbeat module is
        imported directly (as tests do) before the engine; both
        orders expose the same ``StreamHealth`` object;
        fails_when=one order raises or yields a different class;
        seam=none (fresh-process probes); no_claim=runtime behavior.
    """
    for first, second in (
        ("service.orchestration.stream_health", "service.orchestration.engine"),
        ("service.orchestration.engine", "service.orchestration.stream_health"),
    ):
        stdout = _run_probe(
            "import importlib\n"
            f"_first = importlib.import_module({first!r})\n"
            f"_second = importlib.import_module({second!r})\n"
            "assert _first is importlib.import_module(_first.__name__)\n"
            "assert _second is importlib.import_module(_second.__name__)\n"
            "print('import order ok')\n",
            tmp_path,
        )
        assert stdout == "import order ok"


def test_history_warmup_imports_without_loading_engine(tmp_path: Path) -> None:
    """The warmup module must not pull the Watcher engine in.

    Value: protects=Phase 6n's extraction from re-coupling warmup to
        the engine: ``history_warmup`` imports only config,
        marketdata, strategies and the ``runtime`` and
        ``symbol_targets`` siblings, so a fresh
        import loads neither ``engine`` nor any other orchestration
        member; fails_when=history_warmup imports the engine (or a
        member that does); seam=none (fresh-process probe);
        no_claim=warmup behavior (test_watcher_runtime.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration.history_warmup\n"
        "from service.orchestration.history_warmup import HistoryWarmup\n"
        "assert HistoryWarmup is not None\n"
        "assert 'service.orchestration.engine' not in sys.modules\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == (
        "['service.orchestration.candles', 'service.orchestration.history_warmup', "
        "'service.orchestration.runtime', 'service.orchestration.symbol_targets']"
    )


def test_history_warmup_and_engine_import_in_either_order(tmp_path: Path) -> None:
    """Importing warmup first or engine first must resolve identically.

    Value: protects=the internal history_warmup -> engine arrow from
        forming a module-level cycle when the warmup module is
        imported directly (as tests do) before the engine; both
        orders expose the same ``HistoryWarmup`` object;
        fails_when=one order raises or yields a different class;
        seam=none (fresh-process probes); no_claim=runtime behavior.
    """
    for first, second in (
        ("service.orchestration.history_warmup", "service.orchestration.engine"),
        ("service.orchestration.engine", "service.orchestration.history_warmup"),
    ):
        stdout = _run_probe(
            "import importlib\n"
            f"_first = importlib.import_module({first!r})\n"
            f"_second = importlib.import_module({second!r})\n"
            "assert _first is importlib.import_module(_first.__name__)\n"
            "assert _second is importlib.import_module(_second.__name__)\n"
            "print('import order ok')\n",
            tmp_path,
        )
        assert stdout == "import order ok"


def test_symbol_targets_imports_without_loading_engine(tmp_path: Path) -> None:
    """The target-selection module must not pull the Watcher engine in.

    Value: protects=Phase 6o's extraction from re-coupling target
        selection to the engine: ``symbol_targets`` imports only the
        ``runtime`` sibling, so a fresh import loads neither
        ``engine`` nor any other orchestration member;
        fails_when=symbol_targets imports the engine (or a member that
        does); seam=none (fresh-process probe);
        no_claim=target-selection behavior (test_watcher_runtime.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration.symbol_targets\n"
        "from service.orchestration.symbol_targets import SymbolTargets\n"
        "assert SymbolTargets is not None\n"
        "assert 'service.orchestration.engine' not in sys.modules\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == (
        "['service.orchestration.candles', 'service.orchestration.runtime', "
        "'service.orchestration.symbol_targets']"
    )


def test_symbol_targets_and_engine_import_in_either_order(tmp_path: Path) -> None:
    """Importing targets first or engine first must resolve identically.

    Value: protects=the internal symbol_targets -> engine arrow from
        forming a module-level cycle when the targets module is
        imported directly (as tests do) before the engine; both
        orders expose the same ``SymbolTargets`` object;
        fails_when=one order raises or yields a different class;
        seam=none (fresh-process probes); no_claim=runtime behavior.
    """
    for first, second in (
        ("service.orchestration.symbol_targets", "service.orchestration.engine"),
        ("service.orchestration.engine", "service.orchestration.symbol_targets"),
    ):
        stdout = _run_probe(
            "import importlib\n"
            f"_first = importlib.import_module({first!r})\n"
            f"_second = importlib.import_module({second!r})\n"
            "assert _first is importlib.import_module(_first.__name__)\n"
            "assert _second is importlib.import_module(_second.__name__)\n"
            "print('import order ok')\n",
            tmp_path,
        )
        assert stdout == "import order ok"


def test_workers_imports_without_loading_engine(tmp_path: Path) -> None:
    """The queue-worker module must not pull the Watcher engine in.

    Value: protects=Phase 6p's extraction from re-coupling the worker
        loops to the engine: ``workers`` imports only ``model``, the
        infra retry helper and the ``queue`` sibling, so a fresh
        import loads neither ``engine`` nor any other orchestration
        member; fails_when=workers imports the engine (or a member
        that does); seam=none (fresh-process probe);
        no_claim=worker behavior (test_watcher_workers.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration.workers\n"
        "from service.orchestration.workers import process_dca_queue, process_ohlcv_queue\n"
        "assert process_dca_queue is not None and process_ohlcv_queue is not None\n"
        "assert 'service.orchestration.engine' not in sys.modules\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.orchestration.queue', 'service.orchestration.workers']"


def test_workers_and_engine_import_in_either_order(tmp_path: Path) -> None:
    """Importing workers first or engine first must resolve identically.

    Value: protects=the internal workers -> engine arrow from
        forming a module-level cycle when the workers module is
        imported directly (as tests do) before the engine; both
        orders expose the same ``process_dca_queue`` function;
        fails_when=one order raises or yields a different function;
        seam=none (fresh-process probes); no_claim=runtime behavior.
    """
    for first, second in (
        ("service.orchestration.workers", "service.orchestration.engine"),
        ("service.orchestration.engine", "service.orchestration.workers"),
    ):
        stdout = _run_probe(
            "import importlib\n"
            f"_first = importlib.import_module({first!r})\n"
            f"_second = importlib.import_module({second!r})\n"
            "assert _first is importlib.import_module(_first.__name__)\n"
            "assert _second is importlib.import_module(_second.__name__)\n"
            "print('import order ok')\n",
            tmp_path,
        )
        assert stdout == "import order ok"


def test_candles_imports_without_loading_engine(tmp_path: Path) -> None:
    """The candle module must not pull the Watcher engine in.

    Value: protects=Phase 6q's extraction from re-coupling candle
        merging, rollover, snapshots and eviction to the engine:
        ``candles`` imports only the standard library and takes the
        candle mapping explicitly, so a fresh import loads neither
        ``engine`` nor any other orchestration member;
        fails_when=candles imports the engine (or a member that
        does); seam=none (fresh-process probe);
        no_claim=candle behavior (test_watcher_ohlcv_merge.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.orchestration.candles\n"
        "from service.orchestration.candles import merge_candle, prepare_ohlcv_write\n"
        "assert merge_candle is not None and prepare_ohlcv_write is not None\n"
        "assert 'service.orchestration.engine' not in sys.modules\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orchestration.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.orchestration.candles']"


def test_candles_and_engine_import_in_either_order(tmp_path: Path) -> None:
    """Importing candles first or engine first must resolve identically.

    Value: protects=the internal candles -> engine arrow from
        forming a module-level cycle when the candle module is
        imported directly (as tests do) before the engine; both
        orders expose the same ``prepare_ohlcv_write`` function;
        fails_when=one order raises or yields a different function;
        seam=none (fresh-process probes); no_claim=runtime behavior.
    """
    for first, second in (
        ("service.orchestration.candles", "service.orchestration.engine"),
        ("service.orchestration.engine", "service.orchestration.candles"),
    ):
        stdout = _run_probe(
            "import importlib\n"
            f"_first = importlib.import_module({first!r})\n"
            f"_second = importlib.import_module({second!r})\n"
            "assert _first is importlib.import_module(_first.__name__)\n"
            "assert _second is importlib.import_module(_second.__name__)\n"
            "print('import order ok')\n",
            tmp_path,
        )
        assert stdout == "import order ok"


def test_member_imports_create_one_watcher_handler_and_no_tasks(
    tmp_path: Path,
) -> None:
    """Importing the members must not double-register logs or spawn tasks.

    Value: protects=the ``watcher.log`` handler registration (the
        engine creates its logger at import) from duplicating when
        heartbeat state is imported alongside it, and import time
        from starting any asyncio work; fails_when=the watcher
        logger gains a second handler or an import leaves a task
        running; seam=none (fresh-process probe inside asyncio.run);
        no_claim=watcher behavior.
    """
    stdout = _run_probe(
        "import asyncio\n"
        "import logging\n"
        "import service.orchestration.candles\n"
        "import service.orchestration.engine\n"
        "import service.orchestration.history_warmup\n"
        "import service.orchestration.stream_health\n"
        "import service.orchestration.symbol_targets\n"
        "import service.orchestration.workers\n"
        "assert len(logging.getLogger('watcher').handlers) == 1\n"
        "async def _check():\n"
        "    assert len(asyncio.all_tasks()) == 1\n"
        "asyncio.run(_check())\n"
        "print('import side effects ok')\n",
        tmp_path,
    )
    assert stdout == "import side effects ok"


def test_production_paths_excludes_only_the_orchestration_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deep-import scan covers non-orchestration code, even under an ``orchestration`` checkout.

    Value: protects=test_production_code_imports_orchestration_only_through_the_public_surface
        from silently scanning nothing: exclusion is by repo-relative
        parts, so a checkout rooted under a directory named
        ``orchestration`` must still yield ``service/ledger/trades.py``
        while still excluding ``service/orchestration/*``;
        fails_when=_production_paths matches ``orchestration``
        anywhere in the absolute path (or drops a root);
        why_new=no test exercised _production_paths directly -- the
        real-tree scan passes either way because orchestration members
        use no deep imports from outside; seam=none (monkeypatched
        BACKEND_DIR, real generator); no_claim=import shapes found in
        the scanned files (the AST tests pin those).
    """
    backend = tmp_path / "orchestration" / "backend"
    for relative in (
        "controller/view.py",
        "service/ledger/trades.py",
        "service/orchestration/engine.py",
        "service/orchestration/runtime.py",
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
        "service/ledger/trades.py",
        "service/orders/admission/trading_controls.py",
    }


def _production_paths():
    """Yield production modules outside the orchestration context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the orchestration context itself, by repo-relative
        # path: matching "orchestration" anywhere in the absolute path
        # would silently skip every nested module when the checkout
        # sits under a directory named orchestration.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "orchestration"):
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


def _orchestration_imports(path: Path, tree: ast.Module) -> tuple[bool, list[str]]:
    """Return (any import, deep imports) for one parsed file.

    The public surface itself (``service.orchestration``) is allowed;
    only member modules count, including importing a member by name
    from the package. Relative imports are resolved, so a
    ``from ..orchestration.engine import ...`` from a sibling package
    is caught the same way as the absolute form. Function-local
    imports are included because ``ast.walk`` visits every scope.
    """
    any_import = False
    deep: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and (
                module == "service.orchestration"
                or module.startswith("service.orchestration.")
            ):
                any_import = True
            if module and module.startswith("service.orchestration."):
                deep.append(f"{relative}: from {module} import ...")
            elif module == "service.orchestration":
                for alias in node.names:
                    if alias.name in _ORCHESTRATION_MEMBERS:
                        deep.append(
                            f"{relative}: from service.orchestration import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "service.orchestration" or alias.name.startswith(
                    "service.orchestration."
                ):
                    any_import = True
                if alias.name.startswith("service.orchestration."):
                    deep.append(f"{relative}: import {alias.name}")
    return any_import, deep


def _deep_orchestration_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.orchestration.<member>`` imports in one parsed file."""
    return _orchestration_imports(path, tree)[1]


def test_production_code_imports_orchestration_only_through_the_public_surface() -> (
    None
):
    """No cross-context caller may import a ``service.orchestration.<member>`` path.

    Value: protects=the Phase 5f public-surface boundary against a
        silent revert to deep imports (the static context guard
        resolves lazy surface imports to their owners, so a deep revert
        would pass it); fails_when=any production module outside
        service/orchestration imports a member module directly,
        absolutely or relatively, at top level or function-locally;
        why_new=the flat-to-package move created the deep paths this
        test pins; seam=none (AST only); no_claim=runtime import
        behavior (the fresh-process probes pin that separately).
    """
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_orchestration_imports(path, tree))
    assert not offenders, (
        "production code must use the service.orchestration public surface: "
        + "; ".join(offenders)
    )


def test_only_the_composition_root_imports_orchestration() -> None:
    """Only ``app.py`` may import orchestration, through the public surface.

    Value: protects=D5's composition-root rule against a second
        external importer creeping in through the public surface,
        which the deep-import check alone would allow;
        fails_when=any production module other than ``app.py``
        imports ``service.orchestration`` in any form; seam=none
        (AST only); no_claim=runtime import behavior (the
        fresh-process probes pin that separately).
    """
    importers: set[str] = set()
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        any_import, _deep = _orchestration_imports(path, tree)
        if any_import:
            importers.add(path.relative_to(BACKEND_DIR).as_posix())
    assert importers == {"app.py"}


def test_deep_orchestration_imports_catches_relative_member_imports() -> None:
    """A relative member import from a sibling package must be flagged.

    Value: protects=the public-surface AST guard against a
        relative-import bypass (``from ..orchestration.engine import
        ...`` from ``service/dca/`` resolves to the same member path
        the absolute form is caught for); fails_when=
        _deep_orchestration_imports ignores ``ImportFrom`` level;
        why_new=the flat-to-package move created the deep paths this
        test pins; seam=none (synthetic AST, no file on disk);
        no_claim=dynamic importlib/__import__ access (no production
        caller).
    """
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_orchestration_imports(
        path, ast.parse("from ..orchestration.engine import Watcher\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.orchestration.engine import ..."
    ]
    # The public surface itself, even relatively, is allowed.
    assert (
        _deep_orchestration_imports(
            path, ast.parse("from ..orchestration import Watcher\n")
        )
        == []
    )
    assert (
        _deep_orchestration_imports(
            path, ast.parse("from service.orchestration import Watcher\n")
        )
        == []
    )
    # Importing a member by name from the package itself is a deep import,
    # absolutely and relatively.
    assert _deep_orchestration_imports(
        path, ast.parse("from service.orchestration import engine\n")
    ) == ["service/dca/synthetic.py: from service.orchestration import engine ..."]
    assert _deep_orchestration_imports(
        path, ast.parse("from ..orchestration import runtime\n")
    ) == ["service/dca/synthetic.py: from service.orchestration import runtime ..."]
    # A bare package import is not a member import.
    assert (
        _deep_orchestration_imports(path, ast.parse("import service.orchestration\n"))
        == []
    )
    assert _deep_orchestration_imports(
        path, ast.parse("import service.orchestration.engine\n")
    ) == ["service/dca/synthetic.py: import service.orchestration.engine"]


def test_deep_orchestration_imports_catches_function_local_member_imports() -> None:
    """A lazy (function-local) deep import must be flagged too.

    Value: protects=the public-surface AST guard against a
        function-local bypass of the D5 boundary; fails_when=
        _deep_orchestration_imports only scans top-level statements;
        why_new=the orchestration surface is lazy, so a local deep
        import is a plausible revert shape; seam=none (synthetic AST,
        no file on disk); no_claim=dynamic importlib/__import__
        access (no production caller).
    """
    path = BACKEND_DIR / "service" / "orders" / "admission" / "synthetic.py"
    offenders = _deep_orchestration_imports(
        path,
        ast.parse(
            "def _get_watcher():\n"
            "    from service.orchestration.engine import Watcher\n"
            "    return Watcher()\n"
        ),
    )
    assert offenders == [
        "service/orders/admission/synthetic.py: from service.orchestration.engine import ..."
    ]
    # A function-local public-surface import is allowed.
    assert (
        _deep_orchestration_imports(
            path,
            ast.parse(
                "def _get_watcher():\n"
                "    from service.orchestration import Watcher\n"
                "    return Watcher()\n"
            ),
        )
        == []
    )


def _member_sibling_import_offenders(path: Path, tree: ast.Module) -> list[str]:
    """List non-deep orchestration imports inside one orchestration member.

    Members import siblings through deep absolute
    ``service.orchestration.<member>`` paths only. Reaching a sibling
    through the lazy package surface (``from service.orchestration
    import queue``), through a relative import (``from .queue import
    ...``), or through the parent package (``from service import
    orchestration``) is an offender: the surface is reserved for the
    composition root, and a relative form is not the documented
    deep-path convention. ``_production_paths`` excludes the context,
    so no other guard sees these forms.
    """
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module == "service" and any(
                alias.name == "orchestration" for alias in node.names
            ):
                offenders.append(f"{path.name}: from {module} import orchestration ...")
            elif module and (
                module == "service.orchestration"
                or (node.level > 0 and module.startswith("service.orchestration."))
            ):
                offenders.append(f"{path.name}: from {module} import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "service.orchestration":
                    offenders.append(f"{path.name}: import {alias.name}")
    return offenders


def test_orchestration_members_import_siblings_through_deep_absolute_paths() -> None:
    """Internal members use deep absolute sibling paths, never the surface.

    Value: protects=the ``engine`` sibling imports (candles,
        history_warmup, queue, runtime, stream_health,
        symbol_targets, tasks, workers) from drifting to the lazy
        public surface or to a relative form, both of which still
        import cleanly and pass the context and production-surface
        guards;
        fails_when=a member imports ``service.orchestration``
        itself, a sibling relatively, or through ``service``, or
        the engine drops one of its eight sibling imports;
        seam=none (AST only over the real member files);
        no_claim=runtime behavior (the behavior tests exercise the
        moved modules directly).
    """
    offenders: list[str] = []
    for path in sorted((BACKEND_DIR / "service" / "orchestration").glob("*.py")):
        if path.name == "__init__.py":
            # The package surface re-exports its member under
            # TYPE_CHECKING; that is the sanctioned PEP 562 mechanism.
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_member_sibling_import_offenders(path, tree))
    assert not offenders, (
        "orchestration members must use deep absolute sibling imports: "
        + "; ".join(offenders)
    )

    engine = ast.parse(
        (BACKEND_DIR / "service" / "orchestration" / "engine.py").read_text(
            encoding="utf-8"
        )
    )
    deep_modules = {
        node.module
        for node in ast.walk(engine)
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
    }
    assert {
        "service.orchestration.candles",
        "service.orchestration.history_warmup",
        "service.orchestration.queue",
        "service.orchestration.runtime",
        "service.orchestration.stream_health",
        "service.orchestration.symbol_targets",
        "service.orchestration.tasks",
        "service.orchestration.workers",
    } <= deep_modules


def test_member_sibling_import_offenders_catch_surface_and_relative_forms() -> None:
    """The sibling guard flags bare-package, relative, and parent imports.

    Value: protects=_member_sibling_import_offenders from matching
        only the absolute deep form it is supposed to allow;
        fails_when=a surface, relative, or parent-package sibling
        import is treated as an allowed deep import; seam=none
        (synthetic AST, no file on disk); no_claim=runtime import
        behavior.
    """
    path = BACKEND_DIR / "service" / "orchestration" / "engine.py"
    assert (
        _member_sibling_import_offenders(
            path,
            ast.parse("from service.orchestration.queue import queue_dca_payload\n"),
        )
        == []
    )
    assert (
        _member_sibling_import_offenders(
            path, ast.parse("import service.orchestration.queue\n")
        )
        == []
    )
    assert _member_sibling_import_offenders(
        path, ast.parse("from service.orchestration import queue\n")
    ) == ["engine.py: from service.orchestration import ..."]
    assert _member_sibling_import_offenders(
        path, ast.parse("from .queue import queue_dca_payload\n")
    ) == ["engine.py: from service.orchestration.queue import ..."]
    assert _member_sibling_import_offenders(
        path, ast.parse("from . import queue\n")
    ) == ["engine.py: from service.orchestration import ..."]
    assert _member_sibling_import_offenders(
        path, ast.parse("from .. import orchestration\n")
    ) == ["engine.py: from service import orchestration ..."]
    assert _member_sibling_import_offenders(
        path, ast.parse("from service import orchestration\n")
    ) == ["engine.py: from service import orchestration ..."]
    assert _member_sibling_import_offenders(
        path, ast.parse("import service.orchestration\n")
    ) == ["engine.py: import service.orchestration"]
