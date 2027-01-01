"""Static dependency guards for the backend migration.

Value: protects=the context boundaries in docs/designs/backend-target-architecture.md
fails_when=an exception changes identity, a mapped file disappears, or a
    forbidden dependency appears, including inside a function or package.
why_new=the orders wiring probes do not inspect the full static import graph.
seam=none (AST only, without importing application modules).
no_claim=dynamic imports, runtime behavior or economic results.
"""

from __future__ import annotations

import ast
from collections import Counter
from importlib.util import resolve_name
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
Edge = tuple[str, str]

# Paths relative to service, grouped by destination. Update these names and
# the approved exception endpoints in the same commit as each mechanical move.
MEMBERS = {
    "trading": [
        "trading.accumulation_identity",
        "trading.bounded_decimal",
        "trading.lifecycle_types",
        "trading.numeric",
        "trading.trade_math",
        "trading.trading_contracts",
        "trading.trade_lifecycle_config",
        "trading.recovery_sizing",
    ],
    "config": [
        "config.settings",
        "config.contract",
        "config.views",
        "config.persistence",
        "config.redaction",
        "config.migrations",
    ],
    "marketdata": [
        "marketdata.data",
        "marketdata.data_timeframes",
        "marketdata.indicators",
        "marketdata.enrichment",
        "marketdata.housekeeper",
        "marketdata.live_candles",
    ],
    "orchestration": [
        "orchestration.candles",
        "orchestration.engine",
        "orchestration.history_warmup",
        "orchestration.queue",
        "orchestration.runtime",
        "orchestration.stream_health",
        "orchestration.symbol_targets",
        "orchestration.tasks",
        "orchestration.workers",
    ],
    "signals": [
        "signals.runner",
        "signals.admission",
        "signals.settings",
        "signals.csv_import",
        "signals.filter",
        "signals.discovery",
    ],
    "strategies": [
        "strategies.catalog",
        "strategies.capability",
        "strategies.ir",
        "strategies.conditions",
        "strategies.runtime",
        "strategies.persistence",
        "strategies.charts",
        "strategies.presets",
    ],
    "orders.placement": [
        "orders.placement.intents",
        "orders.placement.workflow",
        "orders.placement.reconciliation",
        "orders.placement.recovery",
        "orders.placement.recovery_entry",
        "orders.placement.repair",
    ],
    "orders.exchange": [
        "orders.exchange.transport",
        "orders.exchange.orders",
        "orders.exchange.balances",
        "orders.exchange.clients",
        "orders.exchange.contexts",
        "orders.exchange.helpers",
        "orders.exchange.lookup",
        "orders.exchange.capabilities",
        "orders.exchange.risk",
        "orders.exchange.evidence_types",
        "orders.exchange.feedback_accounting",
    ],
    "orders.contracts": [
        "orders.contracts.lifecycle",
        "orders.contracts.order_mutation_result",
        "orders.contracts.order_routing",
        "orders.contracts.flow",
        "orders.contracts.symbols",
        "orders.contracts.persistence",
    ],
    "orders.admission": [
        "orders.admission.capital_budget",
        "orders.admission.capital_budget_logic",
        "orders.admission.trading_controls",
        "orders.admission.delisting_protection",
    ],
    "orders": [
        "orders.manual_orders",
        "orders.maintenance",
        "orders.monitoring",
    ],
    "ledger": ["ledger.trades", "ledger.realized"],
    "autopilot": [
        "autopilot.mode",
        "autopilot.mode_runtime",
        "autopilot.green_phase",
        "autopilot.green_phase_logic",
        "autopilot.memory",
        "autopilot.trust.trust",
        "autopilot.trust.analytics",
        "autopilot.trust.calibration",
        "autopilot.trust.provider",
        "autopilot.trust.work_queue",
    ],
    "analytics": [
        "analytics.overview",
        "analytics.performance",
        "analytics.backtest",
        "analytics.replay",
    ],
    "operations": [
        "operations.backup",
        "operations.logs",
    ],
    "infra": [
        "infra.database",
        "infra.schema_migrations",
        "infra.msv",
        "infra.sqlite_timestamps",
        "infra.redis",
        "infra.websocket_fanout",
        "infra.origin_policy",
        "infra.work_queue",
    ],
    "dca": ["dca", "dca.sell_fallback"],
    "accumulation": ["accumulation"],
    "entry": ["runtime_services"],
}
OWNERS = {
    f"service.{member}": group
    for group, members in MEMBERS.items()
    for member in members
}
ROOTS = {
    "service": "entry",
    "app": "entry",
    "controller": "controller",
    "helper": "helper",
    "signals": "plugins",
    "staging_check": "staging",
    "model": "model",
}
# Phase 4 removes each pair when its replacement is proven. A freed slot
# cannot be reused for a different source or a different target. Phase 4
# #6 emptied the set: no orders -> mode-engine exceptions remain.
EXCEPTIONS: set[Edge] = set()


