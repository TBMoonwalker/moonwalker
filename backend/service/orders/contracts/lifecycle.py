"""Coordinate lifecycle mutation, snapshot identity and ownership routing."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

import model
from service.orders.contracts.order_requests import normalize_order_symbol
from service.orders.maintenance import (
    TradingMaintenanceBarrier,
    trading_maintenance_barrier,
)
from service.trading import (
    AccumulationIdentity,
    TradeLifecycleMode,
    parse_lifecycle_mode,
)
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.expressions import Q
from tortoise.transactions import in_transaction


class LifecycleMutationCoordinator:
    """Own maintenance admission and the sole per-symbol mutation lock."""

    def __init__(
        self,
        barrier: TradingMaintenanceBarrier = trading_maintenance_barrier,
    ) -> None:
        self._barrier = barrier
        self._locks: dict[str, asyncio.Lock] = {}
        self._held_symbols: ContextVar[frozenset[str]] = ContextVar(
            "moonwalker_held_lifecycle_symbols",
            default=frozenset(),
        )

    def assert_prelocked(self, symbol: str) -> str:
        """Validate that the current task owns the symbol mutation boundary."""
        normalized = normalize_order_symbol(symbol)
        if normalized not in self._held_symbols.get():
            raise RuntimeError(
                f"Lifecycle mutation for {normalized} requires the coordinator lock."
            )
        return normalized

    def _lock_for(self, symbol: str) -> asyncio.Lock:
        """Return the process-wide lock owned by this coordinator."""
        lock = self._locks.get(symbol)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[symbol] = lock
        return lock

    @asynccontextmanager
    async def prelocked(self, symbol: str) -> AsyncIterator[None]:
        """Expose an explicit no-reacquire boundary for internal operations."""
        self.assert_prelocked(symbol)
        yield

    @asynccontextmanager
    async def mutation(self, symbol: str) -> AsyncIterator[bool]:
        """Admit and serialize one symbol mutation without allowing re-entry."""
        normalized = normalize_order_symbol(symbol)
        held_symbols = self._held_symbols.get()
        if normalized in held_symbols:
            raise RuntimeError(
                f"Nested public lifecycle mutation for {normalized} is not allowed."
            )

        async with self._barrier.operation() as admitted:
            if not admitted:
                yield False
                return

            async with self._lock_for(normalized):
                token = self._held_symbols.set(held_symbols | {normalized})
                try:
                    yield True
                finally:
                    self._held_symbols.reset(token)


lifecycle_mutation_coordinator = LifecycleMutationCoordinator()


def _stable_revision(value: Any) -> str:
    """Return an opaque deterministic revision for JSON-compatible state."""
    serialized = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def build_config_revision(config: dict[str, Any]) -> str:
    """Return an opaque revision for one immutable runtime config snapshot."""
    return _stable_revision(config)


@dataclass(frozen=True)
class LifecycleSnapshotIdentity:
    """State that must still match before an evaluated action may execute."""

    symbol: str
    deal_id: str | None
    execution_count: int
    config_revision: str
    automation_paused: bool
    exposure_state: str | None
    tp_limit_order_id: str | None
    dca_policy_revision: str
    lifecycle_mode: str = TradeLifecycleMode.CLASSIC_DCA.value
    accumulation_identity: AccumulationIdentity | None = None

    @classmethod
    def from_trade(
        cls,
        trade: dict[str, Any],
        config: dict[str, Any],
    ) -> "LifecycleSnapshotIdentity":
        """Capture lifecycle identity from an aggregated trade and config."""
        policy_state = {
            "mode": trade.get("dca_sizing_mode"),
            "policy": trade.get("dca_policy_json"),
            "reference_price": trade.get("dca_reference_price"),
            "reference_atr_percent": trade.get("dca_reference_atr_percent"),
            "next_trigger_price": trade.get("dca_next_trigger_price"),
        }
        execution_count = int(
            trade.get("execution_count")
            or (1 + int(trade.get("safetyorders_count") or 0))
        )
        return cls(
            symbol=normalize_order_symbol(str(trade.get("symbol") or "")),
            deal_id=_optional_string(trade.get("deal_id")),
            execution_count=execution_count,
            config_revision=build_config_revision(config),
            automation_paused=bool(trade.get("automation_paused", False)),
            exposure_state=_optional_string(trade.get("exposure_state")),
            tp_limit_order_id=_optional_string(trade.get("tp_limit_order_id")),
            dca_policy_revision=_stable_revision(policy_state),
            lifecycle_mode=parse_lifecycle_mode(trade.get("lifecycle_mode")).value,
            accumulation_identity=_accumulation_identity(trade),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible representation for request boundaries."""
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "LifecycleSnapshotIdentity":
        """Restore a normalized identity received at a service boundary."""
        return cls(
            symbol=normalize_order_symbol(str(payload.get("symbol") or "")),
            deal_id=_optional_string(payload.get("deal_id")),
            execution_count=int(payload.get("execution_count") or 0),
            config_revision=str(payload.get("config_revision") or ""),
            automation_paused=bool(payload.get("automation_paused", False)),
            exposure_state=_optional_string(payload.get("exposure_state")),
            tp_limit_order_id=_optional_string(payload.get("tp_limit_order_id")),
            dca_policy_revision=str(payload.get("dca_policy_revision") or ""),
            lifecycle_mode=parse_lifecycle_mode(payload.get("lifecycle_mode")).value,
            accumulation_identity=_accumulation_identity(payload),
        )


