"""Portable accumulation ownership and immutable strategy dependencies.

Restore preserves identities instead of interpreting old events as new signals.
Conflicting local strategy IDs fail closed; restore never overwrites a strategy.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import model
from service.accumulation.contracts import (
    CUSTODY_STATES,
    AccumulationLifecycle,
    custody_ledger_entries,
    custody_ledger_valid,
    custody_quantity_bounded,
    recognized_fees_valid,
)
from tortoise.backends.base.client import BaseDBAsyncClient

ACCUMULATION_TABLE_MODELS: dict[str, type] = {
    "accumulation_activations": model.AccumulationActivation,
    "accumulation_strategy_states": model.AccumulationStrategyState,
    "accumulation_opportunities": model.AccumulationOpportunity,
    "accumulation_attempts": model.AccumulationAttempt,
    "accumulation_lifecycle_operations": model.AccumulationLifecycleOperation,
    "accumulation_fill_checkpoints": model.AccumulationFillCheckpoint,
    # The custody row stays last: restore deletes in reversed order (the
    # ledger vanishes before the activation it points at) and inserts in
    # dict order (after the activation exists).
    "accumulation_custody": model.AccumulationCustody,
}
_VERSION_TABLES = {
    "accumulation_activations": "strategy_version_id",
    "accumulation_strategy_states": "strategy_version_id",
    "accumulation_opportunities": "strategy_version_id",
    "accumulation_lifecycle_operations": "target_version_id",
}


def referenced_versions(
    tables: dict[str, Any], config_rows: list[dict[str, Any]] | None = None
) -> set[int]:
    """Collect every historical and current pin, including switch targets."""
    versions = {
        row[field]
        for table, field in _VERSION_TABLES.items()
        for row in tables.get(table, [])
        if row.get(field) is not None
    }
    for row in config_rows or []:
        if (
            row.get("key") != "accumulation_strategy_version_id"
            or row.get("value") is None
        ):
            continue
        value = row["value"]
        if (
            row.get("value_type") != "int"
            or isinstance(value, bool)
            or not str(value).isascii()
            or not str(value).isdigit()
            or len(str(value)) > 19
            or not 0 < int(value) < 2**63
        ):
            raise ValueError("Invalid initial accumulation strategy pin in backup.")
        versions.add(int(value))
    return versions


async def export_strategy_dependencies(
    tables: dict[str, Any],
    connection: BaseDBAsyncClient,
    config_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Export exact pins without unrelated drafts or mutable graph caches."""
    versions = (
        await model.StrategyVersion.filter(
            id__in=referenced_versions(tables, config_rows)
        )
        .using_db(connection)
        .order_by("id")
        .values()
    )
    if {row["id"] for row in versions} != referenced_versions(tables, config_rows):
        raise ValueError("Accumulation backup is missing a selected strategy version.")
    definitions = (
        await model.StrategyDefinition.filter(
            slug__in={row["strategy_slug"] for row in versions}
        )
        .using_db(connection)
        .order_by("id")
        .values()
    )
    if {row["slug"] for row in definitions} != {
        row["strategy_slug"] for row in versions
    }:
        raise ValueError("Accumulation backup is missing a strategy definition.")
    return {"definitions": definitions, "versions": versions}


def _index(rows: Any, key: str = "id") -> dict[Any, dict[str, Any]]:
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Accumulation backup tables must contain objects.")
    result: dict[Any, dict[str, Any]] = {}
    for row in rows:
        value = row.get(key)
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            raise ValueError("Accumulation backup identity is missing or invalid.")
        if value in result:
            raise ValueError("Accumulation backup contains duplicate identities.")
        result[value] = row
    return result


def _fill_custody_version_defaults(row: dict[str, Any], schema_version: int) -> None:
    """Fill fields newer than the backup's schema with their era defaults.

    The recognized-fee record arrived with schema 5, the cross-check
    acknowledgment with schema 6 and the review revision counter with schema
    7; an older custody row never wrote them and must not read as
    incomplete. The revision is local optimistic-concurrency state, so an
    era without it starts from a fresh counter. The rows are normalized
    copies, so the filled values flow straight into the restore.
    """
    if schema_version < 5:
        row["recognized_fees_json"] = "[]"
    if schema_version < 6:
        row["cross_check_acknowledged_at_ms"] = None
    if schema_version < 7:
        row["revision"] = 0


