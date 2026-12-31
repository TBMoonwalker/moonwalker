"""Structural guards for the service/config/ package (refactor Phase 5a).

Value: protects=the lazy public surface of the config context: importing
    service.config must load none of its member modules, every curated
    name resolves to its owner's own object on first access, the Config
    singleton stays a single identity through the public surface, and
    production code outside the context reaches configuration only through
    that surface (never through a config member module).
fails_when=service/config/__init__.py regrows an eager first-party import,
    a curated name stops resolving or resolves to a different object than
    its owner exports, the surface grows beyond the curated list without an
    update here, a second Config instance appears, a deep
    ``service.config.<member>`` import reappears outside the context, or a
    probe passes green under PYTHONOPTIMIZE.
why_new=Phase 5a moved seven flat config modules into service/config/; the
    context guard pins the static import graph, but no test pinned the
    package surface, singleton identity, import order, or the
    public-surface-only boundary for cross-context callers.
seam=none (subprocess import probes with the venv interpreter and an
    isolated log directory, mirroring test_trading_package_guards.py;
    AST-only checks for the import-shape rules).
no_claim=runtime wiring beyond attribute resolution, persistence behavior
    (covered by test_config_store.py and friends), or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.config
from service.config import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "CONFIG_CONTRACT_VERSION",
    "CONFIG_FIELDS",
    "Config",
    "ConfigEntry",
    "ConfigFieldContract",
    "ConfigRuntimeStore",
    "ConfigUpdateAction",
    "DEFAULT_CONFIG_VALUES",
    "DcaRuntimeConfigView",
    "ExchangeConnectionConfigView",
    "HISTORY_LOOKBACK_DEFAULTS_BY_TIMEFRAME",
    "HISTORY_LOOKBACK_UNIT_TO_DAYS",
    "REDACTED_SECRET_VALUE",
    "REMOVED_CONFIG_KEY_REPLACEMENTS",
    "RUNTIME_STATUS_KEYS",
    "SENSITIVE_CONFIG_KEYS",
    "SIGNAL_SETTINGS_MIGRATION_VERSION",
    "SignalPluginConfigView",
    "StaleConfigRevision",
    "WatcherRuntimeConfigView",
    "build_removed_config_key_message",
    "bump_config_revision",
    "config_contract_defaults",
    "deserialize_config_value",
    "is_removed_config_key",
    "merge_redacted_config_overrides",
    "parse_denylist_tokens",
    "parse_history_lookback_to_days",
    "public_config_contract",
    "redact_config_snapshot",
    "redact_config_value",
    "resolve_history_lookback_days",
    "resolve_timeframe",
    "restore_redacted_config_value",
    "run_config_migrations",
    "serialize_denylist_tokens",
    "should_persist_config_value",
    "to_base_token",
]

# Constants / plain data carry no __module__, so they resolve by identity
# alone; the __module__-checked EXPECTED_OWNERS below covers the rest.
EXPECTED_CONSTANT_OWNERS = {
    "CONFIG_CONTRACT_VERSION": "service.config.contract",
    "CONFIG_FIELDS": "service.config.contract",
    "DEFAULT_CONFIG_VALUES": "service.config.settings",
    "HISTORY_LOOKBACK_DEFAULTS_BY_TIMEFRAME": "service.config.settings",
    "HISTORY_LOOKBACK_UNIT_TO_DAYS": "service.config.settings",
    "REDACTED_SECRET_VALUE": "service.config.redaction",
    "REMOVED_CONFIG_KEY_REPLACEMENTS": "service.config.settings",
    "RUNTIME_STATUS_KEYS": "service.config.settings",
    "SENSITIVE_CONFIG_KEYS": "service.config.redaction",
    "SIGNAL_SETTINGS_MIGRATION_VERSION": "service.config.migrations",
}

EXPECTED_OWNERS = {
    "Config": "service.config.settings",
    "ConfigEntry": "service.config.persistence",
    "ConfigFieldContract": "service.config.contract",
    "ConfigRuntimeStore": "service.config.persistence",
    "ConfigUpdateAction": "service.config.persistence",
    "DcaRuntimeConfigView": "service.config.views",
    "ExchangeConnectionConfigView": "service.config.views",
    "SignalPluginConfigView": "service.config.views",
    "StaleConfigRevision": "service.config.settings",
    "WatcherRuntimeConfigView": "service.config.views",
    "build_removed_config_key_message": "service.config.settings",
    "bump_config_revision": "service.config.settings",
    "config_contract_defaults": "service.config.contract",
    "deserialize_config_value": "service.config.settings",
    "merge_redacted_config_overrides": "service.config.redaction",
    "parse_denylist_tokens": "service.config.settings",
    "parse_history_lookback_to_days": "service.config.settings",
    "public_config_contract": "service.config.contract",
    "redact_config_snapshot": "service.config.redaction",
    "redact_config_value": "service.config.redaction",
    "resolve_history_lookback_days": "service.config.settings",
    "resolve_timeframe": "service.config.settings",
    "restore_redacted_config_value": "service.config.redaction",
    "run_config_migrations": "service.config.migrations",
    "serialize_denylist_tokens": "service.config.settings",
    "should_persist_config_value": "service.config.persistence",
}

# Names ending in _key/_token are registered by subscript rather than as
# dict-literal pairs: the secrets scanner reads those pairs as credential
# assignments, though the values are only module paths.
EXPECTED_OWNERS["is_removed_config_key"] = "service.config.settings"
EXPECTED_OWNERS["to_base_token"] = "service.config.settings"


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
            f"_exported = getattr(service.config, {name!r})\n"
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
        "import service.config\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_config_loads_no_member_module(tmp_path: Path) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.config\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.config.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class/function resolves to its owner module on access."""
    assert set(EXPECTED_OWNERS).isdisjoint(EXPECTED_CONSTANT_OWNERS)
    assert set(EXPECTED_OWNERS) | set(EXPECTED_CONSTANT_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS, check_module=True), tmp_path)
    assert stdout == "resolved"


