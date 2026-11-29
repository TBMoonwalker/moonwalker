"""Hardware-wallet custody detection for accumulation holdings.

Observes the venue's own withdrawal/deposit history (read-only), latches the
off-exchange total behind a finality debounce, reverts moves that fail,
clears fee residuals within the dust tolerance, and surfaces balance
cross-check mismatches. Nothing in this module can move coins: the custody
path is read-only by construction, and a regression test asserts the
invariant across the custody modules.

Design record: docs/designs/accumulation-hardware-wallet-custody.md
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import uuid4

import helper
import model
from service.accumulation.contracts import (
    OFF_EXCHANGE_CUSTODY_ACTIVE,
    AccumulationStateError,
    canonical_decimal,
)
from service.accumulation.custody_notifications import (
    build_custody_payload,
    notify_accumulation_custody,
)
from service.accumulation.exchange import AccumulationExchangeAdapter
from service.accumulation.movements import (
    MOVEMENT_IN,
    MOVEMENT_OUT,
    STATUS_FAILED,
    STATUS_FINAL,
    AccountMovement,
)
from service.database import run_sqlite_write_with_retry
from service.lifecycle_mutation import lifecycle_mutation_coordinator
from tortoise.transactions import in_transaction

logging = helper.LoggerFactory.get_logger("logs/accumulation.log", "accumulation")

# The operator's chain is BTC; 60 minutes is 6+ confirmations
# (decision recorded 2026-11-26). A move counts only after it has been final
# and stable across this horizon, and the re-check set is bounded by it.
CUSTODY_FINALITY_HORIZON_MS = 60 * 60 * 1_000
# New-event poll cadence (decision: 60-120 s).
CUSTODY_POLL_MS = 90 * 1_000
# Balance cross-check cadence (decision: 15-30 min).
CUSTODY_CROSS_CHECK_MS = 15 * 60 * 1_000
# Residual fallback when the venue publishes no fee config and no fee evidence.
CUSTODY_EPSILON = "0.00000001"

CUSTODY_STATE_NONE = "none"
CUSTODY_STATE_ACTIVE = "active"
CUSTODY_STATE_RETURNING = "returning"
CUSTODY_STATE_DUST_PENDING = "dust_pending"

CUSTODY_ACTION = "custody_move"
CUSTODY_REASONS = frozenset(
    {"custody_latched", "custody_returned", "custody_reverted", "custody_cleared"}
)


class AccumulationCustodyBlockedError(AccumulationStateError):
    """A sale cannot be authorized while base sits off-exchange beyond tolerance."""

    def __init__(self) -> None:
        super().__init__(OFF_EXCHANGE_CUSTODY_ACTIVE)
        self.reason = OFF_EXCHANGE_CUSTODY_ACTIVE


@dataclass(frozen=True)
class CustodyLedgerEvent:
    """One latch flip that needs a durable audit record and a notification."""

    kind: str  # latched | returned | reverted | cleared
    movement_id: str
    txid: str | None
    amount: str
    fee: str
    off_exchange_base: str
    residual: str | None = None


@dataclass(frozen=True)
class CustodyObservation:
    """One completed custody poll for the runtime status surface."""

    symbol: str
    capability: bool
    state: str
    latched: bool
    off_exchange_base: str
    dust_tolerance: str
    custody_fee_base: str
    latched_since_ms: int | None
    last_movement_id: str | None
    last_movement_txid: str | None
    cross_check: str | None
    observed_at_ms: int


def _ledger(raw: str) -> list[dict[str, Any]]:
    """Parse the append-only ledger; corrupt evidence is dropped, never guessed."""
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [
        entry for entry in value if isinstance(entry, dict) and "movement_id" in entry
    ]


def _outstanding(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        entry
        for entry in entries
        if entry.get("counted")
        and not entry.get("internal")
        and not entry.get("cleared")
    ]


def _off_exchange_total(entries: list[dict[str, Any]]) -> Decimal:
    total = Decimal(0)
    for entry in _outstanding(entries):
        amount = Decimal(entry["amount"])
        total += amount if entry["direction"] == MOVEMENT_OUT else -amount
    return total


def _custody_fee_total(entries: list[dict[str, Any]]) -> Decimal:
    return sum(
        (
            Decimal(entry.get("fee", "0"))
            for entry in entries
            if entry.get("counted") and not entry.get("internal")
        ),
        Decimal(0),
    )


def derive_custody_state(entries: list[dict[str, Any]], dust_tolerance: str) -> str:
    """Presentation-only state; the latch keys off the threshold, never this."""
    total = max(_off_exchange_total(entries), Decimal(0))
    tolerance = Decimal(dust_tolerance)
    if total > tolerance:
        returning = any(
            entry.get("counted")
            and not entry.get("internal")
            and entry["direction"] == MOVEMENT_IN
            for entry in entries
        )
        return CUSTODY_STATE_RETURNING if returning else CUSTODY_STATE_ACTIVE
    if total > 0:
        return CUSTODY_STATE_DUST_PENDING
    return CUSTODY_STATE_NONE


def reconcile_custody_ledger(
    entries: list[dict[str, Any]],
    movements: list[AccountMovement],
    *,
    now_ms: int,
    horizon_ms: int,
    dust_tolerance: str,
) -> tuple[list[dict[str, Any]], list[CustodyLedgerEvent]]:
    """Fold fresh venue evidence into the ledger; return the latch flips.

    Pure and deterministic: a move counts only while final and stable across
    the debounce horizon; an internal move is recorded but never latches; a
    final move that later fails is reverted out of the total; a residual
    within the tolerance is cleared (retained in the ledger, total reset to
    zero) so it cannot re-latch a subsequent move.
    """
    entries = [dict(entry) for entry in entries]
    by_id = {str(entry["movement_id"]): entry for entry in entries}
    tolerance = Decimal(dust_tolerance)
    events: list[CustodyLedgerEvent] = []

    def snapshot() -> Decimal:
        return _off_exchange_total(entries)

    for movement in movements:
        entry = by_id.get(movement.movement_id)
        if entry is None:
            entry = {
                "movement_id": movement.movement_id,
                "txid": movement.txid,
                "direction": movement.direction,
                "amount": movement.amount,
                "fee": movement.fee,
                "internal": movement.internal,
                "first_seen_ms": now_ms,
                "observed_ms": movement.observed_at_ms,
                "status": movement.status,
                "final_since_ms": now_ms if movement.status == STATUS_FINAL else None,
                "counted": False,
            }
            by_id[movement.movement_id] = entry
            entries.append(entry)
        elif movement.txid and not entry.get("txid"):
            entry["txid"] = movement.txid
        if entry.get("internal") or movement.internal:
            continue  # On-exchange moves are recorded, never latched.
        if movement.status != entry["status"]:
            if movement.status == STATUS_FAILED:
                entry["status"] = STATUS_FAILED
                if entry["counted"]:
                    entry["counted"] = False
                    entry["reverted_ms"] = now_ms
                    events.append(
                        CustodyLedgerEvent(
                            kind="reverted",
                            movement_id=movement.movement_id,
                            txid=movement.txid or entry.get("txid"),
                            amount=movement.amount,
                            fee=movement.fee,
                            off_exchange_base=str(snapshot()),
                        )
                    )
            elif movement.status == STATUS_FINAL:
                entry["status"] = STATUS_FINAL
                if entry.get("final_since_ms") is None:
                    entry["final_since_ms"] = now_ms
            else:
                entry["status"] = movement.status

    before = snapshot()

    for entry in entries:
        if (
            entry.get("internal")
            or entry.get("counted")
            or entry["status"] != STATUS_FINAL
        ):
            continue
        final_since = entry.get("final_since_ms")
        if final_since is None or now_ms - int(final_since) < horizon_ms:
            continue
        entry["counted"] = True
        entry["counted_ms"] = now_ms

    after = snapshot()
    if after < 0:
        # A deposit beyond the withdrawn amount: the surplus is the operator's
        # own on-exchange coins. Close the cycle; the cross-check surfaces it.
        for entry in _outstanding(entries):
            entry["cleared"] = True
            entry["cleared_ms"] = now_ms
        after = Decimal(0)

    if before <= tolerance < after:
        latched = next(
            (
                entry
                for entry in _outstanding(entries)
                if entry["direction"] == MOVEMENT_OUT
                and entry.get("counted_ms") == now_ms
            ),
            None,
        )
        if latched is not None:
            events.append(
                CustodyLedgerEvent(
                    kind="latched",
                    movement_id=latched["movement_id"],
                    txid=latched.get("txid"),
                    amount=latched["amount"],
                    fee=latched.get("fee", "0"),
                    off_exchange_base=str(after),
                )
            )
    elif before > tolerance >= after:
        if after > 0:
            # Dedicated custody-clearing rule: the fee residual is retained in
            # the ledger as the cleared event; only the running total resets.
            for entry in _outstanding(entries):
                entry["cleared"] = True
                entry["cleared_ms"] = now_ms
            events.append(
                CustodyLedgerEvent(
                    kind="cleared",
                    movement_id="",
                    txid=None,
                    amount=str(after),
                    fee="0",
                    off_exchange_base="0",
                    residual=str(after),
                )
            )
        else:
            returned = next(
                (
                    entry
                    for entry in entries
                    if entry.get("counted")
                    and not entry.get("internal")
                    and entry["direction"] == MOVEMENT_IN
                    and entry.get("counted_ms") == now_ms
                ),
                None,
            )
            if returned is not None:
                events.append(
                    CustodyLedgerEvent(
                        kind="returned",
                        movement_id=returned["movement_id"],
                        txid=returned.get("txid"),
                        amount=returned["amount"],
                        fee=returned.get("fee", "0"),
                        off_exchange_base="0",
                    )
                )
    return entries, events


def _serialize(entries: list[dict[str, Any]]) -> str:
    return json.dumps(entries, sort_keys=True, separators=(",", ":"))


class AccumulationCustodyDetector:
    """Drive one debounced custody poll per activation from the runtime tick."""

    def __init__(self, adapter: AccumulationExchangeAdapter) -> None:
        self.adapter = adapter
        self._next_poll_ms: dict[str, int] = {}
        self._next_cross_check_ms: dict[str, int] = {}

    def prune(self, symbols: set[str]) -> None:
        """Forget cadence state for activations that no longer exist."""
        for mapping in (self._next_poll_ms, self._next_cross_check_ms):
            for key in [key for key in mapping if key not in symbols]:
                del mapping[key]

    async def observe(
        self, activation: model.AccumulationActivation, config: dict[str, Any]
    ) -> CustodyObservation | None:
        """Run one custody poll; None when not yet due or gated off.

        Dry run is a full no-op (no poll, no rows, no latch, no notification);
        a capability-less venue disables detection without touching the row;
        a row observed under another credential scope is reset, never carried
        across accounts.
        """
        now = self.adapter.clock_ms()
        symbol = activation.symbol
        if now < self._next_poll_ms.get(symbol, 0):
            return None
        if config.get("dry_run", True) is True:
            return None
        self._next_poll_ms[symbol] = now + CUSTODY_POLL_MS
        try:
            scope = await self.adapter.account_scope(config)
            if activation.account_scope != scope:
                return None  # Another credential owns this activation.
            if not await self.adapter.movement_capability(config, symbol):
                return CustodyObservation(
                    symbol=symbol,
                    capability=False,
                    state=CUSTODY_STATE_NONE,
                    latched=False,
                    off_exchange_base="0",
                    dust_tolerance="0",
                    custody_fee_base="0",
                    latched_since_ms=None,
                    last_movement_id=None,
                    last_movement_txid=None,
                    cross_check=None,
                    observed_at_ms=now,
                )
            row = await model.AccumulationCustody.get_or_none(
                activation_id=activation.id
            )
            reset = (
                row is None or row.scope != scope or row.venue != config.get("exchange")
            )
            entries = [] if reset else _ledger(row.ledger_json)
            cursor = now if reset else int(row.last_seen_cursor)
            tolerance = None if reset else (row.dust_tolerance or None)
            # A stale baseline re-anchors: moves in the gap are out of scope,
            # the balance cross-check remains the standing backstop.
            if now - cursor > 2 * CUSTODY_FINALITY_HORIZON_MS:
                cursor = now
            since = max(0, min(cursor, now) - CUSTODY_FINALITY_HORIZON_MS)
            movements = await self.adapter.account_movements(config, symbol, since)
            if tolerance is None:
                tolerance = await self._resolve_tolerance(config, symbol, movements)
            old_serialized = "[]" if reset else _serialize(entries)
            entries, events = reconcile_custody_ledger(
                entries,
                movements,
                now_ms=now,
                horizon_ms=CUSTODY_FINALITY_HORIZON_MS,
                dust_tolerance=tolerance,
            )
            total = max(_off_exchange_total(entries), Decimal(0))
            state = derive_custody_state(entries, tolerance)
            latched = total > Decimal(tolerance)
            serialized = _serialize(entries)
            cursor_next = max(cursor, now)
            changed = (
                reset
                or serialized != old_serialized
                or cursor_next != (row.last_seen_cursor if row is not None else 0)
            )
            if changed:
                written = await self._persist(
                    activation,
                    config,
                    scope,
                    entries=serialized,
                    tolerance=tolerance,
                    total=total,
                    state=state,
                    latched=latched,
                    fee_total=_custody_fee_total(entries),
                    cursor=cursor_next,
                    events=events,
                    now=now,
                )
                if not written:
                    self._next_poll_ms[symbol] = now + CUSTODY_POLL_MS // 3
                    return None
            for event in events:
                await self._notify_event(event, symbol, activation, config)
            cross_check = None
            if now >= self._next_cross_check_ms.get(symbol, 0):
                self._next_cross_check_ms[symbol] = now + CUSTODY_CROSS_CHECK_MS
                cross_check = await self._cross_check(
                    activation, config, symbol, total, tolerance, now
                )
            last = max(
                (entry for entry in entries if entry.get("observed_ms")),
                key=lambda entry: entry["observed_ms"],
                default=None,
            )
            return CustodyObservation(
                symbol=symbol,
                capability=True,
                state=state,
                latched=latched,
                off_exchange_base=canonical_decimal(str(total)),
                dust_tolerance=canonical_decimal(tolerance),
                custody_fee_base=canonical_decimal(str(_custody_fee_total(entries))),
                latched_since_ms=(
                    now if latched else (row.latched_since_ms if row else None)
                ),
                last_movement_id=str(last["movement_id"]) if last else None,
                last_movement_txid=last.get("txid") if last else None,
                cross_check=cross_check,
                observed_at_ms=now,
            )
        except AccumulationStateError:
            self._next_poll_ms[symbol] = now + CUSTODY_POLL_MS // 3
            raise

    async def _persist(
        self,
        activation: model.AccumulationActivation,
        config: dict[str, Any],
        scope: str,
        *,
        entries: str,
        tolerance: str,
        total: Decimal,
        state: str,
        latched: bool,
        fee_total: Decimal,
        cursor: int,
        events: list[CustodyLedgerEvent],
        now: int,
    ) -> bool:
        """Commit the row and the custody_move audit trail under the symbol lock."""

        async def persist() -> bool:
            async with in_transaction() as connection:
                row = await model.AccumulationCustody.get_or_none(
                    activation_id=activation.id
                ).using_db(connection)
                if row is None:
                    row = await model.AccumulationCustody.create(
                        using_db=connection,
                        activation=activation,
                        venue=str(config.get("exchange") or ""),
                        scope=scope,
                        dust_tolerance=tolerance,
                    )
                row.venue = str(config.get("exchange") or "")
                row.scope = scope
                row.off_exchange_base = canonical_decimal(str(total))
                row.custody_fee_base = canonical_decimal(str(fee_total))
                row.dust_tolerance = canonical_decimal(tolerance)
                row.last_seen_cursor = cursor
                row.state = state
                row.ledger_json = entries
                row.latched_since_ms = (
                    (row.latched_since_ms if latched and row.latched_since_ms else now)
                    if latched
                    else None
                )
                await row.save(using_db=connection)
                for event in events:
                    await model.AccumulationLifecycleOperation.create(
                        using_db=connection,
                        operation_id=f"custody-{uuid4().hex}",
                        activation=activation,
                        action=CUSTODY_ACTION,
                        request_json=json.dumps(
                            {
                                "event": event.kind,
                                "movement_id": event.movement_id,
                                "txid": event.txid,
                                "amount": event.amount,
                                "fee": event.fee,
                                "residual": event.residual,
                                "off_exchange_base": event.off_exchange_base,
                                "dust_tolerance": tolerance,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        status="applied",
                        previous_state=activation.state,
                        previous_paused=activation.explicitly_paused,
                        result_state=activation.state,
                        result_revision=activation.revision,
                        requested_quantity=event.amount,
                        reason=f"custody_{event.kind}",
                    )
                return True

        async with lifecycle_mutation_coordinator.mutation(
            activation.symbol
        ) as admitted:
            if not admitted:
                return False
            await run_sqlite_write_with_retry(persist, "updating accumulation custody")
            return True

    async def _notify_event(
        self,
        event: CustodyLedgerEvent,
        symbol: str,
        activation: model.AccumulationActivation,
        config: dict[str, Any],
    ) -> None:
        base = symbol.split("/")[0]
        messages = {
            "latched": (
                f"{event.amount} {base} moved off-exchange to a wallet; "
                f"sell for {symbol} is blocked until it returns."
            ),
            "returned": (
                f"{event.amount} {base} returned to the exchange; "
                f"sell for {symbol} is unblocked."
            ),
            "reverted": (
                f"move {event.txid or event.movement_id} was reverted/cancelled "
                f"- custody released for {symbol}."
            ),
            "cleared": (
                f"custody reconciled: {event.residual} {base} fee residual retained; "
                f"sell for {symbol} is unblocked."
            ),
        }
        payload = build_custody_payload(
            event.kind,
            symbol=symbol,
            base=base,
            message=messages.get(event.kind, f"custody {event.kind} for {symbol}."),
            movement_id=event.movement_id or None,
            txid=event.txid,
            amount=event.amount,
            off_exchange_base=event.off_exchange_base,
        )
        await notify_accumulation_custody(payload, config)

    async def _cross_check(
        self,
        activation: model.AccumulationActivation,
        config: dict[str, Any],
        symbol: str,
        total: Decimal,
        tolerance: str,
        now: int,
    ) -> str | None:
        """Standing backstop: a venue balance that no longer matches the ledger.

        A counted off-exchange total whose coins are back on the venue (an
        aged-out reversal or an operator deposit outside the bot) is always
        surfaced for reconcile; it is never silently ignored while the latch
        holds. A deficit (a UI sale or a missed move) is surfaced too, because
        the operator must be able to act on it.
        """
        if total <= 0 or activation.holding_id is None:
            return None
        holding = await model.OpenTrades.get_or_none(id=activation.holding_id)
        if holding is None:
            return None
        expected = max(Decimal(holding.accumulation_net_quantity) - total, Decimal(0))
        free, used, quantum = await self.adapter.custody_balance(config, symbol)
        venue = Decimal(free) + Decimal(used)
        check_tolerance = max(
            Decimal(tolerance),
            Decimal(quantum) if quantum and Decimal(quantum) > 0 else Decimal(0),
        )
        mismatch = None
        if venue > expected + check_tolerance:
            mismatch = "venue_surplus"
        elif venue < expected - check_tolerance:
            mismatch = "venue_deficit"
        # The persisted kind dedupes across restarts: a mismatch that already
        # surfaced is not re-alerted on the next cross-check cycle.
        row = await model.AccumulationCustody.get_or_none(activation_id=activation.id)
        previous = row.last_cross_check if row is not None else "none"
        if mismatch != previous:
            if row is not None:
                row.last_cross_check = mismatch or "none"
                row.last_cross_check_ms = now if mismatch else 0
                await row.save()
            if mismatch is not None:
                base = symbol.split("/")[0]
                payload = build_custody_payload(
                    "cross_check",
                    symbol=symbol,
                    base=base,
                    message=(
                        f"custody cross-check for {symbol}: venue base {venue} "
                        f"does not match the custody ledger (expected {expected}); "
                        f"reconcile before closing."
                    ),
                    venue_base=canonical_decimal(str(venue)),
                    expected_base=canonical_decimal(str(expected)),
                    off_exchange_base=canonical_decimal(str(total)),
                    mismatch=mismatch,
                )
                await notify_accumulation_custody(payload, config)
            elif previous is not None:
                logging.info(
                    "Custody cross-check resolved: symbol=%s previous=%s",
                    symbol,
                    previous,
                )
        return mismatch

    async def _resolve_tolerance(
        self,
        config: dict[str, Any],
        symbol: str,
        movements: list[AccountMovement],
    ) -> str:
        """Venue fee config at enable time, fee evidence, then the fixed epsilon."""
        venue_fee = await self.adapter.custody_fee_default(config, symbol)
        if venue_fee is not None and Decimal(venue_fee) > 0:
            return venue_fee
        evidence = [
            movement.fee
            for movement in movements
            if movement.direction == MOVEMENT_OUT
            and not movement.internal
            and movement.fee != "0"
        ]
        if evidence:
            return str(max(Decimal(value) for value in evidence))
        return CUSTODY_EPSILON