# Existing two-way context dependencies are review points, not permissions.
BIDIRECTIONAL = {
    ("accumulation", "analytics"),
    ("accumulation", "config"),
    ("accumulation", "signals"),
    ("accumulation", "strategies"),
    ("analytics", "dca"),
    ("analytics", "infra"),
    ("analytics", "orders"),
    ("autopilot", "orders"),
    ("config", "signals"),
    ("controller", "entry"),
    ("marketdata", "strategies"),
    ("orders", "signals"),
}


def _owner(module: str) -> str:
    root, _, rest = module.partition(".")
    if root != "service" or not rest:
        return ROOTS[root]
    if module in OWNERS:
        return OWNERS[module]
    # Package surfaces and nested modules must participate in the same rules.
    subgroup = ".".join(rest.split(".")[:2])
    if subgroup in MEMBERS:
        return subgroup
    context = rest.partition(".")[0]
    assert context in MEMBERS, f"Unmapped service module: {module}"
    return context


def _lazy_surface(backend: Path) -> dict[tuple[str, str], str]:
    """Map (package, name) -> module for lazy PEP 562 surface exports.

    Parses each ``_LAZY_EXPORTS`` dict so the guard cannot drift from the
    surface it guards; a context that adopts the same dict pattern joins
    automatically. A facade import then resolves to the owning module, so
    the lazy surface cannot hide a reverse arrow (Wave 1 review repro:
    ``from service.orders import PlacementWorkflow`` inside an exchange
    module used to resolve to the ``service.orders`` package itself).
    """
    mapping: dict[tuple[str, str], str] = {}
    for init_path in sorted((backend / "service").rglob("__init__.py")):
        relative = init_path.relative_to(backend).with_suffix("")
        package = ".".join(relative.parts[:-1])
        tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            if isinstance(node.value, ast.Dict) and any(
                isinstance(target, ast.Name) and target.id == "_LAZY_EXPORTS"
                for target in node.targets
            ):
                for key, value in zip(node.value.keys, node.value.values):
                    if isinstance(key, ast.Constant) and isinstance(
                        value, ast.Constant
                    ):
                        mapping[(package, str(key.value))] = str(value.value)
            # Entries registered by subscript (`_LAZY_EXPORTS["name"] = "mod"`)
            # after the dict literal resolve the same way; missing them would
            # leave those exports resolving to the package itself.
            if isinstance(node.value, ast.Constant):
                for target in node.targets:
                    if (
                        isinstance(target, ast.Subscript)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "_LAZY_EXPORTS"
                        and isinstance(target.slice, ast.Constant)
                    ):
                        mapping[(package, str(target.slice.value))] = str(
                            node.value.value
                        )
    return mapping


def _modules(backend: Path) -> dict[str, Path]:
    modules = {}
    for root in ROOTS:
        directory = backend / root
        paths = (
            directory.rglob("*.py") if directory.is_dir() else [backend / f"{root}.py"]
        )
        for path in paths:
            relative = path.relative_to(backend).with_suffix("")
            if relative.name == "__init__":
                relative = relative.parent
            name = ".".join(relative.parts)
            assert name not in modules, f"Duplicate module: {name}"
            modules[name] = path
    return modules


def _check_membership(modules: set[str]) -> None:
    missing = (OWNERS.keys() | {"model"}) - modules
    assert not missing, f"Missing mapped modules: {sorted(missing)}"
    for module in modules:
        _owner(module)


