"""Durable accumulation command handling, independent of exchange execution.

Entry adapters and the exchange/accounting worker are intentionally separate.
This service never places orders or assumes that cancellation succeeded.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import uuid4

import model
from service.accumulation.commands import (
    CLOSE_ACTIONS,
    ENTRY_ACTIONS,
    RETIRABLE_ACTIONS,
    SALE_ACTIONS,
    AccumulationAction,
    AccumulationCommand,
    AccumulationCommandResult,
    validate_operation_id,
)
from service.accumulation.contracts import (
    OFF_EXCHANGE_CUSTODY_ACTIVE,
    AccumulationLifecycle,
    AccumulationStateError,
    canonical_decimal,
    encode_observations,
)
from service.accumulation.custody_notifications import (
    build_custody_payload,
    notify_accumulation_custody,
)
from service.accumulation.imports import AccumulationImport
from service.accumulation.inventory_evidence import inventory_restore_required
from service.accumulation.state import (
    AccumulationConflictError,
    _load_context,
    load_accumulation_context,
)
from service.capital_budget import CapitalBudgetService
from service.database import run_sqlite_write_with_retry
from service.lifecycle_mutation import lifecycle_mutation_coordinator
from service.order_requests import normalize_order_symbol
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.transactions import in_transaction

_REBASE_ACTIONS = frozenset(
    {"activate", "retry_entry", "resume", "reactivate", "switch_strategy"}
)
_IDLE_STATES = frozenset({"enabled", "paused", "blocked"})


@dataclass(frozen=True)
class AccumulationValidationRequest:
    """Server-owned state a readiness adapter must validate against current inputs."""

    activation_id: str
    symbol: str
    account_scope: str
    target_version_id: int
    revision: int
    consumption_revision: int
    prior_baseline_close_ms: int | None
    imported_inventory: AccumulationImport | None = None
    initial_asap: bool = False


@dataclass(frozen=True)
class AccumulationReadiness:
    """Validated account, compatible strategy and completed-candle warmup result.

    Supplied by a trusted server adapter, never decoded from a dashboard payload.
    No default adapter exists until strategy and ownership validation are wired.
    """

    account_scope: str
    strategy_version_id: int
    baseline_close_ms: int
    observations: dict[str, Any] | None
    # Trusted adapter callback: database/config checks only, never network I/O.
    validate_commit: Callable[[], Awaitable[None]] | None = None


ReadinessValidator = Callable[
    [AccumulationValidationRequest], Awaitable[AccumulationReadiness]
]


def _validate_scope(account_scope: str) -> None:
    if (
        not isinstance(account_scope, str)
        or not account_scope.strip()
        or len(account_scope) > 128
    ):
        raise AccumulationStateError("A bounded account scope is required.")


async def _has_unsettled_execution(
    activation: model.AccumulationActivation, connection: BaseDBAsyncClient
) -> bool:
    # Quarantined and unknown states are NOT proof of terminal zero exposure.
    if (
        await model.PlacementIntent.filter(symbol=activation.symbol)
        .exclude(state__in=("completed", "rejected"))
        .using_db(connection)
        .exists()
    ):
        return True
    if (
        await model.AccumulationOpportunity.filter(unresolved_slot=activation.id)
        .using_db(connection)
        .exists()
    ):
        return True
    return (
        await model.OpenTrades.filter(symbol=activation.symbol)
        .exclude(tp_limit_order_id__isnull=True)
        .exclude(tp_limit_order_id="")
        .using_db(connection)
        .exists()
    )


async def _require_settled(
    activation: model.AccumulationActivation, connection: BaseDBAsyncClient
) -> None:
    if await _has_unsettled_execution(activation, connection):
        raise AccumulationConflictError("Existing orders require reconciliation first.")


async def _require_sale_checkpoint(
    operation: model.AccumulationLifecycleOperation,
    activation: model.AccumulationActivation,
    connection: BaseDBAsyncClient,
) -> None:
    """Require complete accounting proof for the command's own terminal sale."""
    if (
        operation.status == "cancelled"
        and operation.reason == "restore_intent_retired"
        and operation.placement_id is None
        and operation.action in CLOSE_ACTIONS
    ):
        # The explicit retirement transaction verified no unresolved execution.
        # Placement creation and command attachment share one transaction, so
        # this command never authorized an exchange submission.
        return
    placement = await model.PlacementIntent.get_or_none(
        id=operation.placement_id
    ).using_db(connection)
    if (
        placement is None
        or placement.state != "completed"
        or placement.action != "sell"
        or placement.side != "sell"
        or placement.symbol != activation.symbol
    ):
        raise AccumulationConflictError("Confirmed manual-sale accounting is required.")
    checkpoint = await model.AccumulationFillCheckpoint.get_or_none(
        placement=placement
    ).using_db(connection)
    if (
        checkpoint is None
        or checkpoint.activation_id != activation.id
        or not checkpoint.terminal
        or not checkpoint.fees_complete
    ):
        raise AccumulationConflictError(
            "Complete manual-sale accounting checkpoint is required."
        )
    try:
        request = json.loads(placement.request_json)
    except (TypeError, ValueError) as exc:
        raise AccumulationStateError("Corrupt sale intent context.") from exc
    if (
        not isinstance(request, dict)
        or request.get("accumulation_operation_id") != operation.operation_id
        or request.get("accumulation_action") != operation.action
    ):
        raise AccumulationConflictError(
            "Placement does not authorize this manual sale."
        )


