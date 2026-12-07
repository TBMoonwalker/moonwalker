"""Normalized account-movement evidence for custody detection.

Read-only boundary over venue withdrawal/deposit records. Venue status
vocabularies are normalized from the raw payload because CCXT's unified
``status`` is untrusted (incomplete or mismatched for several numeric codes);
internal transfers are classified before direction because the unified
``direction`` is sign-based; and an unrecognized status fails safe to
``pending`` so a move can never be counted as final on a weak signal.

Design record: docs/designs/accumulation-hardware-wallet-custody.md
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from service.accumulation.contracts import AccumulationStateError
from service.accumulation.fill import decimal_evidence

MOVEMENT_OUT = "out"
MOVEMENT_IN = "in"

STATUS_PENDING = "pending"
STATUS_FINAL = "final"
STATUS_FAILED = "failed"


@dataclass(frozen=True)
class AccountMovement:
    """One base-asset movement as reported by the venue's own history."""

    venue: str
    direction: str
    status: str
    amount: str
    fee: str
    movement_id: str
    txid: str | None
    internal: bool
    observed_at_ms: int
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


# Binance reports raw numeric statuses (sapi capital history). Pinned against
# the documented vocabulary; anything else stays pending (fail safe).
# The deposit vocabulary is the current /sapi/v1/capital/deposit/hisrec
# documentation (0 pending, 1 success, 2 rejected, 6 credited but cannot
# withdraw, 7 wrong deposit, 8 waiting user confirm): a successful return
# must reach final so the latch can release, and the credited-but-locked
# state (6) is a completed deposit the account actually holds.
_BINANCE_WITHDRAWAL_STATUS = {
    "0": STATUS_PENDING,  # email sent
    "1": STATUS_PENDING,  # confirming
    "2": STATUS_PENDING,  # waiting for your confirmation
    "3": STATUS_PENDING,  # waiting for arrival
    "4": STATUS_FAILED,  # withdrawal canceled
    "5": STATUS_FAILED,  # withdrawal failed
    "6": STATUS_FINAL,  # withdrawal success
}
_BINANCE_DEPOSIT_STATUS = {
    "0": STATUS_PENDING,  # pending
    "1": STATUS_FINAL,  # success
    "2": STATUS_FAILED,  # rejected
    "6": STATUS_FINAL,  # credited but cannot withdraw (deposit complete)
    "7": STATUS_FAILED,  # wrong deposit
    "8": STATUS_PENDING,  # waiting user confirm
}

_TEXT_FINAL = {
    "ok",
    "success",
    "completed",
    "confirmed",
    "withdraw success",
    "deposit success",
}

# Pinned ccxt 4.5.93 bybit parse_transaction_status maps bybit's string
# status codes into this unified vocabulary before our code sees them;
# anything outside it stays pending (fail safe). Bybit-EU inherits the same
# parser. The v5 deposit endpoint reports a numeric status, and the pinned
# parser passes numeric values through unmapped, so the numeric keys mirror
# the parser's own string mapping (verified against ccxt 4.5.93): a
# confirmed deposit (3) must be able to release the latch. The v5 rollback
# family (7, 70011, 70012, 70013, pinned from Bybit's v5 enum definitions)
# finalizes a blockchain rollback of a credited deposit: 70012 keeps the
# credit valid (final), 70011 deducts it (failed), 7 / 70013 are unresolved.
_BYBIT_STATUS = {
    "ok": STATUS_FINAL,
    "success": STATUS_FINAL,
    "blockchainconfirmed": STATUS_FINAL,
    "3": STATUS_FINAL,  # confirmed deposit (numeric v5 code)
    "7": STATUS_PENDING,  # rollback processing (numeric v5, unresolved)
    "70011": STATUS_FAILED,  # deposit rolled back, no final credit
    "70012": STATUS_FINAL,  # deposit remains successful after rollback review
    "70013": STATUS_PENDING,  # rollback failed, pending manual review
    "pending": STATUS_PENDING,
    "processing": STATUS_PENDING,
    "securitycheck": STATUS_PENDING,
    "unknown": STATUS_PENDING,
    "0": STATUS_PENDING,  # unknown (numeric v5 code)
    "1": STATUS_PENDING,  # to be confirmed (numeric v5 code)
    "2": STATUS_PENDING,  # processing (numeric v5 code)
    "fail": STATUS_FAILED,
    "failed": STATUS_FAILED,
    "canceled": STATUS_FAILED,
    "cancelled": STATUS_FAILED,
    "rejected": STATUS_FAILED,
    "4": STATUS_FAILED,  # deposit failed (numeric v5 code)
}
_TEXT_FAILED = {
    "fail",
    "failed",
    "failure",
    "canceled",
    "cancelled",
    "rejected",
    "withdraw failed",
    "deposit failed",
}


def _raw_info(entry: dict[str, Any]) -> dict[str, Any]:
    info = entry.get("info")
    return info if isinstance(info, dict) else {}