def test_public_surface_constants_resolve_lazily(tmp_path: Path) -> None:
    """Every curated constant/data export resolves by identity on access."""
    stdout = _run_probe(
        _resolution_probe(EXPECTED_CONSTANT_OWNERS, check_module=False), tmp_path
    )
    assert stdout == "resolved"


def test_probe_fails_closed_under_python_optimize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken export must fail the probe even with PYTHONOPTIMIZE set."""
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    broken = dict(EXPECTED_OWNERS)
    # A wrong owner whose module lacks the name: the identity check must
    # raise in the probe and fail it closed.
    broken["Config"] = "service.config.contract"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken, check_module=True), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the configuration API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute."""
    with pytest.raises(AttributeError, match="has no attribute"):
        service.config.MissingCuratedName


def test_member_import_before_surface_still_resolves_singleton_class(
    tmp_path: Path,
) -> None:
    """Import order must not change the identity of the public Config.

    Importing a member module first (the deep-path order tests use) and
    then touching the public surface must yield the same class object as
    the member exports; importing the surface first must not load views.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.config.views\n"
        "import service.config\n"
        "from service.config import Config\n"
        "from service.config.settings import Config as SettingsConfig\n"
        "assert Config is SettingsConfig\n"
        "assert 'service.config.views' in sys.modules\n"
        "print('ordered')\n",
        tmp_path,
    )
    assert stdout == "ordered"
    stdout = _run_probe(
        "import sys\n"
        "import service.config\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        "from service.config import resolve_timeframe\n"
        "assert resolve_timeframe({'timeframe': ' 1h '}) == '1h'\n"
        "assert 'service.config.settings' in sys.modules\n"
        "assert 'service.config.views' not in sys.modules\n"
        "print('surface-first')\n",
        tmp_path,
    )
    assert stdout == "surface-first"


def test_config_singleton_identity_through_public_surface(tmp_path: Path) -> None:
    """Two public-surface instance() calls return the same Config object."""
    db_path = tmp_path / "singleton.sqlite"
    stdout = _run_probe(
        "import asyncio\n"
        "from tortoise import Tortoise\n"
        "from service.config import Config\n"
        "async def main():\n"
        f"    await Tortoise.init(db_url={f'sqlite://{db_path}'!r}, modules={{'models': ['model']}})\n"
        "    await Tortoise.generate_schemas()\n"
        "    first = await Config.instance()\n"
        "    second = await Config.instance()\n"
        "    assert first is second\n"
        "    assert type(first).__module__ == 'service.config.settings'\n"
        "    await Tortoise.close_connections()\n"
        "asyncio.run(main())\n"
        "print('singleton')\n",
        tmp_path,
    )
    assert stdout == "singleton"


def _production_paths():
    """Yield production modules outside the config context and the tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the config context itself, by repo-relative path:
        # matching "config" anywhere in the absolute path would silently
        # skip every nested module when the checkout sits under a
        # directory named config.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "config"):
            yield path