async def _custody_latched(
    activation: model.AccumulationActivation, connection: BaseDBAsyncClient
) -> bool:
    """Whether the custody latch blocks this activation's exits right now.

    The latch keys off the persisted threshold, never the presentation state;
    a missing row (detection disabled, dry run, capability-less venue) never
    blocks.
    """
    custody = await model.AccumulationCustody.get_or_none(
        activation_id=activation.id
    ).using_db(connection)
    if custody is None:
        return False
    return Decimal(custody.off_exchange_base) > Decimal(custody.dust_tolerance)


def _custody_ledger(row: model.AccumulationCustody) -> list[dict[str, Any]]:
    """Parse the append-only ledger; corrupt evidence is dropped, never guessed.

    Mirrors the detector's parser so command-side reconciliation stays import
    cycle free (custody.py imports the exchange adapter, which imports here).
    """
    try:
        value = json.loads(row.ledger_json or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [
        entry for entry in value if isinstance(entry, dict) and "movement_id" in entry
    ]


def _custody_totals(entries: list[dict[str, Any]]) -> tuple[Decimal, Decimal]:
    """(off-exchange total, fee total) exactly as the detector recomputes them."""
    total = Decimal(0)
    fee_total = Decimal(0)
    for entry in entries:
        if not entry.get("counted") or entry.get("internal"):
            continue
        fee_total += Decimal(entry.get("fee", "0"))
        if not entry.get("cleared"):
            amount = Decimal(entry["amount"])
            total += amount if entry["direction"] == "out" else -amount
    return total, fee_total


def _custody_presentation_state(total: Decimal, tolerance: str) -> str:
    """Threshold-only presentation state; the detector refines it next poll."""
    if total > Decimal(tolerance):
        return "active"
    if total > 0:
        return "dust_pending"
    return "none"


async def _apply_custody_command(
    command: AccumulationCommand,
    activation: model.AccumulationActivation,
    connection: Any,
) -> tuple[str, str | None]:
    """Operator commits over the custody ledger: reconcile or re-tolerance.

    The latch always keys off the persisted threshold, so both commands take
    effect immediately without a detector poll. Only the persisted ledger is
    mutated; no exchange call is made and no sale is authorized.
    """
    custody = await model.AccumulationCustody.get_or_none(
        activation_id=activation.id
    ).using_db(connection)
    if custody is None:
        raise AccumulationConflictError(
            "Custody detection has not initialized for this activation."
        )
    base = activation.symbol.split("/")[0]
    if command.action == AccumulationAction.SET_CUSTODY_TOLERANCE:
        assert command.dust_tolerance is not None
        custody.dust_tolerance = command.dust_tolerance
        custody.dust_tolerance_source = "operator"
        total, fee_total = _custody_totals(_custody_ledger(custody))
        custody.off_exchange_base = canonical_decimal(str(max(total, Decimal(0))))
        custody.custody_fee_base = canonical_decimal(str(fee_total))
        custody.state = _custody_presentation_state(total, custody.dust_tolerance)
        await custody.save(using_db=connection)
        return "applied", "custody_tolerance_updated"

    assert command.action == AccumulationAction.RECONCILE_CUSTODY
    assert command.off_exchange_base is not None
    declared = Decimal(command.off_exchange_base)
    entries = _custody_ledger(custody)
    total, fee_total = _custody_totals(entries)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    delta = declared - total
    if delta != 0:
        # A reconciliation is operator authority: it counts immediately, never
        # reverses through the venue window, and survives the poll cadence.
        entries.append(
            {
                "movement_id": f"reconciliation-{command.operation_id}",
                "txid": None,
                "direction": "out" if delta > 0 else "in",
                "amount": canonical_decimal(str(abs(delta))),
                "fee": "0",
                "internal": False,
                "first_seen_ms": now_ms,
                "observed_ms": now_ms,
                "status": "final",
                "final_since_ms": now_ms,
                "counted": True,
                "counted_ms": now_ms,
                "reconciliation": True,
            }
        )
    custody.ledger_json = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    custody.off_exchange_base = command.off_exchange_base
    custody.custody_fee_base = canonical_decimal(str(fee_total))
    custody.state = _custody_presentation_state(declared, custody.dust_tolerance)
    # The declaration is the operator's reconciliation of the last mismatch;
    # the next 15-minute cross-check re-detects any real one.
    custody.last_cross_check = "none"
    custody.last_cross_check_ms = 0
    await custody.save(using_db=connection)
    payload = build_custody_payload(
        "reconciled",
        symbol=activation.symbol,
        base=base,
        message=(
            f"custody reconciled: {command.off_exchange_base} {base} "
            f"off-exchange declared for {activation.symbol}."
        ),
        off_exchange_base=command.off_exchange_base,
    )
    await notify_accumulation_custody(payload, await _custody_config())
    return "applied", "custody_reconciled"


async def _custody_config() -> dict[str, Any]:
    """Config snapshot for the reconciliation notification; never blocks it."""
    try:
        from service.config import Config

        return (await Config.instance()).snapshot()
    except Exception:  # noqa: BLE001 - notification config is best effort.
        return {}


class AccumulationLifecycleService:
    """Serialize and journal operator intent before future execution admission."""

    def __init__(self, validator: ReadinessValidator | None = None) -> None:
        self._validator = validator

    async def rebase_enabled(self, activation_id: str, *, account_scope: str) -> None:
        """Rebuild observations after downtime without enabling or buying anything."""
        context = await load_accumulation_context(activation_id, account_scope)
        activation = await model.AccumulationActivation.get(id=activation_id)
        symbol = activation.symbol
        expected = context.identity
        if (
            expected.state != "enabled"
            or expected.explicitly_paused
            or self._validator is None
        ):
            raise AccumulationConflictError("Only an enabled activation can rebase.")
        request = AccumulationValidationRequest(
            activation_id,
            symbol,
            account_scope,
            expected.strategy_version_id,
            expected.revision,
            expected.consumption_revision,
            expected.baseline_close_ms,
        )
        ready = await self._validator(request)
        if (
            ready.account_scope != account_scope
            or ready.strategy_version_id != expected.strategy_version_id
            or type(ready.baseline_close_ms) is not int
            or ready.baseline_close_ms
            < (context.last_processed_close_ms or expected.baseline_close_ms)
        ):
            raise AccumulationStateError("Rebase identity or baseline changed.")
        observations = encode_observations(ready.observations)

        async def persist() -> None:
            async with in_transaction() as connection:
                current = await _load_context(activation_id, account_scope, connection)
                if current.identity != expected:
                    raise AccumulationConflictError(
                        "Lifecycle changed during runtime rebase."
                    )
                activation = await model.AccumulationActivation.get(
                    id=activation_id
                ).using_db(connection)
                await _require_settled(activation, connection)
                if (
                    await model.AccumulationLifecycleOperation.filter(
                        activation=activation, status="pending"
                    )
                    .using_db(connection)
                    .exists()
                ):
                    raise AccumulationConflictError(
                        "Operator work must settle before rebase."
                    )
                activation.baseline_close_ms = ready.baseline_close_ms
                activation.observation_epoch += 1
                activation.observations_initialized = True
                activation.revision += 1
                await activation.save(using_db=connection)
                await model.AccumulationStrategyState.create(
                    using_db=connection,
                    activation=activation,
                    strategy_version_id=ready.strategy_version_id,
                    observation_epoch=activation.observation_epoch,
                    value_json=observations,
                    last_processed_close_ms=ready.baseline_close_ms,
                    revision=activation.revision,
                )

        async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
            if not admitted:
                raise AccumulationConflictError("Maintenance is active.")
            await run_sqlite_write_with_retry(
                persist, "rebasing accumulation after downtime"
            )

    async def stage_activation(
        self,
        *,
        symbol: str,
        account_scope: str,
        strategy_version_id: int,
        source: str,
        operation_id: str,
        imported_inventory: AccumulationImport | None = None,
    ) -> AccumulationCommandResult:
        """Stage an ASAP/CSV binding; no inventory or executable holding is invented."""
        symbol = normalize_order_symbol(symbol)
        _validate_scope(account_scope)
        validate_operation_id(operation_id)
        if source not in {"asap", "csv"}:
            raise AccumulationStateError("Accumulation requires ASAP or CSV entry.")
        if (source == "csv") != (imported_inventory is not None):
            raise AccumulationStateError(
                "CSV activation requires its inventory declaration."
            )
        if imported_inventory is not None:
            imported_inventory = AccumulationImport.from_dict(
                imported_inventory.to_dict()
            )
            if imported_inventory.symbol != symbol:
                raise AccumulationStateError("CSV inventory belongs to another symbol.")
        if type(strategy_version_id) is not int or strategy_version_id < 1:
            raise AccumulationStateError("An exact strategy version is required.")
        request_json = json.dumps(
            {
                "symbol": symbol,
                "account_scope": account_scope,
                "strategy_version_id": strategy_version_id,
                "source": source,
                "action": "activate",
                "operation_id": operation_id,
                **(
                    {"imported_inventory": imported_inventory.to_dict()}
                    if imported_inventory
                    else {}
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )

        async def persist() -> AccumulationCommandResult:
            async with in_transaction() as connection:
                prior = await self._retry(operation_id, request_json, connection)
                if prior is not None:
                    return prior
                if (
                    await model.AccumulationActivation.filter(symbol=symbol)
                    .using_db(connection)
                    .exists()
                ):
                    raise AccumulationConflictError(
                        "Symbol already has an activation; use explicit lifecycle actions."
                    )
                if (
                    await model.OpenTrades.filter(symbol=symbol)
                    .using_db(connection)
                    .exists()
                ):
                    raise AccumulationConflictError(
                        "Existing holdings cannot be converted to accumulation."
                    )
                if (
                    await model.Trades.filter(symbol=symbol)
                    .using_db(connection)
                    .exists()
                ):
                    raise AccumulationConflictError(
                        "Existing trade ledger requires reconciliation before entry."
                    )
                version = await model.StrategyVersion.get_or_none(
                    id=strategy_version_id
                ).using_db(connection)
                if version is None:
                    raise AccumulationStateError(
                        "Pinned strategy version does not exist."
                    )
                activation = await model.AccumulationActivation.create(
                    using_db=connection,
                    symbol=symbol,
                    account_scope=account_scope,
                    strategy_version_id=version.id,
                    state="validating",
                    explicitly_paused=True,
                    reason="validation_required",
                    revision=1,
                )
                await model.AccumulationReturnTotals.create(
                    activation=activation, using_db=connection
                )
                await _require_settled(activation, connection)
                operation = await model.AccumulationLifecycleOperation.create(
                    using_db=connection,
                    operation_id=operation_id,
                    activation=activation,
                    action="activate",
                    request_json=request_json,
                    previous_state="validating",
                    previous_paused=False,
                    result_state="validating",
                    result_revision=1,
                    target_version_id=version.id,
                    reason="validation_required",
                )
                return AccumulationCommandResult.from_operation(operation)

        return await self._mutate(symbol, persist)

    async def submit(
        self, payload: dict[str, Any], *, account_scope: str
    ) -> AccumulationCommandResult:
        """Persist an idempotent revision-checked command, without exchange effects."""
        command = AccumulationCommand.from_dict(payload)
        if command.action == AccumulationAction.ARCHIVE_DUST:
            raise AccumulationStateError(
                "Dust archival requires fresh exchange evidence."
            )
        _validate_scope(account_scope)
        request_json = command.request_json(account_scope)

        async def persist() -> AccumulationCommandResult:
            async with in_transaction() as connection:
                prior = await self._retry(
                    command.operation_id, request_json, connection
                )
                if prior is not None:
                    return prior
                activation = await model.AccumulationActivation.get_or_none(
                    symbol=command.symbol
                ).using_db(connection)
                if activation is None or activation.account_scope != account_scope:
                    raise AccumulationStateError(
                        "Activation is missing or account scope changed."
                    )
                AccumulationLifecycle(activation.state)
                if activation.revision != command.expected_revision:
                    raise AccumulationConflictError(
                        "Stale lifecycle revision; refresh before retrying."
                    )
                if (
                    await model.AccumulationLifecycleOperation.filter(
                        activation=activation,
                        status="quarantined",
                        action__in=RETIRABLE_ACTIONS,
                    )
                    .using_db(connection)
                    .exists()
                ):
                    raise AccumulationConflictError(
                        "Retire or reconcile interrupted restore commands first."
                    )
                pending = await model.AccumulationLifecycleOperation.filter(
                    activation=activation,
                    status__in=(
                        ["pending", "reconciled"]
                        if command.action == AccumulationAction.RETRY_CLOSE
                        else ["pending"]
                    ),
                ).using_db(connection)
                if command.action == AccumulationAction.RETRY_CLOSE:
                    retired = await model.AccumulationLifecycleOperation.get_or_none(
                        activation=activation,
                        operation_id=command.previous_operation_id,
                        status="cancelled",
                        action__in=CLOSE_ACTIONS,
                        reason="restore_intent_retired",
                        placement_id__isnull=True,
                        result_revision=activation.revision,
                    ).using_db(connection)
                    if retired is not None:
                        pending.append(retired)
                if command.action == AccumulationAction.RETRY_CLOSE:
                    if (
                        activation.state != "closing"
                        or len(pending) != 1
                        or pending[0].operation_id != command.previous_operation_id
                        or pending[0].action not in CLOSE_ACTIONS
                        or pending[0].result_revision != activation.revision
                    ):
                        raise AccumulationConflictError(
                            "Retry close must reference the current pending close."
                        )
                    await _require_settled(activation, connection)
                    await _require_sale_checkpoint(pending[0], activation, connection)
                    pending[0].status = "continued"
                    pending[0].reason = "explicit_close_retry"
                    await pending[0].save(using_db=connection)
                elif pending:
                    if command.action != AccumulationAction.PAUSE or any(
                        row.action not in _REBASE_ACTIONS | ENTRY_ACTIONS
                        or row.placement_id is not None
                        for row in pending
                    ):
                        raise AccumulationConflictError(
                            "A lifecycle operation is already pending."
                        )
                    for row in pending:
                        row.status = "cancelled"
                        row.reason = "superseded_by_pause"
                        await row.save(using_db=connection)
                previous_state, previous_paused = (
                    activation.state,
                    activation.explicitly_paused,
                )
                status, reason = await self._apply_command(
                    command, activation, connection
                )
                activation.revision += 1
                activation.reason = reason
                await activation.save(using_db=connection)
                operation = await model.AccumulationLifecycleOperation.create(
                    using_db=connection,
                    operation_id=command.operation_id,
                    activation=activation,
                    action=command.action.value,
                    request_json=request_json,
                    status=status,
                    previous_state=previous_state,
                    previous_paused=previous_paused,
                    result_state=activation.state,
                    result_revision=activation.revision,
                    target_version_id=command.target_version_id,
                    requested_quantity=command.quantity,
                    reason=reason,
                )
                return AccumulationCommandResult.from_operation(operation)

        return await self._mutate(command.symbol, persist)

    async def _apply_command(
        self,
        command: AccumulationCommand,
        activation: model.AccumulationActivation,
        connection: BaseDBAsyncClient,
    ) -> tuple[str, str | None]:
        action = command.action
        if action == AccumulationAction.REACTIVATE and (
            await model.AppConfig.filter(
                key="trade_mode", value="dynamic_dca", value_type="str"
            )
            .using_db(connection)
            .exists()
        ):
            # This runs inside the lifecycle transaction and maintenance/symbol
            # boundary: an old dashboard cannot reclaim a handed-off DCA symbol.
            raise AccumulationConflictError(
                "Select Accumulation mode before reactivating this registration."
            )
        if (
            action
            in {
                AccumulationAction.RESUME,
                AccumulationAction.REACTIVATE,
                AccumulationAction.SWITCH_STRATEGY,
            }
            and not activation.observations_initialized
        ):
            # A paused/abandoned declaration is not an empty, adopted holding.
            # Entry commands preserve its inventory and exact strategy binding.
            raise AccumulationConflictError(
                "Unvalidated entry requires explicit staged-entry controls."
            )
        if action == AccumulationAction.PAUSE:
            if activation.state in {"closing", "selling_partial", "stopped"}:
                raise AccumulationConflictError("This lifecycle cannot be paused.")
            activation.state, activation.explicitly_paused = "paused", True
            if await _has_unsettled_execution(activation, connection):
                return "pending", "cancellation_and_reconciliation_required"
            return "applied", None
        if action == AccumulationAction.REACTIVATE:
            if activation.state != "stopped" or activation.holding_id is not None:
                raise AccumulationConflictError(
                    "Reactivate requires a fully stopped, empty holding."
                )
            await _require_settled(activation, connection)
            activation.generation = uuid4()
            # A completed holding starts a new purchase cycle. Historical orders
            # retain their generation; only the new cycle's execution guards reset.
            activation.consumption_revision = 0
            activation.execution_guard_json = None
            activation.state, activation.explicitly_paused = "validating", True
            return "pending", "validation_required"
        if action == AccumulationAction.RESUME:
            if activation.state != "paused":
                raise AccumulationConflictError(
                    "Resume requires an explicitly paused activation."
                )
            await _require_settled(activation, connection)
            activation.state = "validating"
            return "pending", "validation_required"
        if activation.state not in _IDLE_STATES and not (
            action == AccumulationAction.RETRY_CLOSE and activation.state == "closing"
        ):
            raise AccumulationConflictError(
                "This lifecycle already has work in progress."
            )
        if action == AccumulationAction.SWITCH_STRATEGY:
            if activation.state == "blocked":
                raise AccumulationConflictError(
                    "Repair blocked ownership before switching strategy."
                )
            version = await model.StrategyVersion.get_or_none(
                id=command.target_version_id
            ).using_db(connection)
            if version is None:
                raise AccumulationStateError("Target strategy version does not exist.")
            activation.state = "switching"
            return "pending", "settlement_and_validation_required"
        if action in {
            AccumulationAction.RECONCILE_CUSTODY,
            AccumulationAction.SET_CUSTODY_TOLERANCE,
        }:
            return await _apply_custody_command(command, activation, connection)
        holding = await model.OpenTrades.get_or_none(id=activation.holding_id).using_db(
            connection
        )
        if (
            action == AccumulationAction.CLOSE
            and holding is None
            and activation.holding_id is None
        ):
            await _require_settled(activation, connection)
            if (
                not activation.observations_initialized
                or await inventory_restore_required(activation, connection)
                or await model.OpenTrades.filter(symbol=activation.symbol)
                .using_db(connection)
                .exists()
            ):
                raise AccumulationConflictError(
                    "Restore recorded inventory before stopping this registration."
                )
            activation.state, activation.explicitly_paused = "stopped", True
            return "applied", "empty_registration_stopped"
        if (
            holding is None
            or holding.symbol != activation.symbol
            or holding.lifecycle_mode != "accumulation"
        ):
            raise AccumulationConflictError(
                "An owned accumulation holding is required to sell."
            )
        if action in CLOSE_ACTIONS:
            canonical_decimal(holding.accumulation_net_quantity, positive=True)
            if await _custody_latched(activation, connection):
                return "rejected", OFF_EXCHANGE_CUSTODY_ACTIVE
            activation.state = "closing"
            return "pending", "settlement_and_manual_execution_required"
        if activation.state == "blocked":
            raise AccumulationConflictError(
                "Repair blocked ownership before a partial sale."
            )
        if await _custody_latched(activation, connection):
            return "rejected", OFF_EXCHANGE_CUSTODY_ACTIVE
        quantity = Decimal(
            canonical_decimal(holding.accumulation_net_quantity, positive=True)
        )
        if Decimal(command.quantity) >= quantity:
            raise AccumulationStateError(
                "Partial quantity must be less than the holding; use Full close."
            )
        activation.state = "selling_partial"
        return "pending", "settlement_and_manual_execution_required"

    @staticmethod
    async def _retry(
        operation_id: str, request_json: str, connection: BaseDBAsyncClient
    ) -> AccumulationCommandResult | None:
        prior = await model.AccumulationLifecycleOperation.get_or_none(
            operation_id=operation_id
        ).using_db(connection)
        if prior is None:
            return None
        prior_request = json.loads(prior.request_json)
        prior_request.pop("_csv_deal_id", None)
        if prior_request != json.loads(request_json):
            raise AccumulationConflictError(
                "operation_id was already used for a different request."
            )
        return AccumulationCommandResult.from_operation(prior)

    @staticmethod
    async def _mutate(
        symbol: str, persist: Callable[[], Awaitable[AccumulationCommandResult]]
    ) -> AccumulationCommandResult:
        async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
            if not admitted:
                raise AccumulationConflictError(
                    "Lifecycle changes are paused during maintenance."
                )
            return await run_sqlite_write_with_retry(
                persist, "updating accumulation lifecycle"
            )

    async def _load_completion(
        self, operation_id: str, account_scope: str, connection: BaseDBAsyncClient
    ) -> tuple[model.AccumulationLifecycleOperation, model.AccumulationActivation]:
        operation = await model.AccumulationLifecycleOperation.get_or_none(
            operation_id=operation_id
        ).using_db(connection)
        if operation is None:
            raise AccumulationStateError("Lifecycle operation was not found.")
        activation = await model.AccumulationActivation.get(
            id=operation.activation_id
        ).using_db(connection)
        if activation.account_scope != account_scope:
            raise AccumulationStateError("Account scope changed.")
        # Completion retries return the journaled outcome even if a newer
        # operator command has since advanced the activation.
        if operation.status == "applied":
            return operation, activation
        if operation.status != "pending" or (
            operation.result_revision != activation.revision
        ):
            raise AccumulationConflictError("Lifecycle operation is no longer current.")
        return operation, activation

    async def complete_rebase(
        self, operation_id: str, *, account_scope: str
    ) -> AccumulationCommandResult:
        """Validate outside the transaction, then atomically rebase if still current."""
        async with in_transaction() as connection:
            operation, activation = await self._load_completion(
                operation_id, account_scope, connection
            )
            if operation.action not in _REBASE_ACTIONS:
                raise AccumulationStateError(
                    "This operation does not rebase a strategy."
                )
            if operation.status == "applied":
                return AccumulationCommandResult.from_operation(operation)
            if self._validator is None:
                raise AccumulationStateError(
                    "Readiness validation is not connected yet."
                )
            await _require_settled(activation, connection)
            activation_request = json.loads(operation.request_json)
            imported_payload = (
                activation_request.get("imported_inventory")
                if operation.action in ENTRY_ACTIONS
                else None
            )
            if (
                operation.action in ENTRY_ACTIONS
                and activation_request.get("source") == "csv"
                and not isinstance(imported_payload, dict)
            ):
                raise AccumulationStateError(
                    "CSV activation is missing its inventory declaration."
                )
            request = AccumulationValidationRequest(
                str(activation.id),
                activation.symbol,
                account_scope,
                operation.target_version_id or activation.strategy_version_id,
                activation.revision,
                activation.consumption_revision,
                activation.baseline_close_ms,
                AccumulationImport.from_dict(imported_payload)
                if imported_payload is not None
                else None,
                initial_asap=(
                    operation.action in ENTRY_ACTIONS
                    and activation_request.get("source") == "asap"
                    and activation.holding_id is None
                    and activation.consumption_revision == 0
                    and activation.baseline_close_ms is None
                ),
            )
        ready = await self._validator(request)
        if (
            ready.account_scope != account_scope
            or ready.strategy_version_id != request.target_version_id
        ):
            raise AccumulationStateError(
                "Readiness result belongs to another account or version."
            )
        if type(ready.baseline_close_ms) is not int or ready.baseline_close_ms < (
            request.prior_baseline_close_ms or 0
        ):
            raise AccumulationStateError("Readiness baseline cannot move backward.")
        if ready.observations is None and not request.initial_asap:
            raise AccumulationStateError("Strategy observations are required.")
        observations = (
            encode_observations(ready.observations)
            if ready.observations is not None
            else None
        )

        async def persist() -> AccumulationCommandResult:
            async with in_transaction() as connection:
                operation, activation = await self._load_completion(
                    operation_id, account_scope, connection
                )
                if operation.status == "applied":
                    return AccumulationCommandResult.from_operation(operation)
                if (
                    activation.revision != request.revision
                    or activation.consumption_revision != request.consumption_revision
                ):
                    raise AccumulationConflictError(
                        "State changed during readiness validation."
                    )
                await _require_settled(activation, connection)
                if (
                    request.imported_inventory is not None
                    and ready.validate_commit is None
                ):
                    raise AccumulationStateError(
                        "CSV ownership commit validation is required."
                    )
                if ready.validate_commit is not None:
                    await ready.validate_commit()
                if request.imported_inventory is not None:
                    imported = request.imported_inventory
                    inventory = imported.inventory()
                    if (
                        activation.holding_id is not None
                        or await model.OpenTrades.filter(symbol=activation.symbol)
                        .using_db(connection)
                        .exists()
                        or await model.Trades.filter(symbol=activation.symbol)
                        .using_db(connection)
                        .exists()
                    ):
                        raise AccumulationConflictError(
                            "CSV inventory is already managed."
                        )
                    holding = await model.OpenTrades.create(
                        using_db=connection,
                        symbol=activation.symbol,
                        deal_id=str(uuid4()),
                        lifecycle_mode="accumulation",
                        execution_history_complete=False,
                        open_date=datetime.fromtimestamp(
                            imported.entries[0][0] / 1000, timezone.utc
                        ).isoformat(),
                        amount=float(imported.quantity),
                        cost=float(imported.cost),
                        avg_price=float(
                            Decimal(imported.cost) / Decimal(imported.quantity)
                        ),
                        accumulation_net_quantity=imported.quantity,
                        accumulation_remaining_cost=imported.cost,
                        accumulation_contributed_quote=inventory.contributed_quote,
                        accumulation_disposal_proceeds="0",
                        accumulation_fees_json=json.dumps(
                            {
                                "totals": inventory.fees,
                                "pending_reports": inventory.pending_fee_reports,
                            }
                        ),
                        accumulation_basis_provenance=inventory.basis_provenance,
                    )
                    activation.holding_id = holding.id
                    # Bind the declared origin to this cycle without fabricating an exchange fill.
                    operation.request_json = json.dumps(
                        {
                            **json.loads(operation.request_json),
                            "_csv_deal_id": holding.deal_id,
                        },
                        sort_keys=True,
                    )
                    await (
                        model.AccumulationReturnTotals.filter(activation=activation)
                        .using_db(connection)
                        .update(
                            provenance_complete=inventory.basis_provenance
                            == "csv_declared_fees",
                            contributed_quote=None,
                            last_quantity=imported.quantity,
                            last_cost=imported.cost,
                        )
                    )
                activation.strategy_version_id = ready.strategy_version_id
                activation.observation_epoch += 1
                activation.baseline_close_ms = ready.baseline_close_ms
                activation.observations_initialized = observations is not None
                activation.explicitly_paused = (
                    operation.previous_paused
                    if operation.action == "switch_strategy"
                    else False
                )
                activation.state = (
                    "paused" if activation.explicitly_paused else "enabled"
                )
                activation.reason = None
                activation.revision += 1
                await activation.save(using_db=connection)
                if observations is not None:
                    await model.AccumulationStrategyState.create(
                        using_db=connection,
                        activation=activation,
                        strategy_version_id=ready.strategy_version_id,
                        observation_epoch=activation.observation_epoch,
                        value_json=observations,
                        last_processed_close_ms=ready.baseline_close_ms,
                        revision=activation.revision,
                    )
                return await self._finish(operation, activation, connection)

        async def commit() -> AccumulationCommandResult:
            async with CapitalBudgetService.reservation_guard():
                return await persist()

        return await self._mutate(request.symbol, commit)

    async def complete_settlement(
        self, operation_id: str, *, account_scope: str
    ) -> AccumulationCommandResult:
        """Finalize pause or manual sale only after persisted reconciliation proof."""
        operation = await model.AccumulationLifecycleOperation.get_or_none(
            operation_id=operation_id
        )
        if operation is None:
            raise AccumulationStateError("Lifecycle operation was not found.")
        activation = await model.AccumulationActivation.get(id=operation.activation_id)

        async def persist() -> AccumulationCommandResult:
            async with in_transaction() as connection:
                operation, activation = await self._load_completion(
                    operation_id, account_scope, connection
                )
                if operation.action not in SALE_ACTIONS | {"pause"}:
                    raise AccumulationStateError(
                        "This operation requires readiness validation."
                    )
                if operation.status == "applied":
                    return AccumulationCommandResult.from_operation(operation)
                await _require_settled(activation, connection)
                if operation.action in SALE_ACTIONS:
                    await _require_sale_checkpoint(operation, activation, connection)
                    holding = await model.OpenTrades.get_or_none(
                        symbol=activation.symbol
                    ).using_db(connection)
                    if operation.action in CLOSE_ACTIONS:
                        if holding is not None:
                            raise AccumulationConflictError(
                                "Full close has a remaining holding or dust."
                            )
                        activation.state, activation.explicitly_paused = "stopped", True
                    else:
                        if holding is None or holding.id != activation.holding_id:
                            raise AccumulationConflictError(
                                "Partial sale must retain its owned holding."
                            )
                        canonical_decimal(
                            holding.accumulation_net_quantity, positive=True
                        )
                        activation.state = operation.previous_state
                        activation.explicitly_paused = operation.previous_paused
                activation.reason = None
                activation.revision += 1
                await activation.save(using_db=connection)
                return await self._finish(operation, activation, connection)

        return await self._mutate(activation.symbol, persist)

    @staticmethod
    async def _finish(
        operation: model.AccumulationLifecycleOperation,
        activation: model.AccumulationActivation,
        connection: BaseDBAsyncClient,
    ) -> AccumulationCommandResult:
        operation.status, operation.reason = "applied", None
        operation.result_state, operation.result_revision = (
            activation.state,
            activation.revision,
        )
        operation.updated_at = datetime.now(timezone.utc)
        await operation.save(using_db=connection)
        return AccumulationCommandResult.from_operation(operation)