def _accumulation_identity(payload: dict[str, Any]) -> AccumulationIdentity | None:
    """Require complete accumulation identity while accepting old DCA snapshots."""
    mode = parse_lifecycle_mode(payload.get("lifecycle_mode"))
    identity = payload.get("accumulation_identity")
    if mode == TradeLifecycleMode.ACCUMULATION:
        return AccumulationIdentity.from_dict(identity)
    if identity is not None:
        raise ValueError("Accumulation identity requires accumulation lifecycle mode.")
    return None


def _optional_string(value: Any) -> str | None:
    """Normalize an optional identity component."""
    normalized = str(value or "").strip()
    return normalized or None


def snapshots_match(
    expected: LifecycleSnapshotIdentity,
    current_trade: dict[str, Any] | None,
    config: dict[str, Any],
) -> bool:
    """Return whether a locked reload still matches the evaluated identity."""
    if current_trade is None:
        return False
    return expected == LifecycleSnapshotIdentity.from_trade(current_trade, config)


class LifecycleRoute(StrEnum):
    """Mutually exclusive destinations for persisted lifecycle ownership."""

    CLASSIC_DCA = "classic_dca"
    ACCUMULATION = "accumulation"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class LifecycleRoutingDecision:
    """Compact authoritative route; no lifetime execution history is loaded."""

    route: LifecycleRoute
    reason: str


async def has_pending_accumulation_work(
    *,
    activation_id: UUID | None = None,
    connection: BaseDBAsyncClient | None = None,
) -> bool:
    """Keep queued commands and unresolved opportunities with their owner.

    The mode-change boundary also checks all placement intents. During symbol
    routing only linked accumulation placements count: a new DCA intent must
    not be mistaken for old accumulation work during reconciliation.
    """
    commands = model.AccumulationLifecycleOperation.filter(status="pending")
    opportunities = model.AccumulationOpportunity.filter(unresolved_slot__isnull=False)
    if activation_id is not None:
        commands = commands.filter(activation_id=activation_id)
        opportunities = opportunities.filter(activation_id=activation_id)
    if (
        await commands.using_db(connection).exists()
        or await opportunities.using_db(connection).exists()
    ):
        return True
    if activation_id is None:
        return False  # The mode-change boundary already checks every placement.
    return (
        await model.PlacementIntent.filter(
            Q(accumulation_attempt__opportunity__activation_id=activation_id)
            | Q(accumulation_lifecycle_operation__activation_id=activation_id)
        )
        .exclude(state__in=("completed", "rejected"))
        .using_db(connection)
        .exists()
    )


async def load_lifecycle_route(
    symbol: str, *, connection: BaseDBAsyncClient | None = None
) -> LifecycleRoutingDecision:
    """Read both ownership records coherently, propagating database failures.

    A stopped, empty, settled activation releases ownership only after an
    explicitly persisted switch to Dynamic DCA. Its history remains intact.
    Unknown modes and inconsistent ownership never default to DCA.
    Mutation callers must additionally hold the symbol lifecycle lock.
    Supply the caller's transaction when admission and persistence are atomic.
    """
    symbol = normalize_order_symbol(symbol)
    transaction = in_transaction() if connection is None else nullcontext(connection)
    async with transaction as connection:
        holding = (
            await model.OpenTrades.filter(symbol=symbol)
            .using_db(connection)
            .first()
            .values("id", "lifecycle_mode")
        )
        activation = (
            await model.AccumulationActivation.filter(symbol=symbol)
            .using_db(connection)
            .first()
            .values("id", "holding_id", "state")
        )
        released = False
        if (
            activation is not None
            and activation["state"] == "stopped"
            and activation["holding_id"] is None
            and (holding is None or holding["lifecycle_mode"] in (None, "classic_dca"))
        ):
            # Read the committed mode in the same snapshot as ownership. A
            # missing row or a stale caller payload cannot authorize a handoff.
            selected_mode = (
                await model.AppConfig.filter(key="trade_mode", value_type="str")
                .using_db(connection)
                .first()
                .values("value")
            )
            released = (
                selected_mode is not None
                and selected_mode["value"] == "dynamic_dca"
                and not await has_pending_accumulation_work(
                    activation_id=activation["id"], connection=connection
                )
            )
    try:
        mode = parse_lifecycle_mode(holding["lifecycle_mode"] if holding else None)
    except ValueError:
        return LifecycleRoutingDecision(
            LifecycleRoute.BLOCKED, "unknown_lifecycle_mode"
        )
    if released:
        return LifecycleRoutingDecision(
            LifecycleRoute.CLASSIC_DCA, "settled_accumulation_handoff"
        )
    if activation is not None:
        if holding is not None and (
            mode != TradeLifecycleMode.ACCUMULATION
            or activation["holding_id"] != holding["id"]
        ):
            return LifecycleRoutingDecision(
                LifecycleRoute.BLOCKED, "lifecycle_conflict"
            )
        if holding is None and activation["holding_id"] is not None:
            return LifecycleRoutingDecision(
                LifecycleRoute.BLOCKED, "lifecycle_conflict"
            )
        return LifecycleRoutingDecision(
            LifecycleRoute.ACCUMULATION, "accumulation_owned"
        )
    if mode == TradeLifecycleMode.ACCUMULATION:
        return LifecycleRoutingDecision(
            LifecycleRoute.BLOCKED, "accumulation_activation_missing"
        )
    return LifecycleRoutingDecision(LifecycleRoute.CLASSIC_DCA, "classic_dca")
