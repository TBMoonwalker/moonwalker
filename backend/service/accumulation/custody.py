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

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

import helper
import model
from helper.utils import canonical_json
from service.accumulation.contracts import (
    CUSTODY_CROSS_CHECK_DEFICIT,
    CUSTODY_CROSS_CHECK_SURPLUS,
    CUSTODY_STATE_ACTIVE,
    CUSTODY_STATE_DUST_PENDING,
    CUSTODY_STATE_NONE,
    CUSTODY_STATE_RETURNING,
    OFF_EXCHANGE_CUSTODY_ACTIVE,
    AccumulationStateError,
    canonical_decimal,
    custody_ledger_entries,
    custody_ledger_totals,
    custody_ledger_valid,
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
from service.orders.contracts.lifecycle_mutation import lifecycle_mutation_coordinator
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

CUSTODY_ACTION = "custody_move"
CUSTODY_REASONS = frozenset(
    {
        "custody_latched",
        "custody_returned",
        "custody_reverted",
        "custody_cleared",
        "custody_reconciliation_absorbed",
    }
)


class AccumulationCustodyBlockedError(AccumulationStateError):
    """A sale cannot be authorized while base sits off-exchange beyond tolerance."""

    def __init__(self) -> None:
        super().__init__(OFF_EXCHANGE_CUSTODY_ACTIVE)
        self.reason = OFF_EXCHANGE_CUSTODY_ACTIVE


@dataclass(frozen=True)
class CustodyLedgerEvent:
    """One latch flip that needs a durable audit record and a notification."""

    kind: str  # latched | returned | reverted | cleared | reconciliation_absorbed
    movement_id: str
    txid: str | None
    amount: str
    fee: str
    off_exchange_base: str
    residual: str | None = None


@dataclass(frozen=True)
class _PersistedCustody:
    """The post-fold custody truth, computed under the symbol lock."""

    written: bool
    total: Decimal
    state: str
    latched: bool
    tolerance: str
    fee_total: Decimal
    cursor: int
    events: tuple[CustodyLedgerEvent, ...]
    force: bool
    latched_since_ms: int | None
    entries: tuple[dict[str, Any], ...]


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
    """Parse the append-only ledger through the shared contracts parser;
    corrupt evidence is dropped, never guessed."""
    return custody_ledger_entries(raw)


def _ledger_valid(raw: str) -> bool:
    """True when a stored ledger is readable and arithmetically complete.

    An unreadable container on an existing row is not an empty ledger: the
    fold must keep the last known threshold instead of releasing the latch.
    """
    return custody_ledger_valid(raw)


def _stored_decimal(raw: Any, fallback: Decimal) -> Decimal:
    """A persisted decimal column, falling back when it is unreadable."""
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError):
        return fallback
    return value if value.is_finite() else fallback


def _hold_last_known(row: model.AccumulationCustody, tolerance_default: str):
    """The cannot_fold hold: the last persisted threshold, the held
    cursor, and the forced cross-check - no save.

    The row is exactly the state the fold cannot trust (an unreadable
    ledger or a total the entries cannot explain) or cannot persist (a
    re-derivation the writer's expansion bound refuses), so the poll
    keeps what the row last proved: the latch holds on the last persisted
    total, the finality window stays in place, and the balance cross-check
    keeps running on the persisted evidence.
    """
    last_total = _stored_decimal(row.off_exchange_base, Decimal(0))
    last_tolerance = _stored_decimal(row.dust_tolerance, Decimal(tolerance_default))
    return _PersistedCustody(
        written=False,
        total=last_total,
        state=row.state,
        latched=last_total > last_tolerance,
        tolerance=row.dust_tolerance or tolerance_default,
        fee_total=_stored_decimal(row.custody_fee_base, Decimal(0)),
        cursor=int(row.last_seen_cursor),
        events=(),
        force=True,
        latched_since_ms=row.latched_since_ms,
        entries=(),
    )


def _outstanding(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        entry
        for entry in entries
        if entry.get("counted")
        and not entry.get("internal")
        and not entry.get("cleared")
    ]


def _off_exchange_total(entries: list[dict[str, Any]]) -> Decimal:
    """The shared contracts fold (custody_ledger_totals); the detector and
    the operator commands must never disagree on this arithmetic."""
    return custody_ledger_totals(entries)[0]


def _custody_fee_total(entries: list[dict[str, Any]]) -> Decimal:
    """Fees the next close will still recognize; recognized fees stay out.
    The shared contracts fold (custody_ledger_totals) computes it with the
    off-exchange total in one pass."""
    return custody_ledger_totals(entries)[1]


def _recon_window(entries: list[dict[str, Any]]) -> tuple[bool, Decimal]:
    """The operator's reconciliation window: (open, covered pending total).

    A reconciliation entry is a standing delta between the venue evidence and
    the operator's declared off-exchange total, declared with the unsettled
    movements it already accounts for recorded in ``covered``. While any of
    those movements is still unsettled the window is open: the authoritative
    total is the counted total plus the still-pending covered movements,
    which equals the declared value by construction and stays continuous as
    each covered movement settles (it moves from the covered sum into the
    counted total). Once every covered movement has settled the window closes
    and the total is the counted total alone, so new movements follow the
    normal finality path.
    """
    by_id = {str(entry.get("movement_id")): entry for entry in entries}
    open_ = False
    covered_total = Decimal(0)
    seen: set[str] = set()
    for entry in entries:
        if not (
            entry.get("reconciliation")
            and entry.get("counted")
            and not entry.get("cleared")
        ):
            continue
        for movement_id in entry.get("covered") or []:
            key = str(movement_id)
            if key in seen:
                # A later reconciliation re-covers the same pending moves;
                # each move counts toward the window exactly once.
                continue
            seen.add(key)
            other = by_id.get(key)
            if other is None:
                continue
            if (
                other.get("internal")
                or other.get("counted")
                or other.get("cleared")
                or other.get("status") == STATUS_FAILED
            ):
                continue
            open_ = True
            amount = Decimal(other["amount"])
            covered_total += amount if other["direction"] == MOVEMENT_OUT else -amount
    return open_, covered_total