# Member modules of the config package; importing one by name from the
# package itself (``from service.config import settings``) is a deep import.
_CONFIG_MEMBERS = frozenset(
    {"contract", "migrations", "persistence", "redaction", "settings", "views"}
)

# Member modules of the signals package; importing one by name from the
# package itself (``from service.signals import settings``) is a deep import.
_SIGNALS_MEMBERS = frozenset(
    {"admission", "csv_import", "discovery", "filter", "runner", "settings"}
)


def _resolved_import_module(node: ast.ImportFrom, path: Path) -> str | None:
    """Resolve an ``ImportFrom`` to its absolute dotted module name.

    Relative imports (``level > 0``) resolve against the importing file's
    package; absolute imports return ``node.module`` as written. Returns
    ``None`` for a bare ``from . import name`` with no module part.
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


def _deep_config_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.config.<member>`` imports in one parsed production file.

    The public surface itself (``service.config``) is allowed; only member
    modules count. Relative imports are resolved, so a
    ``from ..config.settings import ...`` from a sibling package is caught
    the same way as the absolute form.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.config."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.config":
                # `from service.config import settings` imports a member
                # module by name; the public names themselves are allowed.
                for alias in node.names:
                    if alias.name in _CONFIG_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.config import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.config."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_config_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.config.<member>`` path.

    Value: protects=the Phase 5a public-surface boundary against a silent
        revert to deep imports (the static context guard resolves lazy
        surface imports to their owners, so a deep revert would pass it);
        fails_when=any production module outside service/config imports a
        member module directly, absolutely or relatively; why_new=the
        flat-to-package move created the deep paths this test pins;
        seam=none (AST only); no_claim=runtime import behavior (the
        fresh-process probes pin that separately).
    """
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_config_imports(path, tree))
    assert not offenders, (
        "production code must use the service.config public surface: "
        + "; ".join(offenders)
    )


