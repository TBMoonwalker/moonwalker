"""Structural guards for the service/infra/ package (Phase 5j).

Value: protects=the lazy public surface of the infrastructure context:
    importing service.infra must load none of its member modules, every
    curated name resolves to its owner's own object on first access, and
    production code outside the context reaches infrastructure only
    through that surface (never through an infra member module);
fails_when=service/infra/__init__.py regrows an eager first-party import,
    a curated name stops resolving or resolves to a different object
    than its owner exports, the surface grows beyond the curated list
    without an update here, a deep ``service.infra.<member>`` import
    reappears outside the context, or a probe passes green under
    PYTHONOPTIMIZE;
why_new=Phase 5j moved the eight flat infrastructure modules into
    service/infra/; the context guard pins the static import graph, but
    no test pinned the package surface or the public-surface-only
    boundary for cross-context callers, mirroring the dedicated guards
    for operations, analytics, config, marketdata, signals, and ledger;
seam=none (subprocess import probes with the venv interpreter;
    AST-only checks for the import-shape rules);
no_claim=runtime wiring, database/redis values, or queue contents.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.infra
from service.infra import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "CONFIG_CHANNEL",
    "BoundedWorkQueue",
    "CurrentStateProjection",
    "Database",
    "MINIMUM_SUPPORTED_VERSION",
    "TrustedLanHttpMiddleware",
    "WebSocketFanout",
    "WebSocketOriginMiddleware",
    "build_normalized_text_timestamp_sql",
    "coerce_timestamp_like_to_ms",
    "get_msv_baseline",
    "optimize_sqlite_connection",
    "parse_allowed_hosts",
    "parse_allowed_origins",
    "redis_client",
    "run_sqlite_write_with_retry",
    "start_redis",
]

EXPECTED_OWNERS = {
    "CONFIG_CHANNEL": "service.infra.redis",
    "BoundedWorkQueue": "service.infra.work_queue",
    "CurrentStateProjection": "service.infra.websocket_fanout",
    "Database": "service.infra.database",
    "MINIMUM_SUPPORTED_VERSION": "service.infra.msv",
    "TrustedLanHttpMiddleware": "service.infra.origin_policy",
    "WebSocketFanout": "service.infra.websocket_fanout",
    "WebSocketOriginMiddleware": "service.infra.origin_policy",
    "build_normalized_text_timestamp_sql": "service.infra.sqlite_timestamps",
    "coerce_timestamp_like_to_ms": "service.infra.sqlite_timestamps",
    "get_msv_baseline": "service.infra.msv",
    "optimize_sqlite_connection": "service.infra.database",
    "parse_allowed_hosts": "service.infra.origin_policy",
    "parse_allowed_origins": "service.infra.origin_policy",
    "redis_client": "service.infra.redis",
    "run_sqlite_write_with_retry": "service.infra.database",
    "start_redis": "service.infra.redis",
}

# Member modules of the infra package; importing one by name from the
# package itself (``from service.infra import database``) is a deep import.
_INFRA_MEMBERS = frozenset(
    {
        "database",
        "msv",
        "origin_policy",
        "redis",
        "schema_migrations",
        "sqlite_timestamps",
        "websocket_fanout",
        "work_queue",
    }
)

_OLD_FLAT_MODULES = (
    "service.background_work_queue",
    "service.database",
    "service.msv",
    "service.origin_policy",
    "service.redis",
    "service.schema_migrations",
    "service.sqlite_timestamps",
    "service.websocket_fanout",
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
            f"_exported = getattr(service.infra, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            + (
                ""
                if name
                in {"CONFIG_CHANNEL", "MINIMUM_SUPPORTED_VERSION", "redis_client"}
                else f"assert _exported.__module__ == {owner!r}, {name!r}\n"
            )
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.infra\n"
        "assert not [n for n in sys.modules if n.startswith('service.infra.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_infra_loads_no_member_module(tmp_path: Path) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.infra\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.infra.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_owner_module_for_fanout(
    tmp_path: Path,
) -> None:
    """Accessing WebSocketFanout loads only the websocket_fanout owner."""
    stdout = _run_probe(
        "import sys\n"
        "import service.infra\n"
        "assert not [n for n in sys.modules if n.startswith('service.infra.')]\n"
        "assert service.infra.WebSocketFanout is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.infra.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.infra.websocket_fanout']"


def test_public_surface_access_loads_only_the_owner_module_for_work_queue(
    tmp_path: Path,
) -> None:
    """Accessing BoundedWorkQueue loads only the work_queue owner."""
    stdout = _run_probe(
        "import sys\n"
        "import service.infra\n"
        "assert not [n for n in sys.modules if n.startswith('service.infra.')]\n"
        "assert service.infra.BoundedWorkQueue is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.infra.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.infra.work_queue']"


def test_public_surface_access_loads_database_and_its_sibling_chain(
    tmp_path: Path,
) -> None:
    """Accessing Database loads database plus its sibling and analytics chain.

    database.py imports the MSV and migration helpers through sibling
    imports and reaches the replay archive through the analytics public
    surface, which in turn imports the timestamp helpers and the bounded
    work queue through service.infra. Exactly those five infra members
    may appear; no other member may.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.infra\n"
        "assert not [n for n in sys.modules if n.startswith('service.infra.')]\n"
        "assert service.infra.Database is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.infra.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == (
        "['service.infra.database', 'service.infra.msv', "
        "'service.infra.schema_migrations', 'service.infra.sqlite_timestamps', "
        "'service.infra.work_queue']"
    )


