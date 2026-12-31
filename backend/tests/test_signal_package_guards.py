"""Structural guards for the service/signals/ package (Phase 5c).

Value: protects=the lazy public surface of the signals context:
    importing service.signals must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, and production code outside the context reaches signal
    intake only through that surface (never through a signals member
    module);
fails_when=service/signals/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the
    curated list without an update here, a deep
    ``service.signals.<member>`` import reappears outside the
    context, or a probe passes green under PYTHONOPTIMIZE;
why_new=Phase 5c moved five flat signal-intake modules into
    service/signals/; the context guard pins the static import
    graph, but no test pinned the package surface or the
    public-surface-only boundary for cross-context callers, mirroring
    the dedicated guards for config, marketdata, trading, and orders;
seam=none (subprocess import probes with the venv interpreter,
    mirroring test_marketdata_package_guards.py; AST-only checks for
    the import-shape rules);
no_claim=runtime wiring, admission values, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.signals
from service.signals import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "CSVSignalImportService",
    "CommonSignalRuntime",
    "Filter",
    "PendingAdmissionView",
    "SIGNAL_SETTINGS_SCHEMA_VERSION",
    "Signal",
    "SignalAdmissionBatch",
    "SignalAdmissionDecision",
    "SignalAdmissionLease",
    "SignalAdmissionResolver",
    "SignalBotnameFactory",
    "SignalEntryBatchResult",
    "SignalEntryOrderDecision",
    "SignalEntryOrderResolver",
    "SignalMetadataFactory",
    "SignalOrderReceiver",
    "SignalPluginLifecycleError",
    "SignalPluginLoadError",
    "SignalPluginProtocol",
    "SignalSettingsError",
    "SignalSymbolPreparer",
    "build_common_runtime_settings",
    "build_signal_buy_intent",
    "canonicalize_signal_settings",
    "discover_signal_plugins",
    "execute_signal_entry_batch",
    "get_active_open_symbols",
    "is_max_bots_reached",
    "log_signal_admission_decisions",
    "log_signal_entry_order_decisions",
    "parse_signal_settings",
    "pending_admission_boundary",
    "resolve_max_bots_log_interval",
    "resolve_signal_admission_batch",
    "resolve_signal_entry_orders",
    "serialize_signal_settings",
    "serialize_typed_signal_settings",
    "update_waiting_log_state",
]

# Classes and functions carry __module__, so they resolve by identity
# and by owner module; the identity leg catches a same-module
# substitution that __module__ alone cannot distinguish.
EXPECTED_OWNERS = {
    "CSVSignalImportService": "service.signals.csv_import",
    "CommonSignalRuntime": "service.signals.admission",
    "Filter": "service.signals.filter",
    "PendingAdmissionView": "service.signals.admission",
    "Signal": "service.signals.runner",
    "SignalAdmissionBatch": "service.signals.admission",
    "SignalAdmissionDecision": "service.signals.admission",
    "SignalAdmissionLease": "service.signals.admission",
    "SignalEntryBatchResult": "service.signals.admission",
    "SignalEntryOrderDecision": "service.signals.admission",
    "SignalOrderReceiver": "service.signals.admission",
    "SignalPluginLifecycleError": "service.signals.runner",
    "SignalPluginLoadError": "service.signals.runner",
    "SignalPluginProtocol": "service.signals.runner",
    "SignalSettingsError": "service.signals.settings",
    "build_common_runtime_settings": "service.signals.admission",
    "build_signal_buy_intent": "service.signals.admission",
    "canonicalize_signal_settings": "service.signals.settings",
    "discover_signal_plugins": "service.signals.discovery",
    "execute_signal_entry_batch": "service.signals.admission",
    "get_active_open_symbols": "service.signals.admission",
    "is_max_bots_reached": "service.signals.admission",
    "log_signal_admission_decisions": "service.signals.admission",
    "log_signal_entry_order_decisions": "service.signals.admission",
    "parse_signal_settings": "service.signals.admission",
    "pending_admission_boundary": "service.signals.admission",
    "resolve_max_bots_log_interval": "service.signals.admission",
    "resolve_signal_admission_batch": "service.signals.admission",
    "resolve_signal_entry_orders": "service.signals.admission",
    "serialize_signal_settings": "service.signals.settings",
    "serialize_typed_signal_settings": "service.signals.settings",
    "update_waiting_log_state": "service.signals.admission",
}

# Constants and Callable aliases carry no usable owner __module__, so
# they resolve by identity alone.
EXPECTED_CONSTANT_OWNERS = {
    "SIGNAL_SETTINGS_SCHEMA_VERSION": "service.signals.settings",
    "SignalAdmissionResolver": "service.signals.admission",
    "SignalBotnameFactory": "service.signals.admission",
    "SignalEntryOrderResolver": "service.signals.admission",
    "SignalMetadataFactory": "service.signals.admission",
    "SignalSymbolPreparer": "service.signals.admission",
}

# Member modules of the signals package; importing one by name from
# the package itself (``from service.signals import admission``) is a
# deep import.
_SIGNALS_MEMBERS = frozenset(
    {"admission", "csv_import", "discovery", "filter", "runner", "settings"}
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
            f"_exported = getattr(service.signals, {name!r})\n"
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
        "import service.signals\n"
        "assert not [n for n in sys.modules if n.startswith('service.signals.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_signals_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.signals\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.signals.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_owner_module(tmp_path: Path) -> None:
    """Accessing one export loads its owner module and nothing else.

    Value: protects=the lazy surface against an eager cascade from one
        export to the whole package; the settings owner imports only
        the standard library and ``helper.utils``, so exactly one
        member module may appear;
        fails_when=accessing the export loads additional member modules
        or the value stops resolving; seam=none (fresh-process probe);
        no_claim=runtime behavior beyond the import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.signals\n"
        "assert not [n for n in sys.modules if n.startswith('service.signals.')]\n"
        "assert service.signals.SIGNAL_SETTINGS_SCHEMA_VERSION == 1\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.signals.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.signals.settings']"