def _absorb_reconciliation_markers(
    entries: list[dict[str, Any]],
    tolerance: Decimal,
    now_ms: int,
) -> list[dict[str, Any]]:
    """Retire the live reconciliation markers the venue evidence has reproduced.

    A marker bridges the venue evidence to the operator's declaration: while
    its window is open the declaration stands, and once it closes the
    counted total already equals the declaration by construction. When the
    venue-only counted total (every counted move except the markers) then
    reaches the newest declaration within the dust tolerance, the venue
    evidence reproduces the declaration on its own and the marker stack has
    served its purpose. A fresh outbound move that counts in the same poll
    the context settles belongs to a new cycle, not the declared one: it is
    excluded from that comparison so the declaration retires on its own
    cycle's evidence and the fresh move latches normally. Once retired the
    marker is cleared, the reconciliation flag and
    the declared value kept as audit evidence - instead of staying counted
    forever, where it would keep offsetting every later move: a returned
    withdrawal and a fresh one would net against the stale delta, the
    surplus clearing would eat the fresh move, and the latch would release
    with coins still off-exchange.
    """
    live = [
        entry
        for entry in entries
        if entry.get("reconciliation")
        and entry.get("counted")
        and not entry.get("cleared")
    ]
    if not live:
        return []
    by_id = {str(entry.get("movement_id")): entry for entry in entries}
    # While any window is open the declaration is the operator's active
    # accounting; the markers stand down with the latch-flip events.
    for entry in live:
        for movement_id in entry.get("covered") or []:
            other = by_id.get(str(movement_id))
            if other is None:
                continue
            if not (
                other.get("internal")
                or other.get("counted")
                or other.get("cleared")
                or other.get("status") == STATUS_FAILED
            ):
                return []
    # The newest declaration is the current truth; the stack is retired only
    # when the venue evidence reproduces it, not an older declaration the
    # evidence has already moved past.
    newest = max(live, key=lambda entry: int(entry.get("first_seen_ms") or 0))
    try:
        declared = Decimal(newest.get("declared"))
    except (InvalidOperation, TypeError, ValueError):
        return []
    if not declared.is_finite():
        return []

    def venue_sum(skip_fresh_out: bool) -> Decimal:
        total = Decimal(0)
        for entry in _outstanding(entries):
            if entry.get("reconciliation"):
                continue
            if (
                skip_fresh_out
                and entry.get("counted_ms") == now_ms
                and entry["direction"] == MOVEMENT_OUT
            ):
                continue
            amount = Decimal(entry["amount"])
            total += amount if entry["direction"] == MOVEMENT_OUT else -amount
        return total

    venue = venue_sum(False)
    if abs(venue - declared) > tolerance:
        # The declared context can settle in this very poll (its return
        # counts) while a fresh withdrawal of a NEW cycle counts at the same
        # instant: the whole-poll net then carries the fresh move and misses
        # the declaration, so the marker would keep netting against the fresh
        # cycle - or the surplus clear would eat it with no latch. Judge the
        # declaration against the evidence that predates the fresh outbound
        # move: same-poll outbound entries are the new cycle, never the
        # declared context.
        venue = venue_sum(True)
    if abs(venue - declared) > tolerance:
        return []
    for entry in live:
        entry["cleared"] = True
        entry["cleared_ms"] = now_ms
    return live


def _authoritative_total(entries: list[dict[str, Any]]) -> tuple[Decimal, bool]:
    """(off-exchange total, reconciliation window open) for latch and column.

    The latch and the persisted total key off the operator's declaration
    while its window is open, and off the debounced counted total otherwise;
    the two agree by construction at the moment the window closes.
    """
    counted = _off_exchange_total(entries)
    open_, covered_total = _recon_window(entries)
    if open_:
        return max(counted + covered_total, Decimal(0)), True
    return max(counted, Decimal(0)), False


def custody_total_unexplained(
    entries: list[dict[str, Any]],
    stored_total: Decimal,
    stored_fee: Decimal,
) -> bool:
    """True when the persisted custody totals exceed the ledger evidence.

    No production writer persists a total or fee the entries cannot
    re-derive (the fold writes total and ledger atomically from the
    same entries, the reconciliation marker appends an entry with
    every declaration, the rebind reset zeros both together, and the
    close/archive fee recognition zeros the fee column in the same
    write). A stored total above the fold's own re-derivation is
    corruption, and the next ordinary fold or command re-derivation
    would persist the lower total, silently releasing the latch over
    coins still off-exchange.
    """
    total, _ = _authoritative_total(entries)
    fee_total = _custody_fee_total(entries)
    return stored_total > total or stored_fee > fee_total


