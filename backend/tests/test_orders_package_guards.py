"""Structural guards for the service/orders/ package (refactor Wave 1).

Value: protects=the lazy public surface of the orders context: importing
    service.orders must load neither the exchange transport nor the
    placement recovery implementations, and each curated name resolves
    to its owner class on first access.
fails_when=service/orders/__init__.py regrows an eager first-party
    import, a curated name stops resolving, or the surface grows beyond
    the curated list without an update here.
why_new=Wave 1 moved 20 modules into service/orders/; the context guard
    pins the static import graph and test_orders_split_guards.py probes
    the historical orders.py facade split, but no test pinned the
    package surface itself.
seam=none (subprocess import probes with the venv interpreter and an
    isolated log directory, mirroring test_orders_split_guards.py).
no_claim=runtime wiring, trading outcomes, or economic results.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.orders
from service.orders import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "Exchange",
    "PlacementIntentService",
    "PlacementReconciler",
    "PlacementRecoveryEntry",
    "PlacementRecoveryLifecycle",
    "PlacementRecoveryHandler",
    "PlacementRepairService",
    "PlacementWorkflow",
]

EXPECTED_OWNERS = {
    "Exchange": "service.orders.exchange.transport",
    "PlacementIntentService": "service.orders.placement.intents",
    "PlacementReconciler": "service.orders.placement.reconciliation",
    "PlacementRecoveryEntry": "service.orders.placement.recovery_entry",
    "PlacementRecoveryLifecycle": "service.orders.placement.recovery_entry",
    "PlacementRecoveryHandler": "service.orders.placement.recovery",
    "PlacementRepairService": "service.orders.placement.repair",
    "PlacementWorkflow": "service.orders.placement.workflow",
}


def _run_probe(probe: str, tmp_path: Path) -> str:
    """Run one probe in a fresh interpreter and return its stdout."""
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND_DIR),
        "MOONWALKER_LOG_DIR": str(tmp_path),
    }
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_importing_service_orders_loads_no_orders_submodule(
    tmp_path: Path,
) -> None:
    """The context surface must not pull transport or recovery at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.orders\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.orders.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated name resolves to its owner module on first access.

    Value: protects=all seven lazy exports against a missing or wrong
    _LAZY_EXPORTS mapping; fails_when=the surface stops resolving a name
    or resolves it to the wrong module; why_new=the Wave 1 review found
    the original probe exercised only PlacementWorkflow, so a dropped
    mapping for any other export passed green; seam=none (fresh-process
    probe); no_claim=runtime wiring beyond attribute resolution.
    """
    assert set(EXPECTED_OWNERS) == set(CURATED_SURFACE)
    checks = "\n".join(
        f"assert getattr(service.orders, {name!r}).__module__ == {owner!r}, {name!r}"
        for name, owner in EXPECTED_OWNERS.items()
    )
    stdout = _run_probe(
        "import sys\n"
        "import service.orders\n"
        "assert not [n for n in sys.modules if n.startswith('service.orders.')]\n"
        f"{checks}\n"
        "print('resolved')\n",
        tmp_path,
    )
    assert stdout == "resolved"


MANAGER_CLASSES = [
    "ExchangeBuyManager",
    "ExchangeSellManager",
    "ExchangeLimitOrderManager",
    "ExchangeLimitSellManager",
]


def test_exchange_orders_managers_first_import(tmp_path: Path) -> None:
    """Phase 6a: importing the merged managers must not load transport.

    Value: protects=``service.orders.exchange.orders`` from growing a
    module-level import of transport (or placement/mode engines) that
    would create a cycle; fails_when=importing the managers loads
    transport or any manager resolves to a retired module;
    why_new=the four manager modules were separate import targets, so a
    merged module needs its own isolation probe; seam=fresh-process
    probe; no_claim=runtime wiring beyond module identity.
    """
    checks = "\n".join(
        f"assert getattr(orders, {name!r}).__module__ == "
        f"'service.orders.exchange.orders', {name!r}"
        for name in MANAGER_CLASSES
    )
    stdout = _run_probe(
        "import sys\n"
        "from service.orders.exchange import orders\n"
        f"{checks}\n"
        "assert len({getattr(orders, n) for n in "
        f"{MANAGER_CLASSES!r}"
        "}) == 4\n"
        "assert 'service.orders.exchange.transport' not in sys.modules\n"
        "assert not any(n.startswith('service.dca') for n in sys.modules)\n"
        "assert not any(n.startswith('service.orders.placement') "
        "for n in sys.modules)\n"
        "print('managers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "managers-first-ok"


def test_exchange_orders_consumers_first_import(tmp_path: Path) -> None:
    """Phase 6a: consumers importing first still resolve one merged module.

    Value: protects=transport and the DCA subclasses from resolving the
    managers from different modules (or stale retired paths) depending
    on import order; fails_when=a manager resolves to a retired module,
    a DCA subclass inherits the wrong owner, or transport constructs a
    different class than ``orders`` exports; why_new=import-order
    dependence is invisible to the static guard; seam=fresh-process
    probe with a real ``Exchange`` construction; no_claim=exchange
    network behavior (no client is attached).
    """
    checks = "\n".join(
        f"assert getattr(orders, {name!r}).__module__ == "
        f"'service.orders.exchange.orders', {name!r}"
        for name in MANAGER_CLASSES
    )
    # Each DCA subclass's single base must be the matching class
    # from the merged module.
    inheritance = (
        "from service.orders.exchange import orders\n"
        "from service.dca.sell_execution import DcaSellManager\n"
        "from service.dca.limit_orders import DcaLimitOrderManager\n"
        "from service.dca.limit_fills import DcaLimitSellManager\n"
        "assert DcaSellManager.__bases__ == (orders.ExchangeSellManager,)\n"
        "assert DcaLimitOrderManager.__bases__ == (\n"
        "    orders.ExchangeLimitOrderManager,\n"
        ")\n"
        "assert DcaLimitSellManager.__bases__ == (\n"
        "    orders.ExchangeLimitSellManager,\n"
        ")\n"
    )
    stdout = _run_probe(
        "from service.orders.exchange.transport import Exchange\n"
        "from service.orders.exchange import orders\n"
        f"{checks}\n"
        f"{inheritance}\n"
        "exchange = Exchange()\n"
        "assert type(exchange._buy_manager) is orders.ExchangeBuyManager\n"
        "assert type(exchange._sell_manager) is orders.ExchangeSellManager\n"
        "assert type(exchange._limit_sell_manager) is "
        "orders.ExchangeLimitSellManager\n"
        "print('consumers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "consumers-first-ok"


LIFECYCLE_NAMES = [
    "LifecycleMutationCoordinator",
    "LifecycleRoute",
    "LifecycleRoutingDecision",
    "LifecycleSnapshotIdentity",
    "build_config_revision",
    "has_pending_accumulation_work",
    "lifecycle_mutation_coordinator",
    "load_lifecycle_route",
    "snapshots_match",
]


def test_contracts_lifecycle_first_import(tmp_path: Path) -> None:
    """Phase 6b: importing the merged lifecycle must not load mode engines.

    Value: protects=``service.orders.contracts.lifecycle`` from growing a
    module-level import of a mode engine that would create a cycle;
    fails_when=importing the lifecycle loads dca/accumulation or any
    exported name resolves to a retired module; why_new=the three
    lifecycle modules were separate import targets, so a merged module
    needs its own isolation probe; seam=fresh-process probe;
    no_claim=runtime wiring beyond module identity.
    """
    checks = "\n".join(
        f"assert getattr(lifecycle, {name!r}).__module__ == "
        f"'service.orders.contracts.lifecycle', {name!r}"
        for name in LIFECYCLE_NAMES
        if name != "lifecycle_mutation_coordinator"
    )
    stdout = _run_probe(
        "import sys\n"
        "from service.orders.contracts import lifecycle\n"
        f"{checks}\n"
        "assert type(lifecycle.lifecycle_mutation_coordinator) is "
        "lifecycle.LifecycleMutationCoordinator\n"
        "from service.orders.maintenance import trading_maintenance_barrier\n"
        "assert lifecycle.lifecycle_mutation_coordinator._barrier is "
        "trading_maintenance_barrier\n"
        "assert not any(n.startswith('service.dca') for n in sys.modules)\n"
        "assert not any(n.startswith('service.accumulation') "
        "for n in sys.modules)\n"
        "print('lifecycle-first-ok')\n",
        tmp_path,
    )
    assert stdout == "lifecycle-first-ok"


def test_contracts_lifecycle_consumers_first_import(tmp_path: Path) -> None:
    """Phase 6b: consumers importing first still share one coordinator.

    Value: protects=DCA, admission, placement and accumulation consumers
    from resolving lifecycle symbols (or a second coordinator) from
    different modules depending on import order; fails_when=a consumer
    binds a retired module or a distinct coordinator instance; seam=
    fresh-process probe; no_claim=exchange or database behavior.
    """
    stdout = _run_probe(
        "from service.dca import engine as dca_engine\n"
        "from service.dca import order_lifecycle as dca_order_lifecycle\n"
        "from service.orders.contracts import order_routing\n"
        "from service.orders.admission import trading_controls\n"
        "from service.orders.placement import repair\n"
        "from service.accumulation import config as accumulation_config\n"
        "from service.orders.contracts import lifecycle\n"
        "assert dca_engine.load_lifecycle_route is "
        "lifecycle.load_lifecycle_route\n"
        "assert dca_engine.LifecycleSnapshotIdentity is "
        "lifecycle.LifecycleSnapshotIdentity\n"
        "assert dca_order_lifecycle.lifecycle_mutation_coordinator is "
        "lifecycle.lifecycle_mutation_coordinator\n"
        "assert dca_order_lifecycle.snapshots_match is "
        "lifecycle.snapshots_match\n"
        "assert order_routing.load_lifecycle_route is "
        "lifecycle.load_lifecycle_route\n"
        "assert trading_controls.lifecycle_mutation_coordinator is "
        "lifecycle.lifecycle_mutation_coordinator\n"
        "assert repair.lifecycle_mutation_coordinator is "
        "lifecycle.lifecycle_mutation_coordinator\n"
        "assert accumulation_config.has_pending_accumulation_work is "
        "lifecycle.has_pending_accumulation_work\n"
        "print('lifecycle-consumers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "lifecycle-consumers-first-ok"


FLOW_NAMES = [
    "ManualBuyAddRequest",
    "UnsellableRemainderContext",
    "UnsellableStatusSnapshot",
    "build_buy_monitor_payload",
    "build_buy_trade_payload",
    "build_closed_trade_payloads",
    "build_final_sell_executions",
    "build_manual_buy_open_trade_payload",
    "build_manual_buy_order_intent",
    "build_manual_buy_trade_payload",
    "build_manual_sell_order_intent",
    "build_unsellable_remainder_context",
    "build_unsellable_status_snapshot",
    "calculate_trade_duration",
    "parse_manual_buy_add_request",
    "parse_positive_float",
]


def test_contracts_flow_first_import(tmp_path: Path) -> None:
    """Phase 6c: importing the merged flow must not load mode engines.

    Value: protects=``service.orders.contracts.flow`` from growing a
    module-level import of a mode engine (or admission/placement) that
    would create a cycle; fails_when=importing flow loads dca/accumulation
    or any exported name resolves to a retired module; why_new=the four
    flow modules were separate import targets, so a merged module needs
    its own isolation probe; seam=fresh-process probe; no_claim=runtime
    wiring beyond module identity.
    """
    checks = "\n".join(
        f"assert getattr(flow, {name!r}).__module__ == "
        f"'service.orders.contracts.flow', {name!r}"
        for name in FLOW_NAMES
    )
    stdout = _run_probe(
        "import sys\n"
        "from service.orders.contracts import flow\n"
        "from service.orders.contracts import symbols\n"
        "assert flow.normalize_order_symbol is symbols.normalize_order_symbol\n"
        f"{checks}\n"
        "assert 'service.orders.contracts.persistence' not in sys.modules\n"
        "assert 'service.orders.exchange.evidence_types' in sys.modules\n"
        "assert not any(n.startswith('service.dca') for n in sys.modules)\n"
        "assert not any(n.startswith('service.accumulation') "
        "for n in sys.modules)\n"
        "assert not any(n.startswith('service.orders.admission') "
        "for n in sys.modules)\n"
        "assert not any(n.startswith('service.orders.placement') "
        "for n in sys.modules)\n"
        "print('flow-first-ok')\n",
        tmp_path,
    )
    assert stdout == "flow-first-ok"


def test_evidence_alone_does_not_load_flow(tmp_path: Path) -> None:
    """Phase 6c: evidence types resolve symbols without loading flow.

    Value: protects=the cycle-safe ``symbols`` leaf against evidence
    regrowing a flow import (``flow`` imports evidence types, so the
    reverse edge would cycle); fails_when=importing evidence loads flow
    or lifecycle; why_new=the pre-6c evidence -> order_requests edge
    forced the leaf split, so the isolation needs its own pin; seam=
    fresh-process probe; no_claim=runtime wiring beyond module identity.
    """
    stdout = _run_probe(
        "import sys\n"
        "from service.orders.exchange import evidence_types\n"
        "from service.orders.contracts import symbols\n"
        "assert evidence_types.normalize_order_symbol is "
        "symbols.normalize_order_symbol\n"
        "assert 'service.orders.contracts.flow' not in sys.modules\n"
        "assert 'service.orders.contracts.lifecycle' not in sys.modules\n"
        "print('evidence-alone-ok')\n",
        tmp_path,
    )
    assert stdout == "evidence-alone-ok"


def test_contracts_flow_consumers_first_import(tmp_path: Path) -> None:
    """Phase 6c: consumers importing first still share one flow/symbols.

    Value: protects=DCA, exchange evidence and lifecycle consumers from
    resolving flow symbols (or the symbol normalizer) from different
    modules depending on import order; fails_when=a consumer binds a
    retired module or a distinct normalize_order_symbol; seam=
    fresh-process probe; no_claim=exchange or database behavior.
    """
    stdout = _run_probe(
        "import sys\n"
        "from service.dca import dust as dca_dust\n"
        "from service.dca import finalization as dca_finalization\n"
        "from service.orders.exchange import evidence_types\n"
        "from service.orders.contracts import flow, lifecycle, symbols\n"
        "assert dca_finalization.build_closed_trade_payloads is "
        "flow.build_closed_trade_payloads\n"
        "assert dca_finalization.build_buy_trade_payload is "
        "flow.build_buy_trade_payload\n"
        "assert dca_dust.build_unsellable_status_snapshot is "
        "flow.build_unsellable_status_snapshot\n"
        "assert dca_dust.build_unsellable_remainder_context is "
        "flow.build_unsellable_remainder_context\n"
        "assert evidence_types.normalize_order_symbol is "
        "symbols.normalize_order_symbol\n"
        "assert lifecycle.normalize_order_symbol is "
        "symbols.normalize_order_symbol\n"
        "assert flow.normalize_order_symbol is symbols.normalize_order_symbol\n"
        "from service.orders.contracts import persistence\n"
        "assert 'service.orders.contracts.persistence' in sys.modules\n"
        "assert persistence.persist_buy_trade is "
        "dca_finalization.persist_buy_trade\n"
        "assert persistence.persist_unsellable_remainder is "
        "dca_dust.persist_unsellable_remainder\n"
        "print('flow-consumers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "flow-consumers-first-ok"


PERSISTENCE_RECORD_NAMES = [
    "ClosedTradePayloadBundle",
    "ClosedTradePersistenceRecord",
    "ClosedTradeSummaryRecord",
    "OpenTradeBuyDefaults",
    "OpenTradeCreateRecord",
    "OpenTradeDcaDefaults",
    "OpenTradeLifecycleDefaults",
    "OpenTradeUpdateRecord",
    "TradeExecutionRecord",
    "TradePersistenceRecord",
    "UnsellableTradePersistenceRecord",
]

PERSISTENCE_WRITE_NAMES = [
    "invalidate_analytics_overview_cache",
    "persist_buy_trade",
    "persist_closed_trade",
    "persist_manual_buy_add",
    "persist_partial_sell_execution",
    "persist_tp_limit_arming",
    "persist_tp_limit_cancellation",
    "persist_unsellable_remainder",
]


def test_contracts_persistence_first_import(tmp_path: Path) -> None:
    """Phase 6d: importing the merged persistence must not load flow.

    Value: protects=``service.orders.contracts.persistence`` (records plus
    transactional writes) from growing a module-level flow import that
    would cycle through flow's annotation-only record imports; fails_when=
    importing persistence loads flow or any record/write resolves to a
    retired module; why_new=the two persistence modules were separate
    import targets, so the merged module needs its own isolation probe;
    seam=fresh-process probe; no_claim=runtime wiring beyond module
    identity.
    """
    checks = "\n".join(
        f"assert getattr(persistence, {name!r}).__module__ == "
        f"'service.orders.contracts.persistence', {name!r}"
        for name in PERSISTENCE_RECORD_NAMES + PERSISTENCE_WRITE_NAMES
    )
    stdout = _run_probe(
        "import sys\n"
        "from service.orders.contracts import persistence\n"
        f"{checks}\n"
        "assert 'service.orders.contracts.flow' not in sys.modules\n"
        "assert 'service.orders.exchange.evidence_types' in sys.modules\n"
        "assert not any(n.startswith('service.accumulation') "
        "for n in sys.modules)\n"
        "assert not any(n.startswith('service.orders.admission') "
        "for n in sys.modules)\n"
        "print('persistence-first-ok')\n",
        tmp_path,
    )
    assert stdout == "persistence-first-ok"


def test_contracts_persistence_consumers_first_import(tmp_path: Path) -> None:
    """Phase 6d: consumers importing first still share one persistence.

    Value: protects=controller and DCA consumers from resolving record or
    write symbols from different modules depending on import order;
    fails_when=a consumer binds a retired module or a distinct function;
    seam=fresh-process probe; no_claim=exchange or database behavior.
    """
    stdout = _run_probe(
        "from service.dca import dust as dca_dust\n"
        "from service.dca import finalization as dca_finalization\n"
        "from service.dca import order_lifecycle as dca_order_lifecycle\n"
        "from controller import trades as trades_controller\n"
        "from service.orders.contracts import flow, persistence\n"
        "assert dca_finalization.persist_buy_trade is "
        "persistence.persist_buy_trade\n"
        "assert dca_finalization.persist_closed_trade is "
        "persistence.persist_closed_trade\n"
        "assert dca_finalization.persist_partial_sell_execution is "
        "persistence.persist_partial_sell_execution\n"
        "assert dca_dust.persist_unsellable_remainder is "
        "persistence.persist_unsellable_remainder\n"
        "assert dca_order_lifecycle.persist_tp_limit_arming is "
        "persistence.persist_tp_limit_arming\n"
        "assert dca_order_lifecycle.persist_tp_limit_cancellation is "
        "persistence.persist_tp_limit_cancellation\n"
        "assert dca_order_lifecycle.persist_manual_buy_add is "
        "persistence.persist_manual_buy_add\n"
        "assert trades_controller.invalidate_analytics_overview_cache is "
        "persistence.invalidate_analytics_overview_cache\n"
        "assert flow.build_buy_trade_payload.__annotations__['return'] == "
        "'TradePersistenceRecord'\n"
        "print('persistence-consumers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "persistence-consumers-first-ok"


def test_persistence_logger_is_shared_once(tmp_path: Path) -> None:
    """Phase 6d: persistence and the repair queue share one log handler.

    Value: protects=the retained ``order_persistence`` logger from
    double-attaching its file handler when both the merged persistence
    module and ``analytics/replay`` are imported; fails_when=the two
    modules hold distinct loggers or the file handler appears twice;
    seam=fresh-process probe; no_claim=log contents.
    """
    stdout = _run_probe(
        "import logging\n"
        "from service.orders.contracts import persistence\n"
        "import service.analytics.replay as replay\n"
        "assert persistence.logging is replay.order_persistence_logging\n"
        "assert len(\n"
        "    [\n"
        "        handler\n"
        "        for handler in logging.getLogger('order_persistence').handlers\n"
        "        if isinstance(handler, logging.FileHandler)\n"
        "    ]\n"
        ") == 1\n"
        "print('persistence-logger-once-ok')\n",
        tmp_path,
    )
    assert stdout == "persistence-logger-once-ok"


def test_public_surface_is_curated() -> None:
    """The surface exports the cross-context entry points, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.orders raises AttributeError for names outside
        the curated surface, keeping hasattr() and introspection honest;
        fails_when=__getattr__ returns None, raises a non-AttributeError,
        or defaults unknown names to an import; why_new=the sibling guards
        probe curated resolution and import isolation only, so a broken
        fallback passed green; seam=none (in-process attribute probe);
        no_claim=runtime import isolation (the fresh-process guards pin
        that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.orders.MissingCuratedName