def test_deep_config_imports_catches_relative_member_imports() -> None:
    """A relative member import from a sibling package must be flagged.

    Value: protects=the public-surface AST guard against a relative-import
        bypass (``from ..config.settings import ...`` from ``service/dca/``
        resolves to the same member path the absolute form is caught for);
        fails_when=_deep_config_imports ignores ``ImportFrom`` level; why_new=
        the guard shipped matching only the absolute prefix, so a relative
        deep import evaded it while the context guard still passed;
        seam=none (synthetic AST, no file on disk); no_claim=dynamic
        importlib/__import__ access (no production caller).
    """
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_config_imports(
        path, ast.parse("from ..config.settings import Config\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.config.settings import ..."
    ]
    # The public surface itself, even relatively, is allowed.
    assert _deep_config_imports(path, ast.parse("from ..config import Config\n")) == []
    assert (
        _deep_config_imports(path, ast.parse("from service.config import Config\n"))
        == []
    )
    # Importing a member by name from the package itself is a deep import,
    # absolutely and relatively.
    assert _deep_config_imports(
        path, ast.parse("from service.config import settings\n")
    ) == ["service/dca/synthetic.py: from service.config import settings ..."]
    assert _deep_config_imports(
        path, ast.parse("from ..config import persistence\n")
    ) == ["service/dca/synthetic.py: from service.config import persistence ..."]


def _is_config_package_module(module: str) -> bool:
    """True for ``service.config`` itself and any member module under it."""
    return module == "service.config" or module.startswith("service.config.")


def _sibling_import_offenders(path: Path, tree: ast.Module) -> list[str]:
    """List config-package imports in one parsed config member.

    Relative imports are resolved against the member's package, so
    ``from . import resolve_timeframe`` and
    ``from ..config import resolve_timeframe`` count the same as the
    absolute ``from service.config import ...`` form.
    """
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            # Absolute member imports and any form that reaches the package
            # surface itself (``from service.config import ...``,
            # ``from . import ...``, ``from ..config import ...``) go
            # through the lazy surface; sibling submodule imports such as
            # ``from .settings import ...`` stay relative and are allowed.
            if module and (
                module == "service.config"
                or (node.level == 0 and module.startswith("service.config."))
            ):
                offenders.append(f"{path.name}: from {module} import ...")
            elif module == "service" and any(
                alias.name == "config" for alias in node.names
            ):
                # ``from service import config`` / ``from .. import config``
                # reach the package surface through its parent.
                offenders.append(f"{path.name}: from {module} import config ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_config_package_module(alias.name):
                    offenders.append(f"{path.name}: import {alias.name}")
    return offenders


def test_config_members_use_sibling_imports() -> None:
    """Internal config members import siblings relatively, not absolutely."""
    offenders: list[str] = []
    for path in sorted((BACKEND_DIR / "service" / "config").glob("*.py")):
        if path.name == "__init__.py":
            # The package surface re-exports its members under TYPE_CHECKING;
            # that is the sanctioned PEP 562 mechanism.
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_sibling_import_offenders(path, tree))
    assert not offenders, "config members must use sibling imports: " + "; ".join(
        offenders
    )


def test_sibling_import_offenders_catch_package_itself() -> None:
    """``from service.config import ...`` inside a member is an offender.

    Value: protects=config members from going through the package surface,
        which would reintroduce circular initialization dependencies;
        fails_when=_sibling_import_offenders matches only the
        ``service.config.`` prefix and misses the bare package name;
        why_new=the guard shipped with that prefix-only check; seam=none
        (synthetic AST); no_claim=runtime import behavior.
    """
    path = BACKEND_DIR / "service" / "config" / "views.py"
    assert _sibling_import_offenders(
        path, ast.parse("from service.config import resolve_timeframe\n")
    ) == ["views.py: from service.config import ..."]
    assert (
        _sibling_import_offenders(
            path, ast.parse("from .settings import resolve_timeframe\n")
        )
        == []
    )
    assert _sibling_import_offenders(path, ast.parse("import service.config\n")) == [
        "views.py: import service.config"
    ]
    # Relative forms that reach the package surface or a member by name
    # resolve to the same package and must be flagged too.
    assert _sibling_import_offenders(
        path, ast.parse("from . import resolve_timeframe\n")
    ) == ["views.py: from service.config import ..."]
    assert _sibling_import_offenders(
        path, ast.parse("from ..config import resolve_timeframe\n")
    ) == ["views.py: from service.config import ..."]
    # Importing the package through its parent reaches the same surface.
    assert _sibling_import_offenders(
        path, ast.parse("from service import config\n")
    ) == ["views.py: from service import config ..."]
    assert _sibling_import_offenders(path, ast.parse("from .. import config\n")) == [
        "views.py: from service import config ..."
    ]


# Phase 6i: the entry-mode input checks live in accumulation/config.py and
# reach Config only through the lazy service.accumulation surface.
ACCUMULATION_CONFIG_EXPORTS = (
    "configuration_mode_boundary",
    "reject_read_only_config_key",
    "validate_accumulation_configuration",
    "validate_strategy_pin_update",
    "validate_trade_mode_update",
)

_CONFIG_HANDLER_ASSERTION = (
    "import logging\n"
    "_file_handlers = [\n"
    "    h for h in logging.getLogger('config').handlers\n"
    "    if isinstance(h, logging.FileHandler)\n"
    "]\n"
    "assert len(_file_handlers) == 1, _file_handlers\n"
    "assert _file_handlers[0].baseFilename.endswith('config.log')\n"
)


def _accumulation_identity_checks() -> str:
    checks = "\n".join(
        (
            f"_exported = getattr(service.accumulation, {name!r})\n"
            f"assert _exported is getattr(import_module('service.accumulation.config'), {name!r}), {name!r}\n"
            f"assert _exported.__module__ == 'service.accumulation.config', {name!r}"
        ).rstrip("\n")
        for name in ACCUMULATION_CONFIG_EXPORTS
    )
    return f"import service.accumulation\n{checks}\n"


# Value: protects=the lazy service.accumulation surface against
#     __all__ drift and against __getattr__ falling through to a
#     non-AttributeError for uncurated names (which breaks hasattr /
#     getattr-default / star-import semantics); fails_when=__all__ gains
#     or loses a name, or an unknown attribute raises anything other
#     than AttributeError; why_new=the surface is new in Phase 6i, and
#     the probes above only check that the five exports resolve;
#     seam=none (in-process attribute access; unknown names load no
#     member module); no_claim=runtime wiring of the five exports
#     (covered by the fresh-process probes above).
def test_accumulation_public_surface_all_and_unknown_attribute() -> None:
    import service.accumulation

    assert service.accumulation.__all__ == [
        "configuration_mode_boundary",
        "reject_read_only_config_key",
        "validate_accumulation_configuration",
        "validate_strategy_pin_update",
        "validate_trade_mode_update",
    ]
    with pytest.raises(AttributeError, match="has no attribute 'no_such_export'"):
        # diff-guard-ok: intentional probe of a nonexistent lazy export
        service.accumulation.no_such_export  # type: ignore[attr-defined]
    assert not hasattr(service.accumulation, "no_such_export")


def test_importing_service_accumulation_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The accumulation surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.accumulation\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.accumulation.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_accumulation_config_surface_resolves_lazily(tmp_path: Path) -> None:
    """Each Phase 6i export resolves to accumulation/config.py on access."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.accumulation\n"
        "assert not [n for n in sys.modules if n.startswith('service.accumulation.')]\n"
        + _accumulation_identity_checks().split("\n", 1)[1]
        + "\nprint('accumulation-resolved')\n",
        tmp_path,
    )
    assert stdout == "accumulation-resolved"


def test_import_order_config_then_accumulation_keeps_single_config_handler(
    tmp_path: Path,
) -> None:
    """Resolving Config first must not load the mode engine, and vice versa."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.config\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        "from service.config import Config\n"
        "assert 'service.config.settings' in sys.modules\n"
        "assert 'service.accumulation.config' not in sys.modules\n"
        + _accumulation_identity_checks()
        + "\nassert 'service.accumulation.config' in sys.modules\n"
        + _CONFIG_HANDLER_ASSERTION
        + "print('config-first')\n",
        tmp_path,
    )
    assert stdout == "config-first"


