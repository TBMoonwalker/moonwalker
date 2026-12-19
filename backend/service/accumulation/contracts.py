"""Validated storage and decision identities for the accumulation foundation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any
from uuid import UUID

from service.orders.exchange.evidence_types import (
    canonical_decimal as exchange_canonical_decimal,
)

MAX_OBSERVATION_BYTES = 32_768
OBSERVATION_SCHEMA_VERSION = 1


class AccumulationLifecycle(StrEnum):
    """Durable lifecycle states; WAIT reasons do not imply a latched pause."""

    VALIDATING = "validating"
    ENABLED = "enabled"
    BLOCKED = "blocked"
    PAUSED = "paused"
    SWITCHING = "switching"
    SELLING_PARTIAL = "selling_partial"
    CLOSING = "closing"
    STOPPED = "stopped"


# A sale or teardown is blocked while base sits off-exchange beyond tolerance.
OFF_EXCHANGE_CUSTODY_ACTIVE = "OFF_EXCHANGE_CUSTODY_ACTIVE"


class AccumulationStateError(ValueError):
    """Persisted accumulation state is invalid and must block evaluation."""


def canonical_decimal(value: str, *, positive: bool = False) -> str:
    """Validate exact monetary strings with the legacy accumulation exception."""
    try:
        return exchange_canonical_decimal(value, positive=positive)
    except ValueError as exc:
        raise AccumulationStateError(str(exc)) from exc


# The dashboard and the maintenance rebuild expand persisted custody
# quantities to fixed-point notation: an unbounded exponent or an
# oversized coefficient from a crafted or corrupted row would allocate
# a huge string on the event loop per request. The bound covers the
# canonical writer's OUTPUT space - up to 128 fixed-point characters
# now that the writer's round-trip is total - plus the wider forms
# rows persisted before that tightening (or crafted/corrupted rows)
# can carry; rejecting them at restore would be a false positive.
# The length is computed from the coefficient digits and the exponent,
# never by expanding the value.
CUSTODY_EXPANSION_LIMIT = 256


def custody_expansion_length(value: Decimal) -> int:
    """The length of ``format(value, "f")`` computed without expanding.

    A huge exponent is exactly the value this must not format, so the
    length is arithmetic on the coefficient digits and the exponent
    instead of the expansion itself.
    """
    sign, digits, exponent = value.as_tuple()
    if value == 0:
        # Fixed-point notation keeps zero's negative exponent:
        # 0E-3 -> "0.000"; a non-negative exponent has no fractional
        # part, so 0E+2 -> "0".
        if exponent >= 0:
            return 1 + sign
        return 2 - exponent + sign
    coefficient = len(digits)
    if exponent >= 0:
        length = coefficient + exponent
    elif coefficient + exponent > 0:
        length = coefficient + 1
    else:
        length = 2 - exponent
    return length + sign


def custody_quantity_bounded(value: Decimal) -> bool:
    """Finite, nonnegative, and within the displayable fixed-point bound.

    The exponent bound mirrors the canonical writer's own input contract
    (exchange_types.canonical_decimal); the expansion bound keeps the
    fixed-point notation the display and rebuild paths format from
    staying bounded: anything beyond is a DoS, not a quantity.
    """
    if not value.is_finite() or value < 0:
        return False
    if abs(value.as_tuple().exponent) > 128:
        return False
    return custody_expansion_length(value) <= CUSTODY_EXPANSION_LIMIT


# The recognized-fee quote's legitimate output space is set by the
# 512-digit accounting context, not by the base-quantity writer: close
# and archive compute mark = quote_cost / filled and fee_quote =
# fee_base * mark inside it, so an ordinary 3:1-ratio close
# (quote_cost=100, filled=3, fee_base=0.0003) writes a 516-char
# fixed-point quote. The base bound rejects that legitimate fill, so
# the quote keeps its own display bound: the context's realistic worst
# case at canonical input extremes is ~768 chars (a 512-digit mark and
# fee at the smallest exponents) and its full 512-significant-digit
# output space reaches 1023 chars, so 1024 covers every legitimate
# quote while excluding the DoS class (expansion >= 10^6).
CUSTODY_FEE_QUOTE_EXPANSION_LIMIT = 1024


def custody_fee_quote_bounded(value: Decimal) -> bool:
    """Finite, nonnegative, and within the fee quote's display bound.

    The expansion check subsumes the exponent: a quote past the bound
    is a DoS vector (crafted or corrupted), not a charge, and the
    length is arithmetic on the digits and exponent, never an
    expansion of the value.
    """
    if not value.is_finite() or value < 0:
        return False
    return custody_expansion_length(value) <= CUSTODY_FEE_QUOTE_EXPANSION_LIMIT


# Custody presentation states; the sell latch keys off the persisted
# threshold, never off this state, but a restored row must carry a known one.
CUSTODY_STATE_NONE = "none"
CUSTODY_STATE_ACTIVE = "active"
CUSTODY_STATE_RETURNING = "returning"
CUSTODY_STATE_DUST_PENDING = "dust_pending"
CUSTODY_STATES = frozenset(
    {
        CUSTODY_STATE_NONE,
        CUSTODY_STATE_ACTIVE,
        CUSTODY_STATE_RETURNING,
        CUSTODY_STATE_DUST_PENDING,
    }
)
CUSTODY_CROSS_CHECK_SURPLUS = "venue_surplus"
CUSTODY_CROSS_CHECK_DEFICIT = "venue_deficit"
CUSTODY_CROSS_CHECK_KINDS = frozenset(
    {CUSTODY_CROSS_CHECK_SURPLUS, CUSTODY_CROSS_CHECK_DEFICIT}
)

RECOGNIZED_FEES_UNREADABLE = (
    "The recognized custody fee record is unreadable; reconcile the custody "
    "before closing or archiving."
)


def custody_ledger_entry_valid(entry: Any) -> bool:
    """The minimal arithmetic schema every ledger consumer reads unguarded.

    The fold reads ``entry["amount"]`` unguarded, so a missing value must be
    an invalid entry, never a silent zero. Amounts and fees are quantities
    of base the venue moved or charged: a negative value is not a direction
    reversal, it is corruption, and a negative counted move would clamp the
    total to zero and release the latch on the first poll. The fold reads
    the boolean flags by truthiness, so a string flag such as ``"false"``
    is a live boolean, not data: the flags are typed as bool and the
    optional timestamps as int. ``counted`` and ``internal`` must be
    present: both writers (the fold's entry construction and the
    reconciliation marker) always emit them, and a missing ``counted`` reads
    as uncounted - dropping a counted withdrawal from the total, the
    latch-release direction - so an absent flag is an invalid entry, never
    a silent un-count. The quantities are also display-bounded
    (custody_quantity_bounded): the dashboard expands a persisted ledger
    entry to fixed-point notation, so an unbounded exponent or coefficient
    is a DoS, not a quantity.
    """
    if not isinstance(entry, dict):
        return False
    if entry.get("direction") not in ("in", "out"):
        return False
    if not isinstance(entry.get("status"), str):
        return False
    first_seen = entry.get("first_seen_ms")
    if not isinstance(first_seen, int) or isinstance(first_seen, bool):
        return False
    for key in ("amount", "fee"):
        value = entry.get(key)
        if (
            value is None
            or isinstance(value, bool)
            or not isinstance(value, (str, int))
        ):
            return False
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return False
        if not custody_quantity_bounded(parsed):
            return False
    for key in ("counted", "internal"):
        if not isinstance(entry.get(key), bool):
            return False
    for key in ("cleared", "reconciliation"):
        if key in entry and not isinstance(entry[key], bool):
            return False
    for key in ("observed_ms", "final_since_ms", "counted_ms"):
        value = entry.get(key)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int)
        ):
            return False
    return True


def custody_ledger_valid(raw: str | None) -> bool:
    """True when a stored ledger is readable and arithmetically complete.

    An unreadable container on an existing row is not an empty ledger, and
    every element must be valid: a skipped corrupt element would let a
    partial ledger pass and the fold would re-derive a wrong total. The
    fold keys its identity map on the movement id, so a duplicated id
    collapses two entries into one identity while the total sums both, and
    a reconciliation's covered list must be the string ids it iterates:
    a non-list covered is a TypeError out of the fold, not an invalid
    ledger. An empty or absent stored string is the same corruption
    class: the falsy "[]" coercion would let a positive off-exchange
    total restore without any serialized evidence and fold to a zero
    total, releasing the latch over coins still off-exchange.
    """
    if not raw:
        return False
    try:
        value = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(value, list):
        return False
    seen: set[str] = set()
    for entry in value:
        if not (
            isinstance(entry, dict)
            and "movement_id" in entry
            and custody_ledger_entry_valid(entry)
        ):
            return False
        movement_id = entry["movement_id"]
        if not isinstance(movement_id, str) or not movement_id:
            return False
        if movement_id in seen:
            return False
        seen.add(movement_id)
        if entry.get("reconciliation"):
            covered = entry.get("covered")
            if not isinstance(covered, list) or not all(
                isinstance(item, str) for item in covered
            ):
                return False
    return True


def custody_ledger_entries(raw: str | None) -> list[dict[str, Any]]:
    """Parse the append-only ledger; corrupt evidence is dropped, never guessed.

    The detector fold, the operator commands and the restore gate all read
    through this one parser, so a corrupt element can never enter a fold
    from one surface and not the other. The entry schema is the canonical
    contracts check (custody_ledger_entry_valid); container-level integrity
    - duplicate or non-string movement ids, a reconciliation covered list -
    is custody_ledger_valid's job. A caller that needs the complete ledger
    validates strictly first; on a validated ledger this parser's filter is
    the identity.
    """
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return []
    if not isinstance(value, list):
        return []
    return [
        entry
        for entry in value
        if isinstance(entry, dict)
        and "movement_id" in entry
        and custody_ledger_entry_valid(entry)
    ]


def custody_ledger_totals(entries: list[dict[str, Any]]) -> tuple[Decimal, Decimal]:
    """(off-exchange total, fee total) exactly as the detector recomputes them.

    The total sums the outstanding entries - counted, non-internal and not
    cleared - with outbound moves positive and inbound moves negative; the
    fee total sums the transfer fees the next close will still recognize
    (counted, non-internal, not yet marked recognized). The detector fold
    and the operator commands must never disagree on this arithmetic: the
    sell latch and the reconcile delta both key off it. Direction uses the
    contract's own "in"/"out" vocabulary (custody_ledger_entry_valid);
    movements.MOVEMENT_OUT names the same literal. The fold reads amount
    and fee unguarded: entries must have passed the schema check
    (custody_ledger_entry_valid) or been fold-constructed, where both
    fields are schema-valid decimals.
    """
    total = Decimal(0)
    fee_total = Decimal(0)
    for entry in entries:
        if not entry.get("counted") or entry.get("internal"):
            continue
        if entry.get("fee_recognized_ms") is None:
            fee_total += Decimal(entry.get("fee", "0"))
        if not entry.get("cleared"):
            amount = Decimal(entry["amount"])
            total += amount if entry["direction"] == "out" else -amount
    return total, fee_total


def recognized_fees_entry_valid(entry: Any) -> bool:
    """One durable recognized-fee charge: exactly {"date", "quote"}.

    The quote is bounded by the fee-quote contract, not the base
    quantity contract: close and archive compute it inside the
    512-digit accounting context (mark = quote_cost / filled,
    fee_quote = fee_base * mark), so a legitimate fill ratio can
    exceed the base bound (an ordinary 3:1-ratio close writes a
    516-char fixed-point quote). The returns rebuild formats the
    quote to fixed-point notation and persists the result, so
    anything past the fee-quote bound is a DoS, not a charge.
    """
    if not isinstance(entry, dict) or set(entry) != {"date", "quote"}:
        return False
    if not isinstance(entry["date"], str) or not entry["date"]:
        return False
    quote = entry["quote"]
    if quote is None or isinstance(quote, bool) or not isinstance(quote, (str, int)):
        return False
    try:
        parsed = Decimal(str(quote))
    except (InvalidOperation, ValueError):
        return False
    return custody_fee_quote_bounded(parsed)


def recognized_fees_valid(raw: str | None) -> bool:
    """True when the durable recognized-fee record is well-formed."""
    try:
        value = json.loads(raw or "[]")
    except ValueError:
        return False
    if not isinstance(value, list):
        return False
    return all(recognized_fees_entry_valid(entry) for entry in value)


def parse_recognized_fees(raw: str | None) -> list[dict[str, Any]]:
    """Strict parse for the close and archive readers.

    A malformed record is a state error, never an empty record: silently
    treating it as empty would drop a recognized charge from lifetime P&L.
    The operator's reconcile is the repair path.
    """
    try:
        value = json.loads(raw or "[]")
    except ValueError as exc:
        raise AccumulationStateError(RECOGNIZED_FEES_UNREADABLE) from exc
    if not isinstance(value, list) or not all(
        recognized_fees_entry_valid(entry) for entry in value
    ):
        raise AccumulationStateError(RECOGNIZED_FEES_UNREADABLE)
    return value


def _integer(payload: dict[str, Any], name: str, minimum: int = 0) -> int:
    value = payload.get(name)
    if type(value) is not int or value < minimum:
        raise AccumulationStateError(f"Invalid {name}.")
    return value


def _text(payload: dict[str, Any], name: str, limit: int) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AccumulationStateError(f"Invalid {name}.")
    return value


@dataclass(frozen=True)
class AccumulationIdentity:
    """Bind a decision to one account, activation, version and state revision."""

    activation_id: str
    account_scope: str
    generation: str
    state: AccumulationLifecycle
    explicitly_paused: bool
    strategy_version_id: int
    strategy_slug: str
    strategy_version: int
    observation_epoch: int
    baseline_close_ms: int
    revision: int
    consumption_revision: int

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AccumulationIdentity:
        """Reject incomplete identities instead of defaulting them to fresh state."""
        if not isinstance(payload, dict) or set(payload) != set(
            cls.__dataclass_fields__
        ):
            raise AccumulationStateError("Incomplete or unknown accumulation identity.")
        if type(payload.get("explicitly_paused")) is not bool:
            raise AccumulationStateError("Invalid explicitly_paused.")
        try:
            activation_id = str(UUID(_text(payload, "activation_id", 36)))
            generation = str(UUID(_text(payload, "generation", 36)))
            state = AccumulationLifecycle(payload.get("state"))
        except (TypeError, ValueError) as exc:
            raise AccumulationStateError(
                "Invalid accumulation lifecycle identity."
            ) from exc
        return cls(
            activation_id=activation_id,
            account_scope=_text(payload, "account_scope", 128),
            generation=generation,
            state=state,
            explicitly_paused=payload["explicitly_paused"],
            strategy_version_id=_integer(payload, "strategy_version_id", 1),
            strategy_slug=_text(payload, "strategy_slug", 96),
            strategy_version=_integer(payload, "strategy_version", 1),
            observation_epoch=_integer(payload, "observation_epoch"),
            baseline_close_ms=_integer(payload, "baseline_close_ms"),
            revision=_integer(payload, "revision"),
            consumption_revision=_integer(payload, "consumption_revision"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the validated JSON-compatible decision identity."""
        return asdict(self)


def encode_observations(value: dict[str, Any]) -> str:
    """Bound strategy-private JSON and reject nonfinite/unsupported values."""
    if not isinstance(value, dict):
        raise AccumulationStateError("Observations must be an object.")
    try:
        encoded = json.dumps(
            value, allow_nan=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise AccumulationStateError("Invalid observation JSON.") from exc
    if len(encoded.encode("utf-8")) > MAX_OBSERVATION_BYTES:
        raise AccumulationStateError("Observation state exceeds its bounded size.")
    return encoded


def decode_observations(raw: str, schema_version: int) -> dict[str, Any]:
    """Distinguish corrupt or unsupported persisted state from missing state."""
    if schema_version != OBSERVATION_SCHEMA_VERSION:
        raise AccumulationStateError("Unsupported observation schema version.")
    if len(raw.encode("utf-8")) > MAX_OBSERVATION_BYTES:
        raise AccumulationStateError("Observation state exceeds its bounded size.")
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise AccumulationStateError("Corrupt observation JSON.") from exc
    encode_observations(value)
    return value