# Value: protects=single-export load isolation for the remaining four lazy
#     surface owners (msv, origin_policy, redis, sqlite_timestamps);
#     fails_when=accessing one of those exports loads any infra sibling;
#     why_new=pre-existing probes covered only fanout, work_queue and the
#     database chain; seam=none (subprocess import probe); no_claim=runtime
#     behavior beyond module-load isolation.
@pytest.mark.parametrize(
    ("attribute", "expected_loaded"),
    [
        ("get_msv_baseline", "service.infra.msv"),
        ("parse_allowed_origins", "service.infra.origin_policy"),
        ("redis_client", "service.infra.redis"),
        ("coerce_timestamp_like_to_ms", "service.infra.sqlite_timestamps"),
    ],
)
def test_public_surface_access_loads_only_the_owner_module(
    tmp_path: Path, attribute: str, expected_loaded: str
) -> None:
    """Accessing an export loads only its owner module (no infra siblings)."""
    stdout = _run_probe(
        "import sys\n"
        "import service.infra\n"
        "assert not [n for n in sys.modules if n.startswith('service.infra.')]\n"
        f"assert getattr(service.infra, {attribute!r}) is not None\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.infra.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == f"['{expected_loaded}']"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated name resolves to its owner module on access."""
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
    broken["Database"] = "service.infra.redis"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the infrastructure API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_type_checking_imports_match_curated_surface() -> None:
    """TYPE_CHECKING imports name exactly the curated exports, from their owners."""
    tree = ast.parse(
        (BACKEND_DIR / "service" / "infra" / "__init__.py").read_text(encoding="utf-8")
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


def test_import_orders_between_database_and_analytics_are_both_safe(
    tmp_path: Path,
) -> None:
    """infra.database and analytics must import in either order.

    database reaches analytics through its lazy public surface while
    analytics members reach infrastructure through the lazy
    service.infra surface; neither package may import the other eagerly.
    """
    for probe in (
        "import service.infra.database\nimport service.analytics\nprint('ok')\n",
        "import service.analytics\nimport service.infra.database\nprint('ok')\n",
    ):
        assert _run_probe(probe, tmp_path) == "ok"


def test_resolved_import_module_edge_cases() -> None:
    """Relative resolution returns None for bare and overflowing imports."""
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse("from ....infra.database import Database\n").body[0]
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
        service.infra.MissingCuratedName


def test_old_flat_infra_modules_are_gone(tmp_path: Path) -> None:
    """The eight pre-move flat modules must not resolve anymore."""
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


def test_member_modules_import_cleanly(tmp_path: Path) -> None:
    """Every new deep module path imports in a fresh interpreter."""
    members = sorted(f"service.infra.{member}" for member in _INFRA_MEMBERS)
    probe = (
        "import importlib\n"
        f"for _name in {members!r}:\n"
        "    importlib.import_module(_name)\n"
        "print('members resolved')\n"
    )
    assert _run_probe(probe, tmp_path) == "members resolved"


def test_production_paths_excludes_only_the_infra_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deep-import scan covers non-infra code, even under an ``infra`` checkout."""
    backend = tmp_path / "infra" / "backend"
    for relative in (
        "controller/view.py",
        "service/orchestration/engine.py",
        "service/infra/database.py",
        "service/infra/redis.py",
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
    """Yield production modules outside the infra context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the infra context itself, by repo-relative
        # path: matching "infra" anywhere in the absolute path would
        # silently skip every nested module when the checkout sits under
        # a directory named infra.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "infra"):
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


def _deep_infra_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.infra.<member>`` imports in one parsed file.

    The public surface itself (``service.infra``) is allowed; only
    member modules count, including importing a member by name from the
    package. Relative imports are resolved, so a
    ``from ..infra.database import ...`` from a sibling package
    is caught the same way as the absolute form. Function-local imports
    are included because ``ast.walk`` visits every scope.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.infra."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.infra":
                for alias in node.names:
                    if alias.name in _INFRA_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.infra import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.infra."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_infra_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.infra.<member>`` path."""
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_infra_imports(path, tree))
    assert not offenders, (
        "production code must use the service.infra public surface: "
        + "; ".join(offenders)
    )


def test_deep_infra_imports_catches_relative_member_imports() -> None:
    """Relative member imports from a sibling package must be flagged."""
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_infra_imports(
        path, ast.parse("from ..infra.database import Database\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.infra.database import ..."
    ]
    assert _deep_infra_imports(path, ast.parse("from ..infra import Database\n")) == []
    assert (
        _deep_infra_imports(path, ast.parse("from service.infra import Database\n"))
        == []
    )
    assert _deep_infra_imports(
        path, ast.parse("from service.infra import database\n")
    ) == ["service/dca/synthetic.py: from service.infra import database ..."]
    assert _deep_infra_imports(path, ast.parse("from ..infra import redis\n")) == [
        "service/dca/synthetic.py: from service.infra import redis ..."
    ]
    assert _deep_infra_imports(path, ast.parse("import service.infra\n")) == []
    assert _deep_infra_imports(path, ast.parse("import service.infra.database\n")) == [
        "service/dca/synthetic.py: import service.infra.database"
    ]


def test_deep_infra_imports_catches_function_local_member_imports() -> None:
    """A lazy (function-local) deep import must be flagged too."""
    path = BACKEND_DIR / "service" / "orders" / "admission" / "synthetic.py"
    offenders = _deep_infra_imports(
        path,
        ast.parse(
            "def _get_database():\n"
            "    from service.infra.database import Database\n"
            "    return Database()\n"
        ),
    )
    assert offenders == [
        "service/orders/admission/synthetic.py: from service.infra.database import ..."
    ]
    assert (
        _deep_infra_imports(
            path,
            ast.parse(
                "def _get_database():\n"
                "    from service.infra import Database\n"
                "    return Database()\n"
            ),
        )
        == []
    )
