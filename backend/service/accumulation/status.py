"""Bounded, database-only dashboard projections for accumulation ownership."""

from __future__ import annotations

import json
import time
from decimal import Decimal, InvalidOperation
from typing import Any

import model
from helper.async_completion import finish_before_cancellation
from service.accumulation.commands import (
    CLOSE_ACTIONS,
    ENTRY_ACTIONS,
    RETIRABLE_ACTIONS,
    SALE_ACTIONS,
)
from service.accumulation.contracts import (
    CUSTODY_EXPANSION_LIMIT,
    AccumulationStateError,
    canonical_decimal,
    custody_expansion_length,
)
from service.accumulation.imports import AccumulationImport
from service.accumulation.inventory_evidence import inventory_restore_required
from service.accumulation.ownership_evidence import recoverable_client_order_id
from service.accumulation.reporting import (
    accumulation_order_history,
    accumulation_portfolio,
)
from service.orders.contracts.order_requests import normalize_order_symbol
from tortoise.backends.base.client import BaseDBAsyncClient
from tortoise.transactions import in_transaction


async def accumulation_stream_snapshot(
    symbol: str | None,
    *,
    wait_reasons: dict[str, str],
    wait_conditions: dict[str, dict[str, Any]],
    configured_account_scope: str | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build a bounded read-only dashboard payload without exchange calls."""
    return await finish_before_cancellation(
        _read_stream_snapshot(
            symbol,
            wait_reasons=wait_reasons,
            wait_conditions=wait_conditions,
            configured_account_scope=configured_account_scope,
            dry_run=dry_run,
        ),
        name="accumulation:dashboard-snapshot",
    )


async def _read_stream_snapshot(
    symbol: str | None,
    *,
    wait_reasons: dict[str, str],
    wait_conditions: dict[str, dict[str, Any]],
    configured_account_scope: str | None,
    dry_run: bool = False,
) -> dict[str, Any]:
    page = await list_accumulation_status(
        limit=25,
        wait_reasons=wait_reasons,
        wait_conditions=wait_conditions,
        configured_account_scope=configured_account_scope,
        dry_run=dry_run,
    )
    selected = symbol or (
        page["activations"][0]["symbol"] if page["activations"] else None
    )
    detail = (
        await get_accumulation_status(
            selected,
            wait_reasons=wait_reasons,
            wait_conditions=wait_conditions,
            configured_account_scope=configured_account_scope,
            dry_run=dry_run,
        )
        if selected is not None
        else None
    )
    return {"type": "snapshot", "page": page, "detail": detail}


def _holding(row: model.OpenTrades | None) -> dict[str, Any] | None:
    if row is None:
        return None
    fees = None
    try:
        value = json.loads(row.accumulation_fees_json or "null")
        if (
            isinstance(value, dict)
            and set(value) == {"totals", "pending_reports"}
            and type(value["pending_reports"]) is int
            and value["pending_reports"] >= 0
            and isinstance(value["totals"], dict)
            and len(value["totals"]) <= 32
        ):
            fees = {
                "totals": {
                    key: canonical_decimal(amount)
                    for key, amount in value["totals"].items()
                },
                "pending_reports": value["pending_reports"],
            }
    except (ValueError, TypeError):
        pass  # Missing/corrupt fee evidence remains unknown, never zero fees.
    # NULL remains unknown. Never substitute legacy float mirrors or zero.
    return {
        "deal_id": row.deal_id,
        "net_quantity": row.accumulation_net_quantity,
        "remaining_cost": row.accumulation_remaining_cost,
        "contributed_quote": row.accumulation_contributed_quote,
        "disposal_proceeds": row.accumulation_disposal_proceeds,
        "basis_provenance": row.accumulation_basis_provenance,
        "execution_history_complete": row.execution_history_complete,
        "fees": fees,
    }


def _safe_decimal(value: Any) -> str | None:
    """Present one persisted decimal; corrupt evidence stays unknown.

    The fixed-point expansion stays within the custody display bound:
    an unbounded exponent or coefficient from a crafted or corrupted row
    would otherwise allocate a huge string on the event loop per
    request. A quantity beyond the bound is presented as unknown, the
    way every other corrupt value is.
    """
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    if custody_expansion_length(parsed) > CUSTODY_EXPANSION_LIMIT:
        return None
    return format(parsed, "f")


def _custody(row: model.AccumulationCustody | None) -> dict[str, Any] | None:
    """Bounded custody projection; the latch is stated, never re-derived here."""
    if row is None:
        return None
    off_exchange = _safe_decimal(row.off_exchange_base)
    tolerance = _safe_decimal(row.dust_tolerance)
    return {
        "venue": row.venue,
        "state": row.state,
        # The revision the panel sends back with the review-based custody
        # commands, so a review outlived by a poll or another client is a
        # conflict instead of an overwrite.
        "revision": row.revision,
        "latched": (
            off_exchange is not None
            and tolerance is not None
            and Decimal(off_exchange) > Decimal(tolerance)
        ),
        "off_exchange_base": off_exchange,
        "custody_fee_base": _safe_decimal(row.custody_fee_base),
        "dust_tolerance": tolerance,
        "dust_tolerance_source": row.dust_tolerance_source,
        "key_scope_attested": bool(row.key_scope_attested),
        "latched_since_ms": row.latched_since_ms,
        "cross_check": (
            row.last_cross_check if row.last_cross_check != "none" else None
        ),
        "cross_check_ms": row.last_cross_check_ms or None,
        "cross_check_acknowledged_ms": row.cross_check_acknowledged_at_ms,
    }


def _custody_with_dry_run_note(
    custody: dict[str, Any] | None, dry_run: bool
) -> dict[str, Any] | None:
    """The custody status surface; dry run states detection is disabled.

    A live row that stopped being polled is shown with the note alongside the
    stale evidence, so the operator never mistakes a frozen latch for a live
    one.
    """
    if not dry_run:
        return custody
    return {**(custody or {}), "disabled": "dry_run"}


def _custody_movements(
    ledger_raw: str,
) -> tuple[list[dict[str, Any]], bool]:
    """The last 20 ledger movements; the audit op journal keeps the full trail."""
    try:
        value = json.loads(ledger_raw or "[]")
    except ValueError:
        value = []
    if not isinstance(value, list):
        value = []
    entries = [
        entry for entry in value if isinstance(entry, dict) and "movement_id" in entry
    ]
    movements = [
        {
            "movement_id": str(entry["movement_id"]),
            "txid": entry.get("txid"),
            "direction": entry.get("direction"),
            "status": entry.get("status"),
            "amount": _safe_decimal(entry.get("amount", "0")),
            "fee": _safe_decimal(entry.get("fee", "0")),
            "internal": bool(entry.get("internal")),
            "counted": bool(entry.get("counted")),
            "cleared": bool(entry.get("cleared")),
            "reconciliation": bool(entry.get("reconciliation")),
            "observed_ms": entry.get("observed_ms"),
        }
        for entry in entries[-20:]
    ]
    return movements, len(entries) > 20


async def _summaries(
    rows: list[model.AccumulationActivation],
    connection: BaseDBAsyncClient,
    wait_reasons: dict[str, str],
    dry_run: bool,
    configured_account_scope: str | None = None,
    wait_conditions: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    holdings = {
        row.id: row
        for row in await model.OpenTrades.filter(
            id__in=[item.holding_id for item in rows if item.holding_id is not None]
        ).using_db(connection)
    }
    versions = {
        row.id: row
        for row in await model.StrategyVersion.filter(
            id__in=[item.strategy_version_id for item in rows]
        ).using_db(connection)
    }
    custodies = {
        row.activation_id: row
        for row in await model.AccumulationCustody.filter(
            activation_id__in=[item.id for item in rows]
        ).using_db(connection)
    }
    result = []
    for row in rows:
        holding = holdings.get(row.holding_id)
        owned = holding is not None and (
            holding.symbol == row.symbol and holding.lifecycle_mode == "accumulation"
        )
        version = versions.get(row.strategy_version_id)
        runtime_reason = wait_reasons.get("*") or wait_reasons.get(row.symbol)
        condition = (wait_conditions or {}).get(row.symbol)
        if condition is not None and (
            row.state != "enabled"
            or row.explicitly_paused
            or condition.get("activation_id") != str(row.id)
            or condition.get("revision") != row.revision
            or condition.get("strategy_version_id") != row.strategy_version_id
            or condition.get("reason") != runtime_reason
            or configured_account_scope is not None
            and row.account_scope != configured_account_scope
            or not condition["observed_close_ms"]
            <= time.time_ns() // 1_000_000
            < condition["next_close_ms"]
        ):
            condition = None
        result.append(
            {
                "activation_id": str(row.id),
                "account_matches": None
                if configured_account_scope is None
                else row.account_scope == configured_account_scope,
                "symbol": row.symbol,
                "state": row.state,
                "explicitly_paused": row.explicitly_paused,
                "revision": row.revision,
                "reason": row.reason,
                "runtime_wait_reason": runtime_reason,
                "wait_condition": condition,
                "observations_initialized": row.observations_initialized,
                "strategy_version_id": row.strategy_version_id,
                "strategy_slug": version.strategy_slug if version else None,
                "strategy_version": version.version if version else None,
                "inventory_restore_required": (
                    not owned and await inventory_restore_required(row, connection)
                ),
                "holding_integrity": (
                    "unlinked"
                    if row.holding_id is None
                    else "owned"
                    if owned
                    else "invalid"
                ),
                "holding": _holding(holding) if owned else None,
                "custody": _custody_with_dry_run_note(
                    _custody(custodies.get(row.id)), dry_run
                ),
            }
        )
    return result


async def list_accumulation_status(
    *,
    limit: int = 50,
    after: str | None = None,
    wait_reasons: dict[str, str],
    dry_run: bool = False,
    configured_account_scope: str | None = None,
    wait_conditions: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read one keyset page with a consistent inventory/version snapshot."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise AccumulationStateError("limit must be between 1 and 100.")
    query = model.AccumulationActivation.all().order_by("symbol")
    if after is not None:
        query = query.filter(symbol__gt=normalize_order_symbol(after))
    async with in_transaction() as connection:
        rows = await query.limit(limit + 1).using_db(connection)
        return {
            "activations": await _summaries(
                rows[:limit],
                connection,
                wait_reasons,
                dry_run,
                configured_account_scope,
                wait_conditions,
            ),
            "next_after": rows[limit - 1].symbol if len(rows) > limit else None,
            "portfolio": await accumulation_portfolio(connection),
        }


def _operation(row: model.AccumulationLifecycleOperation) -> dict[str, Any]:
    result = {
        "operation_id": row.operation_id,
        "action": row.action,
        "status": row.status,
        "result_state": row.result_state,
        "result_revision": row.result_revision,
        "reason": row.reason,
        "target_version_id": row.target_version_id,
        "requested_quantity": row.requested_quantity,
        "created_at": row.created_at.isoformat(),
    }
    if row.action == "adjust_inventory" and row.status == "applied":
        try:
            request = json.loads(row.request_json)
            command = request["command"]
            result["adjustment"] = {
                "direction": command["direction"],
                "quantity": command["quantity"],
                "note": command["note"],
                **{
                    f"{when}_{name}": values[key]
                    for when, values in (
                        ("before", request["before"]["inventory"]),
                        ("after", request["after"]),
                    )
                    for name, key in (
                        ("quantity", "quantity"),
                        ("cost", "remaining_cost"),
                    )
                },
            }
        except (ValueError, TypeError, KeyError):
            pass  # A corrupt receipt is not an invitation to expose its raw request.
    if row.action in {"reconcile_custody", "set_custody_tolerance"}:
        try:
            request = json.loads(row.request_json)
            if isinstance(request, dict):
                if row.action == "reconcile_custody":
                    result["declared_off_exchange_base"] = request.get(
                        "off_exchange_base"
                    )
                else:
                    result["dust_tolerance"] = request.get("dust_tolerance")
        except (ValueError, TypeError):
            pass
    return result


def _entry(
    row: model.AccumulationLifecycleOperation | None, symbol: str
) -> dict[str, Any] | None:
    if row is None:
        return None
    result = {
        **_operation(row),
        "source": None,
        "declaration": None,
        "declaration_invalid": False,
    }
    try:
        request = json.loads(row.request_json)
        if not isinstance(request, dict) or request.get("source") not in {
            "asap",
            "csv",
        }:
            raise AccumulationStateError("Invalid entry source.")
        result["source"] = request["source"]
        if request["source"] == "csv":
            value = request.get("imported_inventory")
            if not isinstance(value, dict):
                raise AccumulationStateError("Missing declaration.")
            declaration = AccumulationImport.from_dict(value)
            if declaration.symbol != symbol:
                raise AccumulationStateError("Declaration ownership mismatch.")
            result["declaration"] = {
                "net_quantity": declaration.quantity,
                "acquisition_cost": declaration.cost,
                "row_count": len(declaration.entries),
                "first_purchase_ms": declaration.entries[0][0],
                "historical_fees_known": declaration.inventory().pending_fee_reports
                == 0,
                "fees": declaration.inventory().fees,
                "fee_values_known": declaration.inventory().basis_provenance
                == "csv_declared_fees",
            }
    except (ValueError, TypeError, KeyError):
        result["declaration_invalid"] = True
    return result


async def get_accumulation_status(
    symbol: str,
    *,
    wait_reasons: dict[str, str],
    dry_run: bool = False,
    configured_account_scope: str | None = None,
    wait_conditions: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Read a current activation and bounded journal without exposing raw requests."""
    symbol = normalize_order_symbol(symbol)
    async with in_transaction() as connection:
        activation = await model.AccumulationActivation.get_or_none(
            symbol=symbol
        ).using_db(connection)
        if activation is None:
            return None
        result = (
            await _summaries(
                [activation],
                connection,
                wait_reasons,
                dry_run,
                configured_account_scope,
                wait_conditions,
            )
        )[0]
        operations = (
            await model.AccumulationLifecycleOperation.filter(activation=activation)
            .using_db(connection)
            .order_by("-id")
            .limit(21)
        )
        entry = (
            await model.AccumulationLifecycleOperation.filter(
                activation=activation, action__in=ENTRY_ACTIONS | {"abandon_entry"}
            )
            .using_db(connection)
            .order_by("-id")
            .first()
        )
        close = (
            await model.AccumulationLifecycleOperation.filter(
                activation=activation,
                action__in=CLOSE_ACTIONS,
                result_revision=activation.revision,
                status__in=["pending", "reconciled", "cancelled"],
            )
            .using_db(connection)
            .order_by("-id")
            .first()
        )
        custody_row = await model.AccumulationCustody.get_or_none(
            activation_id=activation.id
        ).using_db(connection)
        movements, older = _custody_movements(
            custody_row.ledger_json if custody_row is not None else ""
        )
        result.update(
            close_predecessor=_operation(close) if close is not None else None,
            custody_movements=movements,
            older_custody_movements=older,
            entry=_entry(entry, symbol),
            operations=[_operation(row) for row in operations[:20]],
            older_operations_available=len(operations) > 20,
            portfolio=await accumulation_portfolio(connection),
            **await accumulation_order_history(activation, connection),
            quarantined_orders=[
                {
                    "placement_operation_id": row.operation_id,
                    "side": row.side,
                    "has_lookup_identity": bool(
                        row.exchange_order_id or recoverable_client_order_id(row)
                    ),
                }
                for row in await model.PlacementIntent.filter(
                    symbol=symbol, state__in=["quarantined", "restored_quarantined"]
                )
                .using_db(connection)
                .order_by("id")
                .limit(20)
            ],
            settled_commands=[
                _operation(row)
                for row in await model.AccumulationLifecycleOperation.filter(
                    activation=activation,
                    status="quarantined",
                    action__in=SALE_ACTIONS,
                    placement__state="completed",
                    placement__accumulation_checkpoint__terminal=True,
                    placement__accumulation_checkpoint__fees_complete=True,
                )
                .using_db(connection)
                .order_by("id")
                .limit(20)
            ],
            quarantined_commands=[
                _operation(row)
                for row in await model.AccumulationLifecycleOperation.filter(
                    activation=activation,
                    status="quarantined",
                    placement_id__isnull=True,
                    action__in=RETIRABLE_ACTIONS,
                )
                .using_db(connection)
                .order_by("id")
                .limit(20)
            ],
        )
        return result