def _targets(
    tree: ast.Module,
    package: str,
    modules: set[str],
    lazy: dict[tuple[str, str], str] | None = None,
) -> set[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                child = f"{base}.{alias.name}"
                if child in modules:
                    targets.add(child)
                    continue
                lazy_module = (lazy or {}).get((base, alias.name))
                targets.add(lazy_module if lazy_module else base)
    return {name for name in targets if name.partition(".")[0] in ROOTS}


def _graph(backend: Path) -> set[Edge]:
    paths = _modules(backend)
    modules = set(paths)
    _check_membership(modules)
    lazy = _lazy_surface(backend)
    edges = set()
    for source, path in paths.items():
        package = source if path.name == "__init__.py" else source.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        edges.update(
            (source, target) for target in _targets(tree, package, modules, lazy)
        )
    return edges


def _contexts(edge: Edge) -> Edge:
    source, target = edge
    return _owner(source).partition(".")[0], _owner(target).partition(".")[0]


def _check_boundaries(edges: set[Edge]) -> None:
    restricted = {
        ("orders", "dca"),
        ("orders", "accumulation"),
        ("ledger", "orders"),
        ("dca", "accumulation"),
        ("accumulation", "dca"),
        # Phase 5h: the entry layer supplies the accumulation performance
        # reader; analytics never imports entry (directly or locally).
        ("analytics", "entry"),
    }
    violations = set()
    for edge in edges:
        source, target = _contexts(edge)
        if (
            (source, target) in restricted
            or source == "trading"
            and source != target
            or source == "model"
            and target not in {"model", "trading"}
            or _owner(edge[0]) == "orders.exchange"
            and _owner(edge[1]) == "orders.placement"
            or _owner(edge[0]) == "orders.contracts"
            and _owner(edge[1]) == "orders.admission"
            or edge
            == (
                "service.orders.admission.capital_budget_logic",
                "service.orders.admission.capital_budget",
            )
            # D5: only the composition root (entry) and orchestration
            # itself may import orchestration. The live-candle readers
            # reach the watcher through the marketdata snapshot seam.
            or target == "orchestration"
            and source not in {"entry", "orchestration"}
        ):
            violations.add(edge)
    assert not violations - EXCEPTIONS, (
        f"Unexpected dependencies: {sorted(violations - EXCEPTIONS)}"
    )
    assert not EXCEPTIONS - violations, (
        f"Remove stale exceptions: {sorted(EXCEPTIONS - violations)}"
    )


def test_context_boundaries() -> None:
    """Check all production modules against the exact migration inventory."""
    edges = _graph(BACKEND)
    _check_boundaries(edges)
    pairs = set(map(_contexts, edges))
    assert {(a, b) for a, b in pairs if a < b and (b, a) in pairs} == BIDIRECTIONAL
    # D5: orchestration is private to the composition root. The former
    # live-candle readers now go through the marketdata snapshot seam,
    # so no other context imports orchestration at all.
    assert {
        edge
        for edge in edges
        if _contexts(edge)[1] == "orchestration"
        and _contexts(edge)[0] not in {"entry", "orchestration"}
    } == set()


@pytest.mark.parametrize(
    "edge",
    [
        ("service.trading.trade_math", "helper.logger"),
        ("model.opentrades", "service.orders"),
        ("service.orders.placement.recovery", "service.accumulation"),
        ("service.ledger.trades", "service.orders.placement.intents"),
        # Phase 4 #1: the protocol seam removed this import; it must stay rejected.
        (
            "service.orders.placement.recovery_entry",
            "service.dca.order_lifecycle",
        ),
        # Phase 4 #2: the injected notifier removed this import; it must stay rejected.
        (
            "service.orders.exchange.balances",
            "service.accumulation.notifications",
        ),
        # Phase 4 #3: the shared trading policy removed this import; it must stay rejected.
        (
            "service.orders.contracts.persistence",
            "service.dca.recovery_sizing",
        ),
        # Phase 4 #4: the shared accumulation identity removed this import; it must stay rejected.
        (
            "service.orders.contracts.lifecycle",
            "service.accumulation.contracts",
        ),
        # Phase 4 #5: the shared bounded decimal removed this import; it must stay rejected.
        (
            "service.orders.admission.capital_budget",
            "service.accumulation.contracts",
        ),
        # Phase 4 #6: the injected lifecycle protocol removed this import; it must stay rejected.
        (
            "service.orders.admission.trading_controls",
            "service.dca.order_lifecycle",
        ),
        # Phase 5 closeout: the durable sell fallback is DCA-internal;
        # orders must never import it.
        (
            "service.orders.placement.workflow",
            "service.dca.sell_fallback",
        ),
        # Phase 4 internal guards: admission depends on contracts, never the reverse.
        (
            "service.orders.contracts.flow",
            "service.orders.admission.trading_controls",
        ),
        # Phase 4 internal guards: the admission package itself is also off limits to contracts.
        (
            "service.orders.contracts.flow",
            "service.orders.admission",
        ),
        # Phase 4 internal guards: budget calculations stay independent of budget state.
        (
            "service.orders.admission.capital_budget_logic",
            "service.orders.admission.capital_budget",
        ),
        # Phase 5 prerequisite: the marketdata snapshot seam replaced
        # both live-candle readers' orchestration.runtime imports; they
        # must stay rejected, directly or via the public package.
        ("service.marketdata.data", "service.orchestration.runtime"),
        ("service.analytics.replay", "service.orchestration.runtime"),
        ("service.marketdata.data", "service.orchestration"),
        ("service.analytics.replay", "service.orchestration"),
        # Phase 5h: the performance reader seam replaced both
        # get_active_accumulation_runtime reads; they must stay rejected.
        ("service.analytics.performance", "service.runtime_services"),
        ("service.analytics.overview", "app"),
        ("service.analytics.replay", "service.runtime_services"),
        # The snapshot seam itself must not reach back into orchestration.
        ("service.marketdata.live_candles", "service.orchestration.runtime"),
        ("service.marketdata.live_candles", "service.orchestration"),
    ],
)
def test_forbidden_edge(edge: Edge) -> None:
    """Reject forbidden dependencies at both flat and packaged paths."""
    with pytest.raises(AssertionError, match="Unexpected dependencies"):
        _check_boundaries(EXCEPTIONS | {edge})


@pytest.mark.parametrize(
    "edge",
    [
        # Phase 4 internal guards: admission -> contracts is the allowed direction.
        (
            "service.orders.admission.trading_controls",
            "service.orders.contracts.symbols",
        ),
        # Phase 4 internal guards: budget state -> budget calculations is allowed.
        (
            "service.orders.admission.capital_budget",
            "service.orders.admission.capital_budget_logic",
        ),
    ],
)
def test_allowed_internal_orders_edge(edge: Edge) -> None:
    """Allow the valid direction of each internal orders boundary independently."""
    _check_boundaries({edge})


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (
            "from service.orders import PlacementWorkflow",
            "service.orders.placement.workflow",
        ),
        (
            "from .. import PlacementRecoveryEntry",
            "service.orders.placement.recovery_entry",
        ),
    ],
)
def test_facade_import_cannot_hide_reverse_arrow(statement: str, expected: str) -> None:
    """A lazy-surface import resolves to its owner and trips the guard.

    Value: protects=the exchange->placement one-way arrow against a facade
    bypass; fails_when=_targets stops resolving _LAZY_EXPORTS names to
    their owning modules; why_new=the Wave 1 lazy surface introduced the
    bypass path (a repro inside an exchange module passed the guard before
    the fix); seam=none (AST only); no_claim=runtime import behavior (the
    package guard probe pins that separately).
    """
    modules = set(_modules(BACKEND))
    lazy = _lazy_surface(BACKEND)
    assert lazy.get(("service.orders", "PlacementWorkflow")) is not None
    targets = _targets(ast.parse(statement), "service.orders.exchange", modules, lazy)
    assert targets == {expected}
    with pytest.raises(AssertionError, match="Unexpected dependencies"):
        _check_boundaries(
            EXCEPTIONS | {("service.orders.exchange.transport", expected)}
        )


