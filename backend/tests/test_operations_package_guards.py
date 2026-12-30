"""Structural guards for the service/operations/ package (Phase 5i).

Value: protects=the lazy public surface of the operations context:
    importing service.operations must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, and production code outside the context reaches operations
    only through that surface (never through an operations member
    module);
fails_when=service/operations/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the
    curated list without an update here, a deep
    ``service.operations.<member>`` import reappears outside the
    context, or a probe passes green under PYTHONOPTIMIZE;
why_new=Phase 5i moved the three flat operations modules into
    service/operations/; Phase 6h consolidated the vintage checks
    into ``backup``; the context guard pins the static import
    graph, but no test pinned the package surface or the
    public-surface-only boundary for cross-context callers, mirroring
    the dedicated guards for config, marketdata, signals, analytics,
    and ledger;
seam=none (subprocess import probes with the venv interpreter;
    AST-only checks for the import-shape rules);
no_claim=runtime wiring, backup/restore values, or log contents.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.operations
from service.operations import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "BackupService",
    "LogViewerService",
]

EXPECTED_OWNERS = {
    "BackupService": "service.operations.backup",
    "LogViewerService": "service.operations.logs",
}

# Member modules of the operations package; importing one by name from
# the package itself (``from service.operations import logs``) is a
# deep import.
_OPERATIONS_MEMBERS = frozenset({"backup", "logs"})

# Phase 6h consolidated the vintage checks into ``backup``; the retired
# member path must not resolve again.
_RETIRED_OPERATIONS_MODULES = ("service.operations.backup_vintage",)

_OLD_FLAT_MODULES = (
    "service.backup_restore",
    "service.backup_vintage",
    "service.log_viewer",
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
    checks = "\n".join(
        (
            f"_exported = getattr(service.operations, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            f"assert _exported.__module__ == {owner!r}, {name!r}"
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.operations\n"
        "assert not [n for n in sys.modules if n.startswith('service.operations.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_operations_loads_no_member_module(tmp_path: Path) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.operations\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.operations.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_owner_module_for_logs(
    tmp_path: Path,
) -> None:
    """Accessing LogViewerService loads only the logs owner module."""
    stdout = _run_probe(
        "import sys\n"
        "import service.operations\n"
        "assert not [n for n in sys.modules if n.startswith('service.operations.')]\n"
        "assert service.operations.LogViewerService is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.operations.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.operations.logs']"


def test_public_surface_access_loads_only_backup(tmp_path: Path) -> None:
    """Accessing BackupService loads only the backup owner module."""
    # The vintage helpers now live in backup.py itself (Phase 6h), so no
    # sibling member may appear; no other member may either.
    stdout = _run_probe(
        "import sys\n"
        "import service.operations\n"
        "assert not [n for n in sys.modules if n.startswith('service.operations.')]\n"
        "assert service.operations.BackupService is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.operations.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.operations.backup']"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class resolves to its owner module on access."""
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
    broken["BackupService"] = "service.operations.logs"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the operations API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_type_checking_imports_match_curated_surface() -> None:
    """TYPE_CHECKING imports name exactly the curated exports, from their owners."""
    tree = ast.parse(
        (BACKEND_DIR / "service" / "operations" / "__init__.py").read_text(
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

    overflowing = ast.parse("from ....operations.logs import LogViewerService\n").body[
        0
    ]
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
        service.operations.MissingCuratedName


def test_old_flat_operations_modules_are_gone(tmp_path: Path) -> None:
    """The three pre-move flat modules must not resolve anymore."""
    probe = (
        "import importlib\n"
        f"for _name in {_OLD_FLAT_MODULES!r}:\n"
        "    try:\n"
        "        importlib.import_module(_name)\n"
        "    except ModuleNotFoundError as _exc:\n"
        "        # Only the module's own absence counts: a resurrected legacy\n"
        "        # module failing on a missing dependency must still fail.\n"
        "        assert _exc.name == _name, (_name, _exc.name)\n"
        "        continue\n"
        "    raise AssertionError(_name)\n"
        "print('flat modules gone')\n"
    )
    assert _run_probe(probe, tmp_path) == "flat modules gone"


def test_retired_backup_vintage_module_is_gone(tmp_path: Path) -> None:
    """Phase 6h: ``backup_vintage`` no longer exists as a member module."""
    probe = (
        "import importlib\n"
        f"for _name in {_RETIRED_OPERATIONS_MODULES!r}:\n"
        "    try:\n"
        "        importlib.import_module(_name)\n"
        "    except ModuleNotFoundError as _exc:\n"
        "        assert _exc.name == _name, (_name, _exc.name)\n"
        "        continue\n"
        "    raise AssertionError(_name)\n"
        "print('retired backup_vintage module gone')\n"
    )
    assert _run_probe(probe, tmp_path) == "retired backup_vintage module gone"


def test_member_modules_import_cleanly(tmp_path: Path) -> None:
    """Every new deep module path imports in a fresh interpreter."""
    members = sorted(f"service.operations.{member}" for member in _OPERATIONS_MEMBERS)
    probe = (
        "import importlib\n"
        f"for _name in {members!r}:\n"
        "    importlib.import_module(_name)\n"
        "print('members resolved')\n"
    )
    assert _run_probe(probe, tmp_path) == "members resolved"


def test_production_paths_excludes_only_the_operations_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deep-import scan covers non-operations code, even under an ``operations`` checkout."""
    backend = tmp_path / "operations" / "backend"
    for relative in (
        "controller/view.py",
        "service/orchestration/engine.py",
        "service/operations/backup.py",
        "service/operations/logs.py",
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
    """Yield production modules outside the operations context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the operations context itself, by repo-relative
        # path: matching "operations" anywhere in the absolute path would
        # silently skip every nested module when the checkout sits under
        # a directory named operations.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "operations"):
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


def _deep_operations_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.operations.<member>`` imports in one parsed file.

    The public surface itself (``service.operations``) is allowed; only
    member modules count, including importing a member by name from the
    package. Relative imports are resolved, so a
    ``from ..operations.logs import ...`` from a sibling package
    is caught the same way as the absolute form. Function-local imports
    are included because ``ast.walk`` visits every scope.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.operations."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.operations":
                for alias in node.names:
                    if alias.name in _OPERATIONS_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.operations import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.operations."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_operations_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.operations.<member>`` path."""
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_operations_imports(path, tree))
    assert not offenders, (
        "production code must use the service.operations public surface: "
        + "; ".join(offenders)
    )


def test_deep_operations_imports_catches_relative_member_imports() -> None:
    """Relative member imports from a sibling package must be flagged."""
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_operations_imports(
        path, ast.parse("from ..operations.logs import LogViewerService\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.operations.logs import ..."
    ]
    assert (
        _deep_operations_imports(
            path, ast.parse("from ..operations import BackupService\n")
        )
        == []
    )
    assert (
        _deep_operations_imports(
            path, ast.parse("from service.operations import BackupService\n")
        )
        == []
    )
    assert _deep_operations_imports(
        path, ast.parse("from service.operations import logs\n")
    ) == ["service/dca/synthetic.py: from service.operations import logs ..."]
    assert _deep_operations_imports(
        path, ast.parse("from ..operations import backup\n")
    ) == ["service/dca/synthetic.py: from service.operations import backup ..."]
    assert (
        _deep_operations_imports(path, ast.parse("import service.operations\n")) == []
    )
    assert _deep_operations_imports(
        path, ast.parse("import service.operations.logs\n")
    ) == ["service/dca/synthetic.py: import service.operations.logs"]


def test_deep_operations_imports_catches_function_local_member_imports() -> None:
    """A lazy (function-local) deep import must be flagged too."""
    path = BACKEND_DIR / "service" / "orders" / "admission" / "synthetic.py"
    offenders = _deep_operations_imports(
        path,
        ast.parse(
            "def _get_backup():\n"
            "    from service.operations.backup import BackupService\n"
            "    return BackupService()\n"
        ),
    )
    assert offenders == [
        "service/orders/admission/synthetic.py: from service.operations.backup import ..."
    ]
    assert (
        _deep_operations_imports(
            path,
            ast.parse(
                "def _get_backup():\n"
                "    from service.operations import BackupService\n"
                "    return BackupService()\n"
            ),
        )
        == []
    )
