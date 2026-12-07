"""Bounded routine return accounting; historical rebuilds are maintenance work."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Any

import model
from service.accumulation.contracts import (
    AccumulationStateError,
    canonical_decimal,
    parse_recognized_fees,
)
from service.accumulation.custody import recognize_custody_fees
from service.accumulation.imports import RETURN_BASES


async def record_return_delta(
    activation: Any,
    inventory: Any,
    delta: dict[str, Any],
    *,
    side: str,
    timestamp_ms: int,
    connection: Any,
) -> None:
    """Update derived totals in the caller's fill transaction, exactly once."""
    totals = await model.AccumulationReturnTotals.get_or_none(
        activation=activation
    ).using_db(connection)
    if totals is None:
        if (
            await model.AccumulationFillCheckpoint.filter(activation=activation)
            .using_db(connection)
            .exists()
        ) or (
            await model.AccumulationLifecycleOperation.filter(
                activation=activation,
                status="applied",
                request_json__contains='"_csv_deal_id"',
            )
            .using_db(connection)
            .exists()
        ):
            # Portable/older history requires one maintenance rebuild first.
            # The custody fee is still recognized here: the rebuild re-books
            # realized from execution evidence alone, which carries no fee,
            # so a fee left pending would vanish from lifetime P&L.
            await _recognize_close_custody_fee(
                activation,
                inventory,
                delta,
                side=side,
                timestamp_ms=timestamp_ms,
                connection=connection,
            )
            return
        totals = await model.AccumulationReturnTotals.create(
            using_db=connection, activation=activation
        )
    totals.provenance_complete &= inventory.basis_provenance in RETURN_BASES
    totals.last_quantity, totals.last_cost = (
        inventory.quantity,
        inventory.remaining_cost,
    )
    if side == "buy" and totals.contributed_quote is not None:
        with localcontext() as context:
            context.prec = 512
            totals.contributed_quote = format(
                Decimal(totals.contributed_quote)
                + Decimal(canonical_decimal(delta["quote_cost"])),
                "f",
            )
    if side == "sell":
        if delta["allocated_basis"] is None:
            totals.provenance_complete = False
        else:
            with localcontext() as context:
                context.prec = 512
                quote = activation.symbol.split("/")[1]
                profit = (
                    Decimal(canonical_decimal(delta["quote_cost"]))
                    - Decimal(canonical_decimal(delta["fees"].get(quote, "0")))
                    - Decimal(canonical_decimal(delta["allocated_basis"]))
                )
                try:
                    date = (
                        datetime.fromtimestamp(timestamp_ms / 1000, timezone.utc)
                        .date()
                        .isoformat()
                    )
                except (ValueError, OverflowError, OSError):
                    date = None
                    totals.history_complete = False
                # A full close recognizes the accumulated custody transfer
                # fees as an explicit realized cost, mirroring the
                # execution-fee deduction above; the cycle is then reset.
                fee_quote = await _recognize_close_custody_fee(
                    activation,
                    inventory,
                    delta,
                    side=side,
                    timestamp_ms=timestamp_ms,
                    connection=connection,
                )
                if fee_quote is not None:
                    profit -= fee_quote
                totals.realized_quote = format(
                    Decimal(totals.realized_quote) + profit, "f"
                )
                if date is not None:
                    day, _ = await model.AccumulationReturnDay.get_or_create(
                        activation=activation, date=date, using_db=connection
                    )
                    day.profit = format(Decimal(day.profit) + profit, "f")
                    await day.save(using_db=connection)
    await totals.save(using_db=connection)


async def _recognize_close_custody_fee(
    activation: Any,
    inventory: Any,
    delta: dict[str, Any],
    *,
    side: str,
    timestamp_ms: int,
    connection: Any,
) -> Decimal | None:
    """Recognize the accumulated custody transfer fee on a full close.

    Returns the quote-denominated charge recognized, or None when nothing
    was recognized. The durable record (the ledger mark, the
    recognized_fees append, the zeroed fee base) is what makes the charge
    survive a rebuild: the totals are rebuildable from execution evidence
    alone, which carries no fee, so a fee recognized without its record
    would silently drop out of lifetime P&L on the next rebuild.
    """
    if side != "sell" or Decimal(inventory.quantity) != 0:
        return None
    custody = await model.AccumulationCustody.get_or_none(
        activation=activation
    ).using_db(connection)
    if custody is None or Decimal(custody.custody_fee_base) <= 0:
        return None
    fee_base = Decimal(custody.custody_fee_base)
    try:
        # The fee is base-denominated and the profit is quote-denominated:
        # convert at this close's mark.
        mark = Decimal(canonical_decimal(delta["quote_cost"])) / Decimal(
            canonical_decimal(delta["filled"])
        )
    except (KeyError, ValueError, ArithmeticError, AccumulationStateError):
        mark = None
    if mark is None or mark <= 0:
        # No sell mark to price the fee with: leave it unrecognized rather
        # than deduct it in the wrong unit.
        return None
    try:
        date = (
            datetime.fromtimestamp(timestamp_ms / 1000, timezone.utc).date().isoformat()
        )
    except (ValueError, OverflowError, OSError):
        date = None
    if date is None:
        # A dateless charge cannot be durably recorded: the recognized
        # record is keyed by its date, so without one it would be lost in
        # the next rebuild and the fee would vanish from lifetime P&L.
        # Leave it pending for a later dated close or the archive path.
        logging.warning(
            "Custody close fee left unrecognized: the fill has no "
            "convertible timestamp. activation=%s fee_base=%s",
            activation.id,
            fee_base,
        )
        return None
    fee_quote = fee_base * mark
    ledger_json, _marked = recognize_custody_fees(custody.ledger_json, timestamp_ms)
    custody.ledger_json = ledger_json
    custody.custody_fee_base = "0"
    fees = parse_recognized_fees(custody.recognized_fees_json)
    fees.append({"date": date, "quote": format(fee_quote, "f")})
    custody.recognized_fees_json = json.dumps(fees, sort_keys=True)
    await custody.save(using_db=connection)
    return fee_quote