def _custody_decimal_valid(raw: Any) -> bool:
    """A persisted custody quantity: finite, nonnegative, and displayable.

    The dashboard expands a persisted decimal to fixed-point notation
    synchronously, so an unbounded exponent or an oversized coefficient from
    a crafted or corrupted backup would stall the single instance on an
    ordinary status request. The bound is the canonical writer's OUTPUT
    space (custody_quantity_bounded), not its input length: a fold-written
    column can legally exceed the writer's 128-character input bound, and
    rejecting it at restore would false-positive on a legitimate row.
    """
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return False
    return custody_quantity_bounded(value)


def _validate_custody_values(row: dict[str, Any]) -> None:
    """A custody row must be semantically sound, not just field-complete.

    A ledger or fee record the fold and the close readers would reject is
    restored as-is only to fail the operator's next exit; the backup is the
    last point where the restore can still say no.
    """
    if not custody_ledger_valid(row["ledger_json"]):
        raise ValueError("Accumulation custody ledger is malformed.")
    if not recognized_fees_valid(row["recognized_fees_json"]):
        raise ValueError("Accumulation custody fee record is malformed.")
    if (
        type(row["revision"]) is not int
        or isinstance(row["revision"], bool)
        or row["revision"] < 0
    ):
        raise ValueError("Accumulation custody revision is invalid.")
    for field in ("off_exchange_base", "custody_fee_base", "dust_tolerance"):
        if not _custody_decimal_valid(row[field]):
            raise ValueError(f"Accumulation custody value {field} is invalid.")
    if row["state"] not in CUSTODY_STATES:
        raise ValueError("Accumulation custody state is invalid.")
    # No production writer emits a total or fee the fold's own
    # re-derivation from the same entries would not reproduce (see
    # custody_totals_disagree), so the restore - the only surface with
    # no guaranteed fold behind it, a post-restore history outage may
    # never run one - demands exact agreement in both directions: an
    # overstatement releases the latch over coins still off-exchange,
    # an understatement is read as-is by the exit gates (the alert-only
    # cross-check may stay silent through the outage). Deferred import:
    # custody imports exchange, which imports lifecycle, which this
    # backup path serves.
    from service.accumulation.custody import custody_totals_disagree

    if custody_totals_disagree(
        custody_ledger_entries(row["ledger_json"]),
        Decimal(str(row["off_exchange_base"])),
        Decimal(str(row["custody_fee_base"])),
    ):
        raise ValueError("Accumulation custody totals do not match its ledger.")


def validate_accumulation_backup(
    tables: dict[str, Any],
    intents: list[dict[str, Any]],
    dependencies: Any,
    config_rows: list[dict[str, Any]] | None = None,
    *,
    schema_version: int,
) -> dict[str, Any]:
    """Reject missing ownership/dependencies before replacing any persisted data."""
    has_accumulation = any(tables.get(name) for name in ACCUMULATION_TABLE_MODELS)
    has_accumulation |= bool(referenced_versions({}, config_rows))
    holdings = tables["open_trades"]
    has_accumulation |= any(
        row.get("lifecycle_mode") == "accumulation" for row in holdings
    )
    if not has_accumulation:
        return {"definitions": [], "versions": []}
    if not isinstance(dependencies, dict):
        raise ValueError("Accumulation backup requires pinned strategy dependencies.")
    definitions = _index(dependencies.get("definitions"), "slug")
    versions = _index(dependencies.get("versions"))
    if referenced_versions(tables, config_rows) != set(versions):
        raise ValueError("Accumulation backup has missing or unrelated strategy pins.")
    for version in versions.values():
        if version.get("strategy_slug") not in definitions:
            raise ValueError("Accumulation strategy definition is missing.")
    indexes = {name: _index(tables[name]) for name in ACCUMULATION_TABLE_MODELS}
    for row in indexes["accumulation_custody"].values():
        _fill_custody_version_defaults(row, schema_version)
    for name, rows in indexes.items():
        required = set(ACCUMULATION_TABLE_MODELS[name]._meta.fields_db_projection)
        if any(set(row) != required for row in rows.values()):
            raise ValueError("Accumulation backup record is incomplete or unsupported.")
    for row in indexes["accumulation_custody"].values():
        _validate_custody_values(row)
    holding_index = _index(holdings)
    placement_index = _index(tables["placement_intents"] + intents)
    activations = indexes["accumulation_activations"]
    opportunities = indexes["accumulation_opportunities"]
    linked_holdings: set[int] = set()
    symbols: set[str] = set()
    for activation in activations.values():
        UUID(activation["id"])
        UUID(activation["generation"])
        AccumulationLifecycle(activation["state"])
        symbol = activation["symbol"]
        if symbol in symbols or not activation.get("account_scope"):
            raise ValueError("Accumulation backup ownership is ambiguous.")
        symbols.add(symbol)
        holding_id = activation.get("holding_id")
        if holding_id is not None:
            holding = holding_index.get(holding_id)
            if (
                holding is None
                or holding.get("lifecycle_mode") != "accumulation"
                or holding["symbol"] != symbol
                or holding_id in linked_holdings
            ):
                raise ValueError("Accumulation holding ownership is invalid.")
            linked_holdings.add(holding_id)
    if linked_holdings != {
        row["id"] for row in holdings if row.get("lifecycle_mode") == "accumulation"
    }:
        raise ValueError("Accumulation holding is missing its activation.")
    owners: dict[int, str] = {}
    for name, rows in indexes.items():
        if name == "accumulation_activations":
            continue
        for row in rows.values():
            if name == "accumulation_attempts":
                opportunity = opportunities.get(row.get("opportunity_id"))
                if opportunity is None:
                    raise ValueError("Accumulation attempt is missing its opportunity.")
                activation_id = opportunity["activation_id"]
            else:
                activation_id = row.get("activation_id")
            activation = activations.get(activation_id)
            if activation is None:
                raise ValueError("Accumulation record is missing its activation.")
            placement_id = row.get("placement_id")
            if placement_id is not None:
                placement = placement_index.get(placement_id)
                if placement is None or placement.get("symbol") != activation["symbol"]:
                    raise ValueError("Accumulation placement ownership is invalid.")
                if name in {
                    "accumulation_attempts",
                    "accumulation_lifecycle_operations",
                }:
                    if placement_id in owners:
                        raise ValueError("Accumulation placement has multiple owners.")
                    owners[placement_id] = activation_id
    custody_owners: set[Any] = set()
    for row in indexes["accumulation_custody"].values():
        activation_id = row["activation_id"]
        if activation_id in custody_owners:
            raise ValueError("Accumulation backup holds two custody rows.")
        custody_owners.add(activation_id)
    for row in indexes["accumulation_fill_checkpoints"].values():
        if owners.get(row["placement_id"]) != row["activation_id"]:
            raise ValueError("Accumulation checkpoint is missing its placement owner.")
    return dependencies