def test_lazy_surface_includes_subscript_registered_exports() -> None:
    """Subscript-registered _LAZY_EXPORTS entries resolve to their owner.

    Value: protects=the dependency guard's lazy-surface map from drifting
        from service/config/__init__.py, whose _key/_token exports are
        registered by subscript assignment (secrets-scanner false
        positives); fails_when=_lazy_surface parses only the dict literal,
        leaving those names resolving to the package itself; why_new=the
        subscript registration was introduced to dodge the scanner and the
        guard silently missed it; seam=none (AST only).
    """
    lazy = _lazy_surface(BACKEND)
    assert (
        lazy[("service.config", "is_removed_config_key")] == "service.config.settings"
    )
    assert lazy[("service.config", "to_base_token")] == "service.config.settings"


def test_relative_contracts_to_admission_import_resolves_and_fails() -> None:
    """A relative contracts -> admission import resolves and trips the guard.

    Value: protects=the contracts -> admission package boundary against a
    relative-import bypass; fails_when=_targets stops resolving
    ``from ..admission import trading_controls`` from ``service.orders.contracts``
    to the admission submodule, or _check_boundaries stops rejecting that edge;
    why_new=the package boundary is internal to ``orders``, so the cross-context
    matrix cannot see it; seam=none (AST only, against the real inventory).
    """
    modules = set(_modules(BACKEND))
    lazy = _lazy_surface(BACKEND)
    targets = _targets(
        ast.parse("from ..admission import trading_controls"),
        "service.orders.contracts",
        modules,
        lazy,
    )
    assert targets == {"service.orders.admission.trading_controls"}
    with pytest.raises(AssertionError, match="Unexpected dependencies"):
        _check_boundaries(
            EXCEPTIONS | {("service.orders.contracts.flow", targets.pop())}
        )