def test_typed_write_helper_loads_only_the_settings_owner(tmp_path: Path) -> None:
    """Accessing the Phase 6j typed write helper loads only settings.

    Value: protects=the signals surface against the typed write helper
        pulling admission or other member modules when Config resolves it;
        fails_when=resolving serialize_typed_signal_settings loads any
        service.signals member other than settings, or the helper stops
        resolving; seam=none (fresh-process probe); no_claim=helper
        behavior (covered by test_signal_runtime.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.signals\n"
        "assert not [n for n in sys.modules if n.startswith('service.signals.')]\n"
        "assert service.signals.serialize_typed_signal_settings('str', {}) "
        ".startswith('{\"schema_version\"')\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.signals.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.signals.settings']"


def test_discovery_helper_loads_only_the_discovery_module(tmp_path: Path) -> None:
    """Phase 6k: plugin discovery stays independent of the runner and Config.

    Value: protects=``discover_signal_plugins`` from importing plugins,
        starting workers, or pulling ``runner`` (which imports Config)
        when Config resolves it during metadata refresh;
        fails_when=resolving the helper loads any service.signals member
        other than discovery, or any service.config module;
        seam=none (fresh-process probe);
        no_claim=scan behavior (covered by test_signal_discovery.py).
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.signals\n"
        "assert not [n for n in sys.modules if n.startswith('service.signals.')]\n"
        "assert service.signals.discover_signal_plugins() == [\n"
        "    'asap', 'csv_signal', 'sym_signals', 'websocket_signal',\n"
        "]\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.signals.')\n"
        ")\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        "assert 'service.signals.runner' not in sys.modules\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.signals.discovery']"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class/function resolves to its owner module on access."""
    assert set(EXPECTED_OWNERS).isdisjoint(EXPECTED_CONSTANT_OWNERS)
    assert set(EXPECTED_OWNERS) | set(EXPECTED_CONSTANT_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS, check_module=True), tmp_path)
    assert stdout == "resolved"


