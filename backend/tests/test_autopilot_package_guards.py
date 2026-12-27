"""Structural guards for the service/autopilot/ package (Phase 5g).

Value: protects=the lazy public surface of the autopilot context:
    importing service.autopilot must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, the trust subpackage stays import-safe with no public
    surface of its own, and production code outside the context
    reaches autopilot and AI Trust only through that surface (never
    through a member module at either package level);
fails_when=service/autopilot/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the
    curated list without an update here, a deep
    ``service.autopilot.<member>`` or ``service.autopilot.trust.<member>``
    import reappears outside the context, or a probe passes green
    under PYTHONOPTIMIZE;
why_new=Phase 5g moved the ten flat autopilot/AI Trust modules into
    service/autopilot/ (with the trust subpackage); the context
    guard pins the static import graph, but no test pinned the
    package surface or the public-surface-only boundary for
    cross-context callers, mirroring the dedicated guards for
    ledger, orchestration, config, and signals;
seam=none (subprocess import probes with the venv interpreter,
    mirroring test_ledger_package_guards.py; AST-only checks for
    the import-shape rules);
no_claim=runtime wiring, trading values, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.autopilot
from service.autopilot import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "AVAILABLE_QUOTE_UNSET",
    "AiProviderClient",
    "AiTrustAnalyticsRows",
    "AiTrustCalibrationPolicy",
    "AiTrustConfig",
    "AiTrustEntryGate",
    "AiTrustResponseError",
    "AiWorkQueue",
    "Autopilot",
    "AutopilotMemoryService",
    "AutopilotRuntimeState",
    "CalibrationPrediction",
    "ClosedTradeMemoryRow",
    "GreenPhaseAnalysisResult",
    "GreenPhaseService",
    "GreenPhaseSettings",
    "MemoryEventCandidate",
    "ResolvedTradingPolicy",
    "SymbolAdmissionProfile",
    "SymbolMemorySnapshot",
    "ai_provider_client",
    "ai_work_queue",
    "analyze_green_phase_rows",
    "apply_green_phase_guardrails",
    "attribute_closed_outcome",
    "build_analytics_payload",
    "build_calibration_payload",
    "build_entry_feature_bundle",
    "build_green_phase_override_base",
    "build_green_phase_settings",
    "build_green_phase_state",
    "bump_analytics_revision",
    "enrich_entry_feature_bundle",
    "evaluate_entry_enforcement",
    "get_ai_trust_config",
    "get_shared_autopilot_runtime_state",
    "has_prediction_for_deal",
    "is_entry_observation_enabled",
    "is_green_phase_enabled",
    "load_analytics_rows",
    "observe_new_deal",
    "persist_entry_evaluation",
    "prediction_to_api",
    "rate",
    "recover_pending_outcome_attributions",
    "schedule_entry_observation",
    "schedule_outcome_attribution",
    "should_evaluate_green_phase_guardrails",
    "validate_ai_trust_output",
]

# Classes and functions carry __module__, so they resolve by identity
# and by owner module; the identity leg catches a same-module
# substitution that __module__ alone cannot distinguish. The
# singleton instances (ai_provider_client, ai_work_queue) and the
# AVAILABLE_QUOTE_UNSET sentinel carry no __module__ of their own, so
# the probe checks them by identity only.
EXPECTED_OWNERS = {
    "AVAILABLE_QUOTE_UNSET": "service.autopilot.green_phase",
    "AiProviderClient": "service.autopilot.trust.provider",
    "AiTrustAnalyticsRows": "service.autopilot.trust.analytics",
    "AiTrustCalibrationPolicy": "service.autopilot.trust.calibration",
    "AiTrustConfig": "service.autopilot.trust.trust",
    "AiTrustEntryGate": "service.autopilot.trust.trust",
    "AiTrustResponseError": "service.autopilot.trust.trust",
    "AiWorkQueue": "service.autopilot.trust.work_queue",
    "Autopilot": "service.autopilot.mode",
    "AutopilotMemoryService": "service.autopilot.memory",
    "AutopilotRuntimeState": "service.autopilot.mode_runtime",
    "CalibrationPrediction": "service.autopilot.trust.calibration",
    "ClosedTradeMemoryRow": "service.autopilot.memory",
    "GreenPhaseAnalysisResult": "service.autopilot.green_phase_logic",
    "GreenPhaseService": "service.autopilot.green_phase",
    "GreenPhaseSettings": "service.autopilot.green_phase_logic",
    "MemoryEventCandidate": "service.autopilot.memory",
    "ResolvedTradingPolicy": "service.autopilot.mode",
    "SymbolAdmissionProfile": "service.autopilot.memory",
    "SymbolMemorySnapshot": "service.autopilot.memory",
    "ai_provider_client": "service.autopilot.trust.provider",
    "ai_work_queue": "service.autopilot.trust.work_queue",
    "analyze_green_phase_rows": "service.autopilot.green_phase_logic",
    "apply_green_phase_guardrails": "service.autopilot.green_phase_logic",
    "attribute_closed_outcome": "service.autopilot.trust.trust",
    "build_analytics_payload": "service.autopilot.trust.trust",
    "build_calibration_payload": "service.autopilot.trust.calibration",
    "build_entry_feature_bundle": "service.autopilot.trust.trust",
    "build_green_phase_override_base": "service.autopilot.green_phase_logic",
    "build_green_phase_settings": "service.autopilot.green_phase_logic",
    "build_green_phase_state": "service.autopilot.green_phase_logic",
    "bump_analytics_revision": "service.autopilot.trust.analytics",
    "enrich_entry_feature_bundle": "service.autopilot.trust.trust",
    "evaluate_entry_enforcement": "service.autopilot.trust.trust",
    "get_ai_trust_config": "service.autopilot.trust.trust",
    "get_shared_autopilot_runtime_state": "service.autopilot.mode_runtime",
    "has_prediction_for_deal": "service.autopilot.trust.trust",
    "is_entry_observation_enabled": "service.autopilot.trust.trust",
    "is_green_phase_enabled": "service.autopilot.green_phase_logic",
    "load_analytics_rows": "service.autopilot.trust.analytics",
    "observe_new_deal": "service.autopilot.trust.trust",
    "persist_entry_evaluation": "service.autopilot.trust.trust",
    "prediction_to_api": "service.autopilot.trust.calibration",
    "rate": "service.autopilot.trust.calibration",
    "recover_pending_outcome_attributions": "service.autopilot.trust.trust",
    "schedule_entry_observation": "service.autopilot.trust.trust",
    "schedule_outcome_attribution": "service.autopilot.trust.trust",
    "should_evaluate_green_phase_guardrails": "service.autopilot.green_phase_logic",
    "validate_ai_trust_output": "service.autopilot.trust.trust",
}

# Member modules of the autopilot package; importing one by name from
# the package itself (``from service.autopilot import mode``) is a
# deep import. The trust subpackage is itself a deep-import target:
# production code must go through service.autopilot.
_AUTOPILOT_MEMBERS = frozenset(
    {
        "green_phase",
        "green_phase_logic",
        "memory",
        "mode",
        "mode_runtime",
        "trust",
    }
)

_TRUST_MEMBERS = frozenset(
    {"analytics", "calibration", "provider", "trust", "work_queue"}
)

_ALL_MEMBERS = sorted(
    {f"service.autopilot.{member}" for member in _AUTOPILOT_MEMBERS}
    | {f"service.autopilot.trust.{member}" for member in _TRUST_MEMBERS}
)

# ``service.autopilot`` itself survives as the package; the nine other
# pre-move flat modules must not resolve anymore.
_OLD_FLAT_MODULES = (
    "service.ai_provider",
    "service.ai_trust",
    "service.ai_trust_analytics",
    "service.ai_trust_calibration",
    "service.ai_work_queue",
    "service.autopilot_memory",
    "service.autopilot_runtime",
    "service.green_phase",
    "service.green_phase_logic",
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

    Each export is checked by identity against its owner module, and by
    ``__module__`` when the export carries one (classes and functions),
    so a same-module substitution cannot pass on identity alone.
    """
    checks = "\n".join(
        (
            f"_exported = getattr(service.autopilot, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            f"if hasattr(_exported, '__module__'):\n"
            f"    assert _exported.__module__ == {owner!r}, {name!r}"
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.autopilot\n"
        "assert not [n for n in sys.modules if n.startswith('service.autopilot.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_autopilot_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.autopilot\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.autopilot.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_importing_trust_package_loads_no_member_module(tmp_path: Path) -> None:
    """The trust subpackage must stay import-safe with no eager imports.

    Only the trust package itself may appear: importing it must not
    pull in any trust member module.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.autopilot.trust\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.autopilot.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.autopilot.trust']"


def test_trust_package_has_no_public_surface(tmp_path: Path) -> None:
    """Trust exports live on service.autopilot, never on the subpackage."""
    stdout = _run_probe(
        "import service.autopilot.trust as trust_package\n"
        "assert not hasattr(trust_package, '__all__')\n"
        "assert not hasattr(trust_package, 'AiWorkQueue')\n"
        "assert not hasattr(trust_package, 'ai_work_queue')\n"
        "print('trust is internal')\n",
        tmp_path,
    )
    assert stdout == "trust is internal"


def test_public_surface_access_loads_only_the_owner_module(tmp_path: Path) -> None:
    """Accessing a leaf export loads its owner module and nothing else.

    Value: protects=the lazy surface against an eager cascade from one
        export to the whole package; the work_queue owner imports only
        ``background_work_queue`` and helper, so only the trust package
        itself and the owner module may appear; fails_when=accessing
        the export loads additional member modules or the value stops
        resolving;
        seam=none (fresh-process probe); no_claim=runtime behavior
        beyond the import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.autopilot\n"
        "assert not [n for n in sys.modules if n.startswith('service.autopilot.')]\n"
        "assert service.autopilot.AiWorkQueue is not None\n"
        "assert service.autopilot.ai_work_queue is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.autopilot.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.autopilot.trust', 'service.autopilot.trust.work_queue']"


def test_public_surface_access_loads_only_the_owner_module_for_green_phase(
    tmp_path: Path,
) -> None:
    """Accessing a green_phase_logic export loads that owner and nothing else.

    Value: protects=the lazy surface against a green_phase_logic export
        dragging in its sibling service modules; fails_when=accessing
        ``GreenPhaseSettings`` loads additional member modules or the
        value stops resolving; seam=none (fresh-process probe);
        no_claim=runtime behavior beyond the import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.autopilot\n"
        "assert not [n for n in sys.modules if n.startswith('service.autopilot.')]\n"
        "assert service.autopilot.GreenPhaseSettings is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.autopilot.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.autopilot.green_phase_logic']"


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
        surface; seam=none (fresh-process probe under a monkeypatched
        environment); no_claim=anything beyond the probe's own failure
        behavior.
    """
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    broken = dict(EXPECTED_OWNERS)
    # A wrong owner whose module lacks the name: the identity check must
    # raise in the probe and fail it closed.
    broken["AiWorkQueue"] = "service.autopilot.trust.provider"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the autopilot API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_type_checking_imports_match_curated_surface() -> None:
    """TYPE_CHECKING imports name exactly the curated exports, from their owners.

    Value: protects=the static typing surface from drifting from the
        runtime lazy surface (mypy only sees the TYPE_CHECKING block);
        fails_when=a TYPE_CHECKING import is added, dropped, or pointed
        at a different owner module than _LAZY_EXPORTS resolves;
        seam=none (AST only);
        no_claim=runtime resolution (the fresh-process probes pin that).
    """
    tree = ast.parse(
        (BACKEND_DIR / "service" / "autopilot" / "__init__.py").read_text(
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
    """Relative resolution returns None for bare and overflowing imports.

    Value: protects=_deep_autopilot_imports from crashing or misjudging
        imports that resolve to no dotted module; fails_when=the
        level-overflow guard or the bare ``from . import`` fallback is
        dropped; seam=none (synthetic AST);
        no_claim=dynamic import access (no production caller).
    """
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse("from ....autopilot.mode import Autopilot\n").body[0]
    assert isinstance(overflowing, ast.ImportFrom)
    assert (
        _resolved_import_module(
            overflowing, BACKEND_DIR / "service" / "dca" / "synthetic.py"
        )
        is None
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.autopilot raises AttributeError for names
        outside the curated surface, keeping hasattr() and
        introspection honest; fails_when=__getattr__ returns None,
        raises a non-AttributeError, or defaults unknown names to an
        import; seam=none (in-process attribute probe);
        no_claim=runtime import isolation (the fresh-process guards pin
        that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.autopilot.MissingCuratedName


def test_singleton_identities_are_preserved() -> None:
    """The public surface returns the owners' singleton objects.

    Value: protects=provider startup, queue ownership and the
        available-quote sentinel from splitting into second instances
        when callers go through the lazy surface; fails_when=
        __getattr__ rebuilds, re-imports, or shadows any of the three;
        seam=none (in-process identity probe); no_claim=runtime
        behavior beyond object identity.
    """
    from service.autopilot.green_phase import AVAILABLE_QUOTE_UNSET
    from service.autopilot.trust.provider import ai_provider_client
    from service.autopilot.trust.work_queue import ai_work_queue

    assert service.autopilot.AVAILABLE_QUOTE_UNSET is AVAILABLE_QUOTE_UNSET
    assert service.autopilot.ai_provider_client is ai_provider_client
    assert service.autopilot.ai_work_queue is ai_work_queue


def test_old_flat_autopilot_modules_are_gone(tmp_path: Path) -> None:
    """The nine pre-move flat modules must not resolve anymore.

    Value: protects=Phase 5g from leaving forwarding shims behind;
        fails_when=any old flat path imports again; seam=none
        (fresh-process import probe); no_claim=the new deep paths
        resolve (the member-module probe pins those). ``service.autopilot``
        itself is the package now and is excluded by design.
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
        f"for _name in {_ALL_MEMBERS!r}:\n"
        "    importlib.import_module(_name)\n"
        "print('members resolved')\n"
    )
    assert _run_probe(probe, tmp_path) == "members resolved"


def test_production_paths_excludes_only_the_autopilot_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deep-import scan covers non-autopilot code, even under an ``autopilot`` checkout.

    Value: protects=test_production_code_imports_autopilot_only_through_the_public_surface
        from silently scanning nothing: exclusion is by repo-relative
        parts, so a checkout rooted under a directory named ``autopilot``
        must still yield ``service/orchestration/engine.py`` while still
        excluding ``service/autopilot/*``; fails_when=_production_paths
        matches ``autopilot`` anywhere in the absolute path (or drops a
        root); seam=none (monkeypatched BACKEND_DIR, real generator);
        no_claim=import shapes found in the scanned files (the AST
        tests pin those).
    """
    backend = tmp_path / "autopilot" / "backend"
    for relative in (
        "controller/view.py",
        "service/orchestration/engine.py",
        "service/autopilot/mode.py",
        "service/autopilot/trust/trust.py",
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
    """Yield production modules outside the autopilot context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the autopilot context itself, by repo-relative
        # path: matching "autopilot" anywhere in the absolute path
        # would silently skip every nested module when the checkout
        # sits under a directory named autopilot.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "autopilot"):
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


def _deep_autopilot_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.autopilot.<member>`` imports in one parsed file.

    The public surface itself (``service.autopilot``) is allowed; only
    member modules count, including importing a member by name from
    the package and any member of the internal trust subpackage.
    Relative imports are resolved, so a ``from ..autopilot.mode
    import ...`` from a sibling package is caught the same way as the
    absolute form. Function-local imports are included because
    ``ast.walk`` visits every scope.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.autopilot."):
                # Any dotted submodule -- a member module, the trust
                # package itself, or a trust member -- bypasses the
                # public surface. ``_ALL_MEMBERS`` pins the inventory;
                # the prefix rule also catches any future member.
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.autopilot":
                # ``from service.autopilot import mode`` imports a
                # member module by name; the public names are allowed.
                for alias in node.names:
                    if alias.name in _AUTOPILOT_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.autopilot import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.autopilot."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_autopilot_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.autopilot.<member>`` path.

    Value: protects=the Phase 5g public-surface boundary against a
        silent revert to deep imports (the static context guard
        resolves lazy surface imports to their owners, so a deep
        revert would pass it); fails_when=any production module
        outside service/autopilot imports a member module directly,
        absolutely or relatively, at top level or function-locally,
        at either the autopilot or the trust package level; why_new=
        the flat-to-package move created the deep paths this test
        pins; seam=none (AST only); no_claim=runtime import behavior
        (the fresh-process probes pin that separately).
    """
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_autopilot_imports(path, tree))
    assert not offenders, (
        "production code must use the service.autopilot public surface: "
        + "; ".join(offenders)
    )


def test_deep_autopilot_imports_catches_relative_member_imports() -> None:
    """Relative member imports from a sibling package must be flagged.

    Value: protects=the public-surface AST guard against a
        relative-import bypass (``from ..autopilot.mode import ...``
        from ``service/dca/`` resolves to the same member path the
        absolute form is caught for); fails_when=_deep_autopilot_imports
        ignores ``ImportFrom`` level; why_new=the flat-to-package
        move created the deep paths this test pins; seam=none
        (synthetic AST, no file on disk);
        no_claim=dynamic importlib/__import__ access (no production
        caller).
    """
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_autopilot_imports(
        path, ast.parse("from ..autopilot.mode import Autopilot\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.autopilot.mode import ..."
    ]
    # The public surface itself, even relatively, is allowed.
    assert (
        _deep_autopilot_imports(path, ast.parse("from ..autopilot import Autopilot\n"))
        == []
    )
    assert (
        _deep_autopilot_imports(
            path, ast.parse("from service.autopilot import Autopilot\n")
        )
        == []
    )
    # Importing a member by name from the package itself is a deep import,
    # absolutely and relatively.
    assert _deep_autopilot_imports(
        path, ast.parse("from service.autopilot import mode\n")
    ) == ["service/dca/synthetic.py: from service.autopilot import mode ..."]
    assert _deep_autopilot_imports(
        path, ast.parse("from ..autopilot import trust\n")
    ) == ["service/dca/synthetic.py: from service.autopilot import trust ..."]
    # Trust members are deep imports at the second package level too.
    assert _deep_autopilot_imports(
        path, ast.parse("from service.autopilot.trust import work_queue\n")
    ) == ["service/dca/synthetic.py: from service.autopilot.trust import ..."]
    assert _deep_autopilot_imports(
        path, ast.parse("from ..autopilot.trust.trust import AiWorkQueue\n")
    ) == ["service/dca/synthetic.py: from service.autopilot.trust.trust import ..."]
    # A bare package import is not a member import.
    assert _deep_autopilot_imports(path, ast.parse("import service.autopilot\n")) == []
    assert _deep_autopilot_imports(
        path, ast.parse("import service.autopilot.mode\n")
    ) == ["service/dca/synthetic.py: import service.autopilot.mode"]
    assert _deep_autopilot_imports(
        path, ast.parse("import service.autopilot.trust.work_queue\n")
    ) == ["service/dca/synthetic.py: import service.autopilot.trust.work_queue"]


def test_deep_autopilot_imports_catches_function_local_member_imports() -> None:
    """A lazy (function-local) deep import must be flagged too.

    Value: protects=the public-surface AST guard against a
        function-local bypass; fails_when=_deep_autopilot_imports only
        scans top-level statements; why_new=the autopilot surface is
        lazy, so a local deep import is a plausible revert shape;
        seam=none (synthetic AST, no file on disk);
        no_claim=dynamic importlib/__import__ access (no production
        caller).
    """
    path = BACKEND_DIR / "service" / "orders" / "admission" / "synthetic.py"
    offenders = _deep_autopilot_imports(
        path,
        ast.parse(
            "def _get_autopilot():\n"
            "    from service.autopilot.mode import Autopilot\n"
            "    return Autopilot()\n"
        ),
    )
    assert offenders == [
        "service/orders/admission/synthetic.py: from service.autopilot.mode import ..."
    ]
    # A function-local public-surface import is allowed.
    assert (
        _deep_autopilot_imports(
            path,
            ast.parse(
                "def _get_autopilot():\n"
                "    from service.autopilot import Autopilot\n"
                "    return Autopilot()\n"
            ),
        )
        == []
    )