async def restore_strategy_dependencies(
    dependencies: dict[str, Any], connection: BaseDBAsyncClient
) -> None:
    """Merge exact immutable pins or abort the enclosing restore transaction."""
    for row in dependencies["versions"]:
        existing = await model.StrategyVersion.get_or_none(id=row["id"]).using_db(
            connection
        )
        named = await model.StrategyVersion.get_or_none(
            strategy_slug=row["strategy_slug"], version=row["version"]
        ).using_db(connection)
        if existing is not None or named is not None:
            if (
                existing is None
                or named is None
                or existing.id != named.id
                or any(
                    getattr(existing, key) != row[key]
                    for key in (
                        "strategy_slug",
                        "version",
                        "ir_json",
                        "validation_json",
                        "explanation",
                    )
                )
            ):
                raise ValueError(
                    "Restored strategy pin conflicts with the local strategy catalog."
                )
            continue
        await model.StrategyVersion.create(
            using_db=connection,
            created_at=datetime.fromisoformat(row["created_at"]),
            activated_at=(
                datetime.fromisoformat(row["activated_at"])
                if row.get("activated_at") is not None
                else None
            ),
            **{
                key: row[key]
                for key in (
                    "id",
                    "strategy_slug",
                    "version",
                    "ir_json",
                    "validation_json",
                    "explanation",
                )
            },
        )
    for row in dependencies["definitions"]:
        if (
            await model.StrategyDefinition.filter(slug=row["slug"])
            .using_db(connection)
            .exists()
        ):
            continue
        # A portable pin is not permission to publish a catalog default.
        await model.StrategyDefinition.create(
            using_db=connection,
            slug=row["slug"],
            name=row["name"],
            description=row.get("description"),
            active_version=None,
        )


def safe_accumulation_row(table: str, row: dict[str, Any]) -> dict[str, Any]:
    """Pause restored ownership and invalidate pending executable commands."""
    row = dict(row)
    if table == "accumulation_activations":
        if row["state"] == "enabled":
            row["state"] = "paused"
        row["explicitly_paused"] = True
        row["reason"] = "restore_validation_required"
        row["revision"] += 1
    elif table == "accumulation_lifecycle_operations" and row["status"] == "pending":
        row["status"] = "quarantined"
        row["reason"] = "restore_validation_required"
    elif table == "open_trades" and row.get("lifecycle_mode") == "accumulation":
        row["automation_paused"] = True
    return row