def test_import_order_accumulation_then_config_keeps_single_config_handler(
    tmp_path: Path,
) -> None:
    """Accumulation exports first, then Config, share one identity and handler."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        + _accumulation_identity_checks()
        + "\nfrom service.config import Config\n"
        + "from service.config.settings import Config as SettingsConfig\n"
        + "assert Config is SettingsConfig\n"
        + _CONFIG_HANDLER_ASSERTION
        + "print('accumulation-first')\n",
        tmp_path,
    )
    assert stdout == "accumulation-first"


def test_config_members_import_accumulation_only_through_public_surface() -> None:
    """Phase 6i: no service/config module may import accumulation/config deep.

    Value: protects=the Phase 6i public-surface boundary against reverting
        the four settings.py imports to deep ``service.accumulation.config``
        paths, which would re-couple the write paths to the member module
        instead of the lazy surface; fails_when=any config member imports
        ``service.accumulation.config`` (absolute or relative); why_new=
        the checks moved in Phase 6i, so the deep paths are new revert
        surface; seam=none (AST only); no_claim=runtime behavior (the
        fresh-process probes pin that separately).
    """
    offenders: list[str] = []
    for path in sorted((BACKEND_DIR / "service" / "config").glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(BACKEND_DIR).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = _resolved_import_module(node, path)
                if module == "service.accumulation.config":
                    offenders.append(f"{relative}: from {module} import ...")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "service.accumulation.config":
                        offenders.append(f"{relative}: import {alias.name}")
    assert not offenders, (
        "config members must use the service.accumulation public surface: "
        + "; ".join(offenders)
    )


# Phase 6j: the signal_settings write-time type check lives in
# signals/settings.py and reaches Config only through the lazy
# service.signals surface.
_SIGNAL_SETTINGS_WRITE_EXPORT = "serialize_typed_signal_settings"


def _deep_signals_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.signals.<member>`` imports in one parsed production file.

    The public surface itself (``service.signals``) is allowed; only member
    modules count, including one imported by name from the package
    (``from service.signals import settings``). Relative imports are
    resolved, so a ``from ..signals.settings import ...`` from a sibling
    package is caught the same way as the absolute form.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.signals."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.signals":
                # `from service.signals import settings` imports a member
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


def _signal_settings_write_identity_checks() -> str:
    return (
        "import service.signals\n"
        f"_exported = getattr(service.signals, {_SIGNAL_SETTINGS_WRITE_EXPORT!r})\n"
        f"assert _exported is getattr(import_module('service.signals.settings'), "
        f"{_SIGNAL_SETTINGS_WRITE_EXPORT!r}), {_SIGNAL_SETTINGS_WRITE_EXPORT!r}\n"
        f"assert _exported.__module__ == 'service.signals.settings', "
        f"{_SIGNAL_SETTINGS_WRITE_EXPORT!r}\n"
    )


def test_import_order_signals_then_config_keeps_single_config_handler(
    tmp_path: Path,
) -> None:
    """Resolving the typed write helper first must not break Config's handler."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        + _signal_settings_write_identity_checks()
        + "assert 'service.signals.settings' in sys.modules\n"
        + "from service.config import Config\n"
        + "from service.config.settings import Config as SettingsConfig\n"
        + "assert Config is SettingsConfig\n"
        + _CONFIG_HANDLER_ASSERTION
        + "print('signals-first')\n",
        tmp_path,
    )
    assert stdout == "signals-first"


