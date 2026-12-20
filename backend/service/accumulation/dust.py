"""Verified, atomic transfer of an unsellable remainder out of active management."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import helper
import model
from helper.utils import canonical_json
from service.accumulation.accounting import _inventory
from service.accumulation.commands import (
    CLOSE_ACTIONS,
    AccumulationAction,
    AccumulationCommand,
    AccumulationCommandResult,
)
from service.accumulation.contracts import (
    AccumulationStateError,
    canonical_decimal,
    parse_recognized_fees,
)
from service.accumulation.custody import (
    AccumulationCustodyBlockedError,
    recognize_custody_fees,
)
from service.accumulation.exchange import (
    AccumulationExchangeAdapter,
    AccumulationSaleSizeError,
)
from service.accumulation.lifecycle import (
    _custody_latched,
    _require_sale_checkpoint,
    _require_settled,
)
from service.accumulation.state import AccumulationConflictError
from service.database import run_sqlite_write_with_retry
from service.orders.contracts.lifecycle_mutation import lifecycle_mutation_coordinator
from tortoise.transactions import in_transaction

logging = helper.LoggerFactory.get_logger("logs/accumulation.log", "accumulation")


async def _retry(command: AccumulationCommand, request: str, connection: Any) -> Any:
    prior = await model.AccumulationLifecycleOperation.get_or_none(
        operation_id=command.operation_id
    ).using_db(connection)
    if prior is None:
        return None
    body = json.loads(prior.request_json)
    if not isinstance(body, dict):
        raise AccumulationConflictError("Operation ID already exists.")
    body.pop("_archive", None)
    if prior.action != "archive_dust" or body != json.loads(request):
        raise AccumulationConflictError(
            "Operation ID was already used for another request."
        )
    return AccumulationCommandResult.from_operation(prior)


async def _require_close_accounting(
    close: Any, activation: Any, connection: Any
) -> None:
    """Follow unplaced retries to their settled sale without inventing an order."""
    seen = set()
    while close.placement_id is None:
        if close.operation_id in seen or len(seen) >= 1000:
            raise AccumulationConflictError("Invalid close retry chain.")
        seen.add(close.operation_id)
        if close.action == "close":
            # Placement creation and attachment are atomic. This initial close
            # never sent an order; _require_settled still checks all obligations.
            return
        try:
            predecessor = json.loads(close.request_json)["previous_operation_id"]
        except (ValueError, TypeError, KeyError) as exc:
            raise AccumulationConflictError("Invalid close retry chain.") from exc
        close = await model.AccumulationLifecycleOperation.get_or_none(
            operation_id=predecessor, activation_id=activation.id
        ).using_db(connection)
        if (
            close is None
            or close.action not in CLOSE_ACTIONS
            or close.status != "continued"
            or close.reason != "explicit_close_retry"
        ):
            raise AccumulationConflictError("A settled close predecessor is required.")
    await _require_sale_checkpoint(close, activation, connection)


async def _snapshot(
    command: AccumulationCommand, scope: str, connection: Any
) -> tuple[Any, Any, Any, str]:
    activation = await model.AccumulationActivation.get_or_none(
        symbol=command.symbol
    ).using_db(connection)
    if activation is None or activation.account_scope != scope:
        raise AccumulationConflictError(
            "Registration account changed; refresh before archiving."
        )
    if (
        activation.state != "closing"
        or activation.revision != command.expected_revision
    ):
        raise AccumulationConflictError(
            "Archive requires the current Closing revision."
        )
    pending = await model.AccumulationLifecycleOperation.filter(
        activation=activation,
        status__in=["pending", "reconciled", "quarantined"],
    ).using_db(connection)
    if (
        len(pending) != 1
        or pending[0].status == "quarantined"
        or pending[0].action not in CLOSE_ACTIONS
        or pending[0].operation_id != command.previous_operation_id
        or pending[0].result_revision != activation.revision
    ):
        raise AccumulationConflictError(
            "Archive must reference the current settled close."
        )
    close = pending[0]
    await _require_settled(activation, connection)
    await _require_close_accounting(close, activation, connection)
    holding = await model.OpenTrades.get_or_none(id=activation.holding_id).using_db(
        connection
    )
    if (
        holding is None
        or holding.symbol != command.symbol
        or holding.lifecycle_mode != "accumulation"
        or not holding.deal_id
        or not (
            holding.execution_history_complete
            or holding.accumulation_basis_provenance == "csv_declared_fees"
        )
    ):
        raise AccumulationConflictError("A verified accumulation holding is required.")
    inventory = _inventory(holding)
    if Decimal(inventory.quantity) <= 0 or inventory.pending_fee_reports != 0:
        raise AccumulationConflictError(
            "Positive inventory and complete fees are required."
        )
    snapshot = canonical_json(
        {
            "schema_version": 1,
            "activation_id": str(activation.id),
            "generation": str(activation.generation),
            "account_scope": scope,
            "symbol": command.symbol,
            "deal_id": holding.deal_id,
            "inventory": asdict(inventory),
        }
    )
    return activation, holding, close, snapshot


async def archive_accumulation_dust(
    payload: dict[str, Any], adapter: AccumulationExchangeAdapter
) -> AccumulationCommandResult:
    """Archive only a proved unsellable remainder; never trade or invent proceeds.

    Exchange I/O precedes the symbol lock. The atomic commit rechecks the exact
    inventory, command revision, account, settlement and freshness. A lost HTTP
    response can retry the original ID without repeating the transfer.
    """
    command = AccumulationCommand.from_dict(payload)
    if command.action != AccumulationAction.ARCHIVE_DUST:
        raise AccumulationStateError("Expected archive_dust.")
    config = adapter.config()
    scope = await adapter.account_scope(config)
    request = command.request_json(scope)
    async with in_transaction() as connection:
        prior = await _retry(command, request, connection)
        if prior is not None:
            return prior
        activation, holding, _, snapshot = await _snapshot(command, scope, connection)
        if await _custody_latched(activation, connection, scope):
            raise AccumulationCustodyBlockedError
        custody = await model.AccumulationCustody.get_or_none(
            activation=activation
        ).using_db(connection)
        quantity = holding.accumulation_net_quantity
        fee_pending = custody is not None and Decimal(custody.custody_fee_base) > 0
    # The archive has no sale to mark the custody fee with: when a fee is
    # pending, take the venue's bounded-time bid mark before the evidence
    # window, so the commit's 10 s freshness budget covers only the sale
    # evidence. The mark is best effort: a venue whose ticker endpoint is
    # down can still prove the dust, so the archive proceeds and the fee
    # simply stays unrecognized (recognized at the next close, if any).
    archive_mark = Decimal(0)
    if fee_pending:
        try:
            marks = await adapter.mark_quotes([command.symbol], config)
        except Exception:
            logging.warning(
                "Custody archive mark fetch failed; the archive proceeds "
                "with the fee unrecognized: activation=%s symbol=%s",
                activation.id,
                command.symbol,
                exc_info=True,
            )
        else:
            mark_raw = marks.get(command.symbol, {}).get("bid")
            if isinstance(mark_raw, str) and mark_raw:
                try:
                    candidate = Decimal(canonical_decimal(mark_raw))
                    if candidate.is_finite() and candidate > 0:
                        archive_mark = candidate
                except (ValueError, AccumulationStateError):
                    archive_mark = Decimal(0)
    started = adapter.clock_ms()
    try:
        await adapter.sale_inputs(command.symbol, quantity, config)
    except AccumulationSaleSizeError as exc:
        if exc.reason not in {"WAIT_PRECISION", "WAIT_MINIMUM"}:
            raise AccumulationConflictError(
                "This size restriction is not proof of dust."
            ) from exc
        restriction = exc.reason
        # A size restriction proves the venue will not take the order; it
        # does not prove the base is dust. Dust is a sub-lot or sub-notional
        # remainder the position itself still holds on the venue: the
        # recorded quantity must be the position's own on-venue free share
        # (the fresh free base minus what the other co-located positions
        # still own on the venue - their custody-justified deficit is not
        # reserved) plus at most one trading quantum.

        # The proven custody fee is admitted as well: it left the venue to
        # move this position's coins, so a fee-sized recorded remainder is
        # unsellable base the archive recognizes below as a realized cost.
        # A larger recorded quantity with nothing free is unavailable
        # inventory (off-exchange or encumbered), not dust, and the archive
        # must not delete the holding for it.
        if exc.free_base is None or exc.other_on_venue_base is None:
            raise AccumulationStateError(
                "The sale restriction carries no balance evidence; the dust "
                "proof cannot run."
            ) from exc
        own_free_share = max(
            Decimal(exc.free_base) - Decimal(exc.other_on_venue_base),
            Decimal(0),
        )
        margin = Decimal(exc.quantum) if exc.quantum is not None else Decimal(0)
        # A row observed under another credential scope is stale evidence
        # and proves nothing (the proof stays strict); a corrupt value
        # yields no fee bound, as in the ownership guard.
        fee_bound = Decimal(0)
        if custody is not None and custody.scope == scope:
            try:
                candidate = Decimal(custody.custody_fee_base)
            except (InvalidOperation, TypeError, ValueError):
                candidate = Decimal(0)
            if candidate.is_finite() and candidate > 0:
                fee_bound = candidate
        if Decimal(quantity) > own_free_share + margin + fee_bound:
            raise AccumulationStateError(
                "The recorded quantity is not dust: it exceeds the "
                "position's own on-venue free share, one trading quantum "
                "and the proven custody fee. The base is unavailable "
                "(off-exchange or encumbered), not unsellable."
            ) from exc
    else:
        raise AccumulationConflictError(
            "The remainder is sellable; use Retry remaining sale."
        )
    await adapter.account_scope(config)

    async def persist() -> AccumulationCommandResult:
        async with in_transaction() as connection:
            prior = await _retry(command, request, connection)
            if prior is not None:
                return prior
            activation, holding, close, current = await _snapshot(
                command, scope, connection
            )
            if await _custody_latched(activation, connection, scope):
                raise AccumulationCustodyBlockedError
            if current != snapshot or not 0 <= adapter.clock_ms() - started <= 10000:
                raise AccumulationConflictError(
                    "Inventory or exchange evidence changed; refresh and review again."
                )
            archive = json.loads(snapshot)
            archive["restriction"] = restriction
            archive["operation_id"] = command.operation_id
            archive["archived_at"] = datetime.now(timezone.utc).isoformat()
            inventory = archive["inventory"]
            await model.UnsellableTrades.create(
                using_db=connection,
                symbol=holding.symbol,
                deal_id=holding.deal_id,
                execution_history_complete=holding.execution_history_complete,
                amount=float(inventory["quantity"]),
                cost=float(inventory["remaining_cost"] or 0),
                so_count=holding.so_count,
                avg_price=holding.avg_price,
                current_price=holding.current_price,
                open_date=holding.open_date,
                unsellable_reason="Accumulation dust archived (unsold)",
                unsellable_since=archive["archived_at"],
                accumulation_inventory_json=json.dumps(archive, sort_keys=True),
            )
            previous_paused = activation.explicitly_paused
            activation.holding_id = None
            activation.state, activation.explicitly_paused = "stopped", True
            activation.revision += 1
            activation.reason = "dust_archived"
            await activation.save(using_db=connection)
            await holding.delete(using_db=connection)
            # Transfer managed basis without a sale or realized loss. Reporting
            # verifies the retained archive before accepting the empty holding.
            await (
                model.AccumulationReturnTotals.filter(activation=activation)
                .using_db(connection)
                .update(
                    last_quantity="0",
                    last_cost="0",
                )
            )
            custody = await model.AccumulationCustody.get_or_none(
                activation=activation
            ).using_db(connection)
            if custody is not None and Decimal(custody.custody_fee_base) > 0:
                # Transfer fees that moved this position's coins are a realized
                # cost of the closed cycle, recognized here instead of surfacing
                # as a dust write-off. The fee is base-denominated; convert it
                # to quote at the venue bid mark fetched before the evidence
                # window before deducting it from the quote-denominated
                # realized total. Without a usable mark the fee stays
                # unrecognized: deducting it unconverted would mix the units.
                price = archive_mark
                if price > 0:
                    # The totals row must exist before the ledger marks the
                    # fee recognized: with no place for the charge to land,
                    # the recognition would be silently lost. A row the
                    # archive creates is born incomplete so the maintenance
                    # rebuild re-books contributed and realized from
                    # execution evidence (a pre-branch position has no rows
                    # of its own), subtracting the durable recognized-fee
                    # record exactly once; a row that already stands keeps
                    # its incremental bookkeeping.
                    totals, _ = await model.AccumulationReturnTotals.get_or_create(
                        activation=activation,
                        defaults={
                            "contributed_quote": None,
                            "provenance_complete": False,
                        },
                        using_db=connection,
                    )
                    archive_date = datetime.now(timezone.utc).date().isoformat()
                    custody_fee = Decimal(custody.custody_fee_base)
                    fee_quote = custody_fee * price
                    ledger_json, _marked = recognize_custody_fees(
                        custody.ledger_json,
                        int(datetime.now(timezone.utc).timestamp() * 1000),
                    )
                    custody.ledger_json = ledger_json
                    custody.custody_fee_base = "0"
                    fees = parse_recognized_fees(custody.recognized_fees_json)
                    fees.append({"date": archive_date, "quote": format(fee_quote, "f")})
                    custody.recognized_fees_json = json.dumps(fees, sort_keys=True)
                    await custody.save(using_db=connection)
                    totals.realized_quote = format(
                        Decimal(totals.realized_quote) - fee_quote, "f"
                    )
                    await totals.save(using_db=connection)
                    # The lifetime total and the daily aggregate must move
                    # together, or the dashboard totals disagree immediately.
                    day, _ = await model.AccumulationReturnDay.get_or_create(
                        activation=activation, date=archive_date, using_db=connection
                    )
                    day.profit = format(Decimal(day.profit) - fee_quote, "f")
                    await day.save(using_db=connection)
                else:
                    logging.warning(
                        "Custody fee left unrecognized at archive: "
                        "activation=%s fee_base=%s symbol=%s; no usable venue "
                        "mark, so the fee stays on the custody ledger and is "
                        "recognized at the next close, if any.",
                        activation.id,
                        custody.custody_fee_base,
                        command.symbol,
                    )
            close.status, close.reason = "applied", "remainder_archived"
            close.result_state, close.result_revision = "stopped", activation.revision
            await close.save(using_db=connection)
            operation = await model.AccumulationLifecycleOperation.create(
                using_db=connection,
                operation_id=command.operation_id,
                activation=activation,
                action="archive_dust",
                request_json=json.dumps(
                    {**json.loads(request), "_archive": archive}, sort_keys=True
                ),
                status="applied",
                previous_state="closing",
                previous_paused=previous_paused,
                result_state="stopped",
                result_revision=activation.revision,
                reason="dust_archived",
            )
            return AccumulationCommandResult.from_operation(operation)

    async with lifecycle_mutation_coordinator.mutation(command.symbol) as admitted:
        if not admitted:
            raise AccumulationConflictError("Maintenance is active.")
        await adapter.account_scope(config)
        return await run_sqlite_write_with_retry(persist, "archiving accumulation dust")
