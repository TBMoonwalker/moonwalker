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
    "0": STATUS_PENDING,  # email sent
    "1": STATUS_PENDING,  # confirming
    "6": STATUS_FINAL,  # confirmed
    "7": STATUS_FAILED,  # failed
}

_TEXT_FINAL = {
    "success",
    "completed",
    "confirmed",
    "withdraw success",
    "deposit success",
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


def _is_internal(entry: dict[str, Any]) -> bool:
    """Classify internal transfers before looking at direction or amount.

    Internal transfers (sub-account, futures, funding<->trading wallet) stay on
    the exchange and must never count as custody. CCXT's unified direction is
    sign-based, so an internal transfer appears as an out+in pair; only the
    type-level marker is safe to key on.
    """
    if entry.get("internal") is True:
        return True
    info = _raw_info(entry)
    if info.get("transferType") not in (None, 0, "0"):
        return True
    txid = info.get("txId")
    if isinstance(txid, str) and txid.startswith("Internal transfer"):
        return True
    return False


def _status(venue: str, direction: str, entry: dict[str, Any]) -> str:
    """Normalize from the raw payload; unknown values stay pending."""
    info = _raw_info(entry)
    value = info.get("status", entry.get("status"))
    if value is None:
        return STATUS_PENDING
    if venue == "binance":
        table = (
            _BINANCE_WITHDRAWAL_STATUS
            if direction == MOVEMENT_OUT
            else _BINANCE_DEPOSIT_STATUS
        )
        return table.get(str(value).strip(), STATUS_PENDING)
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
        return None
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
    result: list[AccountMovement] = []
    for entry, direction in entries:
        movement = _normalize(venue, entry, direction)
        if movement is not None:
            result.append(movement)
    return result