def custody_totals_disagree(
    entries: list[dict[str, Any]],
    stored_total: Decimal,
    stored_fee: Decimal,
) -> bool:
    """True when the persisted custody totals differ from the ledger evidence.

    custody_total_unexplained keeps the one-directional check for the
    surfaces a self-healing fold stands behind (stored below the ledger
    heals toward the latch-engaged side on the next fold). The restore
    gate has no such fold guaranteed - a post-restore history outage may
    never run one - and every production writer persists the fold's own
    re-derivation verbatim (the fold writes total and ledger atomically
    from the same entries, the reconciliation command stores the
    re-derivation over its post-marker entry set - which equals the
    operator's declaration whenever the detector's 28-digit context
    round-trips it - the rebind reset zeros both together, and the
    close/archive fee recognition zeros the fee column in the same
    write), so a disagreement in either direction - an overstated total
    the latch would understate, or an understated total or fee a later
    cycle would silently have to raise - is corruption the backup can
    still refuse.
    """
    total, _ = _authoritative_total(entries)
    fee_total = _custody_fee_total(entries)
    return stored_total != total or stored_fee != fee_total


def recognize_custody_fees(ledger_json: str, at_ms: int) -> tuple[str, int]:
    """Mark every counted, unreturned fee as recognized at a close or archive.

    The detector recomputes the fee column from the ledger on every poll, so
    without this mark a reactivated position would sum the same transfer fees
    again and charge them on its next close. Returns the re-serialized ledger
    and the number of entries marked; the input is returned unchanged when
    nothing is marked.
    """
    entries = _ledger(ledger_json)
    marked = 0
    for entry in entries:
        if (
            entry.get("counted")
            and not entry.get("internal")
            and entry.get("fee_recognized_ms") is None
            and Decimal(entry.get("fee", "0")) != 0
        ):
            entry["fee_recognized_ms"] = at_ms
            marked += 1
    if marked:
        return _serialize(entries), marked
    return ledger_json, 0


def _unresolved_movements(
    entries: list[dict[str, Any]], now_ms: int | None = None
) -> list[dict[str, Any]]:
    """Moves the venue may still resolve.

    Their query window must stay open (see _next_cursor) and their presence
    suppresses the stale-baseline re-anchor, so a slow settlement can never
    age out of the evidence before its final status is observed. A counted
    move stays "unresolved" for one more finality horizon after it counts:
    venues can still report a rollback or a reversed final status inside that
    window, and the cursor must keep it in the fetch so a reversal of a
    counted move cannot escape the lookback. The pin survives the clear: a
    counted move that just cleared (its cycle closed, a fee residual
    retained) is exactly the state in which a rollback report would still
    arrive, so ``cleared`` ends the pin only for entries that never
    counted. With ``now_ms`` None (the legacy call shape) only
    never-counted moves are unresolved.
    """
    out: list[dict[str, Any]] = []
    for entry in entries:
        if (
            entry.get("internal")
            or entry.get("status") == STATUS_FAILED
            or (entry.get("cleared") and not entry.get("counted"))
        ):
            continue
        if entry.get("counted"):
            if now_ms is None:
                continue
            counted_ms = entry.get("counted_ms")
            if (
                type(counted_ms) is not int
                or now_ms - counted_ms >= CUSTODY_FINALITY_HORIZON_MS
            ):
                continue
        out.append(entry)
    return out


def _venue_timestamp(entry: dict[str, Any]) -> int:
    """The venue's own timestamp for a movement; the query window keys on it.

    The cursor must pin to this, not to when the bot first saw the move: the
    history fetch is filtered by the venue's ``since``, so a withdrawal first
    seen minutes after its venue timestamp would otherwise fall out of the
    results before the finality horizon and be counted from a single cached
    sighting.
    """
    observed = entry.get("observed_ms")
    if type(observed) is int and observed > 0:
        return observed
    return int(entry["first_seen_ms"])


def _next_cursor(cursor: int, entries: list[dict[str, Any]], now: int) -> int:
    """Advance the window, but never slide it past an unresolved movement.

    A withdrawal that stays pending past the moving 60-minute window must not
    age out before its final status is observed: the cursor pins the window
    start at the venue timestamp of the oldest move the venue has not settled,
    so the ``since``-filtered fetch keeps returning it until it is counted.
    """
    oldest = min(
        (
            _venue_timestamp(entry)
            for entry in _unresolved_movements(entries, now_ms=now)
        ),
        default=None,
    )
    advanced = max(cursor, now)
    if oldest is None:
        return advanced
    return min(advanced, oldest + CUSTODY_FINALITY_HORIZON_MS)