def test_exception_replacement() -> None:
    """The exception inventory is empty: no pairs remain to swap or inherit."""
    assert EXCEPTIONS == set()
    _check_boundaries(EXCEPTIONS)
    with pytest.raises(AssertionError, match="Unexpected dependencies"):
        _check_boundaries(
            {
                (
                    "service.orders.admission.trading_controls",
                    "service.dca.order_lifecycle",
                )
            }
        )
    with pytest.raises(AssertionError, match="Unexpected dependencies"):
        _check_boundaries(
            {
                (
                    "service.orders.admission.trading_controls",
                    "service.dca.engine",
                )
            }
        )


def test_signals_discovery_is_stdlib_only_and_config_uses_owners() -> None:
    """Phase 6k: discovery imports nothing first-party; Config uses the owners.

    Value: protects=``signals/discovery.py`` from growing a first-party
        dependency (in particular on runner/Config, which would make the
        Config metadata refresh circular), and pins the changed module
        pairs: config now reaches strategies only via capability, not
        via the catalog it used to import directly;
        fails_when=discovery gains a first-party edge or config reverts
        to importing PUBLIC_BUILTIN_SLUGS/filter_supported_strategies;
        seam=none (AST only, against the real inventory).
    """
    edges = _graph(BACKEND)
    assert not [edge for edge in edges if edge[0] == "service.signals.discovery"]
    assert ("service.config.settings", "service.signals.discovery") in edges
    assert ("service.config.settings", "service.strategies.capability") in edges
    assert ("service.config.settings", "service.strategies.catalog") not in edges


def test_recovery_atr_resolver_lives_in_trading_not_dca() -> None:
    """Phase 6l: config views resolve the ATR interval through trading.

    Value: protects=the ``config`` → ``dca`` pair from returning: config
        reaches the resolver only via the lazy ``service.trading`` surface,
        while DCA keeps its three config reads; fails_when=config imports
        ``service.dca.recovery_sizing`` again, the trading edge disappears,
        or a DCA → config read is dropped;
        seam=none (AST only, against the real inventory).
    """
    edges = _graph(BACKEND)
    assert not [edge for edge in edges if _contexts(edge) == ("config", "dca")]
    assert [edge for edge in edges if _contexts(edge) == ("config", "trading")] == [
        ("service.config.views", "service.trading.recovery_sizing")
    ]
    assert sorted(edge for edge in edges if _contexts(edge) == ("dca", "config")) == [
        ("service.dca.engine", "service.config.settings"),
        ("service.dca.engine", "service.config.views"),
        ("service.dca.finalization", "service.config.views"),
    ]
    assert EXCEPTIONS == set()