# ccxt client IDs map to the venue names the status vocabularies key on. The
# adapter reports ``str(client.id)``; Bybit EU's client ID is ``bybiteu`` while
# the pinned parser's mapping is documented under ``bybit-eu``. Canonicalizing
# here keeps every downstream branch keyed on one name.
_VENUE_IDS = {"bybiteu": "bybit-eu"}


def _canonical_venue(venue: str) -> str:
    """Map a ccxt client ID to the venue name the status table keys on."""
    key = (venue or "").strip().lower()
    return _VENUE_IDS.get(key, key)


def _is_internal(entry: dict[str, Any]) -> bool:
    """Classify internal transfers before looking at direction or amount.

    Internal transfers (sub-account, futures, funding<->trading wallet) stay on
    the exchange and must never count as custody. CCXT's unified direction is
    sign-based, so an internal transfer appears as an out+in pair; only the
    type-level marker is safe to key on. Bybit's raw ``withdrawType`` marks the
    off-chain kind (1 = transfer to another Bybit account, an email-address
    destination included); only on-chain (0) may ever latch.
    """
    if entry.get("internal") is True:
        return True
    info = _raw_info(entry)
    if info.get("transferType") not in (None, 0, "0"):
        return True
    if info.get("withdrawType") not in (None, 0, "0"):
        return True
    txid = info.get("txId")
    if isinstance(txid, str) and txid.startswith("Internal transfer"):
        return True
    return False


def _status(venue: str, direction: str, entry: dict[str, Any]) -> str:
    """Normalize from the raw payload; unknown values stay pending."""
    info = _raw_info(entry)
    if venue == "binance":
        value = info.get("status", entry.get("status"))
        if value is None:
            return STATUS_PENDING
        table = (
            _BINANCE_WITHDRAWAL_STATUS
            if direction == MOVEMENT_OUT
            else _BINANCE_DEPOSIT_STATUS
        )
        return table.get(str(value).strip(), STATUS_PENDING)
    if venue in ("bybit", "bybit-eu"):
        # The pinned parser already normalized bybit's raw numeric codes;
        # keying on the raw string here would leave every return pending
        # forever and the latch could never release.
        value = entry.get("status")
        if value is None:
            return STATUS_PENDING
        return _BYBIT_STATUS.get(str(value).strip().lower(), STATUS_PENDING)
    value = info.get("status", entry.get("status"))
    if value is None:
        return STATUS_PENDING
    key = str(value).strip().lower()
    if key in _TEXT_FINAL:
        return STATUS_FINAL
    if key in _TEXT_FAILED:
        return STATUS_FAILED
    return STATUS_PENDING


def _fee_base(entry: dict[str, Any], currency: str) -> str:
    """Return the fee in the base asset; foreign-currency fees are not attributed."""
    fee = entry.get("fee")
    if not isinstance(fee, dict) or fee.get("cost") is None:
        return "0"
    fee_currency = fee.get("currency")
    if fee_currency is not None and fee_currency != currency:
        return "0"
    try:
        return decimal_evidence(fee.get("cost"))
    except AccumulationStateError:
        return "0"


def _normalize(venue: str, entry: Any, direction: str) -> AccountMovement | None:
    if not isinstance(entry, dict):
        return None
    currency = entry.get("currency")
    if not isinstance(currency, str) or not currency:
        return None
    try:
        amount = decimal_evidence(entry.get("amount"))
    except AccumulationStateError:
        return None
    movement_id = str(entry.get("id") or _raw_info(entry).get("id") or "")
    if not movement_id:
        # The pinned parsers set no unified id on the deposit records of the
        # target venues, but a deposit always carries the venue's stable
        # chain identity. Identify it by that txid instead of dropping it:
        # a returning coin must be able to release the latch.
        txid = entry.get("txid")
        if not (isinstance(txid, str) and txid.strip()):
            return None
        movement_id = f"txid:{txid.strip()}"
    timestamp = entry.get("timestamp")
    if type(timestamp) is not int or timestamp <= 0:
        return None
    txid = entry.get("txid")
    return AccountMovement(
        venue=venue,
        direction=direction,
        status=_status(venue, direction, entry),
        amount=amount,
        fee=_fee_base(entry, currency),
        movement_id=movement_id,
        txid=txid if isinstance(txid, str) and txid else None,
        internal=_is_internal(entry),
        observed_at_ms=timestamp,
        raw=entry,
    )


def normalize_movements(
    venue: str, entries: list[tuple[Any, str]]
) -> list[AccountMovement]:
    """Normalize raw unified entries tagged with their direction.

    Entries that are not usable movement evidence (missing id, amount,
    currency or timestamp) are dropped, never guessed.
    """
    venue = _canonical_venue(venue)
    result: list[AccountMovement] = []
    for entry, direction in entries:
        movement = _normalize(venue, entry, direction)
        if movement is not None:
            result.append(movement)
    return result