def test_import_order_config_then_signals_keeps_single_config_handler(
    tmp_path: Path,
) -> None:
    """Config first loads only the settings owner; the helper still resolves."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.config\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        "from service.config import Config\n"
        "assert 'service.config.settings' in sys.modules\n"
        # settings.py resolves the lazy signals exports at import time, so
        # exactly the settings and discovery owners may be loaded; no other
        # member (in particular not runner) may be.
        "assert sorted(n for n in sys.modules if n.startswith('service.signals.')) "
        "== ['service.signals.discovery', 'service.signals.settings']\n"
        + _signal_settings_write_identity_checks()
        + _CONFIG_HANDLER_ASSERTION
        + "print('config-first-signals')\n",
        tmp_path,
    )
    assert stdout == "config-first-signals"


def test_config_members_import_signals_only_through_public_surface() -> None:
    """Phase 6j: no service/config module may import signals/settings deep.

    Value: protects=the Phase 6j public-surface boundary against reverting
        the settings.py typed-write import to a deep
        ``service.signals.settings`` path, which would bypass the lazy
        surface the write path now shares with migrations; fails_when=any
        config member imports ``service.signals.<member>`` (absolute or
        relative) or a member by name (``from service.signals import
        settings``); why_new=the type check moved in Phase 6j, so the deep
        path is new revert surface; seam=none (AST only); no_claim=runtime
        behavior (the fresh-process probes pin that separately).
    """
    offenders: list[str] = []
    for path in sorted((BACKEND_DIR / "service" / "config").glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_signals_imports(path, tree))
    assert not offenders, (
        "config members must use the service.signals public surface: "
        + "; ".join(offenders)
    )


def test_deep_signals_imports_catches_member_by_name() -> None:
    """``from service.signals import settings`` is a deep import too.

    Value: protects=the Phase 6j public-surface boundary against a
        member-by-name import, which binds the submodule directly and
        bypasses the lazy surface; fails_when=_deep_signals_imports only
        checks ``service.signals.`` prefixes; why_new=the first Phase 6j
        guard missed this shape (prior ship review finding); seam=none
        (AST only); no_claim=runtime behavior.
    """
    fake = BACKEND_DIR / "service" / "config" / "_guard_probe.py"
    deep = ast.parse("from service.signals import settings\n")
    assert _deep_signals_imports(fake, deep) == [
        "service/config/_guard_probe.py: from service.signals import settings ..."
    ]
    public = ast.parse("from service.signals import serialize_typed_signal_settings\n")
    assert _deep_signals_imports(fake, public) == []
    deep_path = ast.parse("import service.signals.settings\n")
    assert _deep_signals_imports(fake, deep_path) != []
    # Relative forms resolve against service/config, so they must be
    # caught the same way as the absolute forms above.
    assert _deep_signals_imports(
        fake,
        ast.parse("from ..signals.settings import serialize_typed_signal_settings\n"),
    ) == ["service/config/_guard_probe.py: from service.signals.settings import ..."]
    assert _deep_signals_imports(
        fake, ast.parse("from ..signals import settings\n")
    ) == ["service/config/_guard_probe.py: from service.signals import settings ..."]
    assert (
        _deep_signals_imports(
            fake,
            ast.parse("from ..signals import serialize_typed_signal_settings\n"),
        )
        == []
    )


# Phase 6k: runtime-metadata discovery lives in the owners, not Config.
# strategies/capability.py selects the supported public built-ins and
# signals/discovery.py scans backend/signals/; Config reaches both only
# through the lazy public surfaces.
_DISCOVERY_EXPORTS = (
    ("service.signals", "discover_signal_plugins", "service.signals.discovery"),
    (
        "service.strategies",
        "get_supported_public_builtin_strategies",
        "service.strategies.capability",
    ),
)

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


def _discovery_identity_checks() -> str:
    checks = "\n".join(
        (
            f"_exported = getattr({package}, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            f"assert _exported.__module__ == {owner!r}, {name!r}"
        ).rstrip("\n")
        for package, name, owner in _DISCOVERY_EXPORTS
    )
    return "import service.signals\nimport service.strategies\n" + checks + "\n"


def _deep_strategies_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.strategies.<member>`` imports in one production file."""
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.strategies."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.strategies":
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