def test_public_surface_constants_resolve_lazily(tmp_path: Path) -> None:
    """Every curated constant/alias export resolves by identity on access."""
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
    broken["Signal"] = "service.signals.filter"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken, check_module=True), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the signal-intake API, nothing else."""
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
        (BACKEND_DIR / "service" / "signals" / "__init__.py").read_text(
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

    Value: protects=_deep_signals_imports from crashing or misjudging
        imports that resolve to no dotted module; fails_when=the
        level-overflow guard or the bare ``from . import`` fallback is
        dropped; why_new=the synthetic relative cases covered only
        resolvable member imports; seam=none (synthetic AST);
        no_claim=dynamic import access (no production caller).
    """
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse("from ....signals.admission import Signal\n").body[0]
    assert isinstance(overflowing, ast.ImportFrom)
    assert (
        _resolved_import_module(
            overflowing, BACKEND_DIR / "service" / "dca" / "synthetic.py"
        )
        is None
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.signals raises AttributeError for names
        outside the curated surface, keeping hasattr() and introspection
        honest; fails_when=__getattr__ returns None, raises a
        non-AttributeError, or defaults unknown names to an import;
        seam=none (in-process attribute probe); no_claim=runtime
        import isolation (the fresh-process guards pin that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.signals.MissingCuratedName


def test_plugin_modules_resolve_by_existing_names(tmp_path: Path) -> None:
    """The runner's dynamic ``signals.<name>`` loading still resolves.

    Value: protects=the four signal plugins under ``backend/signals/``
        from breaking when intake moved: each must import and expose a
        ``SignalPlugin`` factory; fails_when=a plugin's import of the
        intake surface breaks after the move;
        seam=none (fresh-process import probe); no_claim=plugin
        runtime behavior (covered by test_signal_*.py).
    """
    stdout = _run_probe(
        "import importlib\n"
        "for _name in ('asap', 'csv_signal', 'sym_signals', 'websocket_signal'):\n"
        "    _module = importlib.import_module(f'signals.{_name}')\n"
        "    assert callable(getattr(_module, 'SignalPlugin', None)), _name\n"
        "print('plugins resolved')\n",
        tmp_path,
    )
    assert stdout == "plugins resolved"


def _production_paths():
    """Yield production modules outside the signals context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the signals context itself, by repo-relative
        # path: matching "signals" anywhere in the absolute path
        # would silently skip every nested module when the checkout
        # sits under a directory named signals.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "signals"):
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


def _deep_signals_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.signals.<member>`` imports in one parsed file.

    The public surface itself (``service.signals``) is allowed; only
    member modules count, including importing a member by name from
    the package. Relative imports are resolved, so a
    ``from ..signals.admission import ...`` from a sibling package is
    caught the same way as the absolute form.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.signals."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.signals":
                # ``from service.signals import admission`` imports a member
                # module by name; the public names themselves are allowed.
                for alias in node.names:
                    if alias.name in _SIGNALS_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.signals import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.signals."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_signals_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.signals.<member>`` path.

    Value: protects=the Phase 5c public-surface boundary against a
        silent revert to deep imports (the static context guard
        resolves lazy surface imports to their owners, so a deep revert
        would pass it); fails_when=any production module outside
        service/signals imports a member module directly, absolutely
        or relatively; why_new=the flat-to-package move created the
        deep paths this test pins; seam=none (AST only); no_claim=
        runtime import behavior (the fresh-process probes pin that
        separately).
    """
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_signals_imports(path, tree))
    assert not offenders, (
        "production code must use the service.signals public surface: "
        + "; ".join(offenders)
    )


def test_deep_signals_imports_catches_relative_member_imports() -> None:
    """A relative member import from a sibling package must be flagged.

    Value: protects=the public-surface AST guard against a
        relative-import bypass (``from ..signals.admission import ...``
        from ``service/dca/`` resolves to the same member path the
        absolute form is caught for); fails_when=
        _deep_signals_imports ignores ``ImportFrom`` level; why_new=
        the config guard shipped matching only the absolute prefix, so
        a relative deep import evaded it while the context guard still
        passed; seam=none (synthetic AST, no file on disk);
        no_claim=dynamic importlib/__import__ access (no production
        caller).
    """
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_signals_imports(
        path, ast.parse("from ..signals.admission import Signal\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.signals.admission import ..."
    ]
    # The public surface itself, even relatively, is allowed.
    assert (
        _deep_signals_imports(path, ast.parse("from ..signals import Signal\n")) == []
    )
    assert (
        _deep_signals_imports(path, ast.parse("from service.signals import Signal\n"))
        == []
    )
    # Importing a member by name from the package itself is a deep import,
    # absolutely and relatively.
    assert _deep_signals_imports(
        path, ast.parse("from service.signals import admission\n")
    ) == ["service/dca/synthetic.py: from service.signals import admission ..."]
    assert _deep_signals_imports(path, ast.parse("from ..signals import filter\n")) == [
        "service/dca/synthetic.py: from service.signals import filter ..."
    ]
    # A bare package import is not a member import.
    assert _deep_signals_imports(path, ast.parse("import service.signals\n")) == []
    assert _deep_signals_imports(
        path, ast.parse("import service.signals.admission\n")
    ) == ["service/dca/synthetic.py: import service.signals.admission"]