def test_workers_edges_are_the_phase_6p_baseline() -> None:
    """Phase 6p: queue workers read model/infra and the queue sibling only.

    Value: protects=``orchestration/workers`` from reaching back into
        the engine or the DCA/ledger contexts (it receives them through
        injected callables), and pins that the engine now reaches the
        workers through a deep sibling import;
        fails_when=workers imports ``engine``, ``dca`` or ``ledger``,
        or the engine drops its workers import;
        seam=none (AST only, against the real inventory).
    """
    edges = _graph(BACKEND)
    workers_edges = sorted(
        edge for edge in edges if edge[0] == "service.orchestration.workers"
    )
    assert workers_edges == [
        ("service.orchestration.workers", "model"),
        ("service.orchestration.workers", "service.infra.database"),
        ("service.orchestration.workers", "service.orchestration.queue"),
    ]
    assert ("service.orchestration.engine", "service.orchestration.workers") in edges
    assert EXCEPTIONS == set()


def test_candles_edges_are_the_phase_6q_baseline() -> None:
    """Phase 6q: live-candle operations import no first-party module.

    Value: protects=``orchestration/candles`` from reaching back into
        the engine, runtime state, database or any other context: the
        helpers take the candle mapping explicitly, so the module
        must have no outgoing edges while the engine and runtime
        reach it through deep sibling imports;
        fails_when=candles imports any mapped module, or the engine
        or runtime drops its candles import;
        seam=none (AST only, against the real inventory).
    """
    edges = _graph(BACKEND)
    assert not [edge for edge in edges if edge[0] == "service.orchestration.candles"]
    assert ("service.orchestration.engine", "service.orchestration.candles") in edges
    assert ("service.orchestration.runtime", "service.orchestration.candles") in edges
    assert EXCEPTIONS == set()


def test_missing_member() -> None:
    """An unrecorded move cannot shrink the guard's scope."""
    moved = {"service.orders.exchange.transport"}
    with pytest.raises(AssertionError, match="Missing mapped modules"):
        _check_membership((set(OWNERS) | {"model"}) - moved)


def test_former_flat_sell_fallback_module_is_unmapped() -> None:
    """The Phase 5 closeout move retires the flat sell-fallback path.

    Value: protects=``service.sell_fallback_workflow`` from returning as a
    forwarding or duplicate module; fails_when=_owner maps the former flat
    name again; seam=none (inventory only).
    """
    with pytest.raises(AssertionError, match="Unmapped service module"):
        _owner("service.sell_fallback_workflow")
    assert "service.sell_fallback_workflow" not in OWNERS


