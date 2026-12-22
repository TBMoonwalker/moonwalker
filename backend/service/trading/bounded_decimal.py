"""Bounded decimal validation shared by exchange and accumulation paths.

The pure validator lives in the stdlib-only ``trading`` leaf so the exchange
and accumulation wrappers can delegate to it without either importing the
other (or the mode engine that imports it). It raises plain ``ValueError``;
callers that need a domain exception translate it at their boundary.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


def canonical_decimal(value: str, *, positive: bool = False) -> str:
    """Validate exact monetary strings without accepting binary float inputs.

    The round-trip is total: every accepted value's canonical form is
    itself within this contract's bounds, so a persisted value never
    rejects itself when re-canonicalized.
    """
    if not isinstance(value, str) or not value or len(value) > 128:
        raise ValueError("Expected a bounded decimal string.")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal string.") from exc
    if not parsed.is_finite() or parsed < 0 or (positive and parsed == 0):
        raise ValueError("Decimal must be finite and nonnegative.")
    if abs(parsed.as_tuple().exponent) > 128:
        raise ValueError("Decimal exponent is out of bounds.")
    formatted = format(parsed, "f") if parsed else "0"
    if len(formatted) > 128:
        raise ValueError("Decimal canonical form exceeds the length bound.")
    return formatted