def derive_custody_state(entries: list[dict[str, Any]], dust_tolerance: str) -> str:
    """Presentation-only state; the latch keys off the threshold, never this."""
    total, _ = _authoritative_total(entries)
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

    Pure and deterministic: a move counts only while final, stable across
    the debounce horizon, and present in the current fetch (a cached final
    move the venue no longer returns is stale evidence and never counts);
    normalized evidence (amount, fee, internal classification) is refreshed
    on every sighting, never frozen at first sight; an internal move is
    recorded but never latches; a final move that later fails or loses
    finality is reverted out of the total and only its own clearing group
    reopens; a residual within the tolerance is cleared (retained in the
    ledger, total reset to zero) so it cannot re-latch a subsequent move;
    while an operator reconciliation window is open the venue residual
    clearing and the latch-flip events stand down, because the deficit or
    surplus is the operator's declared accounting, not venue evidence; once
    the venue-only counted total reproduces the newest declaration within the
    tolerance the reconciliation markers are absorbed (retired with a
    reconciliation_absorbed event), so a settled declaration cannot keep
    offsetting later moves.
    """
    entries = [dict(entry) for entry in entries]
    by_id = {str(entry["movement_id"]): entry for entry in entries}
    tolerance = Decimal(dust_tolerance)
    events: list[CustodyLedgerEvent] = []

    def snapshot() -> Decimal:
        return _off_exchange_total(entries)

    def revert(entry: dict[str, Any], movement: AccountMovement) -> None:
        """Reverse a counted entry; its own clearing group reopens as a unit.

        The residual-clear marks both sides of a transfer cycle ``cleared`` on
        the assumption that the cycle closed. If one side later fails (or
        loses finality), that assumption is void: the entries cleared in the
        same clearing event (the same ``cleared_ms`` group) are un-cleared so
        the surviving move's contribution comes back into the total and the
        latch can re-hold. Only that group reopens: clearing groups from
        unrelated, earlier cycles stay closed, so a reversal cannot
        resurrect their residuals and cancel a new withdrawal. Reconciliation
        markers in the group are never un-cleared: an absorbed declaration is
        operator authority, and its retirement is not a venue-residual
        assumption a failed move can void.
        """
        entry["counted"] = False
        entry["reverted_ms"] = now_ms
        if entry.get("cleared"):
            group_ms = entry.get("cleared_ms")
            for other in entries:
                if (
                    other.get("cleared")
                    and other.get("cleared_ms") == group_ms
                    and not other.get("reconciliation")
                ):
                    other["cleared"] = False
                    other["cleared_ms"] = None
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
        else:
            # Normalized evidence is refreshed on every sighting, never frozen
            # at first sight: a pending withdrawal is commonly first reported
            # without its fee, which the venue fills in at finality; a later
            # sighting can also correct the amount or the on-exchange
            # classification.
            if movement.txid and not entry.get("txid"):
                entry["txid"] = movement.txid
            if movement.internal and not entry.get("internal"):
                # An on-exchange move never latches: a counted move newly
                # classified internal is reverted out of the total (and its
                # clearing group reopens as a unit).
                entry["internal"] = True
                if entry.get("counted"):
                    revert(entry, movement)
            if movement.amount != entry["amount"]:
                entry["amount"] = movement.amount
                if entry.get("counted"):
                    # The venue corrected a counted record: the debounced
                    # total is stale. Un-count it; the fresh final sighting
                    # in this same poll re-counts it at the corrected amount.
                    revert(entry, movement)
            if movement.fee != entry["fee"] and entry.get("fee_recognized_ms") is None:
                # A recognized fee is frozen with its durable P&L record.
                entry["fee"] = movement.fee
        if entry.get("internal"):
            continue  # On-exchange moves are recorded, never latched.
        if movement.status != entry["status"]:
            if movement.status == STATUS_FAILED:
                entry["status"] = STATUS_FAILED
                entry["final_since_ms"] = None
                if entry["counted"]:
                    revert(entry, movement)
            elif movement.status == STATUS_FINAL:
                entry["status"] = STATUS_FINAL
                if entry.get("final_since_ms") is None:
                    entry["final_since_ms"] = now_ms
            else:
                # Losing finality restarts the full finality horizon on the
                # next final observation; a stale first-final timestamp would
                # count the move before the horizon had really elapsed. A
                # counted move losing finality is uncounted too: the venue
                # withdrew the final evidence, so a stale deposit can no
                # longer release the latch and a stale withdrawal can no
                # longer block a legitimate sale.
                entry["status"] = movement.status
                entry["final_since_ms"] = None
                if entry.get("counted"):
                    revert(entry, movement)

    before = snapshot()

    # A move counts only on fresh, matching final evidence: the venue may
    # have rolled a final move back, or the window may have moved past it.
    # Counting from a cached sighting alone would latch a vanished
    # withdrawal or release the latch on a vanished deposit.
    fresh_ids = {str(movement.movement_id) for movement in movements}

    for entry in entries:
        if (
            entry.get("internal")
            or entry.get("counted")
            or entry["status"] != STATUS_FINAL
        ):
            continue
        if str(entry["movement_id"]) not in fresh_ids:
            continue
        final_since = entry.get("final_since_ms")
        if final_since is None or now_ms - int(final_since) < horizon_ms:
            continue
        entry["counted"] = True
        entry["counted_ms"] = now_ms

    after = snapshot()
    # The operator's reconciliation window: while it is open the running
    # deficit or surplus is the operator's declared accounting, not venue
    # evidence, so the venue residual clearing and the latch-flip events
    # stand down; the declaration stays authoritative until the covered
    # movements settle or the operator reconciles again.
    recon_open, _ = _recon_window(entries)
    if not recon_open:
        # The venue evidence may have reproduced the operator's declaration
        # since the markers were written (the covered moves settled, a
        # withdrawn amount returned): retire the markers so the running
        # total follows the venue instead of the stale declared delta.
        absorbed = _absorb_reconciliation_markers(entries, tolerance, now_ms)
        if absorbed:
            after = snapshot()
            for entry in absorbed:
                events.append(
                    CustodyLedgerEvent(
                        kind="reconciliation_absorbed",
                        movement_id=entry["movement_id"],
                        txid=None,
                        amount=entry["amount"],
                        fee="0",
                        off_exchange_base=str(after),
                    )
                )
    if after < 0 and not recon_open:
        # A deposit beyond the withdrawn amount: the surplus is the operator's
        # own on-exchange coins. Close the cycle; the cross-check surfaces it.
        # Reconciliation entries are operator authority, never a venue
        # residual: they are never cleared, even after their window closes.
        for entry in _outstanding(entries):
            if not entry.get("reconciliation"):
                entry["cleared"] = True
                entry["cleared_ms"] = now_ms
        after = Decimal(0)

    if not recon_open and before <= tolerance < after:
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
    elif not recon_open and before > tolerance >= after:
        if after > 0:
            # Dedicated custody-clearing rule: the fee residual is retained in
            # the ledger as the cleared event; only the running total resets.
            # Reconciliation entries are operator authority, never a venue
            # residual: they are never cleared here either.
            for entry in _outstanding(entries):
                if entry.get("reconciliation"):
                    continue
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
    return canonical_json(entries)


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
            try:
                capable = await self.adapter.movement_capability(config, symbol)
            except Exception as exc:
                # A probe failure (transport or authentication error) must
                # not silence the balance backstop either: the balance read
                # is independent of the movement history, so a standing
                # mismatch keeps surfacing through a history-endpoint-only
                # outage. A backstop failure keeps the original failure
                # identity for the runtime marker.
                try:
                    await self._standing_cross_check(activation, config, symbol, now)
                except Exception:
                    logging.warning(
                        "Custody cross-check failed while the movement "
                        "capability probe was unavailable: symbol=%s",
                        symbol,
                        exc_info=True,
                    )
                raise exc
            if not capable:
                # The movement history is unavailable, but the balance
                # backstop is independent of it: a standing mismatch must
                # keep surfacing through the outage, not wait for it to end.
                cross_check = await self._standing_cross_check(
                    activation, config, symbol, now
                )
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
                    cross_check=cross_check,
                    observed_at_ms=now,
                )
            row = await model.AccumulationCustody.get_or_none(
                activation_id=activation.id
            )
            reset = (
                row is None or row.scope != scope or row.venue != config.get("exchange")
            )
            ledger_ok = reset or _ledger_valid(row.ledger_json)
            hint = [] if reset else _ledger(row.ledger_json)
            cursor = now if reset else int(row.last_seen_cursor)
            # A stale baseline re-anchors: moves in the gap are out of scope,
            # the balance cross-check (forced below) remains the standing
            # backstop. While a movement is still being resolved the window
            # must not slide past it, so no re-anchor then. An unreadable
            # ledger holds the window in place as well: re-anchoring would
            # declare the gap out of scope on evidence we cannot read.
            if (
                ledger_ok
                and not _unresolved_movements(hint, now_ms=now)
                and now - cursor > 2 * CUSTODY_FINALITY_HORIZON_MS
            ):
                cursor = now
            since = max(0, min(cursor, now) - CUSTODY_FINALITY_HORIZON_MS)
            try:
                movements = await self.adapter.account_movements(config, symbol, since)
            except Exception as exc:
                # The movement history is down: the balance backstop is
                # independent of it and must not go silent during exactly
                # the outage that creates deficits. A backstop failure keeps
                # the original failure identity for the runtime marker.
                try:
                    await self._standing_cross_check(activation, config, symbol, now)
                except Exception:
                    logging.warning(
                        "Custody cross-check failed while the movement "
                        "history was unavailable: symbol=%s",
                        symbol,
                    )
                raise exc
            tolerance = None if reset else (row.dust_tolerance or None)
            if tolerance is None:
                tolerance = await self._resolve_tolerance(config, symbol, movements)
            folded = await self._persist(
                activation,
                config,
                scope,
                movements=movements,
                tolerance_default=tolerance,
                now=now,
            )
            if folded is None:
                self._next_poll_ms[symbol] = now + CUSTODY_POLL_MS // 3
                return None
            for event in folded.events:
                await self._notify_event(
                    event, symbol, activation, config, folded.tolerance, folded.total
                )
            cross_check = None
            if now >= self._next_cross_check_ms.get(symbol, 0):
                cross_check = await self._cross_check(
                    activation,
                    config,
                    symbol,
                    folded.total,
                    folded.tolerance,
                    now,
                )
                # Advance only after the comparison completes: a failed
                # balance read retries on the next poll, and the persisted
                # force marker (cleared inside the check) survives restarts.
                self._next_cross_check_ms[symbol] = now + CUSTODY_CROSS_CHECK_MS
            last = max(
                (entry for entry in folded.entries if entry.get("observed_ms")),
                key=lambda entry: entry["observed_ms"],
                default=None,
            )
            return CustodyObservation(
                symbol=symbol,
                capability=True,
                state=folded.state,
                latched=folded.latched,
                off_exchange_base=canonical_decimal(str(folded.total)),
                dust_tolerance=canonical_decimal(folded.tolerance),
                custody_fee_base=canonical_decimal(str(folded.fee_total)),
                latched_since_ms=folded.latched_since_ms,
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
        movements: list[AccountMovement],
        tolerance_default: str,
        now: int,
    ) -> _PersistedCustody | None:
        """Fold the fetched movements under the symbol lock and commit the
        row and the custody_move audit trail.

        The row is re-read under the lock and the movements are folded into
        the fresh ledger (pure, movement_id-idempotent), so an operator
        custody command committed while the exchange I/O was in flight is
        never overwritten by a stale snapshot.
        """

        async def persist() -> _PersistedCustody:
            async with in_transaction() as connection:
                row = await model.AccumulationCustody.get_or_none(
                    activation_id=activation.id
                ).using_db(connection)
                venue = str(config.get("exchange") or "")
                reset = row is None or row.scope != scope or row.venue != venue
                # The fold cannot run on evidence it cannot trust: an
                # unreadable ledger, or a persisted total (or fee) the
                # entries cannot re-derive. No writer emits a quantity
                # the ledger cannot explain - entry-less or not - so
                # that row is corruption, and the ordinary fold would
                # persist the lower derived total and release the latch
                # over coins still off-exchange. Keep the last
                # persisted threshold (the latch holds), hold the
                # cursor, and force the cross-check; the operator's
                # reconcile command writes a fresh ledger.
                cannot_fold = False
                if row is not None and not reset:
                    if not _ledger_valid(row.ledger_json):
                        cannot_fold = True
                    else:
                        cannot_fold = custody_total_unexplained(
                            _ledger(row.ledger_json),
                            _stored_decimal(row.off_exchange_base, Decimal(0)),
                            _stored_decimal(row.custody_fee_base, Decimal(0)),
                        )
                if cannot_fold:
                    return _hold_last_known(row, tolerance_default)
                entries = [] if reset else _ledger(row.ledger_json)
                cursor = now if reset else int(row.last_seen_cursor)
                re_anchored = False
                if (
                    not _unresolved_movements(entries, now_ms=now)
                    and now - cursor > 2 * CUSTODY_FINALITY_HORIZON_MS
                ):
                    # Moves in the gap are out of scope; the forced
                    # cross-check surfaces anything they missed.
                    cursor = now
                    re_anchored = True
                # The force is durable while pending: a re-anchored baseline,
                # or a force carried over from a failed comparison, keeps the
                # marker set until the deficit comparison actually completes.
                # A vanished holding has no position to protect: no force.
                carried = (
                    bool(row.cross_check_force)
                    if row is not None
                    and not reset
                    and activation.holding_id is not None
                    else False
                )
                force = re_anchored or carried
                if row is None:
                    row = await model.AccumulationCustody.create(
                        using_db=connection,
                        activation=activation,
                        venue=venue,
                        scope=scope,
                    )
                row.venue = venue
                row.scope = scope
                # A new credential makes the old statement void: the
                # operator re-attests the key scope of the key they chose.
                row.key_scope_attested = False if reset else row.key_scope_attested
                row.attested_at_ms = None if reset else row.attested_at_ms
                tolerance = None if reset else (row.dust_tolerance or None)
                if tolerance is None:
                    tolerance = tolerance_default
                old_serialized = _serialize(entries)
                entries, events = reconcile_custody_ledger(
                    entries,
                    movements,
                    now_ms=now,
                    horizon_ms=CUSTODY_FINALITY_HORIZON_MS,
                    dust_tolerance=tolerance,
                )
                # Latch and persisted total key off the operator's declared
                # value while a reconciliation window is open, and off the
                # debounced counted total otherwise; the two agree when the
                # window closes.
                total, _ = _authoritative_total(entries)
                state = derive_custody_state(entries, tolerance)
                latched = total > Decimal(tolerance)
                # The fold cannot persist what the writer's contract
                # refuses: the 28-digit context sum of individually
                # in-contract venue amounts can re-derive a total (or
                # fee, or the venue-derived tolerance) whose canonical
                # expansion exceeds the bound, and raising here would
                # roll back the write on every poll with no operator
                # recovery - the reconcile command re-derives over the
                # same entries and fails the same way. Hold like the
                # corruption branch: keep the last persisted threshold
                # (the latch holds), hold the cursor, force the
                # cross-check until the entry leaves the finality window.
                try:
                    canonical_decimal(str(total))
                    canonical_decimal(str(_custody_fee_total(entries)))
                    canonical_decimal(tolerance)
                except ValueError:
                    return _hold_last_known(row, tolerance_default)
                serialized = _serialize(entries)
                cursor_next = _next_cursor(cursor, entries, now)
                latched_since_ms = (
                    (row.latched_since_ms if row.latched_since_ms else now)
                    if latched
                    else None
                )
                # Operator-visible change and fetch bookkeeping serve
                # different masters: the review revision must not move on
                # the latter.
                changed = reset or serialized != old_serialized
                bookkeeping_changed = cursor_next != int(
                    row.last_seen_cursor
                ) or force != bool(row.cross_check_force)
                if changed or bookkeeping_changed:
                    row.off_exchange_base = canonical_decimal(str(total))
                    row.custody_fee_base = canonical_decimal(
                        str(_custody_fee_total(entries))
                    )
                    row.dust_tolerance = canonical_decimal(tolerance)
                    row.last_seen_cursor = cursor_next
                    row.state = state
                    row.ledger_json = serialized
                    row.latched_since_ms = latched_since_ms
                    row.cross_check_force = force
                    # In steady state the cursor advances to now on every
                    # poll, and the force marker flaps around a re-anchor;
                    # neither is a custody change. Bumping the review
                    # revision with them would 409 an operator review that
                    # spans a poll with "the state changed while you were
                    # reviewing" although nothing they can see moved. The
                    # revision moves on an event (always operator-visible)
                    # or on the visible fields above; the cursor and the
                    # force marker save without a bump.
                    if changed or events:
                        row.revision += 1
                    await row.save(using_db=connection)
                    for event in events:
                        await model.AccumulationLifecycleOperation.create(
                            using_db=connection,
                            operation_id=f"custody-{uuid4().hex}",
                            activation=activation,
                            action=CUSTODY_ACTION,
                            request_json=canonical_json(
                                {
                                    "event": event.kind,
                                    "movement_id": event.movement_id,
                                    "txid": event.txid,
                                    "amount": event.amount,
                                    "fee": event.fee,
                                    "residual": event.residual,
                                    "off_exchange_base": event.off_exchange_base,
                                    "dust_tolerance": tolerance,
                                }
                            ),
                            status="applied",
                            previous_state=activation.state,
                            previous_paused=activation.explicitly_paused,
                            result_state=activation.state,
                            result_revision=activation.revision,
                            requested_quantity=event.amount,
                            reason=f"custody_{event.kind}",
                        )
                return _PersistedCustody(
                    written=changed or bookkeeping_changed,
                    total=total,
                    state=state,
                    latched=latched,
                    tolerance=tolerance,
                    fee_total=_custody_fee_total(entries),
                    cursor=cursor_next,
                    events=tuple(events),
                    # Force the cross-check only when an existing baseline
                    # re-anchored (a move may have been missed in the gap)
                    # or a previously forced comparison has not completed.
                    # A fresh row has no gap: an empty ledger with coins in
                    # transit is the expected state, not a discrepancy.
                    force=force,
                    latched_since_ms=latched_since_ms,
                    entries=tuple(entries),
                )

        async with lifecycle_mutation_coordinator.mutation(
            activation.symbol
        ) as admitted:
            if not admitted:
                return None
            return await run_sqlite_write_with_retry(
                persist, "updating accumulation custody"
            )

    async def _notify_event(
        self,
        event: CustodyLedgerEvent,
        symbol: str,
        activation: model.AccumulationActivation,
        config: dict[str, Any],
        tolerance: str,
        persisted_total: Decimal | None = None,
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
            "cleared": (
                f"custody reconciled: {event.residual} {base} fee residual retained; "
                f"sell for {symbol} is unblocked."
            ),
        }
        off_exchange_for_payload = event.off_exchange_base
        if event.kind == "reverted":
            # State-dependent: a revert only releases the sell gate if the
            # post-revert total actually drops to the tolerance. Saying
            # "custody released" while another move still holds the latch
            # would tell the operator to close over coins in cold storage.
            off_exchange = (
                Decimal(event.off_exchange_base)
                if event.off_exchange_base
                else Decimal(0)
            )
            if off_exchange > Decimal(tolerance):
                message = (
                    f"move {event.txid or event.movement_id} was "
                    f"reverted/cancelled, but {event.off_exchange_base} {base} "
                    f"is still off-exchange; sell for {symbol} stays blocked."
                )
            else:
                message = (
                    f"move {event.txid or event.movement_id} was "
                    f"reverted/cancelled - custody released for {symbol}."
                )
        elif event.kind == "reconciliation_absorbed":
            # State-dependent: absorption retires the operator's declared
            # delta once the venue evidence reproduces it; the sell gate
            # follows the post-absorption total, not the event itself.
            off_exchange = (
                Decimal(event.off_exchange_base)
                if event.off_exchange_base
                else Decimal(0)
            )
            if off_exchange > Decimal(tolerance):
                message = (
                    f"custody reconciliation absorbed: the venue evidence now "
                    f"matches your declaration, and {event.off_exchange_base} "
                    f"{base} is still off-exchange; sell for {symbol} stays "
                    f"blocked."
                )
            else:
                message = (
                    f"custody reconciliation absorbed: the venue evidence now "
                    f"matches your declaration for {symbol}; the ledger "
                    f"follows the venue."
                )
        elif event.kind in ("returned", "cleared"):
            # Ruling (b) 2026-12-09: the flip event alone does not prove the
            # sell gate opened. An outstanding reconciliation marker keeps
            # the persisted total - and the latch - engaged even when the
            # venue cycle cleared, so the message must follow the persisted
            # total instead of claiming "unblocked" over a still-blocked
            # position. The payload's off-exchange field must tell the same
            # story: event.off_exchange_base can be zero for a cleared
            # cycle while the marker still holds coins off-exchange.
            off_exchange_for_payload = (
                str(persisted_total)
                if persisted_total is not None
                else event.off_exchange_base
            )
            if persisted_total is not None and Decimal(persisted_total) > Decimal(
                tolerance
            ):
                lead = (
                    f"{event.amount} {base} returned to the exchange"
                    if event.kind == "returned"
                    else f"custody residual {event.residual} {base} cleared"
                )
                message = (
                    f"{lead}, but {persisted_total} {base} is still "
                    f"off-exchange; sell for {symbol} stays blocked "
                    f"(outstanding reconciliation marker; re-reconcile to "
                    f"release)."
                )
            else:
                message = messages.get(
                    event.kind, f"custody {event.kind} for {symbol}."
                )
        else:
            message = messages.get(event.kind, f"custody {event.kind} for {symbol}.")
        payload = build_custody_payload(
            event.kind,
            symbol=symbol,
            base=base,
            message=message,
            movement_id=event.movement_id or None,
            txid=event.txid,
            amount=event.amount,
            off_exchange_base=off_exchange_for_payload,
        )
        await notify_accumulation_custody(payload, config)

    async def _co_located_base_expectation(
        self, base: str, activation_id: str
    ) -> tuple[Decimal, Decimal]:
        """The (owned, off-exchange) base held by the *other* same-base
        positions on this venue.

        The cross-check compares this activation's ledger against the venue's
        unified-account balance, which also carries every co-located
        same-base position (classic DCA deals and other accumulation
        activations), so the expectation must include them. A co-located
        position's off-exchange coins count only while its custody row
        records them. A position without an owner activation still counts as
        on-venue owned base: this check is diagnostic, and a broken
        ownership link should surface as a deficit signal here (the
        ownership-repair paths raise for it where it matters).
        """
        owned = Decimal(0)
        off_exchange = Decimal(0)
        for position in await model.OpenTrades.filter(symbol__startswith=base + "/"):
            if position.lifecycle_mode == "accumulation":
                owner = await model.AccumulationActivation.get_or_none(
                    holding_id=position.id
                )
                if owner is not None and str(owner.id) == str(activation_id):
                    # This activation's own holding: accounted for by the
                    # caller as net quantity minus its own ledger total.
                    continue
                owned += _stored_decimal(position.accumulation_net_quantity, Decimal(0))
                if owner is not None:
                    custody = await model.AccumulationCustody.get_or_none(
                        activation_id=owner.id
                    )
                    if custody is not None:
                        off_exchange += _stored_decimal(
                            custody.off_exchange_base, Decimal(0)
                        )
            elif position.lifecycle_mode == "classic_dca":
                owned += _stored_decimal(position.amount, Decimal(0))
        return owned, off_exchange

    async def _standing_cross_check(
        self,
        activation: model.AccumulationActivation,
        config: dict[str, Any],
        symbol: str,
        now: int,
    ) -> str | None:
        """The balance backstop on the persisted row, for a poll that could
        not fold fresh evidence (capability refusal, movement history down).

        The balance read is independent of the movement history and must not
        go silent during exactly the outages that create deficits: the last
        committed total and tolerance are still the operator's accounting,
        and the persisted force marker carries a pending re-anchor through
        to the comparison. Cadence advances only after a completed
        comparison, the same as the folded path.
        """
        if now < self._next_cross_check_ms.get(symbol, 0):
            return None
        row = await model.AccumulationCustody.get_or_none(activation_id=activation.id)
        if row is None:
            return None
        check = await self._cross_check(
            activation,
            config,
            symbol,
            _stored_decimal(row.off_exchange_base, Decimal(0)),
            row.dust_tolerance or CUSTODY_EPSILON,
            now,
        )
        self._next_cross_check_ms[symbol] = now + CUSTODY_CROSS_CHECK_MS
        return check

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
        the operator must be able to act on it. The comparison runs for every
        live holding on the cross-check cycle, zero ledger included: a stale
        zero (a counted return that aged out and then reversed, a withdrawal
        never seen) hides a venue deficit that only the exit guard would
        catch, by then with the sale already sized. With ``force`` (a
        re-anchored row or a carried failure) the pending force marker is
        cleared once a comparison completes, so the next cycle starts clean.

        The expectation is scoped to the whole base on this venue, not to
        this holding alone: the balance read is the unified-account total,
        which also carries co-located classic DCA deals and other
        accumulation activations, so a standing co-located position must not
        read as a permanent venue surplus.
        """
        if activation.holding_id is None:
            return None
        holding = await model.OpenTrades.get_or_none(id=activation.holding_id)
        if holding is None:
            return None
        net_quantity = _stored_decimal(holding.accumulation_net_quantity, Decimal(0))
        if net_quantity < 0:
            return None
        (
            co_located_owned,
            co_located_off_exchange,
        ) = await self._co_located_base_expectation(symbol.split("/")[0], activation.id)
        # This activation's own off-exchange total is the live fold value;
        # the co-located share is what the sibling rows last recorded.
        expected = max(
            net_quantity + co_located_owned - total - co_located_off_exchange,
            Decimal(0),
        )
        free, used, quantum = await self.adapter.custody_balance(config, symbol)
        venue = Decimal(free) + Decimal(used)
        check_tolerance = max(
            Decimal(tolerance),
            Decimal(quantum) if quantum and Decimal(quantum) > 0 else Decimal(0),
        )
        mismatch = None
        if venue > expected + check_tolerance:
            mismatch = CUSTODY_CROSS_CHECK_SURPLUS
        elif venue < expected - check_tolerance:
            mismatch = CUSTODY_CROSS_CHECK_DEFICIT
        # The persisted kind dedupes across restarts: a mismatch that already
        # surfaced is not re-alerted on the next cross-check cycle. The record
        # takes the symbol lock and retries the write like every other custody
        # mutation, so it can never crash the poll or clobber a committed
        # operator command with a stale full-row save.
        row = await model.AccumulationCustody.get_or_none(activation_id=activation.id)
        # Normalize both sides: a healthy steady state is "none" == "none"
        # and must not write or log a "resolution" of a mismatch that never
        # existed.
        previous = (row.last_cross_check if row is not None else None) or "none"
        if (mismatch or "none") != previous:
            if row is not None:

                async def record() -> None:
                    async with in_transaction() as connection:
                        fresh = await model.AccumulationCustody.get_or_none(
                            activation_id=activation.id
                        ).using_db(connection)
                        if fresh is None:
                            return  # Vanished under the lock; nothing to record.
                        fresh.last_cross_check = mismatch or "none"
                        fresh.last_cross_check_ms = now if mismatch else 0
                        fresh.cross_check_force = False
                        # Every kind transition retires the previous
                        # acceptance: a fresh or a different mismatch must
                        # alert on its own authority, not on an old
                        # acknowledgment. The revision move is what invalidates
                        # an acknowledgment still in flight.
                        fresh.cross_check_acknowledged_at_ms = None
                        fresh.revision += 1
                        await fresh.save(using_db=connection)

                async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
                    if admitted:
                        await run_sqlite_write_with_retry(
                            record, "recording custody cross-check"
                        )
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
            else:
                # Reached only when a previously recorded kind just cleared.
                logging.info(
                    "Custody cross-check resolved: symbol=%s previous=%s",
                    symbol,
                    previous,
                )
        elif row is not None and row.cross_check_force:
            # The comparison completed with an unchanged kind; clear the
            # pending force so the next cycle starts clean.
            async def record_force() -> None:
                async with in_transaction() as connection:
                    fresh = await model.AccumulationCustody.get_or_none(
                        activation_id=activation.id
                    ).using_db(connection)
                    if fresh is None:
                        return  # Vanished under the lock; nothing to record.
                    fresh.cross_check_force = False
                    fresh.revision += 1
                    await fresh.save(using_db=connection)

            async with lifecycle_mutation_coordinator.mutation(symbol) as admitted:
                if admitted:
                    await run_sqlite_write_with_retry(
                        record_force, "clearing the custody cross-check force"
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