@pytest.mark.parametrize(
    "former",
    [
        "service.orders.exchange.orders_buy",
        "service.orders.exchange.orders_sell",
        "service.orders.exchange.orders_limit",
        "service.orders.exchange.orders_limit_sell",
    ],
)
def test_former_exchange_manager_modules_are_unmapped(former: str) -> None:
    """Phase 6a consolidated the four manager modules into ``orders``.

    Value: protects=the retired ``orders_buy``/``orders_sell``/
    ``orders_limit``/``orders_limit_sell`` paths from returning as
    forwarding or duplicate modules; fails_when=any former name
    rejoins the inventory or its file reappears; seam=none (inventory
    and filesystem only — ``_owner`` maps any ``orders.exchange.*``
    name through the subgroup fallback, so the inventory and file
    presence are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


@pytest.mark.parametrize(
    "former",
    [
        "service.orders.contracts.lifecycle_mutation",
        "service.orders.contracts.lifecycle_snapshot",
        "service.orders.contracts.lifecycle_routing",
    ],
)
def test_former_lifecycle_contract_modules_are_unmapped(former: str) -> None:
    """Phase 6b consolidated the three lifecycle modules into ``lifecycle``.

    Value: protects=the retired ``lifecycle_mutation``/``lifecycle_snapshot``/
    ``lifecycle_routing`` paths from returning as forwarding or duplicate
    modules; fails_when=any former name rejoins the inventory or its file
    reappears; seam=none (inventory and filesystem only — ``_owner`` maps
    any ``orders.contracts.*`` name through the subgroup fallback, so the
    inventory and file presence are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


@pytest.mark.parametrize(
    "former",
    [
        "service.orders.contracts.order_payloads",
        "service.orders.contracts.order_requests",
        "service.orders.contracts.order_intents",
        "service.orders.contracts.order_close_context",
    ],
)
def test_former_flow_contract_modules_are_unmapped(former: str) -> None:
    """Phase 6c consolidated the four flow modules into ``flow``/``symbols``.

    Value: protects=the retired ``order_payloads``/``order_requests``/
    ``order_intents``/``order_close_context`` paths from returning as
    forwarding or duplicate modules; fails_when=any former name rejoins
    the inventory or its file reappears; seam=none (inventory and
    filesystem only — ``_owner`` maps any ``orders.contracts.*`` name
    through the subgroup fallback, so the inventory and file presence
    are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


@pytest.mark.parametrize(
    "former",
    [
        "service.orders.contracts.order_persistence",
        "service.orders.contracts.persistence_records",
    ],
)
def test_former_persistence_contract_modules_are_unmapped(former: str) -> None:
    """Phase 6d consolidated the two persistence modules into ``persistence``.

    Value: protects=the retired ``order_persistence``/``persistence_records``
    paths from returning as forwarding or duplicate modules; fails_when=any
    former name rejoins the inventory or its file reappears; seam=none
    (inventory and filesystem only — ``_owner`` maps any
    ``orders.contracts.*`` name through the subgroup fallback, so the
    inventory and file presence are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


@pytest.mark.parametrize(
    "former",
    [
        "service.marketdata.data_history_sync",
        "service.marketdata.data_ohlcv",
        "service.marketdata.coin_market_cap",
        "service.marketdata.ath",
        "service.marketdata.external_volume",
    ],
)
def test_former_marketdata_helper_modules_are_unmapped(former: str) -> None:
    """Phase 6e/6f consolidated helpers into ``data`` and ``enrichment``.

    Value: protects=the retired ``data_history_sync``/``data_ohlcv`` and
    ``coin_market_cap``/``ath``/``external_volume`` paths from returning
    as forwarding or duplicate modules; fails_when=any former name rejoins
    the inventory or its file reappears; seam=none (inventory and
    filesystem only — ``_owner`` maps any ``marketdata.*`` name through
    the context fallback, so the inventory and file presence are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


@pytest.mark.parametrize(
    "former",
    [
        "service.analytics.repair_queue",
        "service.analytics.replay_indicators",
    ],
)
def test_former_replay_modules_are_unmapped(former: str) -> None:
    """Phase 6g consolidated the repair queue and indicators into ``replay``.

    Value: protects=the retired ``repair_queue``/``replay_indicators``
    paths from returning as forwarding or duplicate modules;
    fails_when=any former name rejoins the inventory or its file
    reappears; seam=none (inventory and filesystem only — ``_owner``
    maps any ``analytics.*`` name through the context fallback, so the
    inventory and file presence are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


@pytest.mark.parametrize(
    "former",
    [
        "service.operations.backup_vintage",
    ],
)
def test_former_backup_vintage_module_is_unmapped(former: str) -> None:
    """Phase 6h consolidated the vintage checks into ``backup``.

    Value: protects=the retired ``backup_vintage`` path from returning as
    a forwarding or duplicate module; fails_when=any former name
    rejoins the inventory or its file reappears; seam=none (inventory
    and filesystem only — ``_owner`` maps any ``operations.*`` name
    through the context fallback, so the inventory and file
    presence are the pin).
    """
    assert former not in OWNERS
    assert former not in {
        f"service.{member}" for members in MEMBERS.values() for member in members
    }
    assert not (BACKEND / Path(*former.split(".")).with_suffix(".py")).exists()


def test_unmapped_service_module() -> None:
    """A net-new service module must fail the guard closed.

    Value: protects=an unmapped service module fails the guard closed; fails_when=the
    _owner context assert is weakened, letting a net-new module shrink guard scope
    undetected; why_new=no test pins this branch (test_missing_member covers the
    reverse direction); seam=none; no_claim=recorded moves stay covered by the
    missing-member check.
    """
    with pytest.raises(AssertionError, match="Unmapped service module"):
        _owner("service.brand_new_module")


def test_duplicate_module_name(tmp_path: Path) -> None:
    """Two files mapping to one module name must fail closed.

    Value: protects=a package/file name collision fails the guard closed instead of
    hiding a module from the graph silently; fails_when=the _modules duplicate assert
    is weakened, letting a collision drop a module without an error; why_new=no test
    pins this branch; seam=none; no_claim=only the collision shape is pinned, not
    directory walk order.
    """
    (tmp_path / "service" / "dca").mkdir(parents=True)
    (tmp_path / "service" / "dca.py").write_text("")
    (tmp_path / "service" / "dca" / "__init__.py").write_text("")
    with pytest.raises(AssertionError, match="Duplicate module"):
        _modules(tmp_path)


def test_nested_relative_imports() -> None:
    """Resolve package aliases, repeated reads and lazy relative imports."""
    tree = ast.parse(
        "from service.orders import placement as p\n"
        "def lazy():\n"
        "    from ..placement import repair\n"
        "    import service.orders.placement\n"
    )
    modules = {"service.orders.placement", "service.orders.placement.repair"}
    targets = _targets(tree, "service.orders.exchange", modules)
    assert targets == modules
    for target in targets:
        with pytest.raises(AssertionError, match="Unexpected dependencies"):
            _check_boundaries(
                EXCEPTIONS | {("service.orders.exchange.clients", target)}
            )


def test_lazy_watcher_runtime_import_is_rejected() -> None:
    """A function-local orchestration.runtime import must not bypass D5.

    Value: protects=the marketdata snapshot seam against a lazy-import
    revival of either former reader; fails_when=_targets stops seeing
    function-local imports or _check_boundaries stops rejecting
    non-entry imports of orchestration; why_new=the seam replaces two
    top-level imports and a lazy import would keep the same reverse
    dependency hidden from a top-level scan; seam=none (AST only).
    """
    tree = ast.parse(
        "def _read_live_candle(symbol):\n"
        "    from service.orchestration.runtime import get_live_candle_snapshot\n"
        "    return get_live_candle_snapshot(symbol)\n"
    )
    modules = {"service.orchestration.runtime"}
    for source in ("service.marketdata.data", "service.analytics.replay"):
        targets = _targets(tree, source, modules)
        assert targets == {"service.orchestration.runtime"}
        with pytest.raises(AssertionError, match="Unexpected dependencies"):
            _check_boundaries(EXCEPTIONS | {(source, targets.pop())})


def test_lazy_analytics_entry_import_is_rejected() -> None:
    """A function-local runtime_services import must not bypass Phase 5h.

    Value: protects=the analytics performance-reader seam against a
    lazy-import revival of either former get_active_accumulation_runtime
    read; fails_when=_targets stops seeing function-local imports or
    _check_boundaries stops rejecting analytics -> entry; seam=none
    (AST only).
    """
    tree = ast.parse(
        "def _read_runtime():\n"
        "    from service.runtime_services import get_active_accumulation_runtime\n"
        "    return get_active_accumulation_runtime()\n"
    )
    modules = {"service.runtime_services"}
    for source in (
        "service.analytics.performance",
        "service.analytics.overview",
    ):
        targets = _targets(tree, source, modules)
        assert targets == {"service.runtime_services"}
        with pytest.raises(AssertionError, match="Unexpected dependencies"):
            _check_boundaries(EXCEPTIONS | {(source, targets.pop())})


def test_relative_mode_dependency() -> None:
    """A sibling-package import inside a mode must not bypass isolation."""
    targets = _targets(
        ast.parse("from ..accumulation import contracts"),
        "service.dca",
        {"service.accumulation.contracts"},
    )
    assert targets == {"service.accumulation.contracts"}
    with pytest.raises(AssertionError, match="Unexpected dependencies"):
        _check_boundaries(EXCEPTIONS | {("service.dca.engine", targets.pop())})


if __name__ == "__main__":
    # Emit the complete cross-context matrix for architecture reviews.
    counts = Counter(map(_contexts, _graph(BACKEND)))
    for (source, target), count in sorted(counts.items()):
        if source != target:
            print(f"{source} -> {target}: {count}")