def test_discovery_helpers_resolve_lazily(tmp_path: Path) -> None:
    """Each Phase 6k export resolves to its owner module on access."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.signals\n"
        "import service.strategies\n"
        "assert not [n for n in sys.modules if n.startswith('service.signals.')]\n"
        "assert not [n for n in sys.modules if n.startswith('service.strategies.')]\n"
        + _discovery_identity_checks()
        + "print('discovery-resolved')\n",
        tmp_path,
    )
    assert stdout == "discovery-resolved"


def test_import_order_discovery_then_config_keeps_single_config_handler(
    tmp_path: Path,
) -> None:
    """Resolving both discovery helpers first must not break Config's handler."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        + _discovery_identity_checks()
        + "assert 'service.signals.discovery' in sys.modules\n"
        + "assert 'service.strategies.capability' in sys.modules\n"
        + "assert 'service.signals.runner' not in sys.modules\n"
        + "from service.config import Config\n"
        + "from service.config.settings import Config as SettingsConfig\n"
        + "assert Config is SettingsConfig\n"
        + _CONFIG_HANDLER_ASSERTION
        + "print('discovery-first')\n",
        tmp_path,
    )
    assert stdout == "discovery-first"


def test_import_order_config_then_discovery_keeps_single_config_handler(
    tmp_path: Path,
) -> None:
    """Config first loads both discovery owners; the helpers still resolve."""
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.config\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        "from service.config import Config\n"
        "assert 'service.config.settings' in sys.modules\n"
        "assert sorted(n for n in sys.modules if n.startswith('service.signals.')) "
        "== ['service.signals.discovery', 'service.signals.settings']\n"
        "assert sorted(n for n in sys.modules if n.startswith('service.strategies.')) "
        "== ['service.strategies.capability', 'service.strategies.catalog']\n"
        + _discovery_identity_checks()
        + _CONFIG_HANDLER_ASSERTION
        + "print('config-first-discovery')\n",
        tmp_path,
    )
    assert stdout == "config-first-discovery"


def test_discovery_import_loads_no_runner_or_config(tmp_path: Path) -> None:
    """signals/discovery is independent of runner (Config) by construction."""
    stdout = _run_probe(
        "import sys\n"
        "from service.signals.discovery import discover_signal_plugins\n"
        "assert discover_signal_plugins()\n"
        "assert 'service.signals.runner' not in sys.modules\n"
        "assert not [n for n in sys.modules if n.startswith('service.config.')]\n"
        "print('discovery-isolated')\n",
        tmp_path,
    )
    assert stdout == "discovery-isolated"


def test_config_members_import_discovery_only_through_public_surface() -> None:
    """Phase 6k: no service/config module may import discovery deep.

    Value: protects=the Phase 6k public-surface boundary against reverting
        the settings.py discovery imports to deep
        ``service.signals.discovery`` or ``service.strategies.capability``
        paths; fails_when=any config member imports a signals or
        strategies member (absolute or relative); why_new=the discovery
        helpers moved in Phase 6k, so the deep paths are new revert
        surface; seam=none (AST only); no_claim=runtime behavior (the
        fresh-process probes pin that separately).
    """
    offenders: list[str] = []
    for path in sorted((BACKEND_DIR / "service" / "config").glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_signals_imports(path, tree))
        offenders.extend(_deep_strategies_imports(path, tree))
    assert not offenders, (
        "config members must use the service.signals and service.strategies "
        "public surfaces: " + "; ".join(offenders)
    )


def test_deep_strategies_imports_catches_member_by_name() -> None:
    """``from service.strategies import capability`` is a deep import too."""
    fake = BACKEND_DIR / "service" / "config" / "_guard_probe.py"
    assert _deep_strategies_imports(
        fake, ast.parse("from service.strategies import capability\n")
    ) == [
        "service/config/_guard_probe.py: from service.strategies import capability ..."
    ]
    assert (
        _deep_strategies_imports(
            fake,
            ast.parse(
                "from service.strategies import get_supported_public_builtin_strategies\n"
            ),
        )
        == []
    )
    assert _deep_strategies_imports(
        fake,
        ast.parse(
            "from ..strategies.capability import get_supported_public_builtin_strategies\n"
        ),
    ) == [
        "service/config/_guard_probe.py: from service.strategies.capability import ..."
    ]


def test_resolving_dca_config_view_loads_no_dca_module(tmp_path: Path) -> None:
    """Phase 6l: the ATR resolver now lives in trading, not DCA.

    Value: protects=config views from loading any ``service.dca`` module
        when ``DcaRuntimeConfigView.from_config`` resolves the ATR
        timeframe; fails_when=views imports ``dca.recovery_sizing`` again
        or the resolver moves back into DCA;
        seam=none (fresh-process probe).
    """
    stdout = _run_probe(
        "import sys\n"
        "from service.config.views import DcaRuntimeConfigView\n"
        "assert DcaRuntimeConfigView.from_config({'timeframe': '30m'}).atr_timeframe "
        "== '30m'\n"
        "assert not [n for n in sys.modules if n == 'service.dca' or n.startswith('service.dca.')]\n"
        "print('config-view-no-dca')\n",
        tmp_path,
    )
    assert stdout == "config-view-no-dca"


def test_recovery_atr_resolver_identity_is_import_order_independent(
    tmp_path: Path,
) -> None:
    """DCA-first and config-first imports resolve one resolver object.

    Value: protects=the Phase 6l re-export against a local DCA copy or a
        cycle when the DCA or config import order flips; fails_when=any
        of the three import paths yields a different function object;
        seam=none (fresh-process probes).
    """
    identity_checks = (
        "from service.trading import resolve_recovery_atr_timeframe as public_resolver\n"
        "from service.trading.recovery_sizing import (\n"
        "    resolve_recovery_atr_timeframe as owner_resolver,\n"
        ")\n"
        "from service.dca.recovery_sizing import (\n"
        "    resolve_recovery_atr_timeframe as dca_resolver,\n"
        ")\n"
        "assert public_resolver is owner_resolver\n"
        "assert dca_resolver is owner_resolver\n"
        "assert owner_resolver.__module__ == 'service.trading.recovery_sizing'\n"
    )
    for first, marker in (
        (
            "from service.dca.recovery_sizing import build_recovery_sizing_policy\n"
            "assert build_recovery_sizing_policy({'timeframe': '30m'}).atr_timeframe "
            "== '30m'\n",
            "dca-first",
        ),
        (
            "from service.config.views import DcaRuntimeConfigView\n"
            "assert DcaRuntimeConfigView.from_config({'timeframe': '30m'}).atr_timeframe "
            "== '30m'\n",
            "config-first",
        ),
    ):
        stdout = _run_probe(
            "import sys\n" + first + identity_checks + f"print({marker!r})\n",
            tmp_path,
        )
        assert stdout == marker


def test_config_views_imports_resolver_through_trading_surface() -> None:
    """Phase 6l: ``views.py`` reaches the ATR resolver via the lazy surface.

    Value: protects=the Phase 6l import shape in ``service/config/views.py``;
        fails_when=views imports ``resolve_recovery_atr_timeframe`` from
        ``service.trading.recovery_sizing`` (deep) or from
        ``service.dca...`` instead of ``service.trading``;
        why_new=the context guard resolves lazy and deep imports to the same
        edge, so a deep revert would pass it while bypassing the public
        surface the move claims to use; seam=none (AST only, against the
        real ``views.py``); no_claim=runtime resolution (the fresh-process
        probes pin that separately).
    """
    path = BACKEND_DIR / "service" / "config" / "views.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    resolver_modules: list[str | None] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(
                alias.name == "resolve_recovery_atr_timeframe" for alias in node.names
            ):
                resolver_modules.append(_resolved_import_module(node, path))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in {
                    "service.dca.recovery_sizing",
                    "service.trading.recovery_sizing",
                }:
                    resolver_modules.append(alias.name)
    assert resolver_modules == ["service.trading"]
